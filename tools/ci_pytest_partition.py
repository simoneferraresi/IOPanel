"""Disjoint Windows CI pytest partitions, single-pass collection gate, and local parallel runner.

Partition by *module* so all parametrizations and fixtures within a file stay
together:
- ``pure``: AST-verified zero-Qt test modules (no PySide6/pyqtgraph/ui/app/app_settings
  imports anywhere in their transitive local import closure and no pytest-qt fixtures),
  executed with ``-p no:pytest-qt``.
- ``camera``: Qt camera widget, recovery, MainWindow camera, and concurrent camera tests.
- ``plot``: Qt pyqtgraph plot, power-monitor trace, and async scan import/export GUI tests.
- ``instruments``: Qt CT400, piezo, PM5020, EDFA, and SHG synchronized lifecycle tests.
- ``core``: catch-all for all remaining Qt application, MainWindow, MATLAB, chrome, and
  packaging tests (any newly added Qt test module defaults here automatically).
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
GROUPS = ("pure", "core", "instruments", "camera", "plot")

FATAL_QT_STDERR_TOKENS = (
    "QThread: Destroyed",
    "QMutex: destroying locked mutex",
)

_FORBIDDEN_PURE_IMPORT_ROOTS = frozenset(
    {
        "PySide6",
        "pyqtgraph",
        "shiboken6",
        "pytestqt",
        "OpenGL",
        "ui",
        "app",
        "app_settings",
    }
)
_QT_FIXTURE_NAMES = frozenset(
    {
        "qapp",
        "qtbot",
        "qtlog",
        "qtmodeltester",
        "qapp_args",
        "qapp_cls",
        "preserved_application_font",
    }
)

# Keep full MainWindow camera lifecycle, recovery, concurrent acquisition, and
# CT400/SHG MainWindow lifecycle shards balanced in dedicated Python/Qt processes.
CAMERA_PREFIXES = ("test_camera", "test_mainwindow_camera", "test_qt_camera", "test_async_vimba")
CAMERA_FILES = frozenset(
    {
        "test_mainwindow_concurrent_simulated_acquisition.py",
        "test_mainwindow_ct400_shg_lifecycle.py",
        "test_mainwindow_physical_camera_failures.py",
    }
)

# Isolate native pyqtgraph/OpenGL plotting and async scan import/export GUI regressions.
PLOT_PREFIXES = ("test_plot", "test_power_monitor", "test_scan_overlay", "test_scan_import_async")
PLOT_FILES = frozenset(
    {
        "test_lazy_alignment_viewer.py",
        "test_scan_export_async.py",
    }
)

# Group Qt instrument panels, monitors, alignment/laser safety, and piezo/EDFA/SHG lifecycles.
INSTRUMENT_PREFIXES = ("test_ct400", "test_piezo", "test_pm5020", "test_edfa", "test_shg")
INSTRUMENT_FILES = frozenset(
    {
        "test_alignment_worker.py",
        "test_laser_power_safety.py",
    }
)

# Tests requiring Win32 native window activation/focus, desktop OpenGL, or native resize geometry.
# Run serialized in a single QT_QPA_PLATFORM=windows worker during --run-parallel
# while offscreen-safe Qt shards execute concurrently with QT_QPA_PLATFORM=offscreen.
NATIVE_WINDOWS_FOCUS_FILES = frozenset(
    {
        "test_mainwindow_camera_integration.py",
        "test_ui_chrome.py",
        "test_lazy_alignment_viewer.py",
        "test_plot_scan_output_power.py",
    }
)
_OFFSCREEN_SHARD_COUNT = 6
_PURE_SHARD_COUNT = 2
_DEFAULT_MODULE_WEIGHT = 0.10

# Intentional process-boundary tests that spawn bounded child Python interpreters.
# New subprocess tests should batch into an existing boundary module or add a justified entry here.
ALLOWED_SUBPROCESS_TEST_FILES = frozenset(
    {
        "test_app_exception_handling.py",
        "test_camera_tools_cli.py",
        "test_ci_pytest_partition.py",
        "test_matlab_engine_manager.py",
        "test_plot_widget_lifetime.py",
        "test_startup_import_boundaries.py",
        "test_windows_packaging.py",
    }
)
# Only desktop-OpenGL offscreen fallback may skip; all other tests must run by default.
ALLOWED_SKIP_TEST_FILES = frozenset({"test_lazy_alignment_viewer.py"})
_DISALLOWED_TOP_LEVEL_TEST_IMPORTS = frozenset({"scipy", "OpenGL", "pyqtgraph.opengl"})
_PR_NUMBERED_TEST_RE = re.compile(r"^test_pr\d+_.*\.py$")
_SUBPROCESS_SPAWN_ATTRS = frozenset({"run", "Popen", "call", "check_call", "check_output"})
_MODULE_RUNTIME_WEIGHTS: dict[str, float] = {
    "test_startup_import_boundaries.py": 2.40,
    "test_app_exception_handling.py": 2.05,
    "test_windows_packaging.py": 2.00,
    "test_mainwindow_camera_integration.py": 1.99,
    "test_lazy_alignment_viewer.py": 1.87,
    "test_ci_pytest_partition.py": 1.85,
    "test_architecture_boundaries.py": 1.75,
    "test_plot_widget_lifetime.py": 1.48,
    "test_mainwindow_ct400_shg_lifecycle.py": 1.13,
    "test_mainwindow_navigation.py": 1.04,
    "test_scan_export_async.py": 1.02,
    "test_pm5020_worker_lifecycle.py": 0.98,
    "test_pm5020_panel_ui.py": 0.95,
    "test_mainwindow_shutdown_lifecycle.py": 0.82,
    "test_matlab_engine_manager.py": 0.82,
    "test_power_monitor_trace_widget.py": 0.80,
    "test_camera_qt_lifecycle.py": 0.77,
    "test_scan_import.py": 0.70,
    "test_camera_tools_cli.py": 0.59,
    "test_plot_scan_traces.py": 0.58,
    "test_ct400_supervised_campaign.py": 0.55,
    "test_plot_histogram_widget.py": 0.55,
    "test_piezo_replacement_ownership.py": 0.51,
    "test_camera_analysis.py": 0.46,
    "test_unsaved_prompts_and_leases.py": 0.46,
    "test_ct400_connection_state.py": 0.45,
    "test_mainwindow_concurrent_simulated_acquisition.py": 0.45,
    "test_mainwindow_physical_camera_failures.py": 0.44,
    "test_ct400_safe_state_parity.py": 0.43,
    "test_mainwindow_init_lifecycle.py": 0.43,
    "test_shg_shutdown_lifecycle.py": 0.40,
    "test_plot_3d_widget.py": 0.37,
    "test_pm5020.py": 0.35,
    "test_shg_owner_integration_qt.py": 0.35,
    "test_edfa_panel.py": 0.33,
    "test_plot_scan_output_power.py": 0.32,
    "test_alignment_worker.py": 0.22,
    "test_camera_driver.py": 0.27,
    "test_ct400_calibration.py": 0.27,
    "test_ct400_driver.py": 0.27,
    "test_laser_power_safety.py": 0.25,
    "test_plot_overlays.py": 0.25,
    "test_camera_panel_ui.py": 0.23,
    "test_ui_chrome.py": 0.21,
    "test_control_panel_scan.py": 0.19,
    "test_simulated_synchronized_acquisition.py": 0.17,
    "test_camera_discovery_dialog.py": 0.16,
    "test_app_settings.py": 0.14,
    "test_alignment_engine.py": 0.12,
    "test_camera_controls.py": 0.12,
}


@dataclass(frozen=True)
class ParallelShard:
    """Disjoint execution shard for local multi-process parallel pytest runs."""

    name: str
    paths: tuple[str, ...]
    qt_qpa_platform: str | None
    extra_pytest_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class ShardRunResult:
    """Outcome of executing one parallel pytest shard."""

    shard: ParallelShard
    returncode: int
    duration_s: float
    stdout: str
    stderr: str
    qt_lifecycle_errors: tuple[str, ...]


_AST_IMPORT_CACHE: dict[tuple[str, int, int, str, bool], tuple[frozenset[str], bool]] = {}
_PURE_MODULE_CACHE: dict[tuple[str, int, int], bool] = {}
_REPO_MODULE_INDEX_CACHE: dict[Path, dict[str, Path]] = {}

_SKIP_MODULE_INDEX_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".worktrees",
        "build",
        "dist",
        "output",
        "docs",
        "assets",
        "packaging",
    }
)


def module_name_for_path(path: Path, root: Path = REPOSITORY_ROOT) -> tuple[str, bool]:
    """Return ``(dotted_module_name, is_package_init)`` for ``path`` relative to ``root``."""
    full_path = path if path.is_absolute() else (root / path)
    try:
        rel = full_path.relative_to(root)
    except ValueError:
        rel = full_path.resolve().relative_to(root.resolve())
    if rel.name == "__init__.py":
        return ".".join(rel.parent.parts), True
    return ".".join(rel.with_suffix("").parts), False


def resolve_import_from(
    module_name: str,
    is_package_init: bool,
    node: ast.ImportFrom,
    known_modules: AbstractSet[str] | None = None,
) -> set[str]:
    """Resolve absolute and relative ``ast.ImportFrom`` statements into dotted target candidates."""
    targets: set[str] = set()
    if node.level == 0:
        if not node.module:
            return targets
        targets.add(node.module)
        for alias in node.names:
            if alias.name == "*":
                continue
            sub = f"{node.module}.{alias.name}"
            if known_modules is None or sub in known_modules:
                targets.add(sub)
        return targets

    parts = [part for part in module_name.split(".") if part]
    pkg_parts = parts if is_package_init else parts[:-1]
    up = node.level - 1
    if up > len(pkg_parts):
        return targets
    base = pkg_parts[: len(pkg_parts) - up]
    if node.module:
        full = ".".join([*base, node.module])
        if full:
            targets.add(full)
            for alias in node.names:
                if alias.name == "*":
                    continue
                sub = f"{full}.{alias.name}"
                if known_modules is None or sub in known_modules:
                    targets.add(sub)
    else:
        base_mod = ".".join(base)
        if base_mod:
            targets.add(base_mod)
        for alias in node.names:
            if alias.name == "*":
                continue
            sub = ".".join([*base, alias.name])
            if sub and (known_modules is None or sub in known_modules):
                targets.add(sub)
    return targets


def _repo_module_index(root: Path) -> dict[str, Path]:
    is_default_repo = root == REPOSITORY_ROOT
    resolved_root = REPOSITORY_ROOT if is_default_repo else root.resolve()
    cached = _REPO_MODULE_INDEX_CACHE.get(resolved_root)
    if cached is not None and is_default_repo:
        return cached

    mapping: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(resolved_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_MODULE_INDEX_DIRS and not d.startswith("."))
        dir_path = Path(dirpath)
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            file_path = dir_path / filename
            try:
                if not file_path.is_file():
                    continue
            except OSError:
                continue
            mod_name, _is_pkg = module_name_for_path(file_path, resolved_root)
            if mod_name:
                mapping[mod_name] = file_path

    if is_default_repo:
        _REPO_MODULE_INDEX_CACHE[resolved_root] = mapping
    return mapping


def _is_usefixtures_call(func: ast.expr) -> bool:
    while isinstance(func, ast.Attribute):
        if "usefixtures" in func.attr:
            return True
        func = func.value
    return isinstance(func, ast.Name) and "usefixtures" in func.id


def _parse_module_imports_and_qt_fixtures(
    path: Path,
    *,
    module_name: str,
    is_package_init: bool,
) -> tuple[frozenset[str], bool]:
    key_path = os.path.abspath(path)
    st = os.stat(key_path)
    cache_key = (key_path, st.st_mtime_ns, st.st_size, module_name, is_package_init)
    cached = _AST_IMPORT_CACHE.get(cache_key)
    if cached is not None:
        return cached

    with open(key_path, encoding="utf-8") as stream:
        source = stream.read()
    tree = ast.parse(source, filename=key_path)
    imports: set[str] = set()
    uses_qt_fixture = False

    # Imports and function defs can only appear in statement blocks, never inside expressions.
    stack: list[ast.stmt] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
            continue
        if isinstance(node, ast.ImportFrom):
            imports.update(resolve_import_from(module_name, is_package_init, node))
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not uses_qt_fixture:
                args = node.args
                if any(arg.arg in _QT_FIXTURE_NAMES for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)):
                    uses_qt_fixture = True
                else:
                    for decorator in node.decorator_list:
                        if isinstance(decorator, ast.Call) and _is_usefixtures_call(decorator.func):
                            for arg in decorator.args:
                                if (
                                    isinstance(arg, ast.Constant)
                                    and isinstance(arg.value, str)
                                    and arg.value in _QT_FIXTURE_NAMES
                                ):
                                    uses_qt_fixture = True
                                    break
                            if uses_qt_fixture:
                                break
            stack.extend(node.body)
            continue
        if isinstance(node, ast.ClassDef):
            stack.extend(node.body)
            continue
        body = getattr(node, "body", None)
        if body:
            stack.extend(body)
        orelse = getattr(node, "orelse", None)
        if orelse:
            stack.extend(orelse)
        finalbody = getattr(node, "finalbody", None)
        if finalbody:
            stack.extend(finalbody)
        handlers = getattr(node, "handlers", None)
        if handlers:
            for handler in handlers:
                stack.extend(handler.body)
        cases = getattr(node, "cases", None)
        if cases:
            for case in cases:
                stack.extend(case.body)

    result = (frozenset(imports), uses_qt_fixture)
    _AST_IMPORT_CACHE[cache_key] = result
    return result


def _has_forbidden_pure_import(imports: frozenset[str]) -> bool:
    return any(target.split(".", 1)[0] in _FORBIDDEN_PURE_IMPORT_ROOTS for target in imports)


def is_pure_zero_qt_module(path: Path, root: Path = REPOSITORY_ROOT) -> bool:
    """Return True iff the test module has zero Qt/UI/AppSettings imports or pytest-qt fixtures."""
    full_path = path if path.is_absolute() else (root / path)
    key_path = os.path.abspath(full_path)
    try:
        st = os.stat(key_path)
    except OSError:
        return False

    is_default_repo = root == REPOSITORY_ROOT or os.path.abspath(root) == str(REPOSITORY_ROOT)
    resolved_root = REPOSITORY_ROOT if is_default_repo else root.resolve()
    pure_cache_key = (key_path, st.st_mtime_ns, st.st_size)
    if is_default_repo:
        cached_pure = _PURE_MODULE_CACHE.get(pure_cache_key)
        if cached_pure is not None:
            return cached_pure

    key_file = Path(key_path)
    try:
        mod_name, is_pkg_init = module_name_for_path(key_file, resolved_root)
    except ValueError:
        mod_name = "" if key_file.name == "__init__.py" else key_file.stem
        is_pkg_init = key_file.name == "__init__.py"

    try:
        direct_imports, uses_qt_fixture = _parse_module_imports_and_qt_fixtures(
            key_file,
            module_name=mod_name,
            is_package_init=is_pkg_init,
        )
    except (OSError, SyntaxError):
        return False

    if uses_qt_fixture or _has_forbidden_pure_import(direct_imports):
        if is_default_repo:
            _PURE_MODULE_CACHE[pure_cache_key] = False
        return False

    module_index = _repo_module_index(resolved_root)
    visited: set[str] = set()
    expanded_files: set[Path] = {key_file}
    queue: deque[str] = deque(direct_imports)
    if mod_name:
        start_parts = mod_name.split(".")
        for length in range(1, len(start_parts)):
            queue.append(".".join(start_parts[:length]))

    while queue:
        target = queue.popleft()
        if target in visited:
            continue
        visited.add(target)

        parts = target.split(".")
        for length in range(1, len(parts) + 1):
            candidate = ".".join(parts[:length])
            local_file = module_index.get(candidate)
            if local_file is not None and local_file not in expanded_files:
                expanded_files.add(local_file)
                try:
                    sub_mod_name, sub_is_pkg_init = module_name_for_path(local_file, resolved_root)
                    sub_imports, _ = _parse_module_imports_and_qt_fixtures(
                        local_file,
                        module_name=sub_mod_name,
                        is_package_init=sub_is_pkg_init,
                    )
                except (OSError, SyntaxError):
                    if is_default_repo:
                        _PURE_MODULE_CACHE[pure_cache_key] = False
                    return False
                if _has_forbidden_pure_import(sub_imports):
                    if is_default_repo:
                        _PURE_MODULE_CACHE[pure_cache_key] = False
                    return False
                for sub in sub_imports:
                    if sub not in visited:
                        queue.append(sub)

    if is_default_repo:
        _PURE_MODULE_CACHE[pure_cache_key] = True
    return True


def _qt_domain_group_for_name(name: str) -> str:
    if name in CAMERA_FILES or name.startswith(CAMERA_PREFIXES):
        return "camera"
    if name in PLOT_FILES or name.startswith(PLOT_PREFIXES):
        return "plot"
    if name in INSTRUMENT_FILES or name.startswith(INSTRUMENT_PREFIXES):
        return "instruments"
    return "core"


def group_for_module(path: Path, root: Path = REPOSITORY_ROOT) -> str:
    full_path = path if path.is_absolute() else (root / path)
    if full_path.is_file() and is_pure_zero_qt_module(full_path, root=root):
        return "pure"
    return _qt_domain_group_for_name(path.name)


def _group_modules(modules: Sequence[str], root: Path = REPOSITORY_ROOT) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {group: [] for group in GROUPS}
    for mod_path in modules:
        grouped[group_for_module(Path(mod_path), root=root)].append(mod_path)
    return grouped


def discover_modules(root: Path = REPOSITORY_ROOT) -> list[str]:
    """Use pytest's default test-module filename patterns under tests/."""
    directory = root / "tests"
    candidates = set(directory.rglob("test_*.py")) | set(directory.rglob("*_test.py"))
    modules: list[str] = []
    for path in candidates:
        try:
            if path.is_file():
                modules.append(path.relative_to(root).as_posix())
        except OSError:
            continue
    if not modules:
        raise ValueError(f"No test modules found under {directory}")
    return sorted(modules)


def paths_for_group(
    group: str,
    root: Path = REPOSITORY_ROOT,
    *,
    allow_empty: bool = False,
    modules: Sequence[str] | None = None,
) -> list[str]:
    if group not in GROUPS:
        raise ValueError(f"Unknown pytest group: {group!r}")
    discovered = list(modules) if modules is not None else discover_modules(root)
    paths = [path for path in discovered if group_for_module(Path(path), root=root) == group]
    if not paths and not allow_empty:
        raise ValueError(f"No modules assigned to required pytest group {group!r}")
    return paths


def parse_nodeids(output: str) -> list[str]:
    """Extract individual pytest node IDs from --collect-only -q output."""
    nodes = []
    for raw in output.splitlines():
        line = raw.strip().replace("\\", "/")
        if line.startswith("tests/") and "::" in line:
            nodes.append(line)
    return nodes


def collect_nodeids(paths: list[str], root: Path = REPOSITORY_ROOT) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        "--disable-warnings",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:pytest-qt",
        *paths,
    ]
    env = os.environ.copy()
    env.pop("IOPANEL_QT_STRESS_CONFIG", None)
    env.pop("IOPANEL_QT_STRESS_CYCLES", None)
    result = subprocess.run(
        command,
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"pytest collection failed ({result.returncode}) for {paths[:3]!r}:\n"
            f"{result.stdout[-4000:]}\n{result.stderr[-4000:]}"
        )
    nodes = parse_nodeids(result.stdout)
    if not nodes:
        raise RuntimeError(f"No pytest node IDs found in collection output:\n{result.stdout[-2000:]}")
    if len(nodes) != len(set(nodes)):
        raise AssertionError(f"Duplicate pytest node IDs in collection: {paths[:3]!r}")
    return nodes


def _matches_import_prefix(name: str, prefixes: frozenset[str]) -> str | None:
    for prefix in prefixes:
        if name == prefix or name.startswith(f"{prefix}."):
            return prefix
    return None


def _top_level_import_violations(rel_path: str, tree: ast.Module) -> list[str]:
    violations: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                matched = _matches_import_prefix(alias.name, _DISALLOWED_TOP_LEVEL_TEST_IMPORTS)
                if matched:
                    violations.append(
                        f"{rel_path}:{stmt.lineno}: top-level import '{alias.name}' "
                        f"(lazy-import '{matched}' inside test/helper functions to keep collection fast)"
                    )
        elif isinstance(stmt, ast.ImportFrom) and stmt.module:
            matched = _matches_import_prefix(stmt.module, _DISALLOWED_TOP_LEVEL_TEST_IMPORTS)
            if matched:
                violations.append(
                    f"{rel_path}:{stmt.lineno}: top-level import from '{stmt.module}' "
                    f"(lazy-import '{matched}' inside test/helper functions to keep collection fast)"
                )
    return violations


def check_test_hygiene(root: Path = REPOSITORY_ROOT) -> list[str]:
    """Enforce lightweight AST hygiene guardrails across tests/ to prevent test slop."""
    violations: list[str] = []
    modules = discover_modules(root)

    pure_helpers = root / "tests" / "pure_helpers.py"
    if pure_helpers.is_file():
        try:
            tree = ast.parse(pure_helpers.read_text(encoding="utf-8"), filename=str(pure_helpers))
        except (OSError, SyntaxError) as exc:
            violations.append(f"tests/pure_helpers.py: failed to parse ({exc})")
        else:
            violations.extend(_top_level_import_violations("tests/pure_helpers.py", tree))

    for rel_path in modules:
        file_path = root / rel_path
        filename = file_path.name
        if _PR_NUMBERED_TEST_RE.match(filename):
            violations.append(
                f"{rel_path}: PR-numbered test module name is disallowed; extend an existing domain test module instead"
            )
        try:
            tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        except (OSError, SyntaxError) as exc:
            violations.append(f"{rel_path}: failed to parse ({exc})")
            continue

        violations.extend(_top_level_import_violations(rel_path, tree))

        imported_subprocess_callables: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                for alias in node.names:
                    if alias.name in _SUBPROCESS_SPAWN_ATTRS:
                        imported_subprocess_callables.add(alias.asname or alias.name)
            elif isinstance(node, ast.Attribute) and node.attr in {"slow", "skip"}:
                if (
                    filename not in ALLOWED_SKIP_TEST_FILES
                    and isinstance(node.value, ast.Attribute)
                    and node.value.attr == "mark"
                    and isinstance(node.value.value, ast.Name)
                    and node.value.value.id == "pytest"
                ):
                    violations.append(
                        f"{rel_path}:{node.lineno}: pytest.mark.{node.attr} is disallowed "
                        "(all tests must run by default; no hidden slow/skip markers)"
                    )
            elif isinstance(node, ast.Call):
                fn = node.func
                if (
                    filename not in ALLOWED_SKIP_TEST_FILES
                    and isinstance(fn, ast.Attribute)
                    and fn.attr == "skipif"
                    and isinstance(fn.value, ast.Attribute)
                    and fn.value.attr == "mark"
                    and isinstance(fn.value.value, ast.Name)
                    and fn.value.value.id == "pytest"
                ):
                    cond_src = ast.unparse(node.args[0]).replace("'", '"') if node.args else ""
                    if cond_src not in {'os.name != "nt"', 'sys.platform != "win32"'}:
                        violations.append(
                            f"{rel_path}:{node.lineno}: pytest.mark.skipif({cond_src}) is disallowed "
                            '(only Windows platform guards `os.name != "nt"` / `sys.platform != "win32"` are allowed)'
                        )
                elif (isinstance(fn, ast.Name) and fn.id == "MainWindow") or (
                    isinstance(fn, ast.Attribute) and fn.attr == "MainWindow"
                ):
                    violations.append(
                        f"{rel_path}:{node.lineno}: direct MainWindow(...) construction is disallowed; "
                        "use tests.qt_helpers.build_test_mainwindow(...)"
                    )
                elif (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "clipboard"
                    and (
                        (isinstance(fn.value, ast.Name) and fn.value.id == "QApplication")
                        or (isinstance(fn.value, ast.Attribute) and fn.value.attr == "QApplication")
                    )
                ):
                    violations.append(
                        f"{rel_path}:{node.lineno}: direct QApplication.clipboard() call is disallowed; "
                        "monkeypatch an in-memory clipboard double and inspect it directly"
                    )
                elif (
                    filename not in ALLOWED_SKIP_TEST_FILES
                    and isinstance(fn, ast.Attribute)
                    and fn.attr == "skip"
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "pytest"
                ):
                    violations.append(
                        f"{rel_path}:{node.lineno}: pytest.skip(...) is disallowed outside ALLOWED_SKIP_TEST_FILES"
                    )
                elif filename not in ALLOWED_SUBPROCESS_TEST_FILES and (
                    (
                        isinstance(fn, ast.Attribute)
                        and fn.attr in _SUBPROCESS_SPAWN_ATTRS
                        and isinstance(fn.value, ast.Name)
                        and fn.value.id == "subprocess"
                    )
                    or (isinstance(fn, ast.Name) and fn.id in imported_subprocess_callables)
                ):
                    violations.append(
                        f"{rel_path}:{node.lineno}: unallowlisted subprocess spawn in tests "
                        "(batch into an existing boundary module or add a justified entry to ALLOWED_SUBPROCESS_TEST_FILES)"
                    )
    return violations


def verify_partition_coverage(root: Path = REPOSITORY_ROOT) -> dict[str, int]:
    """Single-pass collection and test-hygiene verification ensuring exact bijection and >=1 node per module (TEST-007)."""
    modules = discover_modules(root)
    with ThreadPoolExecutor(max_workers=1) as pool:
        collect_future = pool.submit(collect_nodeids, ["tests"], root=root)
        try:
            grouped = _group_modules(modules, root=root)
            for group in GROUPS:
                if not grouped[group]:
                    raise ValueError(f"No modules assigned to required pytest group {group!r}")
            assigned = [name for group in GROUPS for name in grouped[group]]
            if len(assigned) != len(set(assigned)) or set(assigned) != set(modules):
                raise AssertionError("CI module partitions contain duplicates or do not cover the tests directory")
            hygiene_violations = check_test_hygiene(root)
            if hygiene_violations:
                details = "\n  - ".join(hygiene_violations)
                raise AssertionError(f"Test hygiene guardrail violations ({len(hygiene_violations)}):\n  - {details}")
            all_nodes = collect_future.result()
        except Exception:
            collect_future.cancel()
            raise
    nodes_by_module: dict[str, list[str]] = {}
    for nodeid in all_nodes:
        module_rel = nodeid.split("::", 1)[0]
        nodes_by_module.setdefault(module_rel, []).append(nodeid)

    empty_or_skipped_modules = sorted(set(modules) - set(nodes_by_module))
    unexpected_modules = sorted(set(nodes_by_module) - set(modules))
    if empty_or_skipped_modules or unexpected_modules:
        raise AssertionError(
            f"CI pytest collection module mismatch: "
            f"empty_or_skipped_modules={empty_or_skipped_modules[:10]}, "
            f"unexpected_modules={unexpected_modules[:10]}"
        )

    counts = {group: sum(len(nodes_by_module[module]) for module in grouped[group]) for group in GROUPS}
    if sum(counts.values()) != len(all_nodes):
        raise AssertionError(f"Partition item count sum {sum(counts.values())} != collected {len(all_nodes)}")

    print(
        f"Exact pytest collection preserved: {len(all_nodes)} items across {len(modules)} modules; "
        f"per process: {counts}",
        flush=True,
    )
    return counts


def _module_runtime_weight(mod_path: str) -> float:
    return _MODULE_RUNTIME_WEIGHTS.get(Path(mod_path).name, _DEFAULT_MODULE_WEIGHT)


def _lpt_pack(paths: Sequence[str], max_shards: int) -> list[tuple[str, ...]]:
    shard_count = min(max_shards, len(paths))
    bins: list[list[str]] = [[] for _ in range(shard_count)]
    loads = [0.0] * shard_count
    for mod_path in sorted(paths, key=lambda p: (-_module_runtime_weight(p), p)):
        target_bin = min(range(shard_count), key=lambda idx: (loads[idx], len(bins[idx]), idx))
        bins[target_bin].append(mod_path)
        loads[target_bin] += _module_runtime_weight(mod_path)
    return [tuple(sorted(bucket)) for bucket in bins]


def build_parallel_shards(root: Path = REPOSITORY_ROOT) -> list[ParallelShard]:
    """Plan disjoint local parallel shards keeping Win32 focus/clipboard tests serialized in 1 worker."""
    modules = discover_modules(root)
    grouped = _group_modules(modules, root=root)

    native_windows_paths: list[str] = []
    offscreen_paths: list[str] = []
    for qt_group in ("core", "instruments", "camera", "plot"):
        for mod_path in grouped[qt_group]:
            if Path(mod_path).name in NATIVE_WINDOWS_FOCUS_FILES:
                native_windows_paths.append(mod_path)
            else:
                offscreen_paths.append(mod_path)

    planned: list[ParallelShard] = []
    if native_windows_paths:
        planned.append(
            ParallelShard(
                name="native-windows",
                paths=tuple(sorted(native_windows_paths)),
                qt_qpa_platform="windows",
            )
        )
    if offscreen_paths:
        for index, bucket in enumerate(_lpt_pack(offscreen_paths, _OFFSCREEN_SHARD_COUNT), start=1):
            planned.append(
                ParallelShard(
                    name=f"offscreen-{index}",
                    paths=bucket,
                    qt_qpa_platform="offscreen",
                )
            )
    if grouped["pure"]:
        for index, bucket in enumerate(_lpt_pack(grouped["pure"], _PURE_SHARD_COUNT), start=1):
            planned.append(
                ParallelShard(
                    name="pure" if index == 1 else f"pure-{index}",
                    paths=bucket,
                    qt_qpa_platform=None,
                    extra_pytest_args=("-p", "no:pytest-qt"),
                )
            )

    covered = [path for shard in planned for path in shard.paths]
    if len(covered) != len(set(covered)) or set(covered) != set(modules):
        raise AssertionError("Parallel execution shards contain duplicates or do not cover all test modules")
    return planned


def _extract_fatal_qt_lines(*streams: str) -> tuple[str, ...]:
    bad: list[str] = []
    for text in streams:
        for line in text.splitlines():
            if any(token in line for token in FATAL_QT_STDERR_TOKENS):
                bad.append(line.strip())
    return tuple(bad)


def _execute_shard(
    shard: ParallelShard,
    *,
    root: Path,
    basetemp_root: Path,
    pytest_args: tuple[str, ...],
    timeout_s: int,
) -> ShardRunResult:
    env = os.environ.copy()
    env.pop("IOPANEL_QT_STRESS_CONFIG", None)
    env.pop("IOPANEL_QT_STRESS_CYCLES", None)
    env["PYTHONUNBUFFERED"] = "1"
    if shard.qt_qpa_platform is not None:
        env["QT_QPA_PLATFORM"] = shard.qt_qpa_platform

    shard_basetemp = basetemp_root / shard.name
    command = [
        sys.executable,
        "-u",
        "-m",
        "pytest",
        "-q",
        "--tb=short",
        "-p",
        "no:cacheprovider",
        "-o",
        "faulthandler_timeout=30",
        f"--basetemp={shard_basetemp}",
        *shard.extra_pytest_args,
        *pytest_args,
        *shard.paths,
    ]
    started = time.perf_counter()
    process = subprocess.Popen(
        command,
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
        returncode = process.returncode
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
        returncode = 124
    duration_s = time.perf_counter() - started
    qt_errors = _extract_fatal_qt_lines(stdout, stderr)
    if qt_errors and returncode == 0:
        returncode = 1
    return ShardRunResult(
        shard=shard,
        returncode=returncode,
        duration_s=duration_s,
        stdout=stdout,
        stderr=stderr,
        qt_lifecycle_errors=qt_errors,
    )


def run_parallel_shards(
    root: Path = REPOSITORY_ROOT,
    *,
    max_workers: int | None = None,
    timeout_s: int = 300,
    pytest_args: tuple[str, ...] = (),
) -> int:
    """Execute all repository tests across isolated concurrent pure/offscreen/native-Windows workers."""
    shards = build_parallel_shards(root)
    worker_count = min(len(shards), max_workers) if max_workers is not None else len(shards)
    if worker_count < 1:
        raise ValueError("max_workers must be at least 1")

    wall_started = time.perf_counter()
    results_by_name: dict[str, ShardRunResult] = {}
    with tempfile.TemporaryDirectory(prefix="iopanel-parallel-pytest-") as temp_root_str:
        basetemp_root = Path(temp_root_str)
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            future_map = {
                pool.submit(
                    _execute_shard,
                    shard,
                    root=root,
                    basetemp_root=basetemp_root,
                    pytest_args=pytest_args,
                    timeout_s=timeout_s,
                ): shard
                for shard in shards
            }
            for future in as_completed(future_map):
                res = future.result()
                results_by_name[res.shard.name] = res
                qpa_label = res.shard.qt_qpa_platform or "no-qt"
                status = "PASS" if res.returncode == 0 else f"FAIL(rc={res.returncode})"
                non_empty = [line.strip() for line in res.stdout.splitlines() if line.strip()]
                summary = non_empty[-1] if non_empty else ""
                print(
                    f"[{status}] shard={res.shard.name:<14} qpa={qpa_label:<9} "
                    f"files={len(res.shard.paths):>2} duration={res.duration_s:6.2f}s | {summary}",
                    flush=True,
                )

    ordered_results = [results_by_name[shard.name] for shard in shards]
    wall_s = time.perf_counter() - wall_started
    failed = [res for res in ordered_results if res.returncode != 0]
    for res in failed:
        print(f"\n=== FAILED SHARD: {res.shard.name} (rc={res.returncode}) ===", flush=True)
        if res.qt_lifecycle_errors:
            print(f"Fatal Qt lifecycle stderr: {list(res.qt_lifecycle_errors)}", flush=True)
        if res.stdout.strip():
            print(res.stdout[-4000:], flush=True)
        if res.stderr.strip():
            print(res.stderr[-4000:], file=sys.stderr, flush=True)

    total_files = sum(len(shard.paths) for shard in shards)
    print(
        f"Parallel pytest complete: {len(shards) - len(failed)}/{len(shards)} shards passed "
        f"({total_files} modules) in {wall_s:.2f}s wall time.",
        flush=True,
    )
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="Compare exact pytest node IDs with full collection")
    parser.add_argument(
        "--run-parallel",
        action="store_true",
        help="Run pure, offscreen Qt, and serialized native-Windows focus shards in parallel",
    )
    parser.add_argument("--max-workers", type=int, default=None, help="Cap concurrent parallel shard subprocesses")
    parser.add_argument("--timeout-seconds", type=int, default=300, help="Per-shard wall-clock timeout in seconds")
    parser.add_argument(
        "--reverse-order",
        action="store_true",
        help="Forward --reverse-order to each parallel shard to check shared-fixture isolation",
    )
    parser.add_argument(
        "--shuffle-seed",
        type=int,
        default=None,
        help="Forward --shuffle-seed=N to each parallel shard to check order independence",
    )
    args = parser.parse_args(argv)
    if args.verify == args.run_parallel:
        parser.error("Specify exactly one of --verify or --run-parallel")
    if args.reverse_order and args.shuffle_seed is not None:
        parser.error("Specify at most one of --reverse-order or --shuffle-seed")
    if args.verify:
        verify_partition_coverage()
        return 0
    extra_args: list[str] = []
    if args.reverse_order:
        extra_args.append("--reverse-order")
    if args.shuffle_seed is not None:
        extra_args.append(f"--shuffle-seed={args.shuffle_seed}")
    return run_parallel_shards(
        max_workers=args.max_workers,
        timeout_s=args.timeout_seconds,
        pytest_args=tuple(extra_args),
    )


if __name__ == "__main__":
    raise SystemExit(main())

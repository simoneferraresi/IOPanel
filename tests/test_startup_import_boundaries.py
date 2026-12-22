"""Protect cold-start GUI import boundaries, lazy views, and untouched production delay defaults."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from collections import deque
from pathlib import Path

import pytest

from tools.ci_pytest_partition import module_name_for_path, resolve_import_from

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

# Default-pure inversion: every hardware.*, logic.*, package __init__.py, and root
# production module outside these explicit Qt allowlists is automatically enforced
# zero-Qt at import time. Stale entries fail immediately.
EXPLICIT_QT_BACKEND_MODULES = frozenset(
    {
        # hardware (9)
        "hardware.alignment_worker",
        "hardware.camera",
        "hardware.camera_init_worker",
        "hardware.camera_recovery_worker",
        "hardware.ct400_init_worker",
        "hardware.piezo_connection_worker",
        "hardware.piezo_init_worker",
        "hardware.simulated_camera",
        "hardware.vimba_system_init_worker",
        # logic (13)
        "logic.csv_mat_export_worker",
        "logic.ct400_scan_worker",
        "logic.ct400_workers",
        "logic.edfa_monitor",
        "logic.export_task_lifecycle",
        "logic.matlab_engine_manager",
        "logic.pm5020_monitor",
        "logic.power_monitor_export_worker",
        "logic.qt_worker_lifecycle",
        "logic.scan_export_worker",
        "logic.scan_import_worker",
        "logic.shg_sync_workers",
        "logic.task_runner",
    }
)

EXPLICIT_QT_ROOT_MODULES = frozenset({"app", "app_opengl_smoke", "app_settings", "app_smoke"})

DEFERRED_STARTUP_MODULES = (
    "app_opengl_smoke",
    "app_smoke",
    "ui.log_console",
    "ui.camera_widgets",
    "ui.control_panel",
    "ui.ct400_scan_panel",
    "ui.alignment_panel",
    "ui.pm5020_panel",
    "ui.edfa_panel",
    "ui.shg_synchronized_panel",
    "ui.appearance_dialog",
    "ui.ct400_calibration_dialog",
    "ui.ct400_calibration_campaign",
    "ui.discovery_dialog",
    "ui.notices_dialog",
    "ui.plot_3d_widget",
    "ui.plots.scan_plot_widget",
    "ui.plots.matlab_fig_export",
    "hardware.alignment_worker",
    "hardware.camera",
    "hardware.camera_controls",
    "hardware.camera_frame_utils",
    "hardware.camera_init_worker",
    "hardware.camera_recovery_worker",
    "hardware.ct400",
    "hardware.ct400_abi",
    "hardware.ct400_init_worker",
    "hardware.dummy_ct400",
    "hardware.piezo",
    "hardware.piezo_connection_worker",
    "hardware.piezo_init_worker",
    "hardware.pm5020_sdk_loader",
    "hardware.simulated_camera",
    "hardware.vimba_system_init_worker",
    "logic.alignment_engine",
    "logic.ct400_scan_worker",
    "logic.pm5020_monitor",
    "logic.edfa_monitor",
    "logic.scan_import",
    "logic.scan_import_worker",
    "logic.simulated_synchronized_acquisition",
)

# Core Phase 2/3 PERF-A1 empirical cold-import ceilings (numpy + pyqtgraph stay eager;
# deferred hardware drivers, camera UI, LogConsole, scan/export workers, and inactive tabs stay unloaded).
MAX_COLD_APP_IMPORTTIME_LINES = 595
MAX_COLD_APP_SYS_MODULES = 615


def _discover_production_modules(root: Path = REPOSITORY_ROOT) -> dict[str, tuple[Path, bool]]:
    files: list[Path] = [*root.glob("*.py")]
    for pkg in ("hardware", "logic", "ui"):
        pkg_dir = root / pkg
        if pkg_dir.is_dir():
            files.extend(path for path in pkg_dir.rglob("*.py") if "__pycache__" not in path.parts)
    modules: dict[str, tuple[Path, bool]] = {}
    for path in sorted(files):
        if not path.is_file():
            continue
        mod_name, is_pkg_init = module_name_for_path(path, root)
        if mod_name:
            modules[mod_name] = (path, is_pkg_init)
    return modules


def _is_type_checking_guard(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "TYPE_CHECKING"
    if isinstance(node, ast.Attribute):
        return node.attr == "TYPE_CHECKING" and isinstance(node.value, ast.Name)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return any(_is_type_checking_guard(value) for value in node.values)
    return False


def _extract_import_time_targets(
    tree: ast.Module,
    *,
    module_name: str,
    is_package_init: bool,
) -> set[str]:
    targets: set[str] = set()

    def walk_stmts(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(stmt, ast.Import):
                targets.update(alias.name for alias in stmt.names)
            elif isinstance(stmt, ast.ImportFrom):
                targets.update(resolve_import_from(module_name, is_package_init, stmt))
            elif isinstance(stmt, ast.If):
                if not _is_type_checking_guard(stmt.test):
                    walk_stmts(stmt.body)
                walk_stmts(stmt.orelse)
            elif isinstance(stmt, (ast.ClassDef, ast.With, ast.AsyncWith)):
                walk_stmts(stmt.body)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                walk_stmts(stmt.body)
                for h in stmt.handlers:
                    walk_stmts(h.body)
                walk_stmts(stmt.orelse)
                walk_stmts(stmt.finalbody)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                walk_stmts(stmt.body)
                walk_stmts(stmt.orelse)
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    walk_stmts(case.body)

    walk_stmts(tree.body)
    return targets


def _build_import_graph(root: Path = REPOSITORY_ROOT) -> dict[str, set[str]]:
    modules = _discover_production_modules(root)
    return {
        name: _extract_import_time_targets(
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path)),
            module_name=name,
            is_package_init=is_pkg_init,
        )
        for name, (path, is_pkg_init) in modules.items()
    }


def _transitive_closure(start: str, graph: dict[str, set[str]]) -> set[str]:
    visited: set[str] = set()
    queue: deque[str] = deque([start])
    start_parts = start.split(".")
    for length in range(1, len(start_parts)):
        parent = ".".join(start_parts[:length])
        if parent in graph and parent not in visited:
            visited.add(parent)
            queue.append(parent)
    while queue:
        current = queue.popleft()
        for target in graph.get(current, ()):
            if target not in visited:
                visited.add(target)
                if target in graph:
                    queue.append(target)
            parts = target.split(".")
            for length in range(1, len(parts)):
                parent = ".".join(parts[:length])
                if parent in graph and parent not in visited:
                    visited.add(parent)
                    queue.append(parent)
    return visited


def test_static_production_import_closures_preserve_architectural_boundaries() -> None:
    """Prove import-time isolation algebraically across all production modules (recursive + __init__.py)."""
    modules = _discover_production_modules()
    graph = _build_import_graph()
    assert "app" in graph and "ui.main_window" in graph

    stale_backend = sorted(EXPLICIT_QT_BACKEND_MODULES - set(graph))
    assert not stale_backend, f"Stale EXPLICIT_QT_BACKEND_MODULES entries: {stale_backend}"
    stale_root = sorted(EXPLICIT_QT_ROOT_MODULES - set(graph))
    assert not stale_root, f"Stale EXPLICIT_QT_ROOT_MODULES entries: {stale_root}"

    default_pure_modules = sorted(
        name
        for name, (_path, is_pkg_init) in modules.items()
        if (
            is_pkg_init
            or (
                (name in {"hardware", "logic"} or name.startswith(("hardware.", "logic.")))
                and name not in EXPLICIT_QT_BACKEND_MODULES
            )
            or ("." not in name and name not in {"hardware", "logic", "ui"} and name not in EXPLICIT_QT_ROOT_MODULES)
        )
    )
    assert len(default_pure_modules) >= 40

    for module_name in default_pure_modules:
        closure = _transitive_closure(module_name, graph)
        ancestors = {".".join(module_name.split(".")[:i]) for i in range(1, len(module_name.split(".")))}
        roots = {item.split(".")[0] for item in (closure - ancestors)}
        forbidden = roots & {"PySide6", "pyqtgraph", "shiboken6", "OpenGL", "ui", "app", "app_settings", "vmbpy"}
        assert not forbidden, f"{module_name} transitively imports forbidden packages: {sorted(forbidden)}"
        assert "matlab.engine" not in closure and "matlab" not in roots, f"{module_name} eagerly imports MATLAB"

    for module_name in sorted(name for name in graph if name.startswith("logic.")):
        closure = _transitive_closure(module_name, graph)
        roots = {item.split(".")[0] for item in closure}
        assert not (roots & {"pyqtgraph", "OpenGL", "ui", "app", "app_settings"}), f"{module_name} imports GUI layer"
        assert not any(item.startswith(("PySide6.QtWidgets", "PySide6.QtGui", "scipy.io")) for item in closure)
        assert "matlab.engine" not in closure and "matlab" not in roots

    alignment_closure = _transitive_closure("ui.alignment_panel", graph)
    assert not {"ui.plot_widgets", "ui.plot_3d_widget"}.intersection(alignment_closure)
    assert not any(item == p or item.startswith(f"{p}.") for p in ("pyqtgraph", "OpenGL") for item in alignment_closure)
    assert "matlab.engine" not in alignment_closure

    host_3d_closure = _transitive_closure("ui.alignment_3d_host", graph)
    assert not {"ui.plot_widgets", "ui.plot_3d_widget"}.intersection(host_3d_closure)
    assert not any(item == p or item.startswith(f"{p}.") for p in ("pyqtgraph", "OpenGL") for item in host_3d_closure)
    assert "matlab.engine" not in host_3d_closure

    app_closure = _transitive_closure("app", graph)
    assert "cv2" not in _transitive_closure("ui.camera_widgets", graph)
    assert "cv2" not in app_closure
    assert not any(
        item == p or item.startswith(f"{p}.")
        for p in ("scipy.io", "pyqtgraph.opengl", "OpenGL")
        for item in app_closure
    )
    assert "TLPMX" not in app_closure and "matlab.engine" not in app_closure
    deferred_plot_and_export = {
        "ui.alignment_3d_host",
        "ui.plot_widgets",
        "ui.plots.scan_plot_widget",
        "ui.plots.power_monitor_trace",
        "ui.plots.scan_export",
        "ui.plots.scan_overlays_and_cursor",
        "logic.scan_export_worker",
        "logic.power_monitor_export_worker",
    }
    leaked_plot = deferred_plot_and_export.intersection(app_closure)
    assert not leaked_plot, f"app import closure eagerly loads deferred plot/export modules: {sorted(leaked_plot)}"
    leaked = set(DEFERRED_STARTUP_MODULES).intersection(app_closure)
    assert not leaked, f"app import closure eagerly loads deferred modules: {sorted(leaked)}"

    lazy_tabs = ("ui.alignment_panel", "ui.pm5020_panel", "ui.edfa_panel", "ui.shg_synchronized_panel")
    for tab in lazy_tabs:
        cross = (set(lazy_tabs) - {tab}).intersection(_transitive_closure(tab, graph))
        assert not cross, f"Deferred tab {tab} eagerly cross-imports peer deferred tabs: {sorted(cross)}"


def test_type_checking_guard_rejects_negation_and_extracts_orelse_imports() -> None:
    """Verify negated/disjunctive TYPE_CHECKING expressions and else branches remain runtime imports."""
    for positive in (
        "TYPE_CHECKING",
        "typing.TYPE_CHECKING",
        "TYPE_CHECKING and flag",
        "flag and typing.TYPE_CHECKING",
    ):
        expr = ast.parse(positive, mode="eval").body
        assert _is_type_checking_guard(expr), positive
    for runtime_expr in (
        "not TYPE_CHECKING",
        "not typing.TYPE_CHECKING",
        "TYPE_CHECKING or True",
        "(not TYPE_CHECKING) and flag",
    ):
        expr = ast.parse(runtime_expr, mode="eval").body
        assert not _is_type_checking_guard(expr), runtime_expr

    tree = ast.parse(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    import only_type_checked\n"
        "else:\n"
        "    import runtime_else_target\n"
        "if not TYPE_CHECKING:\n"
        "    import runtime_not_tc_target\n"
    )
    targets = _extract_import_time_targets(tree, module_name="logic.sample", is_package_init=False)
    assert "only_type_checked" not in targets
    assert "runtime_else_target" in targets
    assert "runtime_not_tc_target" in targets


@pytest.mark.skipif(sys.platform != "win32", reason="Production cold-start Qt boundary validated on Windows")
def test_cold_process_staged_import_lazy_views_opengl_and_production_defaults(tmp_path: Path) -> None:
    """Single cold subprocess with one MainWindow verifying staged imports, lazy tabs, GL load, and delay defaults."""
    startup_json = tmp_path / "startup.json"
    probe_script = f"""
import builtins
import importlib
import sys
import time
from pathlib import Path
from unittest.mock import patch

# Stage 1: zero-Qt leaf contracts must never load Qt, resources, or hardware SDKs.
import application_icon_registry
import logic.scan_settings
assert not any(name == "PySide6" or name.startswith("PySide6.") for name in sys.modules)
for forbidden in ("ui.assets", "ui.application_icons", "ui.control_panel", "ui.plot_widgets", "hardware.ct400", "vmbpy", "matlab.engine"):
    assert forbidden not in sys.modules, forbidden

# Stage 2: cold app import defers optional I/O, SDKs, OpenGL, and all inactive views/dialogs.
import app

deferred = {DEFERRED_STARTUP_MODULES!r}
assert not set(deferred).intersection(sys.modules), set(deferred).intersection(sys.modules)
for forbidden in (
    "cv2",
    "scipy.io",
    "TLPMX",
    "matlab.engine",
    "pyqtgraph.opengl",
    "OpenGL.GL",
    "ui.alignment_3d_host",
    "ui.plot_widgets",
    "ui.plots.scan_plot_widget",
    "ui.plots.power_monitor_trace",
    "ui.plots.scan_export",
    "ui.plots.scan_overlays_and_cursor",
    "logic.scan_export_worker",
    "logic.power_monitor_export_worker",
):
    assert forbidden not in sys.modules, f"{{forbidden}} imported eagerly during app import"
assert "pyqtgraph" in sys.modules

# Stage 3 + 4 combined on ONE MainWindow via tools.benchmarks.startup.characterize():
# verifies first-paint + deferred init keep deferred modules unloaded, then exercises each lazy tab before close.
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QApplication, QWidget
import ui.main_window as mw_mod
from tools.benchmarks.startup import characterize

panels = {{"ui.alignment_panel", "ui.pm5020_panel", "ui.edfa_panel", "ui.shg_synchronized_panel"}}

class _StubHistWidget(QWidget):
    def __init__(self, *_a, **_kw): super().__init__()
    def schedule_update(self, _data): pass
    def reset_maxima(self): pass

class _NoThreadHistCtrl(mw_mod.HistogramControlPanel):
    def _setup_worker_and_timer(self):
        self.power_fetch_worker.setParent(self)
        self.power_fetch_thread.start = lambda *_a, **_kw: None
        self._worker_shutdown_complete = True
    def cleanup_worker_thread(self):
        if not self._worker_shutdown_requested:
            self._worker_shutdown_requested = self._worker_shutdown_complete = True
            self.timer.stop()
            self.shutdown_complete.emit()
            if self._close_pending:
                QTimer.singleShot(0, self, self.close)

lazy_tabs_checked = []
orig_close = app.MainWindow.close

def _close_with_lazy_tab_probe(self):
    if not lazy_tabs_checked:
        lazy_tabs_checked.append(True)
        assert not set(deferred).intersection(sys.modules), set(deferred).intersection(sys.modules)
        assert not self.has_log_console
        manager = self.matlab_engine_manager
        real_import = builtins.__import__

        def spy_import(target_set, fn):
            builtins.__import__ = lambda name, *a, **kw: (target_set.add(name), real_import(name, *a, **kw))[1]
            try:
                return fn()
            finally:
                builtins.__import__ = real_import

        attempted_import, attempted_tab = set(), set()
        spy_import(attempted_import, lambda: importlib.import_module("ui.alignment_panel"))
        assert "ui.plot_widgets" not in attempted_import and "pyqtgraph" not in attempted_import
        assert panels.intersection(sys.modules) == {{"ui.alignment_panel"}}
        align = spy_import(attempted_tab, lambda: self.alignment_tab)
        assert align is self.tab_widget.widget(2) and self.alignment_tab is align
        assert "ui.plot_widgets" not in attempted_tab and "pyqtgraph.opengl" not in sys.modules
        assert panels.intersection(sys.modules) == {{"ui.alignment_panel"}}
        assert self.edfa_panel is self.tab_widget.widget(4) and self.edfa_panel is self.edfa_panel
        assert panels.intersection(sys.modules) == {{"ui.alignment_panel", "ui.edfa_panel"}}
        assert self.shg_tab is self.tab_widget.widget(5) and self.shg_tab is self.shg_tab
        assert self.pm5020_panel is self.tab_widget.widget(3) and panels.intersection(sys.modules) == panels
        assert self.matlab_engine_manager is manager
        assert "matlab.engine" not in sys.modules and "pyqtgraph.opengl" not in sys.modules
    return orig_close(self)

with (
    patch.object(mw_mod, "HistogramWidget", _StubHistWidget),
    patch.object(mw_mod, "HistogramControlPanel", _NoThreadHistCtrl),
    patch.object(app.MainWindow, "close", _close_with_lazy_tab_probe),
):
    characterize(Path({str(startup_json)!r}), parent_started=time.perf_counter(), deferred_init_delay_ms=1)
assert lazy_tabs_checked == [True], "Lazy-tab probe did not run"

# Stage 4b: legacy compat exports & untouched production delay defaults.
from ui.control_panel import ScanSettings as LegacyScanSettings, ScanWorker
from ui.plot_widgets import HistogramWidget, PlotWidget, ScanSettings as PlotScanSettings
assert logic.scan_settings.ScanSettings is LegacyScanSettings is PlotScanSettings
assert ScanWorker._LASER_COMMAND_DELAY_MS == 150, ScanWorker._LASER_COMMAND_DELAY_MS
assert PlotWidget and HistogramWidget
assert "matlab.engine" not in sys.modules and "pyqtgraph.opengl" not in sys.modules

# Stage 5: explicit 3D widget construction loads OpenGL on demand, and campaign delay default is intact.
from ui.plot_3d_widget import Plot3DWidget
qt_app = QApplication.instance()
assert qt_app is not None
widget = Plot3DWidget()
assert "pyqtgraph.opengl" in sys.modules and "OpenGL.GL" in sys.modules
widget.close()
widget.deleteLater()
qt_app.processEvents()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog
assert CT400SupervisedCampaignDialog._INTER_RUN_DELAY_MS == 2500
"""
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", probe_script],
        cwd=REPOSITORY_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout[-4000:]}\nstderr:\n{result.stderr[-4000:]}"
    assert startup_json.is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="Core Phase 2/3 PERF-A1 cold-import budget validated on Windows")
def test_cold_app_import_module_budget_perf_a1() -> None:
    """Lock Core Phase 2/3 PERF-A1: cold `import app` stays within tight empirical importtime & sys.modules bounds."""
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    probe = (
        "import sys\n"
        "import app\n"
        f"deferred = {DEFERRED_STARTUP_MODULES!r}\n"
        "leaked = sorted(set(deferred).intersection(sys.modules))\n"
        "assert not leaked, f'Leaked deferred modules: {leaked}'\n"
        "print(f'SYS_MODULES={len(sys.modules)}')\n"
    )
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", probe],
        cwd=REPOSITORY_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout[-2000:]}\nstderr:\n{result.stderr[-2000:]}"
    importtime_lines = sum(1 for line in result.stderr.splitlines() if line.startswith("import time:"))
    sys_modules_line = next(line for line in result.stdout.splitlines() if line.startswith("SYS_MODULES="))
    sys_modules_count = int(sys_modules_line.split("=", 1)[1])
    assert importtime_lines <= MAX_COLD_APP_IMPORTTIME_LINES, (
        f"Cold `import app` loaded {importtime_lines} -X importtime modules (budget <= {MAX_COLD_APP_IMPORTTIME_LINES})"
    )
    assert sys_modules_count <= MAX_COLD_APP_SYS_MODULES, (
        f"Cold `import app` populated {sys_modules_count} sys.modules entries (budget <= {MAX_COLD_APP_SYS_MODULES})"
    )

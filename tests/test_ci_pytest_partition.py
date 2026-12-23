"""Contract tests for 5-group CI partitions, parallel sharding, supervisor safety, and workflow dump guards."""

from __future__ import annotations

import ast
import ctypes
import fnmatch
import json
import logging
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import ci_pytest_partition as partitions
from tools import qt_stall_stress_supervisor as supervisor

WORKFLOWS_DIR = partitions.REPOSITORY_ROOT / ".github" / "workflows"
ACTIONS_DIR = partitions.REPOSITORY_ROOT / ".github" / "actions"
SAFE_DIAGNOSTIC_EXTENSIONS = frozenset({".json", ".jsonl", ".log", ".txt"})
BLOCK_SCALAR_HEADER_RE = re.compile(r"^[|>](?:[+-]?[1-9]|[1-9]?[+-]?)$")


# --- 1. CI pytest 5-group partition & parallel LPT sharding ---


def test_repository_modules_partition_across_five_disjoint_groups_exactly_once() -> None:
    assert partitions.GROUPS == ("pure", "core", "instruments", "camera", "plot")
    modules = partitions.discover_modules()
    groups = {g: partitions.paths_for_group(g, modules=modules) for g in partitions.GROUPS}
    selected = [m for g in partitions.GROUPS for m in groups[g]]
    assert len(modules) == len(set(selected)) and set(selected) == set(modules) and all(groups.values())

    for pure_mod in (
        "tests/test_alignment_engine.py",
        "tests/test_architecture_boundaries.py",
        "tests/test_ci_pytest_partition.py",
        "tests/test_startup_import_boundaries.py",
        "tests/test_scan_import.py",
        "tests/test_config_model.py",
        "tests/test_device_lease_registry.py",
        "tests/test_edfa_readonly.py",
        "tests/test_laser_power.py",
        "tests/test_ct400_driver.py",
        "tests/test_camera_analysis.py",
        "tests/test_camera_controls.py",
        "tests/test_camera_tools_cli.py",
        "tests/test_packaging_contracts.py",
    ):
        assert pure_mod not in modules or pure_mod in groups["pure"]
    for qt_mod in ("tests/test_app_settings.py", "tests/test_windows_packaging.py"):
        assert qt_mod not in modules or qt_mod not in groups["pure"]
    for mod, expected_group in (
        ("tests/test_alignment_worker.py", "instruments"),
        ("tests/test_laser_power_safety.py", "instruments"),
        ("tests/test_pm5020_worker_lifecycle.py", "instruments"),
        ("tests/test_pm5020_panel_ui.py", "instruments"),
        ("tests/test_shg_shutdown_lifecycle.py", "instruments"),
        ("tests/test_mainwindow_physical_camera_failures.py", "camera"),
        ("tests/test_lazy_alignment_viewer.py", "plot"),
    ):
        assert mod not in modules or mod in groups[expected_group]


def test_ast_pure_vs_qt_classification_and_default_assignment(tmp_path: Path) -> None:
    tests_dir, logic_dir = tmp_path / "tests", tmp_path / "logic"
    tests_dir.mkdir()
    logic_dir.mkdir()
    (logic_dir / "pure_helper.py").write_text("VALUE = 42\n", encoding="utf-8")
    (logic_dir / "qt_worker.py").write_text("from PySide6.QtCore import QObject\n", encoding="utf-8")
    for name, src in (
        ("test_pure_math.py", "from logic.pure_helper import VALUE\ndef test_val(): assert VALUE == 42\n"),
        ("test_camera_example.py", "def test_cam(qtbot): pass\n"),
        ("test_plot_example.py", "import pyqtgraph\ndef test_plot(): assert pyqtgraph\n"),
        ("test_ct400_panel.py", "def test_ct400(qtbot): pass\n"),
        ("test_new_qt_feature.py", "def test_feature(qapp): pass\n"),
        ("test_indirect_qt_worker.py", "from logic.qt_worker import QObject\ndef test_worker(): assert QObject\n"),
        (
            "test_deferred_settings_import.py",
            "def test_settings():\n    import ui.app_settings\n    assert ui.app_settings\n",
        ),
    ):
        (tests_dir / name).write_text(src, encoding="utf-8")

    assert partitions.paths_for_group("pure", tmp_path) == ["tests/test_pure_math.py"]
    assert partitions.paths_for_group("camera", tmp_path) == ["tests/test_camera_example.py"]
    assert partitions.paths_for_group("plot", tmp_path) == ["tests/test_plot_example.py"]
    assert partitions.paths_for_group("instruments", tmp_path) == ["tests/test_ct400_panel.py"]
    assert partitions.paths_for_group("core", tmp_path) == [
        "tests/test_deferred_settings_import.py",
        "tests/test_indirect_qt_worker.py",
        "tests/test_new_qt_feature.py",
    ]


def test_relative_imports_and_non_empty_init_cannot_evade_pure_classification(tmp_path: Path) -> None:
    """Relative imports (., .sub, .., over-relative) and non-empty __init__.py must never bypass pure zero-Qt."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "logic" / "sub").mkdir(parents=True)
    (tmp_path / "logic" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "logic" / "sub" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "logic" / "qt_leaf.py").write_text("from PySide6.QtCore import QObject\n", encoding="utf-8")
    (tmp_path / "logic" / "sub" / "rel_dot.py").write_text("from . import qt_sibling\n", encoding="utf-8")
    (tmp_path / "logic" / "sub" / "qt_sibling.py").write_text("from PySide6.QtCore import QTimer\n", encoding="utf-8")
    (tmp_path / "logic" / "sub" / "rel_dotdot.py").write_text("from .. import qt_leaf\n", encoding="utf-8")
    (tmp_path / "logic" / "rel_sub.py").write_text("from .sub import qt_sibling\n", encoding="utf-8")
    (tmp_path / "logic" / "over_rel.py").write_text("from ..... import nonexistent\n", encoding="utf-8")

    # Package whose __init__.py itself pulls in PySide6 via relative import.
    (tmp_path / "pkg_qt" / "nested").mkdir(parents=True)
    (tmp_path / "pkg_qt" / "__init__.py").write_text("from . import secret_qt\n", encoding="utf-8")
    (tmp_path / "pkg_qt" / "secret_qt.py").write_text("from PySide6.QtCore import QObject\n", encoding="utf-8")
    (tmp_path / "pkg_qt" / "nested" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg_qt" / "nested" / "pure_leaf.py").write_text("VALUE = 1\n", encoding="utf-8")

    cases = {
        "test_rel_dot.py": "from logic.sub import rel_dot\ndef test_x(): assert rel_dot\n",
        "test_rel_sub.py": "from logic import rel_sub\ndef test_x(): assert rel_sub\n",
        "test_rel_dotdot.py": "from logic.sub import rel_dotdot\ndef test_x(): assert rel_dotdot\n",
        "test_non_empty_init.py": "from pkg_qt.nested.pure_leaf import VALUE\ndef test_x(): assert VALUE == 1\n",
        "test_over_rel_safe.py": "from logic import over_rel\ndef test_x(): assert over_rel\n",
    }
    for name, src in cases.items():
        (tmp_path / "tests" / name).write_text(src, encoding="utf-8")

    assert partitions.is_pure_zero_qt_module(Path("tests/test_rel_dot.py"), root=tmp_path) is False
    assert partitions.is_pure_zero_qt_module(Path("tests/test_rel_sub.py"), root=tmp_path) is False
    assert partitions.is_pure_zero_qt_module(Path("tests/test_rel_dotdot.py"), root=tmp_path) is False
    assert partitions.is_pure_zero_qt_module(Path("tests/test_non_empty_init.py"), root=tmp_path) is False
    assert partitions.is_pure_zero_qt_module(Path("tests/test_over_rel_safe.py"), root=tmp_path) is True
    assert partitions.paths_for_group("pure", tmp_path) == ["tests/test_over_rel_safe.py"]

    # Over-relative AST import never wraps around via negative slice indexing.
    over_node = ast.parse("from ..... import qt_leaf").body[0]
    assert isinstance(over_node, ast.ImportFrom)
    assert partitions.resolve_import_from("logic.sub.mod", False, over_node) == set()


def test_verify_partition_coverage_mocked_and_real_importorskip_zero_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TEST-007: verify_partition_coverage detects empty/skipped modules both mocked and via real pytest --collect-only."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "__init__.py").write_text("", encoding="utf-8")
    syn = {
        "test_pure_unit.py": "def test_pure(): assert True\n",
        "test_core_unit.py": "def test_core(qtbot): assert True\n",
        "test_ct400_unit.py": "def test_inst(qtbot): assert True\n",
        "test_camera_unit.py": "def test_cam(qtbot): assert True\n",
        "test_plot_unit.py": "def test_plot(qtbot): assert True\n",
    }
    for fn, src in syn.items():
        (tests_dir / fn).write_text(src, encoding="utf-8")

    monkeypatch.setattr(
        partitions,
        "collect_nodeids",
        lambda _p, root=partitions.REPOSITORY_ROOT: [f"tests/{n}::t" for n in sorted(syn)],
    )
    assert partitions.verify_partition_coverage(tmp_path) == dict.fromkeys(partitions.GROUPS, 1)

    monkeypatch.setattr(
        partitions,
        "collect_nodeids",
        lambda _p, root=partitions.REPOSITORY_ROOT: [f"tests/{n}::t" for n in sorted(syn) if n != "test_plot_unit.py"],
    )
    with pytest.raises(AssertionError, match=r"empty_or_skipped_modules=\['tests/test_plot_unit\.py'\]"):
        partitions.verify_partition_coverage(tmp_path)

    monkeypatch.undo()
    (tests_dir / "test_wiped_out.py").write_text(
        'import pytest\npytest.importorskip("definitely_missing_dependency_for_partition_test")\ndef test_x(): assert False\n',
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match=r"empty_or_skipped_modules=\['tests/test_wiped_out\.py'\]"):
        partitions.verify_partition_coverage(tmp_path)


def test_parallel_shards_focus_isolation_lpt_packing_and_nodeid_parser(tmp_path: Path) -> None:
    modules = set(partitions.discover_modules())
    shards = partitions.build_parallel_shards()
    shard_map = {s.name: s for s in shards}
    covered = [p for s in shards for p in s.paths]
    assert len(covered) == len(set(covered)) and set(covered) == modules

    pure_shards = [s for s in shards if s.name.startswith("pure")]
    assert "pure" in shard_map and pure_shards
    assert all(s.qt_qpa_platform is None and s.extra_pytest_args == ("-p", "no:pytest-qt") for s in pure_shards)
    pure_paths = {p for s in pure_shards for p in s.paths}

    win_shards = [s for s in shards if s.qt_qpa_platform == "windows"]
    expected_focus = {
        p for p in modules if Path(p).name in partitions.NATIVE_WINDOWS_FOCUS_FILES and p not in pure_paths
    }
    assert (
        len(win_shards) == 1 and win_shards[0].name == "native-windows" and set(win_shards[0].paths) == expected_focus
    )
    assert all(
        s.qt_qpa_platform == "offscreen" and not expected_focus.intersection(s.paths)
        for s in shards
        if not s.name.startswith("pure") and s.name != "native-windows"
    )

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    heavy = (
        "test_mainwindow_ct400_shg_lifecycle.py",
        "test_pm5020_worker_lifecycle.py",
        "test_pm5020_panel_ui.py",
        "test_plot_scan_traces.py",
        "test_piezo_replacement_ownership.py",
        "test_ct400_connection_state.py",
    )
    focus_sample = min(partitions.NATIVE_WINDOWS_FOCUS_FILES)
    for name in (*heavy, *(f"test_l_{i}_qt.py" for i in range(7)), focus_sample):
        (tests_dir / name).write_text("def test_case(qtbot): pass\n", encoding="utf-8")
    (tests_dir / "test_pure_only.py").write_text("def test_pure(): pass\n", encoding="utf-8")

    syn_shards = partitions.build_parallel_shards(tmp_path)
    syn_map = {s.name: s for s in syn_shards}
    offscreen = [s for s in syn_shards if s.name.startswith("offscreen-")]
    assert syn_map["pure"].paths == ("tests/test_pure_only.py",)
    assert syn_map["native-windows"].paths == (f"tests/{focus_sample}",)
    assert len(offscreen) == partitions._OFFSCREEN_SHARD_COUNT
    assert all(s.qt_qpa_platform == "offscreen" and s.paths for s in offscreen)
    assert len({s.name for s in offscreen for p in s.paths if Path(p).name in heavy}) == min(
        len(heavy), partitions._OFFSCREEN_SHARD_COUNT
    )

    assert partitions.parse_nodeids(
        "tests/test_a.py::test_one[param with spaces]\ntests\\test_b.py::TestClass::test_two[1]\n\n2 tests collected\n"
    ) == ["tests/test_a.py::test_one[param with spaces]", "tests/test_b.py::TestClass::test_two[1]"]


def test_hygiene_guardrails_pass_repository_and_flag_test_slop(tmp_path: Path) -> None:
    assert not hasattr(partitions, "ALLOWED_PR_NUMBERED_TEST_FILES")
    assert partitions.check_test_hygiene() == []

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "pure_helpers.py").write_text("from scipy.io import savemat\n", encoding="utf-8")
    (tests_dir / "test_pr99_sprawl.py").write_text(
        (
            "import os\n"
            "import subprocess\n"
            "import pyqtgraph.opengl as gl\n"
            "import pytest\n"
            "@pytest.mark.slow\n"
            "@pytest.mark.skipif(not os.environ.get('RUN_OPT'), reason='opt-in')\n"
            "def test_bad():\n"
            "    MainWindow()\n"
            "    QApplication.clipboard()\n"
            "    subprocess.run(['echo'])\n"
            "    pytest.skip('nope')\n"
        ),
        encoding="utf-8",
    )
    violations = "\n".join(partitions.check_test_hygiene(tmp_path))
    for needle in (
        "tests/pure_helpers.py:1: top-level import from 'scipy.io'",
        "PR-numbered test module name is disallowed",
        "top-level import 'pyqtgraph.opengl'",
        "pytest.mark.slow is disallowed",
        "pytest.mark.skipif(",
        "direct MainWindow(...) construction is disallowed",
        "direct QApplication.clipboard() call is disallowed",
        "unallowlisted subprocess spawn",
        "pytest.skip(...) is disallowed",
    ):
        assert needle in violations


# --- 2. Supervisor command contracts, PID-reuse guards, and taskkill fallback ---


def test_supervisor_commands_fail_closed_validation_and_direct_script_help(tmp_path: Path) -> None:
    modules = partitions.discover_modules()
    for group in partitions.GROUPS:
        cmd = supervisor._pytest_command(suite=True, suite_group=group)
        group_paths = partitions.paths_for_group(group, modules=modules)
        assert cmd[-len(group_paths) :] == group_paths and "tests" not in cmd
        assert ("no:pytest-qt" in cmd) is (group == "pure")

    assert supervisor._pytest_command(suite=True)[-1] == "tests"
    assert supervisor._pytest_command(suite=False) == [
        sys.executable,
        "-u",
        "-X",
        "faulthandler",
        "-m",
        "tools.qt_stall_stress_child",
    ]
    with pytest.raises(ValueError, match="Unknown pytest group"):
        partitions.paths_for_group("unknown")
    with pytest.raises(ValueError, match="requires --suite"):
        supervisor._pytest_command(suite=False, suite_group="camera")
    with pytest.raises(ValueError, match="requires --suite"):
        supervisor.supervise(tmp_path / "invalid", 30, 1, None, suite_group="camera")
    assert not (tmp_path / "invalid").exists()

    help_probe = """
import runpy, sys
from pathlib import Path
root = Path(sys.argv[1])
for rel in ("tools/qt_stall_stress_supervisor.py", "tools/qt_reliability_campaign.py"):
    script = root / rel
    for k in [m for m in sys.modules if m == "tools" or m.startswith("tools.")]:
        sys.modules.pop(k, None)
    sys.path = [str(script.parent), *[p for p in sys.path if Path(p).resolve() != root.resolve()]]
    sys.argv = [str(script), "--help"]
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as exc:
        assert exc.code == 0, f"{rel} exited {exc.code}"
"""
    res = subprocess.run(
        [sys.executable, "-I", "-c", help_probe, str(partitions.REPOSITORY_ROOT)],
        cwd=partitions.REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, res.stderr


def test_supervisor_identity_parsing_procdump_utf16_and_pid_reuse_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"PID": 1234, "CreationDate": "2026-12-13T09:00:00Z"}
    assert supervisor._parse_process_identity("") is None and supervisor._parse_process_identity("   \n ") is None
    assert supervisor._parse_process_identity("[]") is None
    assert supervisor._parse_process_identity(json.dumps(payload)) == payload
    assert supervisor._parse_process_identity(json.dumps([payload])) == payload
    with pytest.raises(RuntimeError, match="unexpected result"):
        supervisor._parse_process_identity(json.dumps([payload, payload]))
    with pytest.raises(TypeError, match="unexpected result"):
        supervisor._parse_process_identity(json.dumps("invalid-scalar"))

    fake_procdump = tmp_path / "procdump64.exe"
    fake_procdump.write_bytes(b"MZ")
    monkeypatch.setenv("PROCDUMP_PATH", str(fake_procdump))
    baseline = {"PID": 4242, "CreationDate": "2026-12-13T09:00:00.0000000Z"}

    monkeypatch.setattr(
        supervisor, "_process_identity", lambda _p: {"PID": 4242, "CreationDate": "2026-12-13T09:05:00Z"}
    )
    assert supervisor._capture_stack(4242, baseline, tmp_path)["status"] == "identity_mismatch"

    ids = iter([baseline, {"PID": 4242, "CreationDate": "2026-12-13T09:06:00Z"}])
    monkeypatch.setattr(supervisor, "_process_identity", lambda _p: next(ids))
    monkeypatch.setattr(subprocess, "run", lambda *a, **_kw: subprocess.CompletedProcess(a[0], 0, b"", b""))
    assert supervisor._capture_stack(4242, baseline, tmp_path)["status"] == "identity_changed_during_capture"

    monkeypatch.setattr(supervisor, "_process_identity", lambda _p: baseline)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: (
            Path(cmd[-1]).write_bytes(b"MDMP-header"),
            subprocess.CompletedProcess(cmd, 0, "ProcDump v11.0\r\nDump 1 complete.\r\n".encode("utf-16-le"), b""),
        )[1],
    )
    captured = supervisor._capture_stack(4242, baseline, tmp_path)
    assert captured["status"] == "captured" and captured["bytes"] > 0 and "Dump 1 complete." in captured["stdout"]


def _patch_taskkill(monkeypatch: pytest.MonkeyPatch, action) -> None:
    real_run = supervisor.subprocess.run
    monkeypatch.setattr(
        supervisor.subprocess,
        "run",
        lambda args, *pos, **kw: (
            action(args, kw)
            if args and str(args[0]).casefold().endswith("taskkill.exe")
            else real_run(args, *pos, **kw)
        ),
    )


def test_terminate_process_tree_falls_back_on_all_taskkill_failures(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(supervisor.os, "name", "nt", raising=False)
    monkeypatch.setattr(supervisor, "_snapshot_windows_descendants", lambda _pid: ([], None))
    monkeypatch.setattr(supervisor, "_terminate_windows_pids", lambda *_args: None)

    for action, expected_log in (
        (lambda _a, _k: (_ for _ in ()).throw(PermissionError("Access is denied")), "taskkill.exe failed"),
        (lambda _a, _k: (_ for _ in ()).throw(OSError("taskkill unavailable")), "taskkill.exe failed"),
        (lambda _a, _k: (_ for _ in ()).throw(subprocess.TimeoutExpired(["taskkill.exe"], 10)), "taskkill.exe failed"),
        (lambda args, _k: subprocess.CompletedProcess(args, 5, b"", b"ERROR: Access is denied."), "returncode=5"),
    ):
        events, alive = [], [True]
        proc = SimpleNamespace(
            pid=99999,
            poll=lambda a=alive: None if a[0] else -9,
            kill=lambda a=alive, ev=events: (ev.append("kill"), a.__setitem__(0, False)),
            terminate=lambda a=alive, ev=events: (ev.append("kill"), a.__setitem__(0, False)),
            wait=lambda *, timeout=None, ev=events: (ev.append(f"wait:{timeout}"), -9)[1],
        )
        _patch_taskkill(monkeypatch, action)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            supervisor._terminate_process_tree(proc)  # type: ignore[arg-type]
        assert proc.poll() is not None and events == ["kill", "wait:10"]
        assert any(expected_log in r.message for r in caplog.records)


def test_supervise_manifest_cleanup_failure_exit_code_and_timeout_taskkill_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _fake_popen(rc: int | None):
        state = [rc]
        return SimpleNamespace(
            pid=77777,
            poll=lambda: state[0],
            wait=lambda timeout=None: -9 if state[0] is None else state[0],
            kill=lambda: state.__setitem__(0, -9),
        )

    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *_a, **_kw: _fake_popen(None))
    monkeypatch.setattr(
        supervisor, "_process_identity", lambda _p: {"ExecutablePath": "C:/x.exe", "CommandLine": "pytest"}
    )
    monkeypatch.setattr(
        supervisor, "_terminate_process_tree", lambda _p: (_ for _ in ()).throw(RuntimeError("teardown boom"))
    )
    out_err = tmp_path / "diag-cleanup-error"
    assert supervisor.supervise(out_err, timeout_s=5, cycles=1, procdump_path=None, suite=True) == 2
    m_err = json.loads((out_err / "manifest.json").read_text(encoding="utf-8"))
    assert "identity did not match" in m_err["supervisor_error"] and "teardown boom" in m_err["cleanup_error"]

    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *_a, **_kw: _fake_popen(42))
    monkeypatch.setattr(
        supervisor, "_process_identity", lambda _p: (_ for _ in ()).throw(subprocess.TimeoutExpired(["pwsh"], 15))
    )
    out_nz = tmp_path / "diag-nonzero"
    assert supervisor.supervise(out_nz, timeout_s=10, cycles=1, procdump_path=None, suite=True) == 42
    m_nz = json.loads((out_nz / "manifest.json").read_text(encoding="utf-8"))
    assert m_nz["returncode"] == 42 and m_nz["timed_out"] is False and "supervisor_error" not in m_nz

    monkeypatch.undo()
    monkeypatch.setattr(
        supervisor,
        "_pytest_command",
        lambda suite, *, suite_group=None: [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    monkeypatch.setattr(
        supervisor, "_process_identity", lambda _p: (_ for _ in ()).throw(subprocess.TimeoutExpired(["pwsh"], 15))
    )
    ticks = iter((0.0, 2.0, 2.0, 2.0))
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: next(ticks, 2.0))
    _patch_taskkill(monkeypatch, lambda _a, _k: (_ for _ in ()).throw(PermissionError("Access is denied")))
    out_to = tmp_path / "diag-timeout"
    assert supervisor.supervise(out_to, timeout_s=1, cycles=1, procdump_path=None, suite=True) == 124
    m_to = json.loads((out_to / "manifest.json").read_text(encoding="utf-8"))
    assert m_to["timed_out"] is True and m_to["returncode"] != 0 and "supervisor_error" not in m_to


@pytest.mark.skipif(os.name != "nt", reason="Windows Toolhelp32 descendant reaping")
def test_terminate_process_tree_reaps_grandchild_on_partial_taskkill_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    inner = "import os, time; print(os.getpid(), flush=True); time.sleep(60)"
    script = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {inner!r}])"
    proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=False)
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.restype, api.OpenProcess.argtypes = (
        ctypes.c_void_p,
        [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32],
    )
    api.WaitForSingleObject.restype, api.WaitForSingleObject.argtypes = (
        ctypes.c_uint32,
        [ctypes.c_void_p, ctypes.c_uint32],
    )
    api.TerminateProcess.restype, api.TerminateProcess.argtypes = ctypes.c_int, [ctypes.c_void_p, ctypes.c_uint32]
    api.CloseHandle.argtypes = [ctypes.c_void_p]
    sync_handle = grandchild_pid = None
    try:
        assert proc.stdout is not None
        grandchild_pid = int(proc.stdout.readline().strip())
        sync_handle = api.OpenProcess(0x00100000, False, grandchild_pid)
        assert sync_handle

        def partial_taskkill(args, _kw):
            proc.kill()
            proc.wait(timeout=5)
            assert proc.poll() is not None and api.WaitForSingleObject(sync_handle, 0) != 0
            return subprocess.CompletedProcess(args, 1, b"", b"ERROR: Access is denied.")

        _patch_taskkill(monkeypatch, partial_taskkill)
        with caplog.at_level(logging.WARNING):
            supervisor._terminate_process_tree(proc)
        assert proc.poll() is not None and api.WaitForSingleObject(sync_handle, 5000) == 0
        assert any("returncode=1" in r.message for r in caplog.records)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if grandchild_pid is not None and sync_handle and api.WaitForSingleObject(sync_handle, 0) != 0:
            term = api.OpenProcess(0x0001, False, grandchild_pid)
            if term:
                api.TerminateProcess(term, 1)
                api.CloseHandle(term)
        if sync_handle:
            api.CloseHandle(sync_handle)
        if proc.stdout is not None:
            proc.stdout.close()


# --- 3. GitHub Actions workflow dump-upload safety (PR-01 / IOP-022) ---


def _scan_workflow_uploads(text: str, name: str) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """Extract (job, upload_paths) and check dump-upload safety for GitHub Actions workflow YAML."""
    jobs_blocks: dict[str, list[str]] = {}
    in_jobs, jobs_ind, cur_job, job_ind = False, -1, None, -1
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        ind = len(raw) - len(raw.lstrip(" "))
        if not in_jobs:
            if s == "jobs:":
                in_jobs, jobs_ind = True, ind
            continue
        if ind <= jobs_ind:
            break
        if cur_job is None or ind <= job_ind:
            if m := re.match(r"^([A-Za-z0-9_-]+):\s*(?:#.*)?$", s):
                cur_job, job_ind = m.group(1), ind
                jobs_blocks[cur_job] = []
            continue
        jobs_blocks[cur_job].append(raw)

    uploads, violations = [], []
    for job, jlines in jobs_blocks.items():
        jtxt = "\n".join(jlines)
        sup_dirs = (
            {m.group(1).strip().strip("/\\") for m in re.finditer(r"--output(?:=|\s+)([^\s'\"`]+)", jtxt)}
            if "qt_stall_stress_supervisor" in jtxt
            else set()
        )
        dump_job = bool(sup_dirs) or "procdump" in jtxt.casefold() or "qt_stall_stress_supervisor" in jtxt
        sample_dumps = [f"{d}/pytest-1234-hang.dmp" for d in sorted(sup_dirs)] or ["pytest-1234-hang.dmp"]
        i = 0
        while i < len(jlines):
            s = jlines[i].strip()
            if not re.match(r"^(?:-\s*)?uses:\s*['\"]?actions/upload-artifact", s):
                i += 1
                continue
            step_ind = len(jlines[i]) - len(jlines[i].lstrip(" ")) + (2 if s.startswith("- ") else 0)
            paths: list[str] = []
            j = i + 1
            while j < len(jlines):
                rs = jlines[j].strip()
                if not rs or rs.startswith("#"):
                    j += 1
                    continue
                ind = len(jlines[j]) - len(jlines[j].lstrip(" "))
                if ind < step_ind or (ind == step_ind and rs.startswith("- ")):
                    break
                if pm := re.match(r"^path:\s*(.*)$", re.sub(r"\s+#.*$", "", rs)):
                    val = pm.group(1).strip()
                    if BLOCK_SCALAR_HEADER_RE.fullmatch(val):
                        j += 1
                        while j < len(jlines) and (
                            not jlines[j].strip() or len(jlines[j]) - len(jlines[j].lstrip(" ")) > ind
                        ):
                            if jlines[j].strip():
                                paths.append(jlines[j].strip())
                            j += 1
                        continue
                    if scalar := val.strip("'\""):
                        paths.append(scalar)
                j += 1
            uploads.append((job, paths))
            pos, label = [p for p in paths if not p.startswith("!")], f"{name}:{job}"
            if not pos:
                violations.append(f"{label} has no positive artifact upload paths")
            for entry in pos:
                norm = entry.replace("\\", "/")
                if ".dmp" in entry.casefold():
                    violations.append(f"{label} explicitly includes dump pattern {entry!r}")
                if not dump_job:
                    continue
                if norm.endswith("/") or norm.rstrip("/") in sup_dirs:
                    violations.append(f"{label} uploads unfiltered dump-capable directory {entry!r}")
                elif any(ch in norm for ch in "*?["):
                    violations.append(f"{label} uses wildcard {entry!r} in a dump-capable job")
                elif Path(norm).suffix.casefold() not in SAFE_DIAGNOSTIC_EXTENSIONS:
                    violations.append(f"{label} uploads non-allowlisted entry {entry!r}")
                elif any(
                    sd.startswith(norm.rstrip("/") + "/")
                    or norm.rstrip("/") == sd
                    or fnmatch.fnmatchcase(sd.casefold(), norm.casefold())
                    for sd in sample_dumps
                ):
                    violations.append(f"{label} matches raw dump")
            i = j
    return uploads, violations


def test_github_workflows_block_raw_dump_uploads_and_keep_diagnostic_allowlist() -> None:
    workflow_files = sorted([*WORKFLOWS_DIR.glob("*.yml"), *WORKFLOWS_DIR.glob("*.yaml")])
    assert {"qt-stall-diagnostic.yml", "tests.yml"}.issubset({p.name for p in workflow_files})
    total_uploads, all_violations = 0, []
    for wf in workflow_files:
        uploads, violations = _scan_workflow_uploads(wf.read_text(encoding="utf-8"), wf.name)
        assert uploads, f"Expected upload-artifact step in {wf.name}"
        total_uploads += len(uploads)
        all_violations.extend(violations)
    assert total_uploads >= 4 and not all_violations, "\n".join(all_violations)

    diag_text = (WORKFLOWS_DIR / "qt-stall-diagnostic.yml").read_text(encoding="utf-8")
    tests_text = (WORKFLOWS_DIR / "tests.yml").read_text(encoding="utf-8")
    procdump_action_text = (ACTIONS_DIR / "install-procdump" / "action.yml").read_text(encoding="utf-8")
    assert "uses: ./.github/actions/install-procdump" in diag_text
    assert "uses: ./.github/actions/install-procdump" in tests_text
    assert "PROCDUMP_PATH" in procdump_action_text
    diag_uploads, _ = _scan_workflow_uploads(diag_text, "qt-stall-diagnostic.yml")
    assert len(diag_uploads) == 1
    assert [p for p in diag_uploads[0][1] if not p.startswith("!")] == [
        "qt-stall-artifacts/manifest.json",
        "qt-stall-artifacts/progress.jsonl",
        "qt-stall-artifacts/pytest.stdout.log",
        "qt-stall-artifacts/pytest.stderr.log",
    ]
    assert any(p.startswith("!") and p.casefold().endswith(".dmp") for p in diag_uploads[0][1])

    for bad_path, expected in (
        ("path: qt-stall-artifacts/", "unfiltered dump-capable directory"),
        ("path: qt-stall-artifacts/*", "uses wildcard"),
        ("path: qt-stall-artifacts/pytest-123-hang.dmp", "explicitly includes dump pattern"),
        ("path: |2\n            qt-stall-artifacts/", "unfiltered dump-capable directory"),
        ("path: |-2\n            qt-stall-artifacts/*.dmp", "explicitly includes dump pattern"),
    ):
        syn = (
            "jobs:\n  qt-stress:\n    steps:\n"
            "      - run: python -m tools.qt_stall_stress_supervisor --output qt-stall-artifacts\n"
            f"      - uses: actions/upload-artifact@v7.0.2\n        with:\n          {bad_path}\n"
        )
        _, viols = _scan_workflow_uploads(syn, "synthetic.yml")
        assert any(expected in v for v in viols), (bad_path, viols)


def test_ci_supply_chain_uv_policy_ruff_dependabot_and_docs_sync() -> None:
    repo = partitions.REPOSITORY_ROOT
    workflow_files = sorted([*WORKFLOWS_DIR.glob("*.yml"), *WORKFLOWS_DIR.glob("*.yaml")])
    assert {"tests.yml", "qt-stall-diagnostic.yml", "windows-package.yml", "performance-baseline.yml"}.issubset(
        {p.name for p in workflow_files}
    )
    action_files = sorted([*ACTIONS_DIR.glob("*/action.yml"), *ACTIONS_DIR.glob("*/action.yaml")])
    assert {"setup-python-uv", "install-procdump"}.issubset({p.parent.name for p in action_files})

    pinned_uses_re = re.compile(
        r"^(?:-\s*)?uses:\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@([0-9a-f]{40})\s+#\s+v\d+\.\d+\.\d+$"
    )
    local_uses_re = re.compile(r"^(?:-\s*)?uses:\s*\./\.github/actions/([A-Za-z0-9_.-]+)$")
    setup_python_uv_count = 0
    procdump_workflows: list[str] = []
    for wf in workflow_files:
        text = wf.read_text(encoding="utf-8")
        assert re.search(r"(?m)^permissions:\s*\r?\n\s+contents:\s*read\b", text), (
            f"{wf.name} must declare explicit top-level 'permissions: contents: read'"
        )
        assert "Procdump.zip" not in text, (
            f"{wf.name} must invoke ./.github/actions/install-procdump instead of inlining Procdump.zip"
        )
        lines = text.splitlines()
        seen_checkout = False
        for idx, raw in enumerate(lines):
            stripped = raw.strip()
            if stripped == "steps:":
                seen_checkout = False
                continue
            if not re.match(r"^(?:-\s*)?uses:", stripped):
                continue
            local_match = local_uses_re.fullmatch(stripped)
            if local_match is not None:
                action_name = local_match.group(1)
                assert seen_checkout, f"{wf.name}:{idx + 1} invokes local action before actions/checkout: {stripped}"
                assert (ACTIONS_DIR / action_name / "action.yml").is_file(), (
                    f"{wf.name}:{idx + 1} references missing local composite action: {stripped}"
                )
                if action_name == "setup-python-uv":
                    setup_python_uv_count += 1
                elif action_name == "install-procdump":
                    procdump_workflows.append(wf.name)
                continue
            match = pinned_uses_re.fullmatch(stripped)
            assert match is not None, f"{wf.name}:{idx + 1} is not pinned to a 40-char SHA with # vX.Y.Z: {stripped}"
            if match.group(1) == "actions/checkout":
                seen_checkout = True
            assert match.group(1) != "astral-sh/setup-uv", (
                f"{wf.name}:{idx + 1} must invoke ./.github/actions/setup-python-uv instead of inline astral-sh/setup-uv"
            )

    setup_python_in_action = 0
    setup_uv_in_action = 0
    for action_file in action_files:
        action_rel = action_file.relative_to(repo).as_posix()
        action_text = action_file.read_text(encoding="utf-8")
        assert re.search(r'(?m)^\s+using:\s*["\']?composite["\']?\s*$', action_text), (
            f"{action_rel} must declare using: composite"
        )
        action_lines = action_text.splitlines()
        for idx, raw in enumerate(action_lines):
            stripped = raw.strip()
            if not re.match(r"^(?:-\s*)?uses:", stripped):
                continue
            match = pinned_uses_re.fullmatch(stripped)
            assert match is not None, f"{action_rel}:{idx + 1} is not pinned to a 40-char SHA with # vX.Y.Z: {stripped}"
            if action_file.parent.name == "setup-python-uv" and match.group(1) == "actions/setup-python":
                setup_python_in_action += 1
            if action_file.parent.name == "setup-python-uv" and match.group(1) == "astral-sh/setup-uv":
                setup_uv_in_action += 1
                block = "\n".join(action_lines[idx : idx + 10])
                assert re.search(r'version:\s*"0\.14\.0"', block), (
                    f"{action_rel}:{idx + 1} must pin astral-sh/setup-uv version to 0.14.0"
                )
                assert re.search(r'checksum:\s*"[0-9a-f]{64}"', block), (
                    f"{action_rel}:{idx + 1} must pin a 64-char SHA-256 checksum for astral-sh/setup-uv"
                )
                assert re.search(r"require-checksums:\s*true\b", block), (
                    f"{action_rel}:{idx + 1} must enable require-checksums on astral-sh/setup-uv"
                )
                assert re.search(r"enable-cache:\s*", block), (
                    f"{action_rel}:{idx + 1} must pass enable-cache to astral-sh/setup-uv"
                )

    assert setup_python_in_action == 1, "Expected pinned actions/setup-python in setup-python-uv/action.yml"
    assert setup_uv_in_action == 1, "Expected pinned astral-sh/setup-uv in setup-python-uv/action.yml"
    assert setup_python_uv_count >= 10, (
        f"Expected >= 10 setup-python-uv invocations across workflows, got {setup_python_uv_count}"
    )
    assert set(procdump_workflows) == {"qt-stall-diagnostic.yml", "tests.yml"}

    procdump_text = (ACTIONS_DIR / "install-procdump" / "action.yml").read_text(encoding="utf-8")
    assert "Procdump.zip" in procdump_text and "Expand-Archive" in procdump_text
    zip_idx = procdump_text.index("Procdump.zip")
    expand_idx = procdump_text.index("Expand-Archive")
    assert re.search(r"\$expectedArchiveSha256\s*=\s*'[0-9A-Fa-f]{64}'", procdump_text)
    assert re.search(r"\$expectedBinarySha256\s*=\s*'[0-9A-Fa-f]{64}'", procdump_text)
    assert "Get-FileHash" in procdump_text[zip_idx:expand_idx], (
        "install-procdump/action.yml must verify Procdump.zip SHA-256 before Expand-Archive"
    )
    assert "Get-FileHash" in procdump_text[expand_idx:], (
        "install-procdump/action.yml must verify extracted procdump64.exe SHA-256"
    )
    assert "Get-AuthenticodeSignature" in procdump_text and "CN=" in procdump_text
    assert "PROCDUMP_PATH=" in procdump_text

    tests_wf = (WORKFLOWS_DIR / "tests.yml").read_text(encoding="utf-8")
    assert "concurrency:" in tests_wf and "cancel-in-progress:" in tests_wf
    assert "python-313-compat:" in tests_wf
    assert "uv-audit:" in tests_wf
    py313_block = tests_wf.split("python-313-compat:", 1)[1].split("uv-audit:", 1)[0]
    assert "continue-on-error: true" in py313_block
    assert 'python-version: "3.13"' in py313_block
    assert "--python 3.13 --no-default-groups --group test" in py313_block
    assert "uv run --no-default-groups --no-sync --python 3.13" in py313_block
    uv_audit_block = tests_wf.split("uv-audit:", 1)[1]
    assert "continue-on-error: true" in uv_audit_block
    assert "uv audit --locked --no-group lab" in uv_audit_block

    win_pkg_wf = (WORKFLOWS_DIR / "windows-package.yml").read_text(encoding="utf-8")
    assert "--no-default-groups --group packaging --group test" in win_pkg_wf
    assert "--group dev" not in win_pkg_wf
    assert "concurrency:" in win_pkg_wf and "GITHUB_STEP_SUMMARY" in win_pkg_wf

    perf_wf = (WORKFLOWS_DIR / "performance-baseline.yml").read_text(encoding="utf-8")
    assert "concurrency:" in perf_wf and "GITHUB_STEP_SUMMARY" in perf_wf

    release_wf = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    assert 'tags:\n      - "v*"' in release_wf
    assert "python -m tools check --full" in release_wf
    assert "SHA256SUMS.txt" in release_wf
    assert "gh @flags" in release_wf and "GITHUB_STEP_SUMMARY" in release_wf

    for community_file in (
        ".github/ISSUE_TEMPLATE/bug_report.yml",
        ".github/ISSUE_TEMPLATE/feature_request.yml",
        ".github/ISSUE_TEMPLATE/config.yml",
        ".github/SECURITY.md",
        ".github/release.yml",
    ):
        assert (repo / community_file).is_file(), f"Missing community/release file: {community_file}"

    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["tool"]["uv"]["required-version"] == ">=0.14.0,<0.15"
    assert pyproject["project"]["license"] == "MIT"
    assert pyproject["project"]["license-files"] == ["LICENSE"]
    assert not any(c.startswith("License ::") for c in pyproject["project"]["classifiers"])
    extend_select = set(pyproject["tool"]["ruff"]["lint"]["extend-select"])
    assert {
        "I",
        "UP",
        "B",
        "C4",
        "PIE",
        "LOG",
        "G",
        "SIM105",
        "RUF100",
        "RUF043",
        "S102",
        "S301",
        "S307",
        "S602",
        "S605",
        "PT",
        "TID251",
    }.issubset(extend_select)

    uv_lock = tomllib.loads((repo / "uv.lock").read_text(encoding="utf-8"))
    locked_versions = {pkg["name"].lower(): pkg["version"] for pkg in uv_lock["package"]}
    icon_reqs = {}
    for line in (repo / "tools" / "icons" / "requirements-icon-tools.txt").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "==" in stripped:
            name, version = stripped.split("==", 1)
            icon_reqs[name.strip().lower()] = version.strip()
    for shared_pkg in ("numpy", "scipy"):
        assert icon_reqs[shared_pkg] == locked_versions[shared_pkg], (
            f"tools/icons/requirements-icon-tools.txt {shared_pkg} drifted from uv.lock"
        )
    assert "opencv-python-headless" not in locked_versions
    assert "opencv-python-headless" not in icon_reqs

    dependabot = (repo / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert 'dependency-name: "pyside6-essentials"' in dependabot
    assert 'dependency-name: "shiboken6"' in dependabot
    assert 'dependency-name: "pyside6"' not in dependabot
    assert '"pytest-cov"' not in dependabot
    assert '"prek"' in dependabot and '"pre-commit"' not in dependabot
    assert '"ty"' in dependabot and '"pyright"' not in dependabot
    icons_block = dependabot.split('directory: "/tools/icons"', 1)[1]
    assert 'day: "monday"' in icons_block

    assert "prek" in locked_versions and "pre-commit" not in locked_versions
    assert "ty" in locked_versions
    assert not ({"pyright", "nodejs-wheel-binaries", "nodeenv"} & set(locked_versions))
    assert "filelock" not in locked_versions and "virtualenv" not in locked_versions
    constraints = pyproject["tool"]["uv"].get("constraint-dependencies", [])
    assert not any(c.lower().startswith(("filelock", "virtualenv")) for c in constraints)
    assert any(c.lower().startswith("setuptools") for c in constraints)

    assert not (repo / ".pre-commit-config.yaml").exists()
    prek_cfg = pyproject["tool"]["prek"]
    assert prek_cfg["default_stages"] == ["pre-commit"]
    prek_repos = prek_cfg["repos"]
    prek_by_repo = {entry["repo"]: entry["hooks"] for entry in prek_repos}
    assert {"builtin", "local"} <= set(prek_by_repo)
    local_hooks = {hook["id"]: hook for hook in prek_by_repo["local"]}
    assert local_hooks["ruff-check"]["entry"] == "uv run --no-default-groups --no-sync ruff check --force-exclude --fix"
    assert local_hooks["ruff-format"]["entry"] == "uv run --no-default-groups --no-sync ruff format --force-exclude"
    assert local_hooks["ty-check"]["stages"] == ["pre-push"]
    assert local_hooks["pytest-partition-verify"]["stages"] == ["pre-push"]
    assert "pre-commit/pre-commit-hooks" not in prek_by_repo
    assert "astral-sh/ruff-pre-commit" not in prek_by_repo

    from tools import __main__ as tools_cli
    from tools import check_repo

    assert tools_cli.LEAF_TARGETS["check"].module == "tools.check_repo"
    default_steps = [step.label for step in check_repo.build_check_steps()]
    assert default_steps == ["ruff check", "ruff format --check", "ty check", "pytest partition --verify"]
    full_fix_steps = [step.label for step in check_repo.build_check_steps(fix=True, full=True)]
    assert full_fix_steps == [
        "ruff check --fix",
        "ruff format",
        "ty check",
        "pytest partition --verify",
        "pytest --run-parallel",
    ]

    link_re = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)")
    for doc_rel in (
        "docs/guides/windows-package-optimization.md",
        "docs/guides/technical-guide.md",
        "docs/guides/performance-baselines.md",
        "docs/reports/typecheck-phase-d-baseline.md",
    ):
        doc_path = repo / doc_rel
        doc_text = doc_path.read_text(encoding="utf-8")
        for target in link_re.findall(doc_text):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            resolved = (doc_path.parent / target).resolve()
            assert resolved.exists(), f"Broken local link {target!r} in {doc_rel}"

    tech_guide = (repo / "docs" / "guides" / "technical-guide.md").read_text(encoding="utf-8")
    assert "config.template.ini" not in tech_guide
    assert "Instruments > Discover Cameras" not in tech_guide
    assert "does not currently define an executable packaging configuration" not in tech_guide
    assert "Cameras > Discover Cameras..." in tech_guide

    perf_doc = (repo / "docs" / "guides" / "performance-baselines.md").read_text(encoding="utf-8")
    assert 'fmt="%.6f"' not in perf_doc and 'fmt="%.17g"' in perf_doc


def test_ty_covers_all_production_modules_and_uses_active_venv() -> None:
    repo = partitions.REPOSITORY_ROOT
    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert "pyright" not in pyproject["tool"], "Legacy [tool.pyright] must be removed after ty cutover."
    ty_cfg = pyproject["tool"]["ty"]
    ty_env = ty_cfg["environment"]
    ty_rules = ty_cfg["rules"]
    ty_src = ty_cfg["src"]

    # Active VIRTUAL_ENV / UV_PROJECT_ENVIRONMENT must drive ty without hardcoded .venv paths.
    assert "python" not in ty_env
    assert ty_env["python-version"] == "3.12"
    assert ty_env["python-platform"] == "win32"
    assert ty_rules["incompatible-method-override"] == "error"
    assert ty_rules["invalid-explicit-override"] == "error"
    assert ty_rules["missing-override-decorator"] == "error"

    include = ty_src["include"]
    exclude = ty_src.get("exclude", [])
    assert {"hardware", "logic", "ui", "tools"}.issubset(include), (
        "Production packages and maintained tools/ must be included at directory level so new modules cannot escape ty."
    )
    assert "tools/icons" in exclude, "tools/icons must stay excluded from default ty checks."

    include_paths = [(repo / entry).resolve() for entry in include]
    for entry, path in zip(include, include_paths, strict=True):
        assert path.exists(), f"[tool.ty.src] include entry {entry!r} does not exist"

    exclude_paths = [(repo / entry).resolve() for entry in exclude]

    def _is_covered(py_file: Path) -> bool:
        resolved = py_file.resolve()
        included = any(resolved == inc or inc in resolved.parents for inc in include_paths)
        excluded = any(resolved == exc or exc in resolved.parents for exc in exclude_paths)
        return included and not excluded

    prod_files = sorted(
        [
            *repo.glob("*.py"),
            *(repo / "hardware").rglob("*.py"),
            *(repo / "logic").rglob("*.py"),
            *(repo / "ui").rglob("*.py"),
        ]
    )
    assert len(prod_files) >= 84
    uncovered = [p.relative_to(repo).as_posix() for p in prod_files if not _is_covered(p)]
    assert not uncovered, f"Production modules escaped [tool.ty.src]: {uncovered}"

    tools_files = sorted(
        p
        for p in (repo / "tools").rglob("*.py")
        if "__pycache__" not in p.parts and "icons" not in p.relative_to(repo / "tools").parts
    )
    assert len(tools_files) >= 20
    uncovered_tools = [p.relative_to(repo).as_posix() for p in tools_files if not _is_covered(p)]
    assert not uncovered_tools, f"Maintained tools modules escaped [tool.ty.src]: {uncovered_tools}"

    assert _is_covered(repo / "ui" / "smoke" / "app_smoke.py")
    assert _is_covered(repo / "ui" / "smoke" / "opengl_smoke.py")
    assert _is_covered(repo / "tools" / "discover" / "cameras.py")
    assert _is_covered(repo / "tools" / "discover" / "piezos.py")
    assert "tools/frozen_opengl_viewer.py" not in include
    assert "tools/qt_test_lifecycle.py" not in include

    bare_ignore_re = re.compile(r"#\s*(?:ty|type):\s*ignore(?!\[[^\]]+\])")
    stale_pyright_re = re.compile(r"#\s*pyright:")
    bare_ignores = [
        f"{p.relative_to(repo).as_posix()}:{idx + 1}"
        for p in (*prod_files, *tools_files)
        for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines())
        if bare_ignore_re.search(line)
    ]
    assert not bare_ignores, f"Bare # ty: ignore / # type: ignore directives without rule codes: {bare_ignores}"

    stale_pyright = [
        f"{p.relative_to(repo).as_posix()}:{idx + 1}"
        for p in (*prod_files, *tools_files)
        for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines())
        if stale_pyright_re.search(line)
    ]
    assert not stale_pyright, f"Stale # pyright: directives remaining after ty cutover: {stale_pyright}"


_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
_HTML_IMG_SRC_RE = re.compile(r"""<img\b[^>]*\bsrc=["']([^"']+)["']""", re.IGNORECASE)
_INLINE_CODE_RE = re.compile(r"`[^`]+`")
_WINDOWS_USER_PATH_RE = re.compile(r"""(?i)[A-Za-z]:[/\\]Users[/\\](?![<{$])[^/\\\s`"'\)>]+""")
_DOC_SCAN_SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "build", "dist", ".worktrees", "output"})


def _scan_markdown_relative_links_and_privacy(
    root: Path,
) -> tuple[list[tuple[str, int, str]], list[tuple[str, int, str]]]:
    broken_links: list[tuple[str, int, str]] = []
    privacy_hits: list[tuple[str, int, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in _DOC_SCAN_SKIP_DIRS and (d == ".github" or not d.startswith("."))
        )
        dir_path = Path(dirpath)
        for filename in sorted(filenames):
            if not filename.endswith(".md"):
                continue
            md_path = dir_path / filename
            rel = md_path.relative_to(root).as_posix()
            lines = md_path.read_text(encoding="utf-8").splitlines()
            in_fence = False
            for line_no, line in enumerate(lines, start=1):
                for match in _WINDOWS_USER_PATH_RE.finditer(line):
                    privacy_hits.append((rel, line_no, match.group(0)))
                if line.lstrip().startswith("```"):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                unquoted = _INLINE_CODE_RE.sub("", line)
                for raw_target in (*_MD_LINK_RE.findall(unquoted), *_HTML_IMG_SRC_RE.findall(unquoted)):
                    target = raw_target.strip()
                    if target.startswith("<") and target.endswith(">"):
                        target = target[1:-1].strip()
                    if " " in target and not (md_path.parent / target.split("#", 1)[0]).exists():
                        target = target.split()[0]
                    target_path = target.split("#", 1)[0].split("?", 1)[0]
                    if not target_path or target_path.startswith(("http://", "https://", "mailto:", "data:")):
                        continue
                    if not (md_path.parent / target_path).resolve().exists():
                        broken_links.append((rel, line_no, target))
    return broken_links, privacy_hits


def test_all_markdown_relative_links_and_windows_user_path_privacy(tmp_path: Path) -> None:
    """Scan all repository Markdown files for broken local links (<img src> & [...](...)) and user-path leaks."""
    broken_links, privacy_hits = _scan_markdown_relative_links_and_privacy(partitions.REPOSITORY_ROOT)

    unexpected_links = [f"{rel}:{line_no} -> {target}" for rel, line_no, target in broken_links]
    assert not unexpected_links, "Broken local Markdown/HTML link(s):\n  - " + "\n  - ".join(unexpected_links)

    privacy_by_file: dict[str, list[tuple[int, str]]] = {}
    for rel, line_no, token in privacy_hits:
        privacy_by_file.setdefault(rel, []).append((line_no, token))
    unexpected_privacy = [
        f"{rel}: {len(hits)} Windows user path leak(s) ({', '.join(f'L{ln}:{tok}' for ln, tok in hits)})"
        for rel, hits in sorted(privacy_by_file.items())
    ]
    assert not unexpected_privacy, "Windows personal user-path leak(s) in docs:\n  - " + "\n  - ".join(
        unexpected_privacy
    )

    # Synthetic verification: catches backslash & forward-slash paths, broken md/img links, and exempts placeholders.
    (tmp_path / "sample.md").write_text(
        (
            "Valid placeholder: `C:/Users/<LAB_WINDOWS_USER>/AppData` and `C:\\Users\\{user}\\repo`\n"
            "Leak backslash: `C:\\Users\\alice\\Desktop`\n"
            "Leak slash: `C:/Users/bob/Desktop`\n"
            "Broken md: [missing](nope.md)\n"
            'Broken img: <img src="missing.png" alt="x">\n'
        ),
        encoding="utf-8",
    )
    syn_links, syn_privacy = _scan_markdown_relative_links_and_privacy(tmp_path)
    assert {(rel, target) for rel, _ln, target in syn_links} == {
        ("sample.md", "nope.md"),
        ("sample.md", "missing.png"),
    }
    assert [tok for _rel, _ln, tok in syn_privacy] == [r"C:\Users\alice", "C:/Users/bob"]


def _extract_top_level_assignment_node(tree: ast.Module, name: str, path: Path) -> ast.expr:
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return stmt.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == name
            and stmt.value is not None
        ):
            return stmt.value
    raise AssertionError(f"Top-level assignment {name!r} not found in {path}")


def _extract_top_level_literal_assignment(path: Path, name: str) -> object:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return ast.literal_eval(_extract_top_level_assignment_node(tree, name, path))


def test_dependency_manifest_and_pm5020_dll_sha256_single_source_parity() -> None:
    """Verify pure-AST parity across pyproject.toml, IOPanel.spec, environment_diagnostics, dll_diagnostics, pm5020."""
    repo = partitions.REPOSITORY_ROOT
    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    dep_re = re.compile(r"^([A-Za-z0-9_.-]+)\s*(==|>=|<=|~=|!=|>|<)\s*([^\s;]+)$")

    pyproject_specs: list[tuple[str, str, str]] = []
    for raw_dep in pyproject["project"]["dependencies"]:
        match = dep_re.fullmatch(raw_dep.strip())
        assert match is not None, f"Unparseable dependency spec in pyproject.toml: {raw_dep!r}"
        pyproject_specs.append((match.group(1), match.group(2), match.group(3)))
    assert len(pyproject_specs) == 8

    spec_path = repo / "packaging" / "IOPanel.spec"
    spec_tree = ast.parse(spec_path.read_text(encoding="utf-8"), filename=str(spec_path))
    has_tomllib_import = any(
        (isinstance(stmt, ast.Import) and any(alias.name == "tomllib" for alias in stmt.names))
        or (isinstance(stmt, ast.ImportFrom) and stmt.module == "tomllib")
        for stmt in spec_tree.body
    )
    assert has_tomllib_import, "packaging/IOPanel.spec must import tomllib to sync CORE_DISTRIBUTIONS"

    core_dist_node = _extract_top_level_assignment_node(spec_tree, "CORE_DISTRIBUTIONS", spec_path)
    assert not isinstance(core_dist_node, (ast.Tuple, ast.List)), (
        "packaging/IOPanel.spec::CORE_DISTRIBUTIONS must not be hardcoded; derive it via _load_core_distributions()"
    )
    assert (
        isinstance(core_dist_node, ast.Call)
        and isinstance(core_dist_node.func, ast.Name)
        and core_dist_node.func.id == "_load_core_distributions"
    ), "packaging/IOPanel.spec::CORE_DISTRIBUTIONS must call _load_core_distributions(...)"
    assert any(
        isinstance(node, ast.Constant) and node.value == "pyproject.toml" for node in ast.walk(core_dist_node)
    ), "packaging/IOPanel.spec::CORE_DISTRIBUTIONS must load dependencies from pyproject.toml"

    hidden_node = _extract_top_level_assignment_node(spec_tree, "hiddenimports", spec_path)
    hidden_strings = {
        node.value for node in ast.walk(hidden_node) if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert "logic.environment_diagnostics" in hidden_strings
    assert "tools.check_environment" not in hidden_strings

    env_diag_specs = _extract_top_level_literal_assignment(
        repo / "logic" / "environment_diagnostics.py", "CORE_DEPENDENCY_SPECS"
    )
    assert isinstance(env_diag_specs, tuple)
    assert tuple(pyproject_specs) == env_diag_specs, (
        "logic/environment_diagnostics.py::CORE_DEPENDENCY_SPECS drifted from pyproject.toml [project.dependencies]"
    )

    pm5020_verified = _extract_top_level_literal_assignment(
        repo / "hardware" / "pm5020_sdk_loader.py", "VERIFIED_PM5020_DLL_X64_SHA256"
    )
    pm5020_broken = _extract_top_level_literal_assignment(
        repo / "hardware" / "pm5020_sdk_loader.py", "KNOWN_BROKEN_PM5020_DLL_X64_SHA256"
    )
    dll_diag_verified = _extract_top_level_literal_assignment(
        repo / "logic" / "dll_diagnostics.py", "VERIFIED_PM5020_DLL_X64_SHA256"
    )
    dll_diag_broken = _extract_top_level_literal_assignment(
        repo / "logic" / "dll_diagnostics.py", "KNOWN_BROKEN_PM5020_DLL_X64_SHA256"
    )
    sha256_re = re.compile(r"^[0-9a-f]{64}$")
    assert isinstance(pm5020_verified, str) and sha256_re.fullmatch(pm5020_verified)
    assert isinstance(pm5020_broken, str) and sha256_re.fullmatch(pm5020_broken)
    assert pm5020_verified == dll_diag_verified, "PM5020 verified DLL SHA-256 drifted from logic/dll_diagnostics.py"
    assert pm5020_broken == dll_diag_broken, "PM5020 known-broken DLL SHA-256 drifted from logic/dll_diagnostics.py"
    assert pm5020_verified != pm5020_broken

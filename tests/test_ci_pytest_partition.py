"""Contract tests for 5-group CI pytest partitions, parallel focus sharding, and supervisor guards."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import ci_pytest_partition as partitions
from tools import qt_stall_stress_supervisor as supervisor


def test_repository_modules_partition_across_five_disjoint_groups_exactly_once() -> None:
    assert partitions.GROUPS == ("pure", "core", "instruments", "camera", "plot")
    modules = partitions.discover_modules()
    groups = {group: partitions.paths_for_group(group, modules=modules) for group in partitions.GROUPS}
    selected = [module for group in partitions.GROUPS for module in groups[group]]

    assert len(modules) == len(set(selected))
    assert set(selected) == set(modules)
    assert all(groups.values())

    assert "tests/test_ci_pytest_partition.py" in groups["pure"]
    assert "tests/test_edfa_readonly.py" in groups["pure"]
    assert "tests/test_device_lease_registry.py" in groups["pure"]
    assert "tests/test_startup_import_boundaries.py" in groups["pure"]
    assert "tests/test_pm5020_monitor.py" in groups["plot"]
    assert "tests/test_mainwindow_ct400_shg_lifecycle.py" in groups["camera"]
    for settings_test in (
        "tests/test_app_settings.py",
        "tests/test_config_startup.py",
        "tests/test_windows_packaging.py",
    ):
        if settings_test in modules:
            assert settings_test in groups["core"]
            assert settings_test not in groups["pure"]


def test_ast_pure_vs_qt_classification_and_default_assignment(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    logic_dir = tmp_path / "logic"
    tests_dir.mkdir()
    logic_dir.mkdir()

    (logic_dir / "pure_helper.py").write_text("VALUE = 42\n", encoding="utf-8")
    (logic_dir / "qt_worker.py").write_text("from PySide6.QtCore import QObject\n", encoding="utf-8")

    (tests_dir / "test_pure_math.py").write_text(
        "from logic.pure_helper import VALUE\ndef test_val(): assert VALUE == 42\n",
        encoding="utf-8",
    )
    (tests_dir / "test_camera_example.py").write_text(
        "def test_cam(qtbot): pass\n",
        encoding="utf-8",
    )
    (tests_dir / "test_plot_example.py").write_text(
        "import pyqtgraph\ndef test_plot(): assert pyqtgraph\n",
        encoding="utf-8",
    )
    (tests_dir / "test_ct400_panel.py").write_text(
        "def test_ct400(qtbot): pass\n",
        encoding="utf-8",
    )
    (tests_dir / "test_new_qt_feature.py").write_text(
        "def test_feature(qapp): pass\n",
        encoding="utf-8",
    )
    (tests_dir / "test_indirect_qt_worker.py").write_text(
        "from logic.qt_worker import QObject\ndef test_worker(): assert QObject\n",
        encoding="utf-8",
    )
    (tests_dir / "test_deferred_settings_import.py").write_text(
        "def test_settings():\n    import app_settings\n    assert app_settings\n",
        encoding="utf-8",
    )

    assert partitions.paths_for_group("pure", tmp_path) == ["tests/test_pure_math.py"]
    assert partitions.paths_for_group("camera", tmp_path) == ["tests/test_camera_example.py"]
    assert partitions.paths_for_group("plot", tmp_path) == ["tests/test_plot_example.py"]
    assert partitions.paths_for_group("instruments", tmp_path) == ["tests/test_ct400_panel.py"]
    assert partitions.paths_for_group("core", tmp_path) == [
        "tests/test_deferred_settings_import.py",
        "tests/test_indirect_qt_worker.py",
        "tests/test_new_qt_feature.py",
    ]


def test_verify_partition_coverage_detects_empty_or_skipped_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    synthetic_files = {
        "test_pure_unit.py": "def test_pure(): pass\n",
        "test_core_unit.py": "def test_core(qtbot): pass\n",
        "test_ct400_unit.py": "def test_inst(qtbot): pass\n",
        "test_camera_unit.py": "def test_cam(qtbot): pass\n",
        "test_plot_unit.py": "def test_plot(qtbot): pass\n",
    }
    for filename, source in synthetic_files.items():
        (tests_dir / filename).write_text(source, encoding="utf-8")

    monkeypatch.setattr(
        partitions,
        "collect_nodeids",
        lambda _paths, root=partitions.REPOSITORY_ROOT: [
            f"tests/{name}::test_case" for name in sorted(synthetic_files)
        ],
    )
    counts = partitions.verify_partition_coverage(tmp_path)
    assert counts == {"pure": 1, "core": 1, "instruments": 1, "camera": 1, "plot": 1}

    # Drop test_plot_unit.py from collected node IDs (simulating module-level skip or 0 tests: TEST-007).
    monkeypatch.setattr(
        partitions,
        "collect_nodeids",
        lambda _paths, root=partitions.REPOSITORY_ROOT: [
            f"tests/{name}::test_case" for name in sorted(synthetic_files) if name != "test_plot_unit.py"
        ],
    )
    with pytest.raises(AssertionError, match="empty_or_skipped_modules=\\['tests/test_plot_unit.py'\\]"):
        partitions.verify_partition_coverage(tmp_path)


def test_verify_partition_coverage_catches_real_importorskip_zero_collection(tmp_path: Path) -> None:
    """End-to-end TEST-007 check: real pytest --collect-only catches a module wiped by importorskip."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "__init__.py").write_text("", encoding="utf-8")
    (tests_dir / "test_pure_ok.py").write_text("def test_pure():\n    assert True\n", encoding="utf-8")
    (tests_dir / "test_core_ok.py").write_text("def test_core(qtbot):\n    assert True\n", encoding="utf-8")
    (tests_dir / "test_ct400_ok.py").write_text("def test_inst(qtbot):\n    assert True\n", encoding="utf-8")
    (tests_dir / "test_camera_ok.py").write_text("def test_cam(qtbot):\n    assert True\n", encoding="utf-8")
    (tests_dir / "test_plot_ok.py").write_text("def test_plot(qtbot):\n    assert True\n", encoding="utf-8")
    (tests_dir / "test_wiped_out.py").write_text(
        'import pytest\npytest.importorskip("definitely_missing_dependency_for_partition_test")\n'
        "def test_never_collected():\n    assert False\n",
        encoding="utf-8",
    )

    with pytest.raises(AssertionError, match=r"empty_or_skipped_modules=\['tests/test_wiped_out\.py'\]"):
        partitions.verify_partition_coverage(tmp_path)


def test_parallel_shards_serialize_native_windows_focus_files_and_isolate_pure() -> None:
    modules = set(partitions.discover_modules())
    shards = partitions.build_parallel_shards()
    shard_map = {shard.name: shard for shard in shards}

    covered = [path for shard in shards for path in shard.paths]
    assert len(covered) == len(set(covered))
    assert set(covered) == modules

    pure_shards = [shard for shard in shards if shard.name.startswith("pure")]
    assert "pure" in shard_map
    assert pure_shards
    for shard in pure_shards:
        assert shard.qt_qpa_platform is None
        assert shard.extra_pytest_args == ("-p", "no:pytest-qt")
    pure_paths = {path for shard in pure_shards for path in shard.paths}

    windows_shards = [shard for shard in shards if shard.qt_qpa_platform == "windows"]
    assert len(windows_shards) == 1
    assert windows_shards[0].name == "native-windows"
    assert partitions.NATIVE_WINDOWS_FOCUS_FILES == frozenset(
        {
            "test_mainwindow_camera_integration.py",
            "test_ui_chrome.py",
            "test_lazy_alignment_viewer.py",
            "test_plot_scan_output_power.py",
        }
    )

    expected_focus = {
        path for path in modules if Path(path).name in partitions.NATIVE_WINDOWS_FOCUS_FILES and path not in pure_paths
    }
    assert set(windows_shards[0].paths) == expected_focus

    for shard in shards:
        if not shard.name.startswith("pure") and shard.name != "native-windows":
            assert shard.qt_qpa_platform == "offscreen"
            assert not expected_focus.intersection(shard.paths)


def test_parallel_shards_pack_offscreen_modules_with_lpt_weights(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    heavy = (
        "test_mainwindow_ct400_shg_lifecycle.py",
        "test_pm5020_monitor.py",
        "test_ct400_connection_state.py",
        "test_piezo_replacement_ownership.py",
        "test_plot_widgets.py",
    )
    light = (
        "test_alpha_qt.py",
        "test_beta_qt.py",
        "test_gamma_qt.py",
        "test_delta_qt.py",
        "test_epsilon_qt.py",
        "test_zeta_qt.py",
        "test_eta_qt.py",
    )
    for name in (*heavy, *light, "test_ui_chrome.py"):
        (tests_dir / name).write_text("def test_case(qtbot): pass\n", encoding="utf-8")
    (tests_dir / "test_pure_only.py").write_text("def test_pure(): pass\n", encoding="utf-8")

    shards = partitions.build_parallel_shards(tmp_path)
    shard_map = {shard.name: shard for shard in shards}
    offscreen = [shard for shard in shards if shard.name.startswith("offscreen-")]

    assert shard_map["pure"].paths == ("tests/test_pure_only.py",)
    assert shard_map["native-windows"].paths == ("tests/test_ui_chrome.py",)
    assert len(offscreen) == partitions._OFFSCREEN_SHARD_COUNT
    assert all(shard.qt_qpa_platform == "offscreen" and shard.paths for shard in offscreen)

    heavy_shards = {shard.name for shard in offscreen for path in shard.paths if Path(path).name in heavy}
    assert len(heavy_shards) == min(len(heavy), partitions._OFFSCREEN_SHARD_COUNT)


def test_collection_parser_preserves_parametrizations_and_whitespace() -> None:
    stdout = (
        "tests/test_a.py::test_one[param with spaces]\n"
        "tests\\test_b.py::TestClass::test_two[1]\n"
        "\n2 tests collected in 0.03s\n"
    )
    assert partitions.parse_nodeids(stdout) == [
        "tests/test_a.py::test_one[param with spaces]",
        "tests/test_b.py::TestClass::test_two[1]",
    ]


def test_supervisor_commands_and_fail_closed_partition_validation(tmp_path: Path) -> None:
    modules = partitions.discover_modules()
    for group in partitions.GROUPS:
        command = supervisor._pytest_command(suite=True, suite_group=group)
        group_paths = partitions.paths_for_group(group, modules=modules)
        assert command[-len(group_paths) :] == group_paths
        assert "tests" not in command
        if group == "pure":
            assert "-p" in command and "no:pytest-qt" in command
        else:
            assert "no:pytest-qt" not in command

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

    help_procs = [
        (
            script_rel,
            subprocess.Popen(
                [sys.executable, str(partitions.REPOSITORY_ROOT / script_rel), "--help"],
                cwd=partitions.REPOSITORY_ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ),
        )
        for script_rel in ("tools/qt_stall_stress_supervisor.py", "tools/qt_reliability_campaign.py")
    ]
    for script_rel, proc in help_procs:
        _stdout, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 0, f"{script_rel} --help failed:\n{stderr}"


def test_supervisor_parse_process_identity_contracts() -> None:
    assert supervisor._parse_process_identity("") is None
    assert supervisor._parse_process_identity("   \n ") is None
    assert supervisor._parse_process_identity("[]") is None

    payload = {"PID": 1234, "CreationDate": "2026-12-13T09:00:00Z"}
    assert supervisor._parse_process_identity(json.dumps(payload)) == payload
    assert supervisor._parse_process_identity(json.dumps([payload])) == payload

    with pytest.raises(RuntimeError, match="unexpected result"):
        supervisor._parse_process_identity(json.dumps([payload, payload]))
    with pytest.raises(TypeError, match="unexpected result"):
        supervisor._parse_process_identity(json.dumps("invalid-scalar"))


def test_supervisor_capture_stack_utf16_output_and_pid_reuse_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_procdump = tmp_path / "procdump64.exe"
    fake_procdump.write_bytes(b"MZ")
    monkeypatch.setenv("PROCDUMP_PATH", str(fake_procdump))

    baseline_identity = {"PID": 4242, "CreationDate": "2026-12-13T09:00:00.0000000Z"}

    # 1. Pre-capture PID reuse -> identity_mismatch before running ProcDump.
    monkeypatch.setattr(
        supervisor,
        "_process_identity",
        lambda _pid: {"PID": 4242, "CreationDate": "2026-12-13T09:05:00.0000000Z"},
    )
    mismatch = supervisor._capture_stack(4242, baseline_identity, tmp_path)
    assert mismatch["status"] == "identity_mismatch"

    # 2. Mid-capture PID reuse -> identity_changed_during_capture.
    identities = iter(
        [
            baseline_identity,
            {"PID": 4242, "CreationDate": "2026-12-13T09:06:00.0000000Z"},
        ]
    )
    monkeypatch.setattr(supervisor, "_process_identity", lambda _pid: next(identities))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout=b"", stderr=b""),
    )
    changed = supervisor._capture_stack(4242, baseline_identity, tmp_path)
    assert changed["status"] == "identity_changed_during_capture"

    # 3. Valid UTF-16LE ProcDump completion output + written dump file -> captured.
    monkeypatch.setattr(supervisor, "_process_identity", lambda _pid: baseline_identity)

    def fake_procdump_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        dump_target = Path(cmd[-1])
        dump_target.write_bytes(b"MDMP-header")
        utf16_msg = "ProcDump v11.0\r\nDump 1 complete.\r\n".encode("utf-16-le")
        return subprocess.CompletedProcess(cmd, 0, stdout=utf16_msg, stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_procdump_run)
    captured = supervisor._capture_stack(4242, baseline_identity, tmp_path)
    assert captured["status"] == "captured"
    assert captured["bytes"] > 0
    assert "Dump 1 complete." in captured["stdout"]


def test_supervisor_terminate_process_tree_falls_back_to_kill_when_taskkill_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    state = {"alive": True}

    def poll() -> int | None:
        return None if state["alive"] else -9

    def kill() -> None:
        events.append("kill")
        state["alive"] = False

    def wait(*, timeout: float | None = None) -> int:
        events.append(f"wait:{timeout}")
        return -9

    fake_proc = SimpleNamespace(pid=99999, poll=poll, kill=kill, terminate=kill, wait=wait)
    monkeypatch.setattr(supervisor.os, "name", "nt", raising=False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"Access is denied"),
    )

    supervisor._terminate_process_tree(fake_proc)  # type: ignore[arg-type]
    assert events == ["kill", "wait:10"]


def _patch_taskkill(monkeypatch: pytest.MonkeyPatch, action) -> None:
    real_run = supervisor.subprocess.run

    def fake_run(args, *pos, **kwargs):
        if args and str(args[0]).casefold().endswith("taskkill.exe"):
            return action(args, kwargs)
        return real_run(args, *pos, **kwargs)

    monkeypatch.setattr(supervisor.subprocess, "run", fake_run)


@pytest.mark.parametrize(
    "exc",
    [
        PermissionError("Access is denied"),
        OSError("taskkill unavailable"),
        subprocess.TimeoutExpired(["taskkill.exe"], 10),
    ],
)
def test_terminate_process_tree_falls_back_when_taskkill_raises(monkeypatch, caplog, exc):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    kill_calls = 0
    real_kill = process.kill

    def tracked_kill():
        nonlocal kill_calls
        kill_calls += 1
        return real_kill()

    monkeypatch.setattr(process, "kill", tracked_kill)
    _patch_taskkill(monkeypatch, lambda _args, _kwargs: (_ for _ in ()).throw(exc))
    try:
        with caplog.at_level(logging.WARNING):
            supervisor._terminate_process_tree(process)
        assert process.poll() is not None
        if os.name == "nt":
            assert kill_calls == 1
            assert any("taskkill.exe failed" in record.message for record in caplog.records)
    finally:
        if process.poll() is None:
            real_kill()
            process.wait(timeout=5)


def test_terminate_process_tree_falls_back_when_taskkill_returns_nonzero(monkeypatch, caplog):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    kill_calls = 0
    real_kill = process.kill

    def tracked_kill():
        nonlocal kill_calls
        kill_calls += 1
        return real_kill()

    monkeypatch.setattr(process, "kill", tracked_kill)
    _patch_taskkill(
        monkeypatch,
        lambda args, _kwargs: subprocess.CompletedProcess(args, 5, b"", b"ERROR: Access is denied."),
    )
    try:
        with caplog.at_level(logging.WARNING):
            supervisor._terminate_process_tree(process)
        assert process.poll() is not None
        if os.name == "nt":
            assert kill_calls == 1
            assert any("returncode=5" in record.message for record in caplog.records)
    finally:
        if process.poll() is None:
            real_kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("failure_mode", ["permission_error", "os_error", "nonzero_exit"])
def test_supervise_kills_child_and_writes_manifest_when_taskkill_fails(monkeypatch, tmp_path, failure_mode):
    monkeypatch.setattr(
        supervisor,
        "_pytest_command",
        lambda suite, *, suite_group=None: [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    monkeypatch.setattr(
        supervisor,
        "_process_identity",
        lambda _pid: (_ for _ in ()).throw(subprocess.TimeoutExpired(["powershell.exe"], timeout=15)),
    )

    def fail_taskkill(args, _kwargs):
        if failure_mode == "permission_error":
            raise PermissionError("Access is denied")
        if failure_mode == "os_error":
            raise OSError("taskkill cannot start")
        return subprocess.CompletedProcess(args, 1, b"", b"ERROR: Access is denied.")

    _patch_taskkill(monkeypatch, fail_taskkill)
    out = tmp_path / f"diag-{failure_mode}"
    status = supervisor.supervise(out, timeout_s=1, cycles=1, procdump_path=None, suite=True)

    manifest_path = out / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert status == 124
    assert manifest["timed_out"] is True
    assert manifest["returncode"] != 0
    assert "supervisor_error" not in manifest


def test_supervise_writes_manifest_even_when_cleanup_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(
        supervisor,
        "_pytest_command",
        lambda suite, *, suite_group=None: [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    monkeypatch.setattr(
        supervisor,
        "_process_identity",
        lambda _pid: {"ExecutablePath": "C:/unrelated.exe", "CommandLine": "pytest"},
    )
    real_terminate = supervisor._terminate_process_tree

    def failing_terminate(process):
        real_terminate(process)
        raise RuntimeError("simulated teardown failure")

    monkeypatch.setattr(supervisor, "_terminate_process_tree", failing_terminate)
    out = tmp_path / "diag-cleanup-error"
    status = supervisor.supervise(out, timeout_s=5, cycles=1, procdump_path=None, suite=True)

    manifest_path = out / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert status == 2
    assert "identity did not match" in manifest["supervisor_error"]
    assert "simulated teardown failure" in manifest["cleanup_error"]


def test_supervise_preserves_nonzero_child_exit_code(monkeypatch, tmp_path):
    monkeypatch.setattr(
        supervisor,
        "_pytest_command",
        lambda suite, *, suite_group=None: [sys.executable, "-c", "import sys; sys.exit(42)"],
    )
    monkeypatch.setattr(
        supervisor,
        "_process_identity",
        lambda _pid: (_ for _ in ()).throw(subprocess.TimeoutExpired(["powershell.exe"], timeout=15)),
    )
    out = tmp_path / "diag-nonzero"
    status = supervisor.supervise(out, timeout_s=10, cycles=1, procdump_path=None, suite=True)

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert status == 42
    assert manifest["returncode"] == 42
    assert manifest["timed_out"] is False
    assert "supervisor_error" not in manifest


@pytest.mark.skipif(os.name != "nt", reason="Windows Toolhelp32 descendant reaping")
@pytest.mark.parametrize("failure_kind", ["nonzero", "timeout"])
def test_terminate_process_tree_reaps_grandchild_on_partial_taskkill_failure(monkeypatch, caplog, failure_kind):
    inner = "import os, time; print(os.getpid(), flush=True); time.sleep(60)"
    script = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {inner!r}])"
    process = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=False)
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.restype = ctypes.c_void_p
    api.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    api.WaitForSingleObject.restype = ctypes.c_uint32
    api.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    api.TerminateProcess.restype = ctypes.c_int
    api.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    api.CloseHandle.argtypes = [ctypes.c_void_p]
    sync_handle = None
    grandchild_pid: int | None = None
    try:
        assert process.stdout is not None
        grandchild_pid = int(process.stdout.readline().strip())
        sync_handle = api.OpenProcess(0x00100000, False, grandchild_pid)
        assert sync_handle

        def partial_taskkill(args, _kwargs):
            process.kill()
            process.wait(timeout=5)
            assert process.poll() is not None
            assert api.WaitForSingleObject(sync_handle, 0) != 0
            if failure_kind == "timeout":
                raise subprocess.TimeoutExpired(args, 10)
            return subprocess.CompletedProcess(args, 1, b"", b"ERROR: Access is denied.")

        _patch_taskkill(monkeypatch, partial_taskkill)
        with caplog.at_level(logging.WARNING):
            supervisor._terminate_process_tree(process)

        assert process.poll() is not None
        assert api.WaitForSingleObject(sync_handle, 5000) == 0
        expected = "TimeoutExpired" if failure_kind == "timeout" else "returncode=1"
        assert any(expected in record.message for record in caplog.records)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if grandchild_pid is not None and sync_handle and api.WaitForSingleObject(sync_handle, 0) != 0:
            term_handle = api.OpenProcess(0x0001, False, grandchild_pid)
            if term_handle:
                api.TerminateProcess(term_handle, 1)
                api.CloseHandle(term_handle)
        if sync_handle:
            api.CloseHandle(sync_handle)
        if process.stdout is not None:
            process.stdout.close()

# Test suite conventions and anti-slop rules — `tests/`

These rules supplement root `AGENTS.md` and `docs/guides/qt-test-lifecycle-guidelines.md` whenever adding or editing tests. Most structural rules are enforced automatically by `ruff check .`, `tools/ci_pytest_partition.py --verify`, and `tests/conftest.py`.

## 1. Where new tests belong

- **Extend an existing domain module** (`test_scan_import.py`, `test_pm5020_panel_ui.py`, `test_pm5020_worker_lifecycle.py`, `test_ct400_safe_state_parity.py`, `test_mainwindow_shutdown_lifecycle.py`, etc.) instead of creating per-PR or single-issue files. All `test_pr<N>_*.py` filenames are unconditionally rejected by `--verify`.
- **Separate pure logic from Qt UI**: keep pure math, protocol, parser, config, and CLI checks free of `PySide6`, `pyqtgraph`, `shiboken6`, `OpenGL`, `ui`, `app`, and `app_settings` so they classify into the `pure` shard (`-p no:pytest-qt`). `tests/conftest.py` fails the `pure` session if any Qt/OpenGL module enters `sys.modules`.
- **Keep everything running by default**: `@pytest.mark.slow`, `@pytest.mark.skip`, opt-in `@pytest.mark.skipif` (anything other than Windows platform guards `os.name != "nt"` / `sys.platform != "win32"`), and `pytest.skip(...)` are rejected by `--verify` outside `ALLOWED_SKIP_TEST_FILES` (currently only desktop-OpenGL offscreen fallback in `test_lazy_alignment_viewer.py`).

## 2. Reuse canonical helpers and fixtures

Check these modules before writing any new fake, builder, or reset helper:

- **`tests/pure_helpers.py` (strictly zero-Qt, lazy heavy imports)**:
  - Config & scans: `make_in_memory_config`, `make_sim_camera_config`, `make_scan_acquisition_settings`, `make_scan_measurement`, `make_imported_scan`, `write_scan_csv`, `mat_bytes_from_dict`, `save_scan_fixture`
  - Power monitor: `make_pm_acquisition_settings`, `make_pm_recording`
  - Hardware doubles: `FakeFeature`, `FakeDevice`, `CountingFeature`, `CountingDevice`, `RecordingFeature`, `StreamingFakeCamera`, `FakeTLPMX`, `FakeAlignmentPiezo`, `NonSubclassProtocolCT400`
  - Deterministic sync: `VirtualClock`, `make_gate`, `gated_patch`
- **`tests/qt_helpers.py`**:
  - Window & settings: `make_settings`, `build_test_mainwindow` (defaults to `stub_histogram=True, stub_log_console=True, stub_monitor_thread=True, show=False` — pass `stub_*=False` only when directly testing those components), `StubHistogramWidget`, `StubLogConsole`, `FastSimulatedCamera`
  - Module-scoped reuse & cleanup: `module_widget_scope`, `reset_mainwindow_for_reuse`, `reset_plot_widget`, `reset_ct400_panel`, `close_and_delete_widget`, `cleanup_module_widget`, `ensure_histogram_worker_stopped`, `wait_until`, `qt_thread_stopped`, `runner_stopped`
  - Doubles & UI hooks: `GatedDummyCT400`, `NonSubclassProtocolCT400`, `fake_physical_ct400`, `FakeFuture`, `ControlledFuture`, `FakeEngine`, `FinishedSignalWorker`, `MemoryClipboard`, `stub_clipboard`, `MessageBoxRecorder`, `stub_message_boxes`, `stub_dialog_exec`, `fake_left_click`

Direct `MainWindow(...)` constructor calls in `tests/test_*.py` are rejected by `--verify` — always construct via `build_test_mainwindow(...)`.

## 3. Speed and determinism standards

- **No blind sleeps**: `time.sleep` and `QTest.qWait` are banned in `tests/` by Ruff `TID251`. Synchronize with `threading.Event`, `make_gate`, `VirtualClock`, or `qtbot.waitUntil` (use `# noqa: TID251` only for justified zero-delay GIL yields like `time.sleep(0)`).
- **No live Win32 clipboard calls**: direct `QApplication.clipboard()` calls are rejected by `--verify` to prevent Win32 `OleSetClipboard` flakes; monkeypatch an in-memory clipboard double and assert against the double.
- **No top-level heavy imports**: top-level `scipy`, `OpenGL`, and `pyqtgraph.opengl` imports in `tests/test_*.py` or `tests/pure_helpers.py` are rejected by `--verify`; import them lazily inside the test or helper that needs them. Never run `savemat()` or generate large fixtures at module import time.
- **Keep synthetic payloads small**: when testing `MAX_*` limits or DoS guards, assert the exact production constants once and then `monkeypatch` smaller bounds for the behavioral tests rather than allocating multi-MB files or 100k-point arrays.
- **Batch widgets and subprocesses**:
  - Validate repetitive dialog/panel inputs inside one widget or dialog instance rather than spawning dozens of `@pytest.mark.parametrize` widgets.
  - Reuse module-scoped windows/panels for non-destructive cases; keep destructive `close()` / `cleanup()` / `__init__` tests on fresh instances.
  - New `subprocess.run` / `Popen` calls in `tests/test_*.py` are blocked by `--verify` outside `ALLOWED_SUBPROCESS_TEST_FILES`. Batch cold-process checks into an existing process-boundary module instead of spawning a fresh Python/PySide6 interpreter per test.
- **Keep shard balance current**: when adding or substantially changing a `>0.5s` module, update `_MODULE_RUNTIME_WEIGHTS` (and domain routing if needed) in `tools/ci_pytest_partition.py`.

## 4. Verification checklist for test changes

```powershell
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync ty check
uv run --no-sync python -m tools.ci_pytest_partition --verify
uv run --no-sync pytest --reverse-order <modified_test_files>
uv run --no-sync python -m tools.ci_pytest_partition --run-parallel
```

Always run `--reverse-order` (or `--shuffle-seed=42`) on any modified file that uses module-scoped fixtures to prove zero cross-test state leakage.

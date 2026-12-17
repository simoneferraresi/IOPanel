# Repository agent instructions — IOPanel

These instructions apply to the entire repository, including future tests and PRs.

## Non-negotiable safety and validation

- IOPanel operates lasers, cameras, motion hardware, and power meters. **Never run, open, discover, initialize, or modify physical equipment** without explicit operator authorization for that action. An ordinary GUI launch using the lab `config.ini` can open physical cameras. Prefer `packaging/config.simulation.ini` and DummyCT400; do not copy private device identifiers into tests or evidence.
- Use Python 3.12 x64 and the pinned uv version. On developer/CI machines without vendor SDKs, use `uv sync --locked --no-default-groups --extra test` (add `--extra lint --extra typecheck` for static checks). Do not modify the operational lab `.venv` or hardware configuration.
- Preserve hardware ownership, selected-input laser safe-state behavior, cancellation and worker-shutdown guarantees. Preserve the PySide6/Qt 6.12.0 baseline established by merged PR #232. Future Qt upgrades and OpenGL backend changes require independent compatibility qualification.
- Never regard passing pytest assertions followed by a nonzero native process exit (e.g. `0xC0000409`, `0xC0000005`, `0xC0000374`) as success. Do not hide stalls with retries, skips, xfails, longer timeouts, swallowed exceptions, or forced termination.

## Qt ownership and lifecycle rules

- Create and manipulate QWidgets, plots and Qt graphics on the GUI thread. All window startup, async result handling and shutdown must have explicit, testable ownership/lifecycle boundaries.
- Python-implemented QObject workers must not be destroyed unpredictably in a native background thread: consult `logic/qt_worker_lifecycle.py` and use the existing `retire_worker_on_thread_finish` pattern when adding worker QThreads. Preserve strong references through native thread completion and deferred destruction. Do not introduce `QThread.finished -> worker.deleteLater` casually for Python QObject workers.
- A worker's `finished` signal is not native `destroyed`; `deleteLater` is asynchronous; closing a widget is not necessarily accepted while operations are active. Verify Qt thread affinity, child-QObject affinity, queued callbacks, pending MetaCalls, thread joins, and accepted close before deletion.
- A closing MainWindow cannot admit new initialization/recovery/scan operations. Construct the GUI graph before launching asynchronous initialization workers; guard late results and callbacks; make cleanup idempotent.
- For memory tracing around camera/native callbacks, do not disable tracer hooks while foreign threads can still acquire Python thread state. Maintain caller-owned tracers and join producers/converters before stopping a locally owned tracer.
- Never silently change OpenGL backend policy to conceal an RDP/driver mismatch. Explicit `QT_OPENGL=desktop` successes and automatic software-fallback failures are different validation results.

## Adding or modifying tests

- **Use pytest-qt's session `qapp` and `qtbot`**, plus `tests/conftest.py`'s automatic session-INI `QSettings` isolation, pure-first lazy-Qt ordering, and native-lifecycle guards. Do not construct `QApplication`, `QGuiApplication` or `QCoreApplication` in the pytest interpreter (`tests/conftest.py` enforces a runtime double-application guard and captures fatal `QThread`/`QMutex` Qt warnings). Truly independent application lifecycle tests must launch a bounded subprocess.
- Register every test-owned QWidget with `qtbot.addWidget` when practical. Clean up other native windows explicitly; do not leave QObjects, QThreads, QRunnables, active timers, deferred deletion, pending callbacks, or global state for interpreter finalization. Preserve an accepted asynchronous close; never destroy windows with active workers merely to make teardown fast.
- Prefer deterministic signals, state transitions and `qtbot.waitUntil` with justified bounds; don't introduce timing sleeps where a completion signal/invariant is available. For keyboard shortcuts involving native focus, activate the window and wait for activation before sending input.
- Tests about CT400, MATLAB or plotting alone must not bring up simulated cameras gratuitously. Retain meaningful *real Qt + simulated hardware* tests wherever production GUI/thread lifetime matters. Never weaken assertions or remove coverage just to make CI green.
- Keep QSettings, temp directories, logs, native diagnostics, and processes isolated. Memory dumps contain process memory: never upload raw dumps to public GitHub Actions artifacts.
- **Test performance & hygiene (`tests/qt_helpers.py`, `tests/pure_helpers.py`):**
  - Use `build_test_mainwindow(..., stub_histogram=True, stub_log_console=True, stub_monitor_thread=True)` unless specifically testing `HistogramWidget`, `LogConsole`, or `HistogramControlPanel`'s live monitor thread.
  - Reuse module-scoped widgets/windows across non-destructive cases via `reset_mainwindow_for_reuse`, `reset_plot_widget`, and `reset_ct400_panel` (with `cleanup_module_widget` on teardown).
  - Batch repetitive `QDialog`/widget validation cases inside a single widget/dialog instead of spawning dozens/hundreds of `@pytest.mark.parametrize` widgets, and batch cold CLI/import-boundary subprocess checks into 1–2 subprocesses.
  - Avoid live Win32 `QApplication.clipboard` (`OleSetClipboard`) calls in tests; monkeypatch an in-memory clipboard double instead.
  - Keep `_MODULE_RUNTIME_WEIGHTS` updated in `tools/ci_pytest_partition.py` when adding or substantially changing heavy test modules so `--run-parallel` shards stay balanced.
- New test modules must be discoverable as `test_*.py` or `*_test.py`; `tools/ci_pytest_partition.py --verify` must prove exact single-pass collection bijection across all five disjoint partitions (`pure`, `core`, `instruments`, `camera`, `plot` — 59 test modules / 63 files in `tests/`) with at least one collected test per module. Zero-Qt modules classify into `pure` automatically and run with `-p no:pytest-qt` (including pure logic, import-boundary, driver, and camera analysis/CLI modules such as `test_laser_power.py`, `test_ct400_driver.py`, and `test_camera_analysis.py`); domain Qt modules route to `instruments` (including `test_alignment_worker.py`, `test_laser_power_safety.py`, and `test_pm5020_monitor.py`), `camera` (including `test_mainwindow_physical_camera_failures.py`), or `plot` (including `test_lazy_alignment_viewer.py` and `test_scan_export_async.py`), and other newly added Qt modules default to `core`. For fast local multi-process execution that serializes Win32 focus tests (`NATIVE_WINDOWS_FOCUS_FILES`) while running pure and offscreen Qt shards concurrently, use `uv run --no-sync python -m tools.ci_pytest_partition --run-parallel` (bare `uv run --no-sync pytest` also runs 100% of tests with pure-first lazy-Qt ordering).

## Required checks before proposing a merge

1. `uv run --no-sync ruff check .`, `uv run --no-sync ruff format --check .`, and `uv run --no-sync pyright` (after locked dev environment sync).
2. `uv run --no-sync python -m tools.ci_pytest_partition --verify`, then the complete hardware-independent `pure`, `core`, `instruments`, `camera` and `plot` partitions in separate supervised processes (or `--run-parallel` locally during iteration).
3. For GUI/QThread/fixture/Qt runtime/plot lifecycle changes, repeat native Windows processes using `tools.qt_reliability_campaign` at a proportionate scale, with **every** process and supervisor exit code zero; run frozen smoke/OpenGL qualifications as appropriate and document limitations.
4. Compare before/after evidence and provide exact SHAs, commands, test counts, warnings, skips, native-exit results and unresolved problems. Do not operate real hardware or deploy to the lab PC without authorization.

Read `docs/qt-lifecycle-corrections-2026-10-22.md` and `docs/qt-test-lifecycle-guidelines.md` before changing Qt worker lifetimes or the test framework. The October investigation is a source of validated invariants, **not** a claim that every historical plot crash or hardware SDK path has been fixed.

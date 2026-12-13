"""Driver-free asynchronous scan-import GUI lifecycle and unsaved-prompt regressions."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from hardware.ct400_types import Detector
from logic.scan_import import ScanImportError
from tests.pure_helpers import make_gate, make_scan_measurement, save_scan_fixture
from tests.qt_helpers import (
    build_test_mainwindow,
    cleanup_module_widget,
    make_in_memory_config,
    reset_plot_widget,
)
from tools.qt_test_lifecycle import native_window_roots
from ui import main_window as main_window_module
from ui.unsaved_prompts import suppress_unsaved_prompts

_MW_FLAGS = ("disable_lazy_init", "stub_histogram", "stub_log_console", "stub_monitor_thread", "stub_vimba", "show")


def _make_mw(owner, settings_path, monkeypatch=None, *, register_qtbot=True):
    kw = {k: True for k in _MW_FLAGS}
    return build_test_mainwindow(
        owner,
        monkeypatch,
        config=make_in_memory_config(),
        settings_path=settings_path,
        register_qtbot=register_qtbot,
        **kw,
    )


def _reset_scan_import_window(window: main_window_module.MainWindow) -> main_window_module.MainWindow:
    if window._ct400_operation_state is not main_window_module.CT400OperationState.IDLE:
        window._handle_ct400_scan_finished()
    window._scan_import_generation, window._scan_import_thread_stopped = 0, False
    window._scan_import_context = window._scan_import_outcome = None
    reset_plot_widget(window.plot_widget)
    window._update_scan_import_actions()
    window.statusBar().clearMessage()
    window.tab_widget.setCurrentIndex(0)
    window.settings._settings.clear()
    window.settings._settings.sync()
    return window


@pytest.fixture(scope="module")
def shared_scan_import_window(qapp, tmp_path_factory):
    prev_roots = native_window_roots(qapp)
    window = _make_mw(qapp, tmp_path_factory.mktemp("scan-import-mod") / "settings.ini", register_qtbot=False)
    try:
        yield window
    finally:
        _reset_scan_import_window(window)
        cleanup_module_widget(window, qapp, prev_roots)


def _gate_load_scan(monkeypatch, calls=None):
    started, release = make_gate()
    real_loader = main_window_module.load_scan

    def gated(target):
        if calls is not None:
            calls.append(str(target))
        started.set()
        assert release.wait(4), "gate"
        return real_loader(target)

    monkeypatch.setattr(main_window_module, "load_scan", gated)
    return started, release


def _scan_file(tmp_path, kind="csv"):
    m = make_scan_measurement(
        [1510.0, 1510.01, 1510.02],
        [[1.0, 2.0, 3.0], [-1.0, -2.0, -3.0]],
        (Detector.DE_2, Detector.DE_1),
        end_wavelength_nm=1510.02,
        resolution_pm=10,
        backend="synthetic",
        completed_at_utc=datetime(2026, 10, 1, tzinfo=UTC),
    )
    return save_scan_fixture(tmp_path, "saved", m, kind=kind, comment="async import test"), m


def _select(monkeypatch, path):
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName", lambda *_a, **_kw: (str(path), "IOPanel"))


def _wait_task_done(qtbot, window, *, owned=False):
    qtbot.waitUntil(
        lambda: window._scan_import_task is None and (not owned or not window._owned_scan_import_tasks), timeout=5000
    )


def _prep(shared_window, monkeypatch, tmp_path, kind="csv"):
    window = _reset_scan_import_window(shared_window)
    path, original = _scan_file(tmp_path, kind)
    _select(monkeypatch, path)
    return window, path, original


@pytest.mark.parametrize(("kind", "overlay"), [("csv", False), ("mat", True)], ids=["csv-open", "mat-overlay"])
def test_async_import_real_schema_roundtrip_offline(
    qtbot, monkeypatch, tmp_path, shared_scan_import_window, kind, overlay
):
    window, _path, original = _prep(shared_scan_import_window, monkeypatch, tmp_path, kind)
    (window._add_scan_to_plot if overlay else window._open_scan_file)()
    assert window._scan_import_task is not None and not window.open_scan_action.isEnabled()
    assert not window.add_scan_action.isEnabled()
    _wait_task_done(qtbot, window)
    assert window.open_scan_action.isEnabled()
    if overlay:
        assert len(window.plot_widget.scan_overlays) == 1
        imported = window.plot_widget.scan_overlays[0].scan
    else:
        imported = window.plot_widget.current_imported_scan
        assert imported is not None and not window.plot_widget.save_btn.isEnabled()
    assert imported.detectors == original.detectors and imported.comment == "async import test"
    assert not imported.wavelengths_nm.flags.writeable and not imported.detector_data.flags.writeable
    np.testing.assert_array_equal(imported.detector_data, original.detector_data)


def test_in_flight_scan_import_is_nonblocking_and_rejects_duplicate(
    qtbot, monkeypatch, tmp_path, shared_scan_import_window
):
    window, _path, _ = _prep(shared_scan_import_window, monkeypatch, tmp_path)
    calls = []
    started, release = _gate_load_scan(monkeypatch, calls)
    try:
        window._open_scan_file()
        qtbot.waitUntil(started.is_set, timeout=3000)
        assert window._scan_import_task is not None and window._scan_import_task.worker_thread.parent() is window
        events = []
        main_window_module.QTimer.singleShot(0, lambda: events.append("responsive"))
        qtbot.waitUntil(lambda: bool(events), timeout=500)
        window._add_scan_to_plot()
        assert len(calls) == 1 and window.plot_widget.current_imported_scan is None
    finally:
        release.set()
    _wait_task_done(qtbot, window, owned=True)
    assert window.plot_widget.current_imported_scan is not None


def test_scan_started_during_parsing_discarded_even_after_scan_finishes(
    qtbot, monkeypatch, tmp_path, shared_scan_import_window
):
    window, path, _ = _prep(shared_scan_import_window, monkeypatch, tmp_path)
    started, release = _gate_load_scan(monkeypatch)
    try:
        window._open_scan_file()
        qtbot.waitUntil(started.is_set, timeout=3000)
        window._handle_ct400_scan_started()
        assert not window.open_scan_action.isEnabled() and not window.add_scan_action.isEnabled()
        assert not window.plot_widget.load_btn.isEnabled()
        window._handle_ct400_scan_finished()
    finally:
        release.set()
    _wait_task_done(qtbot, window)
    assert window.plot_widget.current_imported_scan is None and window.open_scan_action.isEnabled()
    assert window.add_scan_action.isEnabled() and window.plot_widget.load_btn.isEnabled()
    monkeypatch.setattr(
        main_window_module.QFileDialog,
        "getOpenFileName",
        lambda *_a, **_kw: (window._handle_ct400_scan_started(), (str(path), "CSV"))[1],
    )
    monkeypatch.setattr(main_window_module, "load_scan", lambda _p: (_ for _ in ()).throw(AssertionError("must stop")))
    window._open_scan_file()
    assert window.plot_widget.current_imported_scan is None
    window._handle_ct400_scan_finished()


def test_scan_import_close_waits_without_blocking_and_ignores_late_result(qtbot, monkeypatch, tmp_path):
    window = _make_mw(qtbot, tmp_path / "settings.ini", monkeypatch)
    path, _ = _scan_file(tmp_path)
    _select(monkeypatch, path)
    started, release = _gate_load_scan(monkeypatch)
    try:
        window._open_scan_file()
        qtbot.waitUntil(started.is_set, timeout=3000)
        window.close()
        assert window._pending_scan_import_close and window.isVisible()
        assert window.plot_widget.current_imported_scan is None
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert window._scan_import_task is None and window.plot_widget.current_imported_scan is None


def _run_action(qtbot, window, fn):
    fn()
    _wait_task_done(qtbot, window)


def test_import_errors_report_on_ui_thread_without_mutating_plot(
    qtbot, monkeypatch, tmp_path, shared_scan_import_window
):
    window, _path, _ = _prep(shared_scan_import_window, monkeypatch, tmp_path)
    warnings = []
    monkeypatch.setattr(main_window_module.QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    monkeypatch.setattr(main_window_module, "load_scan", lambda _p: (_ for _ in ()).throw(ScanImportError("bad data")))
    _run_action(qtbot, window, window._open_scan_file)
    assert len(warnings) == 1 and "bad data" in warnings[0]
    assert window.plot_widget.current_imported_scan is None and window.open_scan_action.isEnabled()


def test_repeated_scan_import_worker_teardown_retains_qthread_until_deleted(
    qtbot, monkeypatch, tmp_path, shared_scan_import_window
):
    window = _reset_scan_import_window(shared_scan_import_window)
    paths = (_scan_file(tmp_path, "csv")[0], _scan_file(tmp_path, "mat")[0])
    for index in range(3):
        selected = paths[index % 2]
        _select(monkeypatch, selected)
        window._open_scan_file()
        assert window._scan_import_task is not None and window._scan_import_task.worker_thread.parent() is window
        _wait_task_done(qtbot, window, owned=True)
        imported = window.plot_widget.current_imported_scan
        assert imported is not None and imported.source_path == selected.resolve()
    assert not window._owned_scan_import_tasks


def test_import_confirms_unsaved_acquisition_and_preserves_reference(
    qtbot, monkeypatch, tmp_path, shared_scan_import_window
):
    window = _reset_scan_import_window(shared_scan_import_window)
    settings, scan_dir = window.settings, tmp_path / "scans"
    scan_dir.mkdir()
    scan_path, acquired = _scan_file(scan_dir, "csv")
    corrupt_path = scan_dir / "corrupt.csv"
    corrupt_path.write_text("not an IOPanel scan", encoding="utf-8")

    selected_path = [str(scan_path)]
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName", lambda *_a, **_kw: (selected_path[0], "CSV"))
    answers = [main_window_module.QMessageBox.StandardButton.No, main_window_module.QMessageBox.StandardButton.Yes]
    prompts, warnings = [], []
    monkeypatch.setattr(main_window_module.QMessageBox, "question", lambda *a: prompts.append(a[2]) or answers.pop(0))
    monkeypatch.setattr(main_window_module.QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    monkeypatch.setattr(main_window_module.QMessageBox, "information", lambda *_a: None)

    pw = window.plot_widget
    pw.set_measurement(acquired)
    pw.freeze_current_trace()
    frozen = pw.reference_measurement
    pw.saved_files_list, pw.error_list = [], []
    pw._export_measurement, pw.pending_saves = acquired, 1
    pw._handle_matlab_save_finished("fig", True, str(tmp_path / "acquired.fig"))
    assert pw.has_unsaved_acquisition()

    with suppress_unsaved_prompts(False):
        _run_action(qtbot, window, window._add_scan_to_plot)
        assert pw.current_measurement is acquired and pw.reference_measurement is frozen
        assert (
            len(pw.scan_overlays) == 1
            and prompts == []
            and settings.directory("Paths/scan_import") == scan_dir.resolve()
        )

        _run_action(qtbot, window, window._open_scan_file)
        assert pw.current_measurement is acquired and pw.reference_measurement is frozen

        _run_action(qtbot, window, window._open_scan_file)
        imported = pw.current_imported_scan
        assert imported is not None and imported.source_path == scan_path.resolve()
        assert pw.reference_measurement is frozen and not pw.has_unsaved_acquisition()
        assert not pw.save_btn.isEnabled() and len(prompts) == 2

        _run_action(qtbot, window, pw.load_btn.click)
        assert len(prompts) == 2
        imported = pw.current_imported_scan
        selected_path[0] = str(corrupt_path)
        _run_action(qtbot, window, window._open_scan_file)
        assert pw.current_imported_scan is imported and pw.reference_measurement is frozen and warnings

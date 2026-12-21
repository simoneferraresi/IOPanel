"""Consolidated CT400 control-panel scan outcomes, progress/ETA, detector selection, metaclass, and settings contracts."""

from __future__ import annotations

import inspect
import json
import logging
import threading
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox

from hardware.ct400_types import Detector, Enable, LaserInput, ScanWaitResult
from hardware.dummy_ct400 import DummyCT400
from logic.scan_export import build_scan_export_v2
from logic.scan_settings import ScanSettings
from tests.qt_helpers import (
    NonSubclassProtocolCT400,
    _no_thread_histogram_panel_cls,
    close_and_delete_widget,
    make_in_memory_config,
    reset_ct400_panel,
)
from ui import control_panel as control_panel_module
from ui.constants import (
    MSG_SCAN_CANCELLED,
    MSG_SCAN_COMPLETED,
    MSG_SCAN_COMPLETED_WITH_WARNING,
    MSG_SCAN_FAILED,
    MSG_SCAN_READY,
    MSG_SCAN_SCANNING,
    MSG_SCAN_STOPPING,
)
from ui.control_panel import CT400CommonLaserGroup, CT400ControlPanel, HistogramControlPanel
from ui.plot_widgets import PlotWidget


@pytest.fixture(scope="module")
def module_scan_panel(qapp):
    panel = CT400ControlPanel(ScanSettings(), DummyCT400(scan_duration=0), make_in_memory_config())
    panel.show()
    try:
        yield panel
    finally:
        close_and_delete_widget(panel, qapp)


@pytest.fixture
def scan_panel(module_scan_panel: CT400ControlPanel):
    reset_ct400_panel(module_scan_panel)
    try:
        yield module_scan_panel
    finally:
        reset_ct400_panel(module_scan_panel)


def _gated_scan(device, result_code, message="controlled result"):
    entered, release = threading.Event(), threading.Event()

    def wait_end():
        entered.set()
        if not release.wait(5):
            raise TimeoutError("test did not release ScanWaitEnd")
        return ScanWaitResult(result_code, message)

    device.scan_wait_end = wait_end
    return entered, release


def _wait_for_finish(qtbot, panel):
    qtbot.waitUntil(lambda: not panel.scanning, timeout=3000)
    if panel.scan_thread is not None:
        panel.scan_thread.wait(3000)


def _assert_activity_reset(panel):
    assert not panel._scan_elapsed_timer.isActive()
    assert not panel.progress_bar.isVisible() and not panel.scan_elapsed_label.isVisible()
    assert panel.scan_elapsed_label.text() == "Elapsed: 00:00"


def test_ct400_panels_compose_common_laser_group_without_qabcmeta_or_pyright_ignores(qtbot, scan_panel):
    assert not inspect.isabstract(CT400CommonLaserGroup)
    assert not inspect.isabstract(CT400ControlPanel) and not inspect.isabstract(HistogramControlPanel)
    assert isinstance(scan_panel.common_laser_group, CT400CommonLaserGroup)
    assert scan_panel.laser_power is scan_panel.common_laser_group.laser_power
    assert scan_panel.power_unit is scan_panel.common_laser_group.power_unit
    assert scan_panel.input_port is scan_panel.common_laser_group.input_port

    monitor = _no_thread_histogram_panel_cls()(None, make_in_memory_config())
    qtbot.addWidget(monitor)
    try:
        assert isinstance(monitor.common_laser_group, CT400CommonLaserGroup)
        assert monitor.laser_power is monitor.common_laser_group.laser_power
        assert monitor.power_unit is monitor.common_laser_group.power_unit
        assert monitor.input_port is monitor.common_laser_group.input_port
    finally:
        monitor.cleanup_worker_thread()

    ui_dir = Path(control_panel_module.__file__).resolve().parent
    for filename in (
        "control_panel.py",
        "ct400_common_controls.py",
        "ct400_monitor_recording.py",
        "ct400_scan_panel.py",
        "ct400_monitor_panel.py",
    ):
        source = (ui_dir / filename).read_text(encoding="utf-8")
        assert "QABCMeta" not in source, filename
        assert "pyright: ignore" not in source, filename


def test_shutdown_suppresses_validation_and_connection_modals_on_both_ct400_panels(qtbot, monkeypatch):
    modals: list[tuple[str, str]] = []
    for severity in ("information", "warning", "critical"):
        monkeypatch.setattr(
            QMessageBox,
            severity,
            lambda _parent, title, _msg, *_a, _sev=severity: modals.append((_sev, title)),
        )

    scan = CT400ControlPanel(ScanSettings(), None, make_in_memory_config())
    monitor = _no_thread_histogram_panel_cls()(None, make_in_memory_config())
    qtbot.addWidget(scan)
    qtbot.addWidget(monitor)
    try:
        scan.prepare_shutdown()
        monitor.prepare_shutdown()
        assert scan.is_shutting_down() and monitor.is_shutting_down()
        assert not scan.scan_btn.isEnabled() and not monitor.monitor_btn.isEnabled()
        assert "shutting down" in scan.scan_btn.toolTip().lower()
        assert "shutting down" in monitor.monitor_btn.toolTip().lower()

        scan.scan_btn.click()
        monitor.monitor_btn.click()
        assert modals == []
    finally:
        monitor.cleanup_worker_thread()


def test_scan_settings_contract_reexports_and_shared_mutation(qtbot, scan_panel):
    from ui.control_panel import ScanSettings as Legacy
    from ui.plot_widgets import ScanSettings as Plot

    assert ScanSettings is Legacy is Plot
    assert vars(ScanSettings()) == {"resolution": "N/A", "motor_speed": "N/A", "laser_power": "N/A", "power_unit": ""}
    settings = scan_panel.shared_settings
    plot, fallback = PlotWidget(settings), PlotWidget(object())
    for widget in (plot, fallback):
        qtbot.addWidget(widget)

    assert plot.shared_settings is settings
    scan_panel.resolution.setText("10")
    scan_panel.motor_speed.setText("2")
    scan_panel.laser_power.setText("4")
    scan_panel.update_shared_settings()
    assert (settings.resolution, settings.motor_speed, settings.laser_power) == ("10", "2", "4")
    assert settings.power_unit == scan_panel.power_unit.currentText() and plot.shared_settings.resolution == "10"
    assert type(fallback.shared_settings) is ScanSettings and fallback.shared_settings.resolution == "N/A"


def test_scan_activity_initial_indeterminate_elapsed_and_idempotent_reset(scan_panel, monkeypatch):
    p, now = scan_panel, [100.0]
    _assert_activity_reset(p)
    monkeypatch.setattr(control_panel_module.time, "perf_counter", lambda: now[0])
    p._start_scan_activity_ui()

    assert p.progress_bar.isVisible() and (p.progress_bar.minimum(), p.progress_bar.maximum()) == (0, 0)
    assert not p.progress_bar.isTextVisible() and p.scan_elapsed_label.isVisible()
    assert p.scan_elapsed_label.text() == "Elapsed: 00:00    Estimated remaining: unavailable"
    assert p._scan_elapsed_timer.interval() == 1000 and p._scan_elapsed_timer.isActive()

    for t, expected in ((101.2, "00:01"), (3765.9, "61:05")):
        now[0] = t
        p._update_scan_elapsed()
        assert p.scan_elapsed_label.text() == f"Elapsed: {expected}    Estimated remaining: unavailable"

    p._reset_scan_ui()
    p._reset_scan_ui()
    _assert_activity_reset(p)
    assert p._scan_started_at is None and p._scan_estimated_duration_seconds is None
    assert (p.progress_bar.minimum(), p.progress_bar.maximum(), p.progress_bar.value()) == (0, 100, 0)


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (0, "Elapsed: 00:00    Estimated remaining: 00:02"),
        (1.01, "Elapsed: 00:01    Estimated remaining: 00:01"),
        (2, "Elapsed: 00:02    Estimated duration exceeded"),
        (9, "Elapsed: 00:09    Estimated duration exceeded"),
    ],
)
def test_eta_uses_snapshot_and_reports_overrun(scan_panel, monkeypatch, elapsed, expected):
    now = [10.0]
    monkeypatch.setattr(control_panel_module.time, "perf_counter", lambda: now[0])
    scan_panel._scan_estimated_duration_seconds = 2
    scan_panel._start_scan_activity_ui()
    scan_panel.motor_speed.setText("99")
    now[0] += elapsed
    scan_panel._update_scan_elapsed()
    assert scan_panel.scan_elapsed_label.text() == expected
    assert (scan_panel.progress_bar.minimum(), scan_panel.progress_bar.maximum()) == (0, 0)


def test_stopping_state_calibrated_tooltip_and_perf_counter_skew(scan_panel, monkeypatch):
    p, now = scan_panel, [10.0]
    monkeypatch.setattr(control_panel_module.time, "perf_counter", lambda: now[0])
    p._scan_estimated_duration_seconds = 50
    p._start_scan_activity_ui()
    p._scan_stopping = True
    now[0] += 3
    p._update_scan_elapsed()
    assert p.scan_elapsed_label.text() == "Elapsed: 00:03    Stopping…"

    p._reset_scan_ui()
    p._scan_eta_calibrated, p._scan_estimated_duration_seconds = True, 9.66
    p._start_scan_activity_ui()
    assert "Lab-calibrated" in p.scan_elapsed_label.toolTip()
    assert "Calibrated ETA remaining: 00:10" in p.scan_elapsed_label.text()
    p._reset_scan_ui()
    assert not p._scan_eta_calibrated and p.scan_elapsed_label.toolTip() == ""

    # Under monotonic vs perf_counter skew, elapsed/ETA still follows perf_counter.
    now[0] = 1000.0
    monkeypatch.setattr(control_panel_module.time, "monotonic", lambda: 5000.0)
    p._scan_estimated_duration_seconds = 10.0
    p._start_scan_activity_ui()
    assert p.scan_elapsed_label.text() == "Elapsed: 00:00    Estimated remaining: 00:10"
    now[0] = 1003.2
    p._update_scan_elapsed()
    assert p.scan_elapsed_label.text() == "Elapsed: 00:03    Estimated remaining: 00:07"


def test_invalid_scan_validation_does_not_start_activity(scan_panel, monkeypatch):
    scan_panel.final_wl.setText("1549")
    monkeypatch.setattr(control_panel_module.QMessageBox, "critical", lambda *_args: None)
    scan_panel._start_scan()
    assert not scan_panel.scanning
    _assert_activity_reset(scan_panel)


def test_simulated_scan_eta_is_unavailable_logs_speed_source_and_exports_edited_speed(
    qtbot, monkeypatch, scan_panel, caplog
):
    """Combines ETA/timing-log verification with W2-03 edited motor_speed export check."""
    p, device = scan_panel, scan_panel.ct400
    monkeypatch.setattr(p.config.scan_defaults, "speed_nm_s", 3)
    p.initial_wl.setText("1550")
    p.final_wl.setText("1556")
    p.motor_speed.setText("25")
    p.set_next_scan_id("calibration-run-007")
    timing_events, measurements = [], []
    p.scan_timing_ready.connect(timing_events.append)
    p.scan_data_ready.connect(measurements.append)
    try:
        with caplog.at_level(logging.INFO, logger="LabApp.control_panel"):
            p._start_scan()
            active_label = p.scan_elapsed_label.text()
            active_range = (p.progress_bar.minimum(), p.progress_bar.maximum())
            qtbot.waitUntil(lambda: not p.scanning and len(measurements) == 1, timeout=3000)
            _wait_for_finish(qtbot, p)

        assert active_label.endswith("Estimated remaining: unavailable") and active_range == (0, 0)
        assert device.scan_wait_end_calls == 1
        rec = next(r for r in caplog.records if r.getMessage().startswith("Scan timing summary: "))
        timing = json.loads(rec.getMessage().split(": ", 1)[1])
        assert timing["configured_speed_nm_s_at_connect"] is None and timing["scan_panel_speed_nm_s"] == "25"
        assert timing["scan_panel_speed_differs_from_configured"] is None and timing["simulated"] is True
        m = measurements[0]
        assert m.simulated is True and m.configured_speed_nm_s is None and m.settings.requested_speed_nm_s == "25"
        assert len(timing_events) == 1 and timing_events[0]["scan_id"] == "calibration-run-007"
        assert m.scan_id == timing_events[0]["scan_id"]
        assert timing_events[0]["gui_start_to_completion_seconds"] >= timing_events[0]["worker_duration_seconds"]
        assert timing_events[0]["gui_completion_dispatch_latency_seconds"] >= 0
        exported = build_scan_export_v2(m)
        assert "# Speed(nm/s): 25" in exported.csv_header and exported.mat_data["speed_nms"] == "25"
    finally:
        p.scan_timing_ready.disconnect(timing_events.append)
        p.scan_data_ready.disconnect(measurements.append)


def test_status_lifecycle_success_replaces_previous_outcome_and_resets_activity(qtbot, scan_panel):
    p, device = scan_panel, scan_panel.ct400
    assert p.scan_status_label.text() == MSG_SCAN_READY
    for _ in range(2):
        entered, release = _gated_scan(device, 0)
        try:
            p._start_scan()
            assert p.scan_status_label.text() == MSG_SCAN_SCANNING and entered.wait(2)
            assert p._scan_elapsed_timer.isActive() and p.progress_bar.isVisible()
            release.set()
            _wait_for_finish(qtbot, p)
            assert p.scan_status_label.text() == MSG_SCAN_COMPLETED
            _assert_activity_reset(p)
        finally:
            release.set()
            if p.scan_thread is not None:
                p.scan_thread.wait(3000)


@pytest.mark.parametrize("fail_stop", [False, True])
def test_stop_keeps_stopping_ui_until_cancelled_thread_finishes(qtbot, scan_panel, monkeypatch, fail_stop):
    p, device = scan_panel, scan_panel.ct400
    entered, release = _gated_scan(device, 1, "cancelled")
    if fail_stop:
        device.stop_scan = lambda: (_ for _ in ()).throw(RuntimeError("stop request failed"))
    dialogs = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: dialogs.append(args))
    try:
        p._start_scan()
        assert entered.wait(2) and p.progress_bar.isVisible() and p._scan_elapsed_timer.isActive()
        p._toggle_scan()

        assert p.scan_status_label.text() == MSG_SCAN_STOPPING and p.scan_btn.text() == "Stopping Scan…"
        assert not p.scan_btn.isEnabled() and p.progress_bar.isVisible()
        assert (p.progress_bar.minimum(), p.progress_bar.maximum()) == (0, 0)
        assert p.scan_elapsed_label.isVisible() and p._scan_elapsed_timer.isActive() and p.scan_thread.isRunning()
        if fail_stop:
            assert dialogs and dialogs[0][1] == "CT400 Stop Failed"
        else:
            assert dialogs == []

        release.set()
        _wait_for_finish(qtbot, p)
        assert p.scan_status_label.text() == MSG_SCAN_CANCELLED
        _assert_activity_reset(p)
    finally:
        release.set()
        if p.scan_thread is not None:
            p.scan_thread.wait(3000)


def test_warning_outcome_keeps_detailed_warning_signal_and_resets_activity(qtbot, scan_panel):
    p = scan_panel
    entered, release = _gated_scan(p.ct400, 100, "resolution adjusted")
    warnings = []
    p.scan_warning.connect(warnings.append)
    try:
        p._start_scan()
        assert entered.wait(2) and p.progress_bar.isVisible()
        release.set()
        _wait_for_finish(qtbot, p)
        assert p.scan_status_label.text() == MSG_SCAN_COMPLETED_WITH_WARNING
        assert warnings == ["CT400 scan warning 100: resolution adjusted"]
        _assert_activity_reset(p)
    finally:
        release.set()
        p.scan_warning.disconnect(warnings.append)
        if p.scan_thread is not None:
            p.scan_thread.wait(3000)


@pytest.mark.parametrize(
    ("result_code", "dialog_title"),
    [(2, "CT400 Scan Error"), (6, "Unexpected CT400 Result")],
    ids=["fatal", "unexpected"],
)
def test_terminal_error_is_failed_preserves_critical_dialog_and_resets_activity(
    qtbot, scan_panel, monkeypatch, result_code, dialog_title
):
    p = scan_panel
    entered, release = _gated_scan(p.ct400, result_code, "controlled error")
    dialogs = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: dialogs.append(args))
    try:
        p._start_scan()
        assert entered.wait(2) and p.progress_bar.isVisible()
        release.set()
        _wait_for_finish(qtbot, p)
        assert p.scan_status_label.text() == MSG_SCAN_FAILED
        assert len(dialogs) == 1 and dialogs[0][1] == dialog_title and "controlled error" in dialogs[0][2]
        _assert_activity_reset(p)
    finally:
        release.set()
        if p.scan_thread is not None:
            p.scan_thread.wait(3000)


def test_generic_exception_sets_failed_after_critical_dialog(qtbot, scan_panel, monkeypatch):
    scan_panel.ct400.set_sampling_res = lambda _r: (_ for _ in ()).throw(RuntimeError("sampling setup broke"))
    dialogs = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: dialogs.append(args))
    scan_panel._start_scan()
    _wait_for_finish(qtbot, scan_panel)
    assert scan_panel.scan_status_label.text() == MSG_SCAN_FAILED
    assert len(dialogs) == 1 and dialogs[0][1] == "CT400 Operation Error" and "sampling setup broke" in dialogs[0][2]
    _assert_activity_reset(scan_panel)


@pytest.mark.parametrize(
    ("monotonic_base", "perf_base"),
    [
        (5000.0, 1000.0),
        (1000.0, 5000.0),
    ],
)
def test_scan_gui_duration_and_elapsed_ignore_monotonic_perf_counter_skew(
    qtbot, scan_panel, monkeypatch, monotonic_base, perf_base
):
    """IOP-014 / SCI-001: _scan_started_at and completion timing stay on time.perf_counter()."""
    reset_ct400_panel(scan_panel, DummyCT400(scan_duration=0.002))
    real_perf = control_panel_module.time.perf_counter
    origin = real_perf()
    monkeypatch.setattr(control_panel_module.time, "monotonic", lambda: monotonic_base + (real_perf() - origin))
    monkeypatch.setattr(control_panel_module.time, "perf_counter", lambda: perf_base + (real_perf() - origin))

    timings: list[dict] = []
    scan_panel.scan_timing_ready.connect(timings.append)
    try:
        wall_start = real_perf()
        scan_panel._start_scan()
        qtbot.waitUntil(lambda: not scan_panel.scanning and len(timings) == 1, timeout=5000)
        wall_elapsed = real_perf() - wall_start
        _wait_for_finish(qtbot, scan_panel)

        timing = timings[0]
        gui_dur, wk_dur = timing["gui_start_to_completion_seconds"], timing["worker_duration_seconds"]
        assert gui_dur is not None and wk_dur is not None and wk_dur > 0.0
        assert gui_dur >= wk_dur and abs(gui_dur - wall_elapsed) < 1.0
    finally:
        scan_panel.scan_timing_ready.disconnect(timings.append)
        if scan_panel.scan_thread is not None:
            scan_panel.scan_thread.wait(3000)


def test_physical_motor_speed_tooltip_explains_connect_time_speed_source(scan_panel):
    """W2-11: physical motor_speed tooltip must explain [ScanDefaults] speed_nm_s / calibration override."""
    scan_panel.set_instrument(NonSubclassProtocolCT400())
    tip0 = scan_panel.motor_speed.toolTip()
    assert "[ScanDefaults] speed_nm_s" in tip0 and "calibration override" in tip0
    assert "disconnect to change speed" not in tip0.lower()

    scan_panel.set_connected_laser_input(LaserInput.LI_1, configured_speed_nm_s=20)
    assert scan_panel.motor_speed.isReadOnly()
    tip1 = scan_panel.motor_speed.toolTip()
    assert "20 nm/s" in tip1 and "[ScanDefaults] speed_nm_s" in tip1 and "calibration override" in tip1
    assert "disconnect to change speed" not in tip1.lower()


@pytest.mark.parametrize(
    ("selected", "expected"),
    [
        ((), (Detector.DE_1,)),
        ((Detector.DE_3,), (Detector.DE_1, Detector.DE_3)),
        ((Detector.DE_2, Detector.DE_4), (Detector.DE_1, Detector.DE_2, Detector.DE_4)),
        ((Detector.DE_2, Detector.DE_3, Detector.DE_4), (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)),
    ],
)
def test_scan_detector_selection_is_identity_based_ordered_and_excludes_de5(scan_panel, selected, expected):
    for detector in (Detector.DE_2, Detector.DE_3, Detector.DE_4):
        scan_panel.scan_detector_cbs[detector].setChecked(detector in selected)
    assert scan_panel._selected_scan_detectors() == expected
    assert Detector.DE_5 not in scan_panel._selected_scan_detectors()


def test_scan_detector_controls_defaults_states_and_monitor_independence(qtbot, scan_panel):
    cbs = scan_panel.scan_detector_cbs
    opt = (Detector.DE_2, Detector.DE_3, Detector.DE_4)
    assert tuple(cbs) == (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)
    assert [cb.text() for cb in cbs.values()] == ["Det 1", "Det 2", "Det 3", "Det 4"]
    assert [cb.isChecked() for cb in cbs.values()] == [True, False, False, False]
    assert not cbs[Detector.DE_1].isEnabled() and all(cbs[d].isEnabled() for d in opt)

    scan_panel.on_instrument_connected(False)
    assert all(not cbs[d].isEnabled() for d in cbs) and cbs[Detector.DE_1].isChecked()
    scan_panel.on_instrument_connected(True)
    assert (
        not cbs[Detector.DE_1].isEnabled() and cbs[Detector.DE_1].isChecked() and all(cbs[d].isEnabled() for d in opt)
    )

    scan_panel.set_ct400_operation_state("MONITORING")
    assert all(not cbs[d].isEnabled() for d in cbs)
    scan_panel.set_ct400_operation_state("IDLE")
    assert all(cbs[d].isEnabled() for d in opt)

    monitor = _no_thread_histogram_panel_cls()(None, make_in_memory_config())
    qtbot.addWidget(monitor)
    try:
        cbs[Detector.DE_3].setChecked(True)
        assert [cb.isChecked() for cb in monitor.detector_cbs] == [True, True, True, True]
        monitor.detector_cbs[1].setChecked(False)
        assert not cbs[Detector.DE_2].isChecked() and cbs[Detector.DE_3].isChecked()
    finally:
        monitor.cleanup_worker_thread()


def test_simulated_scan_freezes_detector_selection_and_applies_one_array_write(qtbot, scan_panel):
    p, device = scan_panel, scan_panel.ct400
    assert isinstance(device, DummyCT400)
    gate = threading.Event()
    device._wait_gate = gate
    writes, requests, measurements = [], [], []
    orig_data = device.get_data_points
    device.set_detector_array = lambda *flags: writes.append(flags)
    device.get_data_points = lambda dets: (requests.append(tuple(dets)), orig_data(dets))[1]
    p.scan_data_ready.connect(measurements.append)

    for d in (Detector.DE_2, Detector.DE_3, Detector.DE_4):
        p.scan_detector_cbs[d].setChecked(True)
    p.scan_detector_cbs[Detector.DE_2].setChecked(False)
    p.scan_detector_cbs[Detector.DE_4].setChecked(False)
    assert writes == []

    try:
        p._start_scan()
        qtbot.waitUntil(lambda: len(writes) == 1, timeout=2000)
        assert writes == [(Enable.DISABLE, Enable.ENABLE, Enable.DISABLE, Enable.DISABLE)]
        assert all(not p.scan_detector_cbs[d].isEnabled() for d in p.scan_detector_cbs)
        assert p.scan_detector_cbs[Detector.DE_1].isChecked()

        p.scan_detector_cbs[Detector.DE_2].setChecked(True)
        p.scan_detector_cbs[Detector.DE_3].setChecked(False)
        gate.set()
        qtbot.waitUntil(lambda: len(measurements) == 1 and not p.scanning, timeout=3000)

        first = measurements[0]
        assert (
            first.settings.detectors == (Detector.DE_1, Detector.DE_3) and first.detectors == first.settings.detectors
        )
        assert first.detector_data.shape == (2, len(first.wavelengths_nm))
        assert requests == [(Detector.DE_1, Detector.DE_3)] and len(writes) == 1
        assert p.scan_detector_cbs[Detector.DE_1].isChecked() and not p.scan_detector_cbs[Detector.DE_1].isEnabled()
        assert all(p.scan_detector_cbs[d].isEnabled() for d in (Detector.DE_2, Detector.DE_3, Detector.DE_4))

        gate.clear()
        p.scan_detector_cbs[Detector.DE_2].setChecked(True)
        p.scan_detector_cbs[Detector.DE_3].setChecked(False)
        p.scan_detector_cbs[Detector.DE_4].setChecked(True)
        p._start_scan()
        qtbot.waitUntil(lambda: len(writes) == 2, timeout=2000)
        assert writes[1] == (Enable.ENABLE, Enable.DISABLE, Enable.ENABLE, Enable.DISABLE)
        gate.set()
        qtbot.waitUntil(lambda: len(measurements) == 2 and not p.scanning, timeout=3000)

        second = measurements[1]
        assert second.settings.detectors == (Detector.DE_1, Detector.DE_2, Detector.DE_4)
        assert second.detectors == second.settings.detectors
        assert requests[1] == (Detector.DE_1, Detector.DE_2, Detector.DE_4) and len(writes) == 2
    finally:
        gate.set()
        p.scan_data_ready.disconnect(measurements.append)
        if p.scanning and p.scan_thread is not None:
            qtbot.waitUntil(lambda: not p.scanning, timeout=3000)

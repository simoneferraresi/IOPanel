"""Consolidated CT400 control-panel scan outcomes, progress/ETA, metaclass, and settings contracts."""

from __future__ import annotations

import inspect
import json
import logging
import threading

import pytest
from PySide6.QtWidgets import QMessageBox

from config_model import AppConfig
from hardware.ct400_types import ScanWaitResult
from hardware.dummy_ct400 import DummyCT400
from logic.scan_settings import ScanSettings
from tests.qt_helpers import close_and_delete_widget, make_in_memory_config, reset_ct400_panel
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
from ui.control_panel import BaseControlPanel, CT400ControlPanel, HistogramControlPanel
from ui.plot_widgets import PlotWidget


@pytest.fixture(scope="module")
def module_scan_panel(qapp):
    panel = CT400ControlPanel(ScanSettings(), DummyCT400(scan_duration=0), make_in_memory_config())
    try:
        yield panel
    finally:
        close_and_delete_widget(panel, qapp)


@pytest.fixture
def scan_panel(module_scan_panel: CT400ControlPanel):
    module_scan_panel.hide()
    reset_ct400_panel(module_scan_panel)
    module_scan_panel.show()
    try:
        yield module_scan_panel
    finally:
        module_scan_panel.hide()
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


def test_abstract_base_control_panel_metaclass_and_concrete_subclasses(scan_panel):
    assert inspect.isabstract(BaseControlPanel)
    assert not inspect.isabstract(CT400ControlPanel) and not inspect.isabstract(HistogramControlPanel)
    with pytest.raises(TypeError, match="BaseControlPanel") as exc_info:
        BaseControlPanel(None, AppConfig())
    msg = str(exc_info.value)
    for member in (
        "_force_stop",
        "_get_configurable_widgets",
        "_get_main_action_button",
        "_init_subclass_ui",
        "is_busy",
    ):
        assert member in msg
    assert not inspect.isabstract(type(scan_panel))


def test_scan_settings_contract_reexports_and_shared_mutation(qtbot):
    from ui.control_panel import ScanSettings as Legacy
    from ui.plot_widgets import ScanSettings as Plot

    assert ScanSettings is Legacy is Plot
    settings = ScanSettings()
    assert vars(settings) == {"resolution": "N/A", "motor_speed": "N/A", "laser_power": "N/A", "power_unit": ""}
    panel = CT400ControlPanel(settings, None, make_in_memory_config())
    plot, fallback = PlotWidget(settings), PlotWidget(object())
    for widget in (panel, plot, fallback):
        qtbot.addWidget(widget)

    assert panel.shared_settings is settings and plot.shared_settings is settings
    panel.resolution.setText("10")
    panel.motor_speed.setText("2")
    panel.laser_power.setText("4")
    panel.update_shared_settings()
    assert (settings.resolution, settings.motor_speed, settings.laser_power) == ("10", "2", "4")
    assert settings.power_unit == panel.power_unit.currentText() and plot.shared_settings.resolution == "10"
    assert type(fallback.shared_settings) is ScanSettings and fallback.shared_settings.resolution == "N/A"


def test_scan_activity_initial_indeterminate_elapsed_and_idempotent_reset(scan_panel, monkeypatch):
    p = scan_panel
    _assert_activity_reset(p)
    now = [100.0]
    monkeypatch.setattr(control_panel_module.time, "monotonic", lambda: now[0])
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
    monkeypatch.setattr(control_panel_module.time, "monotonic", lambda: now[0])
    scan_panel._scan_estimated_duration_seconds = 2
    scan_panel._start_scan_activity_ui()
    scan_panel.motor_speed.setText("99")
    now[0] += elapsed
    scan_panel._update_scan_elapsed()
    assert scan_panel.scan_elapsed_label.text() == expected
    assert (scan_panel.progress_bar.minimum(), scan_panel.progress_bar.maximum()) == (0, 0)


def test_stopping_state_and_calibrated_tooltip_formatting(scan_panel, monkeypatch):
    p, now = scan_panel, [10.0]
    monkeypatch.setattr(control_panel_module.time, "monotonic", lambda: now[0])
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


def test_invalid_scan_validation_does_not_start_activity(scan_panel, monkeypatch):
    scan_panel.final_wl.setText("1549")
    monkeypatch.setattr(control_panel_module.QMessageBox, "critical", lambda *_args: None)
    scan_panel._start_scan()
    assert not scan_panel.scanning
    _assert_activity_reset(scan_panel)


def test_simulated_scan_eta_is_unavailable_and_logs_speed_source(qtbot, scan_panel, caplog):
    p, device = scan_panel, scan_panel.ct400
    p.config.scan_defaults.speed_nm_s = 3
    p.initial_wl.setText("1550")
    p.final_wl.setText("1556")
    p.set_next_scan_id("calibration-run-007")
    timing_events, measurements = [], []
    p.scan_timing_ready.connect(timing_events.append)
    p.scan_data_ready.connect(measurements.append)
    try:
        with caplog.at_level(logging.INFO, logger="LabApp.control_panel"):
            p._start_scan()
            active_label = p.scan_elapsed_label.text()
            active_range = (p.progress_bar.minimum(), p.progress_bar.maximum())
            qtbot.waitUntil(lambda: not p.scanning, timeout=3000)

        assert active_label.endswith("Estimated remaining: unavailable") and active_range == (0, 0)
        assert device.scan_wait_end_calls == 1
        rec = next(r for r in caplog.records if r.getMessage().startswith("Scan timing summary: "))
        timing = json.loads(rec.getMessage().split(": ", 1)[1])
        assert timing["configured_speed_nm_s_at_connect"] == 3 and timing["scan_panel_speed_nm_s"] == "10"
        assert timing["scan_panel_speed_differs_from_configured"] is True and timing["simulated"] is True
        assert len(timing_events) == 1 and timing_events[0]["scan_id"] == "calibration-run-007"
        assert measurements[0].scan_id == timing_events[0]["scan_id"]
        assert timing_events[0]["gui_start_to_completion_seconds"] >= timing_events[0]["worker_duration_seconds"]
        assert timing_events[0]["gui_completion_dispatch_latency_seconds"] >= 0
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

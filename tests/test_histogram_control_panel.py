"""HistogramControlPanel safety guards and Power Monitor recording lifecycle tests."""

from __future__ import annotations

import time
from contextlib import ExitStack
from typing import cast

import numpy as np
import pytest
from PySide6.QtCore import QSignalBlocker

from hardware.ct400_types import Detector, PowerData
from hardware.dummy_ct400 import DummyCT400
from logic.power_monitor_recording import PowerMonitorRecordingStopReason
from tests.qt_helpers import make_in_memory_config, module_widget_scope, stub_message_boxes
from ui.control_panel import HistogramControlPanel


def _reset_histogram_panel(panel: HistogramControlPanel) -> None:
    panel.reset_for_test_reuse(make_in_memory_config())
    panel.set_instrument(DummyCT400(scan_duration=0))
    panel.wavelength_input.setText("1550")
    panel.set_laser_power_input("1.0", "dBm")
    panel.input_port.setCurrentIndex(0)
    for index, checked in enumerate((True, False, True, False)):
        with QSignalBlocker(panel.detector_cbs[index]):
            panel.detector_cbs[index].setChecked(checked)
    panel.monitor_btn.setText("Start Monitoring")
    panel.on_instrument_connected(True)


@pytest.fixture(scope="module")
def module_histogram_panel(qapp):
    with module_widget_scope(
        qapp, lambda: HistogramControlPanel(DummyCT400(scan_duration=0), make_in_memory_config())
    ) as panel:
        yield panel


@pytest.fixture
def hist_panel(module_histogram_panel: HistogramControlPanel):
    _reset_histogram_panel(module_histogram_panel)
    try:
        yield module_histogram_panel, module_histogram_panel.ct400
    finally:
        _reset_histogram_panel(module_histogram_panel)


def _start_active_recording(panel: HistogramControlPanel) -> None:
    panel.monitoring = True
    panel.timer.start()
    panel.recording.update_button(monitoring=True, stop_pending=panel.monitor_stop_pending)
    panel.record_btn.click()


def _connect_temp(stack: ExitStack, signal, slot) -> None:
    signal.connect(slot)
    stack.callback(signal.disconnect, slot)


def test_monitor_start_rejects_missing_ct400_when_connected_flag_is_true(hist_panel, monkeypatch, caplog):
    panel, _ = hist_panel
    panel.set_instrument(None)
    panel.is_instrument_connected, panel.ct400 = True, None
    starts = []
    boxes = stub_message_boxes(monkeypatch)
    with ExitStack() as stack:
        _connect_temp(stack, panel.operation_started, lambda: starts.append(True))
        assert panel._apply_monitoring_settings() is False
        panel.start_monitoring()
        assert boxes.warnings == [(panel, "Not Connected", "CT400 device is not connected.")] and boxes.criticals == []
        assert not panel.monitoring and not panel.monitor_starting and starts == []
        assert panel.power_fetch_worker.ct400 is None and not panel.timer.isActive()
        assert "CT400 device reference is unavailable" in caplog.text


def test_recording_captures_irregular_samples_and_manual_stop_keeps_monitoring(hist_panel, monkeypatch):
    panel, device = hist_panel
    assert (
        not panel.recording.session.active and not panel.record_btn.isEnabled() and panel.record_btn.text() == "Record"
    )
    assert (
        panel.record_btn.icon().cacheKey() == panel.recording.record_icon.cacheKey()
        and not panel.recording.record_icon.isNull()
    )
    assert panel.recording_elapsed_label.isHidden() and panel.last_recording is None
    times = iter([100.0, 100.25, 100.63, 101.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(times))
    emitted, displayed, started, samples, reads = [], [], [], [], []
    with ExitStack() as stack:
        for sig, buf in (
            (panel.recording_completed, emitted),
            (panel.recording_started, started),
            (panel.recording_sample_captured, samples),
            (panel.power_data_ready, displayed),
        ):
            _connect_temp(stack, sig, buf.append)
        _start_active_recording(panel)
        device.get_all_powers = lambda: reads.append(True) or PowerData(1.0, {})

        assert panel.recording.session.active and panel.record_btn.text() == "Stop Recording"
        assert panel.record_btn.icon().cacheKey() == panel.recording.stop_recording_icon.cacheKey()
        assert not panel.recording_elapsed_label.isHidden()
        assert panel.recording.session.settings.detectors == (Detector.DE_1, Detector.DE_3)
        assert started == [panel.recording.session.settings]

        panel._handle_worker_data_ready(PowerData(10.0, {Detector.DE_1: 11.0, Detector.DE_3: 13.0}))
        panel._handle_worker_data_ready(PowerData(20.0, {Detector.DE_1: 21.0}))
        assert len(samples) == 2 and samples[0].elapsed_s == 0.25
        assert samples[0].detectors == (Detector.DE_1, Detector.DE_3) and samples[0].detector_values == (11.0, 13.0)
        assert np.isnan(samples[1].detector_values[1])
        assert displayed[-1]["pout"] == 20.0
        assert set(displayed[-1]["detectors"]) == {"Det 1", "Det 2", "Det 3", "Det 4"}
        assert displayed[-1]["detectors"]["Det 1"] == 21.0
        assert np.isnan(displayed[-1]["detectors"]["Det 2"])
        assert np.isnan(displayed[-1]["detectors"]["Det 3"])
        assert np.isnan(displayed[-1]["detectors"]["Det 4"])

        panel.recording.finalize(
            PowerMonitorRecordingStopReason.USER_STOPPED,
            ct400=panel.ct400,
            monitoring=panel.monitoring,
            stop_pending=panel.monitor_stop_pending,
        )
        rec = panel.last_recording
        assert rec is emitted[0] and rec.stop_reason is PowerMonitorRecordingStopReason.USER_STOPPED
        assert rec.detector_unit == "dBm" and rec.pout_unit == "dBm"
        np.testing.assert_allclose(rec.elapsed_s, [0.25, 0.63])
        np.testing.assert_allclose(rec.pout_data, [10.0, 20.0])
        assert rec.detector_data[1, 1] != rec.detector_data[1, 1]
        assert panel.monitoring and panel.timer.isActive() and panel.record_btn.isEnabled()
        assert (
            panel.record_btn.text() == "Record"
            and panel.record_btn.icon().cacheKey() == panel.recording.record_icon.cacheKey()
        )
        assert panel.recording_elapsed_label.isHidden() and reads == []


def test_monitor_stop_auto_finalizes_and_keeps_zero_sample_recording(qtbot, hist_panel, monkeypatch):
    panel, _ = hist_panel
    monkeypatch.setattr(time, "monotonic", lambda: 20.0)
    emitted, samples = [], []
    with ExitStack() as stack:
        _connect_temp(stack, panel.recording_completed, emitted.append)
        _connect_temp(stack, panel.recording_sample_captured, samples.append)
        _start_active_recording(panel)
        panel.stop_monitoring()
        assert samples == [] and len(emitted) == 1
        assert emitted[0].stop_reason is PowerMonitorRecordingStopReason.MONITORING_STOPPED
        assert emitted[0].elapsed_s.shape == (0,) and emitted[0].pout_data.shape == (0,)
        assert emitted[0].detector_data.shape == (2, 0) and not panel.recording.session.active
        qtbot.waitUntil(lambda: not panel.monitor_stop_pending, timeout=3000)


def test_monitor_error_auto_finalizes_captured_samples(qtbot, hist_panel, monkeypatch):
    panel, _ = hist_panel
    times = iter([10.0, 10.5, 11.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(times))
    emitted = []
    with ExitStack() as stack:
        _connect_temp(stack, panel.recording_completed, emitted.append)
        _start_active_recording(panel)
        panel._handle_worker_data_ready(PowerData(1.0, {Detector.DE_1: 2.0, Detector.DE_3: 3.0}))
        panel.stop_monitoring(instrument_error_or_disconnect=True)
        assert len(emitted) == 1 and emitted[0].stop_reason is PowerMonitorRecordingStopReason.MONITORING_ERROR
        np.testing.assert_array_equal(emitted[0].pout_data, [1.0])
        qtbot.waitUntil(lambda: not panel.monitor_stop_pending, timeout=3000)


def test_malformed_recording_sample_does_not_break_live_display_or_partially_append(hist_panel, monkeypatch):
    panel, _ = hist_panel
    times = iter([30.0, 30.25, 30.5, 30.8])
    monkeypatch.setattr(time, "monotonic", lambda: next(times))
    displayed, samples = [], []
    with ExitStack() as stack:
        _connect_temp(stack, panel.power_data_ready, displayed.append)
        _connect_temp(stack, panel.recording_sample_captured, samples.append)
        _start_active_recording(panel)

        malformed = PowerData(3.0, cast(dict[Detector, float], {Detector.DE_1: "not numeric", Detector.DE_3: 9.0}))
        panel._handle_worker_data_ready(malformed)
        assert displayed[-1]["pout"] == 3.0 and displayed[-1]["detectors"]["Det 1"] == "not numeric"
        assert panel.monitoring and panel.recording.session.active and panel.recording.session.elapsed_list() == []
        assert (
            panel.recording.session.pout_list() == []
            and panel.recording.session.detector_values_list() == [[], []]
            and samples == []
        )

        panel._handle_worker_data_ready(PowerData(4.0, {Detector.DE_1: 5.0, Detector.DE_3: 6.0}))
        assert (
            panel.recording.session.elapsed_list()
            and len(panel.recording.session.elapsed_list()) == 1
            and panel.recording.session.pout_list() == [4.0]
        )
        assert panel.recording.session.detector_values_list() == [[5.0], [6.0]] and len(samples) == 1
        panel.record_btn.click()


@pytest.mark.parametrize("stop_mode", ["monitor_stop", "manual_stop"])
def test_recording_stop_recovers_when_finalization_fails(qtbot, hist_panel, monkeypatch, stop_mode):
    panel, _ = hist_panel
    emitted, discarded, finished, errors = [], [], [], []
    with ExitStack() as stack:
        _connect_temp(stack, panel.recording_completed, emitted.append)
        _connect_temp(stack, panel.recording_discarded, lambda: discarded.append(True))
        _connect_temp(stack, panel.operation_finished, lambda: finished.append(True))
        _connect_temp(stack, panel.recording_finalization_failed, errors.append)
        if stop_mode == "manual_stop":
            # Pre-seed an existing recording to verify failed finalization clears stale last_recording too.
            _start_active_recording(panel)
            panel._handle_worker_data_ready(PowerData(1.0, {Detector.DE_1: -10.0, Detector.DE_3: -20.0}))
            panel.recording.finalize_safely(
                PowerMonitorRecordingStopReason.USER_STOPPED,
                ct400=panel.ct400,
                monitoring=panel.monitoring,
                stop_pending=panel.monitor_stop_pending,
            )
            assert panel.last_recording is not None
        monkeypatch.setattr(
            "ui.ct400_monitor_recording.PowerMonitorRecording",
            lambda **_kw: (_ for _ in ()).throw(RuntimeError("controlled recording construction failure")),
        )
        _start_active_recording(panel)
        if stop_mode == "monitor_stop":
            panel.stop_monitoring()
            assert not panel.monitoring and not panel.timer.isActive() and discarded == [True]
            qtbot.waitUntil(lambda: not panel.monitor_stop_pending, timeout=3000)
            assert finished == [True] and not panel.record_btn.isEnabled()
        else:
            panel.record_btn.click()
            assert panel.monitoring and panel.timer.isActive() and panel.record_btn.isEnabled()
        assert not panel.recording.session.active and panel.recording.session.settings is None
        assert len(errors) == 1 and "controlled recording construction failure" in errors[0]
        assert (len(emitted) == (1 if stop_mode == "manual_stop" else 0)) and panel.record_btn.text() == "Record"
        assert not panel.recording_error_label.isHidden()
        assert "controlled recording construction failure" in panel.recording_error_label.text()
        assert panel.last_recording is None
        if stop_mode == "manual_stop":
            panel.record_btn.click()
            assert panel.recording_error_label.isHidden()
            panel.clear_recording_state()


def test_backward_ntp_step_preserves_power_monitor_recording_and_logs_warning(hist_panel, monkeypatch, caplog):
    import logging
    from datetime import UTC, datetime, timedelta
    from unittest.mock import patch

    panel, _ = hist_panel
    times = iter([100.0, 100.25, 100.75, 101.2])
    monkeypatch.setattr(time, "monotonic", lambda: next(times))
    completed, discarded = [], []
    with ExitStack() as stack:
        _connect_temp(stack, panel.recording_completed, completed.append)
        _connect_temp(stack, panel.recording_discarded, lambda: discarded.append(True))
        panel.monitoring = True
        panel.timer.start()
        panel.recording.update_button(monitoring=True, stop_pending=panel.monitor_stop_pending)

        t_start = datetime(2026, 12, 5, 12, 0, 10, 500000, tzinfo=UTC)
        t_stepped_back = t_start - timedelta(milliseconds=50)

        with patch("ui.ct400_monitor_recording.datetime") as mock_dt:
            mock_dt.now.return_value = t_start
            panel.record_btn.click()

        panel._handle_worker_data_ready(PowerData(10.0, {Detector.DE_1: -12.0, Detector.DE_3: -15.0}))
        panel._handle_worker_data_ready(PowerData(10.1, {Detector.DE_1: -12.2, Detector.DE_3: -15.2}))

        with (
            caplog.at_level(logging.WARNING, logger="LabApp.control_panel"),
            patch("ui.ct400_monitor_recording.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = t_stepped_back
            panel.recording.finalize_safely(
                PowerMonitorRecordingStopReason.USER_STOPPED,
                ct400=panel.ct400,
                monitoring=panel.monitoring,
                stop_pending=panel.monitor_stop_pending,
            )

        assert len(completed) == 1
        assert discarded == []
        recording = panel.last_recording
        assert recording is completed[0]
        assert recording.wall_clock_step_detected is True
        assert recording.wall_clock_step_warning is not None
        assert recording.duration_s == pytest.approx(1.2)
        np.testing.assert_allclose(recording.elapsed_s, [0.25, 0.75])
        assert panel.recording_error_label.isHidden()
        assert "stepped backward" in caplog.text.lower()

"""PR-09 regressions: unsaved-acquisition protection, modal suppression, and explicit CT400 lease lookup.

Auto-assigned to the ``core`` pytest partition: intentionally uses ZERO
``SimulatedCamera`` instances per ``AGENTS.md`` partition hygiene rules.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMessageBox

from app_settings import AppSettings
from config_model import AppConfig
from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput, PowerData
from hardware.dummy_ct400 import DummyCT400
from hardware.pm5020_types import PowerChannel, PowerReading
from logic.device_lease_registry import DeviceResource, LeaseState, ResourceSnapshot
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingStopReason,
)
from logic.scan_import import ImportedScan
from logic.scan_measurement import ScanAcquisitionSettings, ScanMeasurement
from ui import control_panel as control_panel_module
from ui import main_window as main_window_module
from ui import plot_widgets as plot_widgets_module
from ui.control_panel import ScanSettings
from ui.main_window import MainWindow
from ui.plot_widgets import PlotWidget
from ui.unsaved_prompts import ENV_SUPPRESS_UNSAVED_PROMPTS, suppress_unsaved_prompts


def _make_window(qtbot, monkeypatch, tmp_path: Path, *, suppress_unsaved_prompts_flag: bool = False) -> MainWindow:
    monkeypatch.setattr(main_window_module.MainWindow, "_begin_lazy_init", lambda _self: None)
    monkeypatch.setattr(plot_widgets_module, "MATLAB_ENGINE_AVAILABLE", False)
    config = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation", "pm5020_backend": "simulation"}})
    config.scan_defaults.input_port = 1
    config.scan_defaults.min_wavelength_nm = 1530
    config.scan_defaults.max_wavelength_nm = 1565
    config.scan_defaults.speed_nm_s = 10
    settings = AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    window = MainWindow(config, settings=settings, suppress_unsaved_prompts=suppress_unsaved_prompts_flag)
    qtbot.addWidget(window)
    return window


def _sample_scan() -> ScanMeasurement:
    settings = ScanAcquisitionSettings(
        requested_start_wavelength_nm=1540.0,
        requested_end_wavelength_nm=1550.0,
        requested_resolution_pm=10,
        requested_speed_nm_s="10",
        entered_laser_power="1.0",
        entered_laser_power_unit="mW",
        laser_power_mw=1.0,
        laser_input=LaserInput.LI_1,
        detectors=(Detector.DE_1,),
    )
    return ScanMeasurement(
        settings=settings,
        wavelengths_nm=np.array([1540.0, 1545.0, 1550.0], dtype=np.float64),
        detector_data=np.array([[-10.0, -9.0, -8.0]], dtype=np.float64),
        detectors=(Detector.DE_1,),
        final_pout=-5.0,
        result_kind=CT400ScanResultKind.SUCCESS,
        raw_result_code=0,
        result_message="",
        backend="simulation",
        simulated=True,
        completed_at_utc=datetime.now(UTC),
    )


def _sample_imported_scan(path: Path) -> ImportedScan:
    return ImportedScan(
        wavelengths_nm=np.array([1540.0, 1545.0, 1550.0], dtype=np.float64),
        detector_data=np.array([[-10.0, -9.0, -8.0]], dtype=np.float64),
        detectors=(Detector.DE_1,),
        source_path=path,
        source_format="CSV",
        schema_version=2,
        completed_at_utc=datetime.now(UTC),
        resolution_pm=10,
        speed_nm_s=10.0,
        laser_power=1.0,
        laser_power_unit="mW",
        laser_input=LaserInput.LI_1,
        comment="imported",
        backend="simulation",
        simulated=True,
        result_kind=CT400ScanResultKind.SUCCESS,
        raw_result_code=0,
        final_pout=-5.0,
    )


def _sample_recording(sample_count: int = 2) -> PowerMonitorRecording:
    settings = PowerMonitorAcquisitionSettings(
        wavelength_nm=1550.0,
        entered_laser_power="1.0",
        entered_laser_power_unit="mW",
        laser_power_mw=1.0,
        laser_input=LaserInput.LI_1,
        detectors=(Detector.DE_1,),
        requested_poll_interval_ms=200,
    )
    now = datetime.now(UTC)
    elapsed = np.arange(sample_count, dtype=np.float64) * 0.2
    pout = np.zeros(sample_count, dtype=np.float64)
    det = np.full((1, sample_count), -12.0, dtype=np.float64)
    return PowerMonitorRecording(
        settings=settings,
        elapsed_s=elapsed,
        pout_data=pout,
        detector_data=det,
        detectors=(Detector.DE_1,),
        started_at_utc=now,
        completed_at_utc=now + timedelta(seconds=1),
        duration_s=1.0,
        backend="simulation",
        simulated=True,
        stop_reason=PowerMonitorRecordingStopReason.USER_STOPPED,
    )


def test_plot_widget_clear_plot_confirms_unsaved_scan_and_skips_when_saved_or_imported(qtbot, monkeypatch, tmp_path):
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)
    measurement = _sample_scan()
    widget.set_measurement(measurement)
    widget.freeze_current_trace()

    prompts: list[str] = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _parent, title, _msg, *_args: prompts.append(title) or answers.pop(0),
    )

    with suppress_unsaved_prompts(False):
        # Declining preserves measurement and frozen reference intact.
        widget.clear_btn.click()
        assert prompts == ["Clear Unsaved Scan?"]
        assert widget.current_measurement is measurement
        assert widget.reference_measurement is measurement

        # Accepting clears the plot.
        widget.clear_btn.click()
        assert len(prompts) == 2
        assert widget.current_measurement is None
        assert widget.reference_measurement is None

        # Saved measurements do not prompt.
        saved = _sample_scan()
        widget.set_measurement(saved)
        widget._mark_measurement_saved(saved)
        assert not widget.has_unsaved_acquisition()
        assert widget.clear_plot() is True
        assert widget.current_measurement is None
        assert len(prompts) == 2

        # Imported scans do not prompt.
        widget.set_imported_scan(_sample_imported_scan(tmp_path / "saved.csv"))
        assert not widget.has_unsaved_acquisition()
        assert widget.clear_plot() is True
        assert widget.current_measurement is None
        assert len(prompts) == 2

    # When suppressed (CI/test default), clearing unsaved scan does not prompt.
    widget.set_measurement(_sample_scan())
    assert widget.clear_plot() is True
    assert widget.current_measurement is None
    assert len(prompts) == 2


def test_new_scan_start_confirms_unsaved_overwrite_and_checks_post_modal_toctou(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path)
    dummy = DummyCT400(scan_duration=0)
    window._on_ct400_initialized(dummy)
    panel = window.control_panel
    panel.initial_wl.setText("1550.0")
    panel.final_wl.setText("1550.01")
    panel.resolution.setText("5")
    window.plot_widget.set_measurement(_sample_scan())
    assert window.has_unsaved_acquisition() is True

    prompts: list[str] = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]

    def fake_question(_parent, title, _msg, *_args):
        prompts.append(title)
        return answers.pop(0)

    monkeypatch.setattr(control_panel_module.QMessageBox, "question", fake_question)

    with suppress_unsaved_prompts(False):
        # Declining aborts before starting ScanWorker or emitting operation_started.
        panel._start_scan()
        assert prompts == ["Replace Unsaved Scan?"]
        assert not panel.scanning
        assert panel.scan_thread is None
        assert window._ct400_operation_state.name == "IDLE"

        # Post-modal TOCTOU: if shutdown starts while modal is open, accepting must NOT start a scan.
        def accept_after_shutdown(_parent, title, _msg, *_args):
            prompts.append(title)
            panel.prepare_shutdown()
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(control_panel_module.QMessageBox, "question", accept_after_shutdown)
        panel._start_scan()
        assert len(prompts) == 2
        assert not panel.scanning
        assert panel.scan_thread is None

        # Restore shutdown flag and verify normal confirmation starts the scan.
        panel._shutdown_requested = False
        monkeypatch.setattr(control_panel_module.QMessageBox, "question", fake_question)
        panel._start_scan()
        assert len(prompts) == 3
        qtbot.waitUntil(lambda: not panel.scanning and panel.scan_thread is None, timeout=4000)

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_new_power_monitor_recording_confirms_unsaved_overwrite_and_clears_last_recording_on_discard(
    qtbot, monkeypatch, tmp_path
):
    window = _make_window(qtbot, monkeypatch, tmp_path)
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    monitor = window.histogram_control
    monitor.monitoring = True
    monitor._monitor_stop_pending = False
    monitor.wavelength_input.setText("1550")
    monitor.laser_power.setText("1.0")
    monitor.detector_cbs[0].setChecked(True)

    # Create a completed unsaved recording and route it through MainWindow.
    first = _sample_recording(sample_count=2)
    monitor.last_recording = first
    window._handle_power_monitor_recording_started(first.settings)
    window._handle_power_monitor_recording_completed(first)
    trace = window.power_monitor_trace_widget
    assert trace is not None
    assert trace.has_unsaved_acquisition() is True
    assert window.has_unsaved_acquisition() is True

    prompts: list[str] = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(
        control_panel_module.QMessageBox,
        "question",
        lambda _parent, title, _msg, *_args: prompts.append(title) or answers.pop(0),
    )

    with suppress_unsaved_prompts(False):
        # Declining preserves existing recording.
        monitor._start_recording()
        assert prompts == ["Replace Unsaved Recording?"]
        assert not monitor._recording_active
        assert monitor.last_recording is first
        assert trace.current_recording is first

        # Accepting clears previous recording and starts the new one.
        monitor._start_recording()
        assert len(prompts) == 2
        assert monitor._recording_active is True
        assert monitor.last_recording is None
        assert trace.current_recording is None

    # Discarding clears both trace widget and monitor.last_recording.
    monitor._clear_recording_state()
    monitor.last_recording = first
    window._handle_power_monitor_recording_completed(first)
    window._handle_power_monitor_recording_discarded()
    assert monitor.last_recording is None
    assert trace.current_recording is None
    assert window.has_unsaved_acquisition() is False

    # Already-saved recording does not prompt on next recording start.
    second = _sample_recording(sample_count=2)
    monitor.last_recording = second
    window._handle_power_monitor_recording_completed(second)
    trace._mark_recording_saved(second)
    assert trace.has_unsaved_acquisition() is False
    with suppress_unsaved_prompts(False):
        monitor._start_recording()
        assert monitor._recording_active is True
        assert len(prompts) == 2

    monitor._clear_recording_state()
    monitor.monitoring = False
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_mainwindow_close_prompts_before_shutdown_latch_and_never_reprompts_during_deferred_close(
    qtbot, monkeypatch, tmp_path
):
    """IOP-012 / ARCH-004 + PR-05 invariant: prompt strictly BEFORE _shutdown_requested and Qt in_close deferral."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    window.plot_widget.set_measurement(_sample_scan())
    rec = _sample_recording(sample_count=2)
    window._handle_power_monitor_recording_started(rec.settings)
    window._handle_power_monitor_recording_completed(rec)
    assert window.power_monitor_trace_widget is not None
    # Hiding the trace widget must NOT hide the unsaved recording from close protection!
    window.power_monitor_trace_widget.close_trace_button.click()
    assert window.power_monitor_trace_widget.isHidden()

    pm = window.pm5020_panel
    pm._on_monitoring_started(0, 1)
    pm._on_reading(PowerReading.now(PowerChannel.CH1, 1e-3), 0.1)
    pm._on_activity_state("Connected / idle")

    assert window.unsaved_acquisition_descriptions() == [
        "Wavelength Scan measurement",
        "CT400 Power Monitor recording",
        "PM5020 channel traces",
    ]

    observed_states: list[tuple[str, str, bool, bool]] = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]

    def inspect_modal(_parent, title, message, *_args):
        observed_states.append((title, message, window._shutdown_requested, window._in_close_event))
        return answers.pop(0)

    monkeypatch.setattr(main_window_module.QMessageBox, "question", inspect_modal)

    with suppress_unsaved_prompts(False):
        # 1) Declining close keeps window completely alive and NEVER sets _shutdown_requested!
        assert window.close() is False
        assert len(observed_states) == 1
        title, message, shutdown_during_prompt, in_close_during_prompt = observed_states[0]
        assert title == "Close With Unsaved Measurements?"
        assert "Wavelength Scan measurement" in message
        assert "CT400 Power Monitor recording" in message
        assert "PM5020 channel traces" in message
        assert shutdown_during_prompt is False
        assert in_close_during_prompt is False
        assert window._shutdown_requested is False
        assert window._shutdown_complete is False
        assert window._unsaved_close_confirmed is False
        assert window.has_unsaved_acquisition() is True

        # 2) Confirming close with an active deferred operation must prompt ONLY ONCE across deferred retries!
        window._piezo_operations_in_flight.add("left")
        assert window.close() is False
        assert len(observed_states) == 2
        assert observed_states[1][2] is False  # _shutdown_requested was still False during prompt
        assert observed_states[1][3] is False  # _in_close_event was still False during prompt
        assert window._shutdown_requested is True
        assert window._pending_piezo_operation_close is True

        # Finish the deferred piezo op so close retries via QTimer.singleShot(0, self, self.close).
        window._complete_piezo_operation("left")
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)
        assert len(observed_states) == 2  # Never re-prompted during deferred close!


def test_mainwindow_close_modal_suppression_guards_prevent_blocking_in_non_interactive_modes(
    qtbot, monkeypatch, tmp_path
):
    prompts: list[str] = []
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "question",
        lambda _p, title, *_a: prompts.append(title) or QMessageBox.StandardButton.No,
    )

    # 1) Smoke-mode / per-window suppression flag.
    win_smoke = _make_window(qtbot, monkeypatch, tmp_path / "smoke", suppress_unsaved_prompts_flag=True)
    win_smoke.plot_widget.set_measurement(_sample_scan())
    with suppress_unsaved_prompts(False):
        win_smoke.close()
        qtbot.waitUntil(lambda: win_smoke._shutdown_complete, timeout=5000)
    assert prompts == []

    # 2) Environment-variable suppression guard.
    win_env = _make_window(qtbot, monkeypatch, tmp_path / "env", suppress_unsaved_prompts_flag=False)
    win_env.plot_widget.set_measurement(_sample_scan())
    monkeypatch.setenv(ENV_SUPPRESS_UNSAVED_PROMPTS, "1")
    with suppress_unsaved_prompts(False):
        win_env.close()
        qtbot.waitUntil(lambda: win_env._shutdown_complete, timeout=5000)
    assert prompts == []

    # 3) Process-wide conftest/test suppression guard.
    monkeypatch.delenv(ENV_SUPPRESS_UNSAVED_PROMPTS, raising=False)
    win_test = _make_window(qtbot, monkeypatch, tmp_path / "test", suppress_unsaved_prompts_flag=False)
    win_test.plot_widget.set_measurement(_sample_scan())
    with suppress_unsaved_prompts(True):
        win_test.close()
        qtbot.waitUntil(lambda: win_test._shutdown_complete, timeout=5000)
    assert prompts == []


def test_mainwindow_ct400_lease_lookup_uses_explicit_resource_not_positional_index(qtbot, monkeypatch, tmp_path):
    """IOP-057 / ARCH-010: CT400 lease checks must filter by DeviceResource.CT400 even if snapshot order changes."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    initial_device = DummyCT400(scan_duration=0)
    replacement_device = DummyCT400(scan_duration=0)
    window._on_ct400_initialized(initial_device)

    # Case 1: PM5020 is at index 0 and OWNED; CT400 is at index 1 and FREE.
    monkeypatch.setattr(
        window.device_lease_registry,
        "snapshot",
        lambda: (
            ResourceSnapshot(DeviceResource.PM5020, "pm5020-owner-worker", 1, LeaseState.RESERVED, False, None),
            ResourceSnapshot(DeviceResource.CT400, None, None, None, False, None),
        ),
    )
    assert window._ct400_lease_available_for_new_operation() is True
    window._pending_ct400_device_replacement = replacement_device
    window._apply_pending_ct400_device_replacement()
    assert window.ct400_device is replacement_device
    assert window._pending_ct400_device_replacement is None

    # Case 2: PM5020 is at index 0 and FREE; CT400 is at index 1 and OWNED.
    third_device = DummyCT400(scan_duration=0)
    monkeypatch.setattr(
        window.device_lease_registry,
        "snapshot",
        lambda: (
            ResourceSnapshot(DeviceResource.PM5020, None, None, None, False, None),
            ResourceSnapshot(DeviceResource.CT400, "synchronized-acquisition", 2, LeaseState.RESERVED, False, None),
        ),
    )
    assert window._ct400_lease_available_for_new_operation() is False
    window._pending_ct400_device_replacement = third_device
    window._apply_pending_ct400_device_replacement()
    assert window.ct400_device is replacement_device
    assert window._pending_ct400_device_replacement is third_device

    # Also verify _on_ct400_initialized defers replacement when CT400 is at index 1 and owned by sync.
    fourth_device = DummyCT400(scan_duration=0)
    window._on_ct400_initialized(fourth_device)
    assert window.ct400_device is replacement_device
    assert window._pending_ct400_device_replacement is fourth_device

    # Clean up pending state and close cleanly.
    window._pending_ct400_device_replacement = None
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_active_recording_samples_count_as_unsaved_on_close_without_blocking_cancel(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path)
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    monitor = window.histogram_control
    monitor.monitoring = True
    monitor._monitor_stop_pending = False
    monitor.wavelength_input.setText("1550")
    monitor.laser_power.setText("1.0")
    monitor.detector_cbs[0].setChecked(True)
    monitor._start_recording()
    monitor._capture_recording_sample(PowerData(pout=0.0, detectors={Detector.DE_1: -11.0}))
    assert window.has_unsaved_acquisition() is True

    prompts: list[str] = []
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "question",
        lambda _p, title, *_a: prompts.append(title) or QMessageBox.StandardButton.No,
    )
    with suppress_unsaved_prompts(False):
        assert window.close() is False
        assert prompts == ["Close With Unsaved Measurements?"]
        assert not window._shutdown_requested
        assert monitor._recording_active is True

    # Cleanup cleanly without prompts.
    monitor._clear_recording_state()
    monitor.monitoring = False
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_calibration_campaign_scan_dispatch_skips_unsaved_overwrite_prompt(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path)
    scan_entered = threading.Event()
    release_scan = threading.Event()

    class GatedDummy(DummyCT400):
        def scan_wait_end(self):
            scan_entered.set()
            release_scan.wait(timeout=3.0)
            return super().scan_wait_end()

    window._on_ct400_initialized(GatedDummy(scan_duration=0))
    panel = window.control_panel
    panel.initial_wl.setText("1550.0")
    panel.final_wl.setText("1550.01")
    panel.resolution.setText("5")
    window.plot_widget.set_measurement(_sample_scan())
    assert window.has_unsaved_acquisition() is True

    prompts: list[str] = []
    monkeypatch.setattr(
        control_panel_module.QMessageBox,
        "question",
        lambda _p, title, *_a: prompts.append(title) or QMessageBox.StandardButton.No,
    )
    from logic.ct400_calibration import CalibrationCase, build_calibration_matrix

    owner = object()
    panel.set_connected_laser_input(LaserInput.LI_1, configured_speed_nm_s=10)
    panel.reserve_calibration(owner)
    run = build_calibration_matrix((CalibrationCase("PR09-CAL-1", 1550.0, 1550.01, 10.0, 5, ("DE_1",), 1),))[0]
    try:
        with suppress_unsaved_prompts(False):
            panel.run_calibration_scan(
                owner,
                run=run,
                laser_power_mw=1.0,
                laser_input=LaserInput.LI_1,
                configured_speed_nm_s=10.0,
            )
            assert scan_entered.wait(timeout=3.0)
            assert prompts == []
    finally:
        release_scan.set()
        qtbot.waitUntil(lambda: not panel.scanning and panel.scan_thread is None, timeout=4000)
        panel.release_calibration(owner)
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_start_scan_revalidates_parameters_and_input_authorization_after_unsaved_modal(qtbot, monkeypatch, tmp_path):
    """W2-06: mutations during the unsaved-scan modal must never emit unauthorized cmd_laser calls or stale metadata."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    cmd_laser_calls: list[tuple[LaserInput, object, float, float]] = []
    set_scan_calls: list[tuple[float, float, float]] = []
    warnings: list[str] = []
    criticals: list[str] = []
    monkeypatch.setattr(
        control_panel_module.QMessageBox,
        "warning",
        lambda _parent, _title, msg, *_args: warnings.append(msg),
    )
    monkeypatch.setattr(
        control_panel_module.QMessageBox,
        "critical",
        lambda _parent, _title, msg, *_args: criticals.append(msg),
    )

    class RecordingDummy(DummyCT400):
        def cmd_laser(self, laser_input, enable, wavelength, power):
            cmd_laser_calls.append((laser_input, enable, float(wavelength), float(power)))
            return super().cmd_laser(laser_input, enable, wavelength, power)

        def set_scan(self, power, min_wl, max_wl):
            set_scan_calls.append((float(power), float(min_wl), float(max_wl)))
            return super().set_scan(power, min_wl, max_wl)

    dummy = RecordingDummy(scan_duration=0)
    window._on_ct400_initialized(dummy)
    panel = window.control_panel
    panel.initial_wl.setText("1550.0")
    panel.final_wl.setText("1550.01")
    panel.resolution.setText("5")
    panel.motor_speed.setText("10")
    panel.laser_power.setText("1.0")
    li1_idx = panel.input_port.findData(LaserInput.LI_1)
    li2_idx = panel.input_port.findData(LaserInput.LI_2)
    assert li1_idx >= 0 and li2_idx >= 0
    panel.input_port.setCurrentIndex(li1_idx)
    panel.set_connected_laser_input(LaserInput.LI_1, configured_speed_nm_s=10)
    window.plot_widget.set_measurement(_sample_scan())

    with suppress_unsaved_prompts(False):
        # 1) Mutate connected input (LI_1 -> LI_2) and laser power ('1.0' -> '2.0')
        # while the modal is open without changing the selected input_port combo:
        # must abort with ZERO unauthorized cmd_laser calls.
        def mutate_connected_input_only(_parent, _title, _msg, *_args):
            panel.set_connected_laser_input(LaserInput.LI_2, configured_speed_nm_s=10)
            panel.laser_power.setText("2.0")
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(control_panel_module.QMessageBox, "question", mutate_connected_input_only)
        panel._start_scan()
        assert not panel.scanning
        assert panel.scan_thread is None
        assert cmd_laser_calls == []
        assert set_scan_calls == []

        # 2) Reset to LI_1 + '1.0' mW, then mutate BOTH connected input AND
        # selected input_port (LI_1 -> LI_2) plus laser power ('1.0' -> '2.0')
        # and motor_speed ('10' -> '25') while the modal is open:
        # must emit ZERO LI_1 cmd_laser calls, use LI_2 at 2.0 mW, and store
        # consistent metadata matching the post-modal inputs.
        panel.set_connected_laser_input(LaserInput.LI_1, configured_speed_nm_s=10)
        panel.input_port.setCurrentIndex(li1_idx)
        panel.laser_power.setText("1.0")
        panel.motor_speed.setText("10")

        def mutate_connected_and_selected_input(_parent, _title, _msg, *_args):
            panel.set_connected_laser_input(LaserInput.LI_2, configured_speed_nm_s=10)
            panel.input_port.setCurrentIndex(li2_idx)
            panel.laser_power.setText("2.0")
            panel.motor_speed.setText("25")
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(control_panel_module.QMessageBox, "question", mutate_connected_and_selected_input)
        panel._start_scan()
        qtbot.waitUntil(lambda: not panel.scanning and panel.scan_thread is None, timeout=4000)

        assert cmd_laser_calls
        assert all(call[0] is LaserInput.LI_2 for call in cmd_laser_calls)
        assert len(set_scan_calls) == 1
        assert set_scan_calls[0][0] == pytest.approx(2.0)
        assert set_scan_calls[0][1] == pytest.approx(1550.0)
        assert set_scan_calls[0][2] == pytest.approx(1550.01)

        completed = window.plot_widget.current_measurement
        assert isinstance(completed, ScanMeasurement)
        assert completed.settings.laser_input is LaserInput.LI_2
        assert completed.settings.entered_laser_power == "2.0"
        assert completed.settings.laser_power_mw == pytest.approx(2.0)
        assert completed.settings.requested_speed_nm_s == "25"

        # 3) Mutate laser power to an invalid value during the modal: must
        # re-validate, reject, and make zero new cmd_laser calls.
        assert warnings == []
        assert criticals == []
        calls_before_invalid = len(cmd_laser_calls)
        scans_before_invalid = len(set_scan_calls)

        def mutate_to_invalid_power(_parent, _title, _msg, *_args):
            panel.laser_power.setText("-5.0")
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(control_panel_module.QMessageBox, "question", mutate_to_invalid_power)
        panel._start_scan()
        assert not panel.scanning
        assert panel.scan_thread is None
        assert len(cmd_laser_calls) == calls_before_invalid
        assert len(set_scan_calls) == scans_before_invalid
        assert criticals

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_apply_imported_scan_routes_through_confirm_discard_unsaved_acquisition(qtbot, monkeypatch, tmp_path):
    """W2-12: MainWindow._apply_imported_scan must respect suppress_unsaved_prompts."""
    prompts: list[str] = []
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "question",
        lambda _parent, title, *_args: prompts.append(title) or QMessageBox.StandardButton.No,
    )

    # 1) Process-wide suppression (test/CI default) skips modal and replaces scan.
    window = _make_window(qtbot, monkeypatch, tmp_path / "proc")
    window.plot_widget.set_measurement(_sample_scan())
    imported = _sample_imported_scan(tmp_path / "imported.csv")
    with suppress_unsaved_prompts(True):
        window._apply_imported_scan(imported, add_overlay=False)
    assert prompts == []
    assert window.plot_widget.current_imported_scan is imported
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)

    # 2) Per-window suppression flag (smoke mode) skips modal even when global suppression is False.
    smoke_window = _make_window(qtbot, monkeypatch, tmp_path / "smoke", suppress_unsaved_prompts_flag=True)
    smoke_window.plot_widget.set_measurement(_sample_scan())
    with suppress_unsaved_prompts(False):
        smoke_window._apply_imported_scan(imported, add_overlay=False)
    assert prompts == []
    assert smoke_window.plot_widget.current_imported_scan is imported
    smoke_window.close()
    qtbot.waitUntil(lambda: smoke_window._shutdown_complete, timeout=5000)

    # 3) Interactive mode prompts and preserves the unsaved scan when declined.
    interactive_window = _make_window(qtbot, monkeypatch, tmp_path / "interactive")
    unsaved = _sample_scan()
    interactive_window.plot_widget.set_measurement(unsaved)
    with suppress_unsaved_prompts(False):
        interactive_window._apply_imported_scan(imported, add_overlay=False)
    assert prompts == ["Replace Unsaved Scan?"]
    assert interactive_window.plot_widget.current_measurement is unsaved
    assert interactive_window.plot_widget.current_imported_scan is None
    interactive_window.close()
    qtbot.waitUntil(lambda: interactive_window._shutdown_complete, timeout=5000)


def test_plot_widget_has_unsaved_acquisition_requires_exportable_measurement(qtbot):
    """W2-12: non-exportable scans (empty wavelengths, no detectors, or DE_5) must not report unsaved."""
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)

    def _make_scan(wavelengths: list[float], detectors: tuple[Detector, ...]) -> ScanMeasurement:
        settings = ScanAcquisitionSettings(
            requested_start_wavelength_nm=1540.0,
            requested_end_wavelength_nm=1550.0,
            requested_resolution_pm=10,
            requested_speed_nm_s="10",
            entered_laser_power="1.0",
            entered_laser_power_unit="mW",
            laser_power_mw=1.0,
            laser_input=LaserInput.LI_1,
            detectors=detectors,
        )
        wl = np.asarray(wavelengths, dtype=np.float64)
        data = np.zeros((len(detectors), wl.size), dtype=np.float64)
        return ScanMeasurement(
            settings=settings,
            wavelengths_nm=wl,
            detector_data=data,
            detectors=detectors,
            final_pout=-5.0,
            result_kind=CT400ScanResultKind.SUCCESS,
            raw_result_code=0,
            result_message="",
            backend="simulation",
            simulated=True,
            completed_at_utc=datetime.now(UTC),
        )

    # Zero-wavelength scan is not exportable.
    widget.set_measurement(_make_scan([], (Detector.DE_1,)))
    assert widget.has_unsaved_acquisition() is False
    assert not widget.save_btn.isEnabled()

    # Zero-detector scan is not exportable.
    widget.set_measurement(_make_scan([1540.0, 1550.0], ()))
    assert widget.has_unsaved_acquisition() is False
    assert not widget.save_btn.isEnabled()

    # External/BNC detector (DE_5) scan is not exportable.
    widget.set_measurement(_make_scan([1540.0, 1550.0], (Detector.DE_5,)))
    assert widget.has_unsaved_acquisition() is False
    assert not widget.save_btn.isEnabled()

    # Exportable optical scan reports unsaved and enables Save.
    widget.set_measurement(_make_scan([1540.0, 1550.0], (Detector.DE_1,)))
    assert widget.has_unsaved_acquisition() is True
    assert widget.save_btn.isEnabled()

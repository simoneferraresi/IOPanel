"""Unsaved-acquisition protection, modal suppression, and explicit CT400 lease-lookup regression tests.

Auto-assigned to the ``core`` pytest partition: intentionally uses ZERO
``SimulatedCamera`` instances per ``AGENTS.md`` partition hygiene rules.
"""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtWidgets import QMessageBox

from hardware.ct400_types import Detector, LaserInput, PowerData
from hardware.dummy_ct400 import DummyCT400
from hardware.pm5020_types import PowerChannel, PowerReading
from logic.ct400_calibration import CalibrationCase, build_calibration_matrix
from logic.device_lease_registry import DeviceResource, LeaseState, ResourceSnapshot
from logic.scan_measurement import ScanMeasurement
from logic.shutdown_coordinator import PendingCloseFlag
from tests.pure_helpers import (
    make_imported_scan,
    make_in_memory_config,
    make_pm_acquisition_settings,
    make_pm_recording,
    make_scan_measurement,
)
from tests.qt_helpers import (
    build_test_mainwindow,
    make_settings,
    module_widget_scope,
    reset_mainwindow_for_reuse,
    stub_message_boxes,
)
from ui.main_window import MainWindow
from ui.plots import matlab_fig_export
from ui.unsaved_prompts import (
    ENV_SUPPRESS_UNSAVED_PROMPTS,
    suppress_unsaved_prompts,
    unsaved_prompts_suppressed,
)


def _unsaved_config():
    return make_in_memory_config(
        instruments_overrides={"pm5020_backend": "simulation"},
        scan_defaults_overrides={
            "input_port": 1,
            "min_wavelength_nm": 1530,
            "max_wavelength_nm": 1565,
            "speed_nm_s": 10,
        },
    )


def _make_window(qtbot, monkeypatch, tmp_path: Path, *, suppress_flag: bool = False) -> MainWindow:
    monkeypatch.setattr(matlab_fig_export, "MATLAB_ENGINE_AVAILABLE", False)
    return build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=_unsaved_config(),
        settings_path=tmp_path / "prefs.ini",
        suppress_unsaved_prompts=suppress_flag,
    )


@pytest.fixture(scope="module")
def _module_unsaved_window(qapp, tmp_path_factory):
    settings = make_settings(tmp_path_factory.mktemp("unsaved-mod") / "prefs.ini")
    orig_matlab = matlab_fig_export.MATLAB_ENGINE_AVAILABLE
    matlab_fig_export.MATLAB_ENGINE_AVAILABLE = False
    try:
        with module_widget_scope(
            qapp,
            lambda: build_test_mainwindow(
                qapp,
                config=_unsaved_config(),
                settings=settings,
                register_qtbot=False,
                suppress_unsaved_prompts=False,
            ),
        ) as window:
            yield window
    finally:
        matlab_fig_export.MATLAB_ENGINE_AVAILABLE = orig_matlab


@pytest.fixture
def shared_window(_module_unsaved_window: MainWindow, monkeypatch):
    monkeypatch.setattr(matlab_fig_export, "MATLAB_ENGINE_AVAILABLE", False)
    reset_mainwindow_for_reuse(_module_unsaved_window)
    try:
        yield _module_unsaved_window
    finally:
        reset_mainwindow_for_reuse(_module_unsaved_window)


def _sample_scan(
    wavelengths: list[float] | None = None,
    detectors: tuple[Detector, ...] = (Detector.DE_1,),
) -> ScanMeasurement:
    wl = np.array([1540.0, 1545.0, 1550.0] if wavelengths is None else wavelengths, dtype=np.float64)
    data = (
        np.array([[-10.0, -9.0, -8.0]], dtype=np.float64)
        if wavelengths is None and detectors == (Detector.DE_1,)
        else np.zeros((len(detectors), wl.size), dtype=np.float64)
    )
    return make_scan_measurement(
        wl,
        data,
        detectors,
        start_wavelength_nm=1540.0,
        end_wavelength_nm=1550.0,
        resolution_pm=10,
        speed_nm_s="10",
        entered_laser_power="1.0",
        entered_laser_power_unit="mW",
        laser_power_mw=1.0,
        laser_input=LaserInput.LI_1,
        final_pout=-5.0,
        backend="simulation",
    )


def _sample_imported(path: Path):
    return make_imported_scan(
        path,
        wavelengths=[1540.0, 1545.0, 1550.0],
        detectors=(Detector.DE_1,),
        values=[[-10.0, -9.0, -8.0]],
        resolution_pm=10,
        speed_nm_s=10.0,
        laser_power=1.0,
        laser_power_unit="mW",
        laser_input=LaserInput.LI_1,
        comment="imported",
        backend="simulation",
        final_pout=-5.0,
    )


def _sample_recording(sample_count: int = 2):
    return make_pm_recording(
        settings=make_pm_acquisition_settings((Detector.DE_1,), requested_poll_interval_ms=200),
        elapsed_s=np.arange(sample_count, dtype=np.float64) * 0.2,
        pout_data=np.zeros(sample_count, dtype=np.float64),
        detector_data=np.full((1, sample_count), -12.0, dtype=np.float64),
        duration_s=1.0,
        backend="simulation",
    )


def test_plot_widget_clear_plot_confirms_unsaved_and_requires_exportable_measurement(
    monkeypatch, tmp_path, shared_window
):
    widget = shared_window.plot_widget
    measurement = _sample_scan()
    widget.set_measurement(measurement)
    widget.freeze_current_trace()

    boxes = stub_message_boxes(
        monkeypatch, question_result=[QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    )

    with suppress_unsaved_prompts(False):
        widget.clear_btn.click()
        assert [title for _p, title, _m in boxes.questions] == ["Clear Unsaved Scan?"]
        assert widget.current_measurement is measurement and widget.reference_measurement is measurement

        widget.clear_btn.click()
        assert len(boxes.questions) == 2 and widget.current_measurement is None and widget.reference_measurement is None

        saved = _sample_scan()
        widget.set_measurement(saved)
        widget.export_coordinator.mark_measurement_saved(saved)
        assert not widget.has_unsaved_acquisition() and widget.clear_plot() is True
        assert widget.current_measurement is None and len(boxes.questions) == 2

        widget.set_imported_scan(_sample_imported(tmp_path / "saved.csv"))
        assert not widget.has_unsaved_acquisition() and widget.clear_plot() is True
        assert widget.current_measurement is None and len(boxes.questions) == 2

    widget.set_measurement(_sample_scan())
    assert widget.clear_plot() is True and widget.current_measurement is None and len(boxes.questions) == 2

    # W2-12: non-exportable scans (empty wavelengths, no detectors, DE_5) must not report unsaved.
    for wl, dets, exportable in (
        ([], (Detector.DE_1,), False),
        ([1540.0, 1550.0], (), False),
        ([1540.0, 1550.0], (Detector.DE_5,), False),
        ([1540.0, 1550.0], (Detector.DE_1,), True),
    ):
        widget.set_measurement(_sample_scan(wl, dets))
        assert widget.has_unsaved_acquisition() is exportable
        assert widget.save_btn.isEnabled() is exportable


def test_new_scan_start_confirms_unsaved_overwrite_and_checks_post_modal_toctou(qtbot, monkeypatch, shared_window):
    window = shared_window
    window.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400(scan_duration=0))
    panel = window.control_panel
    for attr, val in (("initial_wl", "1550.0"), ("final_wl", "1550.01"), ("resolution", "5")):
        getattr(panel, attr).setText(val)
    window.plot_widget.set_measurement(_sample_scan())
    assert window.has_unsaved_acquisition() is True

    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    boxes = stub_message_boxes(monkeypatch, question_result=lambda *_a: answers.pop(0))

    with suppress_unsaved_prompts(False):
        panel.start_scan()
        assert [title for _p, title, _m in boxes.questions] == ["Replace Unsaved Scan?"]
        assert (
            not panel.scanning
            and panel.scan_thread is None
            and window.ct400_connection_snapshot().operation_state_name == "IDLE"
        )

        # Post-modal TOCTOU: shutdown during modal prevents scan start even when accepted.
        toctou_boxes = stub_message_boxes(
            monkeypatch,
            question_result=lambda *_a: (panel.prepare_shutdown(), QMessageBox.StandardButton.Yes)[1],
        )
        panel.start_scan()
        assert len(toctou_boxes.questions) == 1 and not panel.scanning and panel.scan_thread is None

        panel._shutdown_requested = False
        accept_boxes = stub_message_boxes(monkeypatch, question_result=lambda *_a: answers.pop(0))
        panel.start_scan()
        assert len(accept_boxes.questions) == 1
        qtbot.waitUntil(lambda: not panel.scanning and panel.scan_thread is None, timeout=4000)


def test_new_power_monitor_recording_confirms_unsaved_overwrite_and_clears_last_recording_on_discard(
    monkeypatch, shared_window
):
    window = shared_window
    window.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400(scan_duration=0))
    monitor = window.histogram_control
    monitor.monitoring = True
    monitor.recording.update_button(monitoring=True, stop_pending=False)
    monitor.wavelength_input.setText("1550")
    monitor.laser_power.setText("1.0")
    monitor.detector_cbs[0].setChecked(True)

    first = _sample_recording(sample_count=2)
    monitor.last_recording = first
    window.scan_io_controller.handle_power_monitor_recording_started(first.settings)
    window.scan_io_controller.handle_power_monitor_recording_completed(first)
    trace = window.power_monitor_trace_widget
    assert trace is not None and trace.has_unsaved_acquisition() and window.has_unsaved_acquisition()

    boxes = stub_message_boxes(
        monkeypatch, question_result=[QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    )

    with suppress_unsaved_prompts(False):
        monitor.record_btn.click()
        assert [title for _p, title, _m in boxes.questions] == [
            "Replace Unsaved Recording?"
        ] and not monitor.recording.session.active
        assert monitor.last_recording is first and trace.current_recording is first

        monitor.record_btn.click()
        assert len(boxes.questions) == 2 and monitor.recording.session.active
        assert monitor.last_recording is None and trace.current_recording is None

    monitor.clear_recording_state()
    monitor.last_recording = first
    window.scan_io_controller.handle_power_monitor_recording_completed(first)
    window.scan_io_controller.handle_power_monitor_recording_discarded()
    assert monitor.last_recording is None and trace.current_recording is None and not window.has_unsaved_acquisition()

    second = _sample_recording(sample_count=2)
    monitor.last_recording = second
    window.scan_io_controller.handle_power_monitor_recording_completed(second)
    trace._mark_recording_saved(second)
    assert not trace.has_unsaved_acquisition()
    with suppress_unsaved_prompts(False):
        monitor.record_btn.click()
        assert monitor.recording.session.active and len(boxes.questions) == 2

    monitor.clear_recording_state()
    monitor.monitoring = False


def test_mainwindow_close_prompts_before_shutdown_latch_and_never_reprompts_during_deferred_close(
    qtbot, monkeypatch, tmp_path
):
    """IOP-012 / ARCH-004 + PR-05: prompt strictly BEFORE shutdown_requested and Qt in_close deferral."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    window.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400(scan_duration=0))
    window.plot_widget.set_measurement(_sample_scan())
    rec = _sample_recording(sample_count=2)
    window.scan_io_controller.handle_power_monitor_recording_started(rec.settings)
    window.scan_io_controller.handle_power_monitor_recording_completed(rec)
    assert window.power_monitor_trace_widget is not None
    # Hiding trace widget must NOT hide unsaved recording from close protection.
    window.power_monitor_trace_widget.close_trace_button.click()
    assert window.power_monitor_trace_widget.isHidden()

    pm = window.pm5020_panel
    pm.action_coordinator.on_monitoring_started(0, 1)
    pm.handle_reading(PowerReading.now(PowerChannel.CH1, 1e-3), 0.1)
    pm.handle_activity_state("Connected / idle")

    assert window.unsaved_acquisition_descriptions() == [
        "Wavelength Scan measurement",
        "CT400 Power Monitor recording",
        "PM5020 channel traces",
    ]

    observed: list[tuple[str, str, bool, bool]] = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    stub_message_boxes(
        monkeypatch,
        question_result=lambda _p, title, msg, *_a: (
            observed.append((title, msg, window.is_shutdown_requested(), window.shutdown_coordinator.in_close_event))
            or answers.pop(0)
        ),
    )

    with suppress_unsaved_prompts(False):
        assert window.close() is False
        assert len(observed) == 1
        title, message, sd_during, in_close_during = observed[0]
        assert title == "Close With Unsaved Measurements?"
        assert all(
            lbl in message
            for lbl in ("Wavelength Scan measurement", "CT400 Power Monitor recording", "PM5020 channel traces")
        )
        assert not sd_during and not in_close_during
        assert (
            not window.is_shutdown_requested()
            and not window.is_shutdown_complete()
            and not window.shutdown_coordinator.unsaved_close_confirmed
        )
        assert window.has_unsaved_acquisition()

        window.piezo_alignment_controller.piezo_operations_in_flight.add("left")
        assert window.close() is False
        assert len(observed) == 2 and not observed[1][2] and not observed[1][3]
        assert window.is_shutdown_requested() and window.shutdown_coordinator.is_pending(
            PendingCloseFlag.PIEZO_OPERATION
        )

        window.piezo_alignment_controller.complete_piezo_operation("left")
        qtbot.waitUntil(lambda: window.is_shutdown_complete(), timeout=5000)
        assert len(observed) == 2


def test_mainwindow_close_modal_suppression_guards_prevent_blocking_in_non_interactive_modes(
    qtbot, monkeypatch, tmp_path, shared_window
):
    boxes = stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.No)

    # 1) Real MainWindow per-window / smoke-mode suppression flag through full shutdown.
    win_smoke = _make_window(qtbot, monkeypatch, tmp_path / "smoke", suppress_flag=True)
    win_smoke.plot_widget.set_measurement(_sample_scan())
    with suppress_unsaved_prompts(False):
        win_smoke.close()
        qtbot.waitUntil(lambda: win_smoke.is_shutdown_complete(), timeout=5000)
    assert boxes.questions == []

    # 2) Env-var and 3) process-wide suppression guards through real closeEvent on shared_window.
    window = shared_window
    window.plot_widget.set_measurement(_sample_scan())
    handled: list[bool] = []
    monkeypatch.setattr(
        window.shutdown_orchestrator, "handle_close_event", lambda ev: (handled.append(True), ev.ignore())
    )

    monkeypatch.setenv(ENV_SUPPRESS_UNSAVED_PROMPTS, "1")
    with suppress_unsaved_prompts(False):
        window.close()
    assert boxes.questions == [] and handled == [True] and window.shutdown_coordinator.unsaved_close_confirmed

    window.shutdown_coordinator.unsaved_close_confirmed = False
    monkeypatch.delenv(ENV_SUPPRESS_UNSAVED_PROMPTS, raising=False)
    with suppress_unsaved_prompts(True):
        window.close()
    assert boxes.questions == [] and handled == [True, True] and window.shutdown_coordinator.unsaved_close_confirmed


def test_mainwindow_ct400_lease_lookup_uses_explicit_resource_not_positional_index(monkeypatch, shared_window):
    """IOP-057 / ARCH-010: CT400 lease checks must filter by DeviceResource.CT400 regardless of snapshot order."""
    window = shared_window
    initial, replacement, third, fourth = (DummyCT400(scan_duration=0) for _ in range(4))
    window.ct400_controller.init_coordinator.on_ct400_initialized(initial)

    # Case 1: PM5020 at index 0 OWNED; CT400 at index 1 FREE.
    monkeypatch.setattr(
        window.device_lease_registry,
        "snapshot",
        lambda: (
            ResourceSnapshot(DeviceResource.PM5020, "pm5020-owner-worker", 1, LeaseState.RESERVED, False, None),
            ResourceSnapshot(DeviceResource.CT400, None, None, None, False, None),
        ),
    )
    assert window.is_ct400_available_for_new_operation() is True
    window.ct400_controller.init_tracker.pending_device_replacement = replacement
    window.ct400_controller.init_coordinator.apply_pending_device_replacement()
    assert (
        window.ct400_device is replacement and window.ct400_controller.init_tracker.pending_device_replacement is None
    )

    # Case 2: PM5020 at index 0 FREE; CT400 at index 1 OWNED.
    monkeypatch.setattr(
        window.device_lease_registry,
        "snapshot",
        lambda: (
            ResourceSnapshot(DeviceResource.PM5020, None, None, None, False, None),
            ResourceSnapshot(DeviceResource.CT400, "synchronized-acquisition", 2, LeaseState.RESERVED, False, None),
        ),
    )
    assert window.is_ct400_available_for_new_operation() is False
    window.ct400_controller.init_tracker.pending_device_replacement = third
    window.ct400_controller.init_coordinator.apply_pending_device_replacement()
    assert (
        window.ct400_device is replacement and window.ct400_controller.init_tracker.pending_device_replacement is third
    )

    window.ct400_controller.init_coordinator.on_ct400_initialized(fourth)
    assert (
        window.ct400_device is replacement and window.ct400_controller.init_tracker.pending_device_replacement is fourth
    )


def test_active_recording_samples_count_as_unsaved_on_close_without_blocking_cancel(monkeypatch, shared_window):
    window = shared_window
    window.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400(scan_duration=0))
    monitor = window.histogram_control
    monitor.monitoring = True
    monitor.recording.update_button(monitoring=True, stop_pending=False)
    monitor.wavelength_input.setText("1550")
    monitor.laser_power.setText("1.0")
    monitor.detector_cbs[0].setChecked(True)
    monitor.record_btn.click()
    monitor.recording.capture_sample(PowerData(pout=0.0, detectors={Detector.DE_1: -11.0}))
    assert window.has_unsaved_acquisition() is True

    boxes = stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.No)
    with suppress_unsaved_prompts(False):
        assert window.close() is False
        assert [title for _p, title, _m in boxes.questions] == ["Close With Unsaved Measurements?"]
        assert not window.is_shutdown_requested() and monitor.recording.session.active


def test_calibration_campaign_scan_dispatch_skips_unsaved_overwrite_prompt(qtbot, monkeypatch, shared_window):
    window = shared_window
    scan_entered, release_scan = threading.Event(), threading.Event()

    class GatedDummy(DummyCT400):
        def scan_wait_end(self):
            scan_entered.set()
            release_scan.wait(timeout=3.0)
            return super().scan_wait_end()

    window.ct400_controller.init_coordinator.on_ct400_initialized(GatedDummy(scan_duration=0))
    panel = window.control_panel
    for attr, val in (("initial_wl", "1550.0"), ("final_wl", "1550.01"), ("resolution", "5")):
        getattr(panel, attr).setText(val)
    window.plot_widget.set_measurement(_sample_scan())
    assert window.has_unsaved_acquisition() is True

    boxes = stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.No)
    owner = object()
    panel.set_connected_laser_input(LaserInput.LI_1, configured_speed_nm_s=10)
    panel.reserve_calibration(owner)
    run = build_calibration_matrix((CalibrationCase("PR09-CAL-1", 1550.0, 1550.01, 10.0, 5, ("DE_1",), 1),))[0]
    try:
        with suppress_unsaved_prompts(False):
            panel.run_calibration_scan(
                owner, run=run, laser_power_mw=1.0, laser_input=LaserInput.LI_1, configured_speed_nm_s=10.0
            )
            assert scan_entered.wait(timeout=3.0) and boxes.questions == []
    finally:
        release_scan.set()
        qtbot.waitUntil(lambda: not panel.scanning and panel.scan_thread is None, timeout=4000)
        panel.release_calibration(owner)


def test_start_scan_revalidates_parameters_and_input_authorization_after_unsaved_modal(
    qtbot, monkeypatch, shared_window
):
    """W2-06: mutations during the unsaved-scan modal must never emit unauthorized cmd_laser calls or stale metadata."""
    window = shared_window
    cmd_calls, scan_calls = [], []

    class RecordingDummy(DummyCT400):
        def cmd_laser(self, laser_input, enable, wavelength, power):
            cmd_calls.append((laser_input, enable, float(wavelength), float(power)))
            return super().cmd_laser(laser_input, enable, wavelength, power)

        def set_scan(self, power, min_wl, max_wl):
            scan_calls.append((float(power), float(min_wl), float(max_wl)))
            return super().set_scan(power, min_wl, max_wl)

    window.ct400_controller.init_coordinator.on_ct400_initialized(RecordingDummy(scan_duration=0))
    panel = window.control_panel
    for attr, val in (
        ("initial_wl", "1550.0"),
        ("final_wl", "1550.01"),
        ("resolution", "5"),
        ("motor_speed", "10"),
        ("laser_power", "1.0"),
    ):
        getattr(panel, attr).setText(val)
    li1_idx, li2_idx = panel.input_port.findData(LaserInput.LI_1), panel.input_port.findData(LaserInput.LI_2)
    assert li1_idx >= 0 and li2_idx >= 0
    panel.input_port.setCurrentIndex(li1_idx)
    panel.set_connected_laser_input(LaserInput.LI_1, configured_speed_nm_s=10)
    window.plot_widget.set_measurement(_sample_scan())

    with suppress_unsaved_prompts(False):
        # 1) Mutate connected input only -> mismatch aborts with ZERO driver calls.
        def mutate_connected_only(*_a):
            panel.set_connected_laser_input(LaserInput.LI_2, configured_speed_nm_s=10)
            panel.laser_power.setText("2.0")
            return QMessageBox.StandardButton.Yes

        stub_message_boxes(monkeypatch, question_result=mutate_connected_only)
        panel.start_scan()
        assert not panel.scanning and panel.scan_thread is None and cmd_calls == [] and scan_calls == []

        # 2) Mutate BOTH connected & selected input + power + speed -> uses LI_2 @ 2.0 mW & consistent metadata.
        panel.set_connected_laser_input(LaserInput.LI_1, configured_speed_nm_s=10)
        panel.input_port.setCurrentIndex(li1_idx)
        panel.laser_power.setText("1.0")
        panel.motor_speed.setText("10")

        def mutate_both(*_a):
            panel.set_connected_laser_input(LaserInput.LI_2, configured_speed_nm_s=10)
            panel.input_port.setCurrentIndex(li2_idx)
            panel.laser_power.setText("2.0")
            panel.motor_speed.setText("25")
            return QMessageBox.StandardButton.Yes

        boxes_both = stub_message_boxes(monkeypatch, question_result=mutate_both)
        panel.start_scan()
        qtbot.waitUntil(lambda: not panel.scanning and panel.scan_thread is None, timeout=4000)
        assert cmd_calls and all(call[0] is LaserInput.LI_2 for call in cmd_calls)
        assert len(scan_calls) == 1 and scan_calls[0] == pytest.approx((2.0, 1550.0, 1550.01))
        completed = window.plot_widget.current_measurement
        assert isinstance(completed, ScanMeasurement)
        assert completed.settings.laser_input is LaserInput.LI_2
        assert completed.settings.entered_laser_power == "2.0"
        assert completed.settings.laser_power_mw == pytest.approx(2.0)
        assert completed.settings.requested_speed_nm_s == "25"

        # 3) Mutate laser power to invalid during modal -> rejected with zero new calls.
        assert boxes_both.warnings == [] and boxes_both.criticals == []
        prev_cmd, prev_scan = len(cmd_calls), len(scan_calls)
        boxes_invalid = stub_message_boxes(
            monkeypatch,
            question_result=lambda *_a: (panel.laser_power.setText("-5.0"), QMessageBox.StandardButton.Yes)[1],
        )
        panel.start_scan()
        assert not panel.scanning and panel.scan_thread is None
        assert len(cmd_calls) == prev_cmd and len(scan_calls) == prev_scan and boxes_invalid.criticals


def test_apply_imported_scan_routes_through_confirm_discard_unsaved_acquisition(monkeypatch, tmp_path, shared_window):
    """W2-12: MainWindow._apply_imported_scan must respect suppress_unsaved_prompts."""
    boxes = stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.No)

    window = shared_window
    imported = _sample_imported(tmp_path / "imported.csv")

    # 1) Process-wide suppression skips modal and replaces scan.
    window.plot_widget.set_measurement(_sample_scan())
    with suppress_unsaved_prompts(True):
        window.scan_io_controller.apply_imported_scan(imported, add_overlay=False)
    assert boxes.questions == [] and window.plot_widget.current_imported_scan is imported

    # 2) Interactive mode prompts and preserves unsaved scan when declined.
    reset_mainwindow_for_reuse(window)
    unsaved = _sample_scan()
    window.plot_widget.set_measurement(unsaved)
    with suppress_unsaved_prompts(False):
        window.scan_io_controller.apply_imported_scan(imported, add_overlay=False)
    assert [title for _p, title, _m in boxes.questions] == ["Replace Unsaved Scan?"]
    assert window.plot_widget.current_measurement is unsaved and window.plot_widget.current_imported_scan is None

    # 3) Per-window suppression flag (smoke mode) skips modal even when global suppression is False.
    boxes.questions.clear()
    window.set_unsaved_prompts_suppressed(True)
    try:
        assert window.unsaved_prompts_suppressed is True
        with suppress_unsaved_prompts(False):
            assert unsaved_prompts_suppressed(window) is True
            assert unsaved_prompts_suppressed(window.plot_widget) is True
            window.scan_io_controller.apply_imported_scan(imported, add_overlay=False)
        assert boxes.questions == [] and window.plot_widget.current_imported_scan is imported
    finally:
        window.set_unsaved_prompts_suppressed(False)
    assert window.unsaved_prompts_suppressed is False

"""Regression tests for MainWindow hardware-first shutdown, modal suppression, TOCTOU guards, and worker sync.

Auto-assigned to the ``core`` pytest partition: intentionally uses ZERO
``SimulatedCamera`` instances per ``AGENTS.md`` partition hygiene rules.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PySide6.QtCore import QObject, QSettings, Qt, Signal
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QMessageBox

from app_settings import AppSettings
from config_model import AppConfig
from hardware.camera_init_worker import CameraInitWorker
from hardware.ct400 import CT400, CT400Error
from hardware.ct400_init_worker import CT400InitOutcome, CT400InitWorker
from hardware.ct400_types import Detector, Enable, LaserInput, PowerData, ScanWaitResult
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_edfa import DummyEDFA
from hardware.dummy_pm5020 import DummyPM5020
from hardware.piezo_init_worker import PiezoInitWorker
from hardware.pm5020_types import BurstAcquisitionConfig, ChannelConfig, PM5020State, PowerChannel, PowerReading
from logic.device_lease_registry import DeviceLeaseRegistry, DeviceResource, LeaseState
from logic.edfa_monitor import EDFAMonitorWorker
from logic.matlab_engine_manager import MatlabEngineManager, MatlabEngineState
from logic.pm5020_monitor import PM5020MonitorWorker
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingStopReason,
)
from logic.scan_measurement import ScanAcquisitionSettings, ScanMeasurement
from logic.task_runner import TaskRunner
from ui import alignment_panel as alignment_panel_module
from ui import control_panel as control_panel_module
from ui import edfa_panel as edfa_panel_module
from ui import main_window as main_window_module
from ui import plot_widgets as plot_widgets_module
from ui import pm5020_panel as pm5020_panel_module
from ui.control_panel import PowerFetchWorker
from ui.edfa_panel import EDFAReadOnlyPanel
from ui.main_window import CT400OperationState, CT400Status, MainWindow
from ui.pm5020_panel import PM5020Panel


def _make_window(qtbot, monkeypatch, tmp_path: Path, extra_instruments: dict | None = None) -> MainWindow:
    monkeypatch.setattr(main_window_module.MainWindow, "_begin_lazy_init", lambda _self: None)
    monkeypatch.setattr(plot_widgets_module, "MATLAB_ENGINE_AVAILABLE", False)
    instruments: dict[str, object] = {"ct400_backend": "simulation"}
    if extra_instruments:
        instruments.update(extra_instruments)
    config = AppConfig.from_ini_dict({"Instruments": instruments})
    config.scan_defaults.input_port = 1
    config.scan_defaults.min_wavelength_nm = 1530
    config.scan_defaults.max_wavelength_nm = 1565
    config.scan_defaults.speed_nm_s = 10
    settings = AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    window = MainWindow(config, settings=settings)
    qtbot.addWidget(window)
    return window


def _sample_recording() -> PowerMonitorRecording:
    settings = PowerMonitorAcquisitionSettings(
        wavelength_nm=1550.0,
        entered_laser_power="1.0",
        entered_laser_power_unit="mW",
        laser_power_mw=1.0,
        laser_input=LaserInput.LI_1,
        detectors=(Detector.DE_1,),
        requested_poll_interval_ms=100,
    )
    now = datetime.now(UTC)
    return PowerMonitorRecording(
        settings=settings,
        elapsed_s=np.array([0.0, 0.1], dtype=np.float64),
        pout_data=np.array([-10.0, -9.5], dtype=np.float64),
        detector_data=np.array([[-10.0, -9.5]], dtype=np.float64),
        detectors=(Detector.DE_1,),
        started_at_utc=now,
        completed_at_utc=now,
        duration_s=0.1,
        backend="simulation",
        simulated=True,
        stop_reason=PowerMonitorRecordingStopReason.USER_STOPPED,
    )


def _sample_scan_measurement() -> ScanMeasurement:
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
        result_kind=None,
        raw_result_code=0,
        result_message="",
        backend="simulation",
        simulated=True,
        completed_at_utc=datetime.now(UTC),
    )


def test_matlab_shutdown_failure_still_executes_all_hardware_cleanups(qtbot, monkeypatch, tmp_path):
    """IOP-010/QT-007/BLIND-017: MATLAB quit failure must never skip hardware cleanup."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    calls = {"laser_disable": 0, "ct400_close": 0, "piezo_disconnect": 0, "camera_close": 0, "vimba_exit": 0}

    class FailingEngine:
        def quit(self):
            raise RuntimeError("MATLAB native quit failed")

    class ReadyFuture:
        def done(self):
            return True

        def result(self):
            return FailingEngine()

    orig_mgr = window.matlab_engine_manager
    orig_mgr.shutdown()
    orig_mgr.deleteLater()
    mgr = MatlabEngineManager(
        available=True,
        start_engine=lambda background=True: ReadyFuture(),
        poll_interval_ms=10,
        parent=window,
    )
    mgr.state_changed.connect(window._refresh_global_status)
    window.matlab_engine_manager = mgr
    mgr.prewarm()
    qtbot.waitUntil(lambda: mgr.state is MatlabEngineState.READY, timeout=3000)

    device = CT400.__new__(CT400)
    device.handle = 55

    def fake_cmd_laser(*_args, **kwargs):
        if kwargs.get("enable") is Enable.DISABLE or (len(_args) >= 2 and _args[1] is Enable.DISABLE):
            calls["laser_disable"] += 1

    def fake_close():
        calls["ct400_close"] += 1
        device.handle = None

    device.cmd_laser = fake_cmd_laser
    device.close = fake_close
    window._on_ct400_initialized(device)
    window.control_panel.input_port.setCurrentIndex(window.control_panel.input_port.findData(LaserInput.LI_1))
    window._handle_ct400_connection_success("Connected", LaserInput.LI_1)
    window.piezo_left = SimpleNamespace(
        is_connected=lambda: True,
        disconnect=lambda: calls.__setitem__("piezo_disconnect", calls["piezo_disconnect"] + 1),
    )
    window.cameras.append(
        SimpleNamespace(
            camera_name="StubCam",
            close=lambda: calls.__setitem__("camera_close", calls["camera_close"] + 1),
        )
    )
    window.vmb_instance = SimpleNamespace(__exit__=lambda *_a: calls.__setitem__("vimba_exit", calls["vimba_exit"] + 1))

    try:
        assert window.close() is False
        qtbot.waitUntil(lambda: mgr.state is MatlabEngineState.SHUTDOWN_FAILED, timeout=3000)
        qtbot.waitUntil(lambda: window._hardware_cleanup_complete, timeout=3000)

        assert not window._shutdown_complete
        assert calls == {
            "laser_disable": 1,
            "ct400_close": 1,
            "piezo_disconnect": 1,
            "camera_close": 1,
            "vimba_exit": 1,
        }
        # Re-invoking close must remain strictly idempotent.
        assert window.close() is False
        assert calls == {
            "laser_disable": 1,
            "ct400_close": 1,
            "piezo_disconnect": 1,
            "camera_close": 1,
            "vimba_exit": 1,
        }
    finally:
        mgr._failed_disposals.clear()
        mgr._shutdown_complete = True
        if window._plot_widget is not None:
            window._plot_widget._finish_cleanup_if_ready()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)


def test_matlab_prepopulated_failed_disposals_emits_shutdown_failed_once(qtbot):
    """IOP-010: Pre-populated _failed_disposals must still emit shutdown_failed once."""
    manager = MatlabEngineManager(available=True, start_engine=lambda **_kw: None, poll_interval_ms=5)
    manager._failed_disposals.append(SimpleNamespace(error="prior disposal failure"))  # type: ignore[arg-type]
    failures = QSignalSpy(manager.shutdown_failed)
    try:
        manager.shutdown()
        manager.shutdown()
        assert manager.state is MatlabEngineState.SHUTDOWN_FAILED
        assert failures.count() == 1
        assert "prior disposal failure" in failures.at(0)[0]
    finally:
        manager.deleteLater()


def test_shg_timeout_and_pm_cleanup_failure_clear_active_and_allow_recovery(qtbot, monkeypatch, tmp_path):
    """IOP-010/BLIND-005/IOP-038D: SHG timeout & failed cleanup unblock close and retain recoverable lease."""
    window = _make_window(
        qtbot,
        monkeypatch,
        tmp_path,
        extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"},
    )
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    shg = window.shg_tab

    # 1) Pre-quiesce timeout must clear active without deadlocking.
    shg._token = 1
    shg._pm_generation = 0
    shg._pm_quiesced = False
    shg._ct_thread_stopped = True
    shg._on_timeout()
    assert not shg.active
    assert shg._token is None
    assert shg.quarantined_request is None

    # 2) Post-reservation cleanup timeout quarantines BOTH resources, clears active, retains request, and recovers.
    req = window.synchronized_owner_leases.reserve(ct400_generation=2, pm5020_generation=0)
    shg._token = 2
    shg._pm_generation = 0
    shg._request = req
    shg._pm_quiesced = True
    shg._pm_cleanup_requested = True
    shg._ct_thread_stopped = True
    shg._ct_ack = True
    shg._on_timeout()
    assert not shg.active
    assert shg._token is None
    assert shg.quarantined is True
    assert shg.quarantined_request is req
    assert all(item.state is LeaseState.UNCERTAIN for item in window.device_lease_registry.snapshot())

    # Attempting to start while quarantined refuses cleanly and never constructs lazy EDFA tab (IOP-038D).
    shg.start_capture(destination_root=tmp_path / "blocked")
    assert not shg.active
    assert "quarantined" in shg.status_label.text().lower()
    assert window._edfa_panel is None

    # Explicit operator recovery clears quarantine on BOTH resources without restarting the app.
    assert shg.confirm_operator_recovery(operator_confirmed=True) is True
    assert shg.quarantined is False
    assert shg.quarantined_request is None
    assert all(item.state is None and item.owner is None for item in window.device_lease_registry.snapshot())

    # 3) _on_pm_cleaned(ok=False) also retains quarantined_request and leaves active False so close succeeds.
    req2 = window.synchronized_owner_leases.reserve(ct400_generation=3, pm5020_generation=1)
    shg._token = 3
    shg._pm_generation = 1
    shg._request = req2
    shg._pm_quiesced = True
    shg._pm_cleanup_requested = True
    shg._ct_thread_stopped = True
    shg._ct_ack = True
    shg._on_pm_cleaned(3, 1, False, "simulated cleanup fault")
    assert not shg.active
    assert shg._token is None
    assert shg.quarantined_request is req2

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_shutdown_suppresses_alignment_and_piezo_modals(qtbot, monkeypatch, tmp_path):
    """IOP-008/QT-004: Alignment and Piezo modals must be suppressed once shutdown starts."""
    modals: list[tuple[str, str]] = []
    for mod in (alignment_panel_module, main_window_module):
        for method in ("information", "warning", "critical"):
            monkeypatch.setattr(
                mod.QMessageBox,
                method,
                lambda _parent, title, text, *_a, method=method, **_kw: modals.append((method, title)),
            )

    # Path A: Real AlignmentWorker running when MainWindow.close() defers.
    window = _make_window(qtbot, monkeypatch, tmp_path)
    entered = threading.Event()

    class SlowCT400(DummyCT400):
        def get_all_powers(self):
            entered.set()
            time.sleep(0.05)
            return super().get_all_powers()

    window._on_ct400_initialized(SlowCT400())
    stub_piezo = SimpleNamespace(
        VOLTS_PER_NM=0.001,
        port="COM1",
        is_connected=lambda: True,
        disconnect=lambda: None,
        get_voltage=lambda _a: 10.0,
        set_voltage=lambda _a, _v: None,
        move_nm=lambda _a, _d: None,
    )
    window.piezo_left = stub_piezo
    window.piezo_right = stub_piezo
    align = window.alignment_tab
    window._sync_alignment_hardware()

    align.align_button.setChecked(True)
    align.toggle_alignment(True)
    assert entered.wait(timeout=3.0)

    assert window.close() is False
    assert window._pending_ct400_operation_close
    # Also exercise error & mapping callbacks while shutting down.
    align.on_worker_error("late worker error during shutdown")
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)
    assert modals == []

    # Path B: Piezo failure during deferred piezo close suppresses QMessageBox.critical.
    window_b = _make_window(qtbot, monkeypatch, tmp_path / "b")
    window_b._piezo_operations_in_flight.add("left")
    assert window_b.close() is False
    assert window_b._pending_piezo_operation_close
    window_b._on_piezo_connection_failed("left", "simulated piezo failure")
    qtbot.waitUntil(lambda: window_b._shutdown_complete, timeout=3000)
    assert modals == []


def test_scan_stop_failure_in_close_event_suppresses_modal_and_resumes_close(qtbot, monkeypatch, tmp_path):
    """IOP-008/BLIND-018 Mode B: Sync ScanStop failure inside closeEvent must not show modal or lose close."""
    modals: list[str] = []
    monkeypatch.setattr(
        control_panel_module.QMessageBox,
        "critical",
        lambda _parent, title, *_a, **_kw: modals.append(title),
    )
    window = _make_window(qtbot, monkeypatch, tmp_path)
    scan_started = threading.Event()
    release_scan = threading.Event()

    class StopFailCT400(DummyCT400):
        def stop_scan(self):
            raise CT400Error("native ScanStop failed")

        def scan_wait_end(self):
            scan_started.set()
            release_scan.wait(timeout=3.0)
            return ScanWaitResult(0, "")

    window._on_ct400_initialized(StopFailCT400())
    window.control_panel._start_scan()
    assert scan_started.wait(timeout=3.0)

    try:
        # Must return False immediately without synchronous modal dialog.
        assert window.close() is False
        assert modals == []
        assert window._pending_ct400_operation_close
    finally:
        release_scan.set()

    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)
    assert modals == []


def test_schedule_deferred_close_survives_synchronous_resume_inside_close_event(qtbot, monkeypatch, tmp_path):
    """BLIND-018 Mode B: Resuming close synchronously inside closeEvent must not be dropped by Qt in_close."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    window._piezo_operations_in_flight.add("left")

    orig_defer = window._defer_close_for_active_work

    def defer_then_sync_finish(event):
        deferred = orig_defer(event)
        if deferred and "left" in window._piezo_operations_in_flight:
            # Complete synchronously while closeEvent() is still on the C++ call stack.
            window._complete_piezo_operation("left")
        return deferred

    monkeypatch.setattr(window, "_defer_close_for_active_work", defer_then_sync_finish)
    window.show()
    assert window.close() is False
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)


def test_monitor_laser_disable_failure_suppresses_modal_during_shutdown_while_quarantining(
    qtbot, monkeypatch, tmp_path
):
    """IOP-008 + PR-03 parity: Failed monitor laser disable during shutdown suppresses modal but still quarantines."""
    monitor_modals: list[str] = []
    monkeypatch.setattr(
        control_panel_module.QMessageBox,
        "warning",
        lambda _parent, title, *_a, **_kw: monitor_modals.append(title),
    )
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "warning",
        lambda *_a, **_kw: QMessageBox.StandardButton.Ok,
    )
    window = _make_window(qtbot, monkeypatch, tmp_path)
    device = CT400.__new__(CT400)
    device.handle = 42
    device.set_detector_array = lambda *_a, **_kw: None
    device.get_all_powers = lambda: PowerData(0.0, {})
    device.close = lambda: setattr(device, "handle", None)

    def cmd_laser(_port, enable, *_a, **_kw):
        if enable is Enable.DISABLE:
            raise CT400Error("simulated disable timeout")

    device.cmd_laser = cmd_laser
    window._on_ct400_initialized(device)
    window.histogram_control.input_port.setCurrentIndex(window.histogram_control.input_port.findData(LaserInput.LI_1))
    window._handle_ct400_connection_success("Connected", LaserInput.LI_1)
    window.histogram_control._start_monitoring()
    window.histogram_control.timer.stop()
    assert window._ct400_operation_state is CT400OperationState.MONITORING

    assert window.close() is False
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)

    assert monitor_modals == []
    assert window._ct400_scan_state_uncertain is True
    ct_snap = next(item for item in window.device_lease_registry.snapshot() if item.resource is DeviceResource.CT400)
    assert ct_snap.state is LeaseState.UNCERTAIN


def test_scanning_close_race_defers_until_scan_thread_finished_completes(qtbot, qapp, monkeypatch, tmp_path):
    """IOP-035/QT-005/BLIND-016: Close while scan_thread already exited but _scan_thread_finished queued must defer."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    events: list[tuple[str, str, bool]] = []
    device = DummyCT400(scan_duration=0)
    device.scan_wait_end = lambda: ScanWaitResult(0, "")
    orig_close = device.close

    def spy_close():
        events.append(("ct400.close", window._ct400_operation_state.name, window.control_panel.scanning))
        return orig_close()

    device.close = spy_close
    window._on_ct400_initialized(device)
    window.is_ct400_connected_state = True
    # Pre-retire histogram_control so only _defer_close_for_active_work guards ct400.close().
    window.histogram_control.cleanup_worker_thread()
    qtbot.waitUntil(lambda: window.histogram_control.shutdown_finished, timeout=3000)

    cp = window.control_panel
    cp._start_scan()
    scan_thread = cp.scan_thread
    scan_worker = cp.scan_worker
    assert scan_thread is not None and scan_worker is not None
    worker_done = threading.Event()
    scan_worker.finished.connect(worker_done.set, Qt.ConnectionType.DirectConnection)
    assert worker_done.wait(timeout=3.0)
    # DirectConnection on scan_worker.finished -> scan_thread.quit lets scan_thread stop without GUI processEvents!
    deadline = time.monotonic() + 3.0
    while scan_thread.isRunning() and time.monotonic() < deadline:
        time.sleep(0.002)
    assert not scan_thread.isRunning()
    assert cp.scanning is True
    assert window._ct400_operation_state is CT400OperationState.SCANNING

    # Call close BEFORE queued _scan_thread_finished() runs.
    assert window.close() is False
    assert not window._shutdown_complete
    assert events == []

    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)
    assert events == [("ct400.close", "IDLE", False)]


def test_post_modal_toctou_guards_across_edfa_exporters_and_ct400_connect(qtbot, monkeypatch, tmp_path):
    """IOP-009/QT-006/BLIND-019/NEW-004: Closing during modals must block post-modal dispatch everywhere."""
    # A1: MainWindow.close() while physical EDFA confirmation modal is open (unstarted thread).
    window = _make_window(
        qtbot,
        monkeypatch,
        tmp_path / "a1",
        extra_instruments={"edfa_backend": "physical", "edfa_gpib_resource_name": "GPIB0::16::INSTR"},
    )
    connect_calls: list[str] = []
    worker = EDFAMonitorWorker(physical_factory=lambda res, *_a: (connect_calls.append(res), DummyEDFA())[1])
    edfa = EDFAReadOnlyPanel(
        parent=window,
        backend_mode="physical",
        resource_name="GPIB0::16::INSTR",
        worker=worker,
    )
    window._edfa_panel = edfa

    def close_during_edfa_modal(*_a, **_kw):
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(edfa_panel_module.QMessageBox, "question", close_during_edfa_modal)
    edfa.request_connect()
    assert edfa._shutdown_requested is True
    assert not edfa.task.worker_thread.isRunning()
    assert connect_calls == []

    # A2: Standalone EDFAReadOnlyPanel.close() during connect & configuration modals.
    standalone_calls: list[str] = []
    standalone_worker = EDFAMonitorWorker(
        physical_factory=lambda res, *_a: (standalone_calls.append(res), DummyEDFA())[1]
    )
    edfa_standalone = EDFAReadOnlyPanel(
        backend_mode="physical",
        resource_name="GPIB0::16::INSTR",
        worker=standalone_worker,
    )
    qtbot.addWidget(edfa_standalone)
    monkeypatch.setattr(
        edfa_panel_module.QMessageBox,
        "question",
        lambda *_a, **_kw: (edfa_standalone.close(), QMessageBox.StandardButton.Yes)[1],
    )
    edfa_standalone.request_connect()
    assert edfa_standalone._shutdown_requested is True
    assert not edfa_standalone.task.worker_thread.isRunning()
    assert standalone_calls == []

    # B1: PowerMonitorTraceWidget.save_recording() post-modal guard (without clobbering shutdown flag!).
    window_b = _make_window(qtbot, monkeypatch, tmp_path / "b1")
    rec = _sample_recording()
    window_b._handle_power_monitor_recording_started(rec.settings)
    window_b._handle_power_monitor_recording_completed(rec)
    trace = window_b.power_monitor_trace_widget
    assert trace is not None
    pm_exports: list[object] = []
    monkeypatch.setattr(trace._power_monitor_export_lifecycle, "start", lambda w, **_kw: pm_exports.append(w))

    class CloseDuringPMExportDialog:
        class DialogCode:
            Accepted = 1

        def __init__(self, *_a, **_kw):
            self.export_request = SimpleNamespace(
                directory=tmp_path / "b1", base_name="after_close", csv=True, mat=False, comment=""
            )

        def exec(self):
            window_b.close()
            qtbot.waitUntil(lambda: window_b._shutdown_complete, timeout=3000)
            return self.DialogCode.Accepted

    monkeypatch.setattr(plot_widgets_module, "PowerMonitorExportDialog", CloseDuringPMExportDialog)
    trace.save_recording()
    assert trace._closing_for_power_monitor_export is True
    assert pm_exports == []

    # B2: PlotWidget.save_scan_data() post-modal guard.
    window_b2 = _make_window(qtbot, monkeypatch, tmp_path / "b2")
    plot = window_b2.plot_widget
    plot.set_measurement(_sample_scan_measurement())
    scan_exports: list[object] = []
    monkeypatch.setattr(plot._scan_export_lifecycle, "start", lambda w, **_kw: scan_exports.append(w))

    class CloseDuringScanExportDialog:
        class DialogCode:
            Accepted = 1

        def __init__(self, *_a, **_kw):
            self.export_request = SimpleNamespace(
                directory=tmp_path / "b2",
                base_name="scan_after_close",
                csv=True,
                mat=False,
                fig=False,
                fig_preference=False,
                comment="",
            )

        def exec(self):
            window_b2.close()
            qtbot.waitUntil(lambda: window_b2._shutdown_complete, timeout=3000)
            return self.DialogCode.Accepted

    monkeypatch.setattr(plot_widgets_module, "ScanExportDialog", CloseDuringScanExportDialog)
    plot.save_scan_data()
    assert scan_exports == []

    # B3: PM5020Panel._save_traces() post-modal guard.
    pm_panel = PM5020Panel(backend_mode="simulation")
    qtbot.addWidget(pm_panel)
    now = datetime.now(UTC)
    pm_panel._trace_samples = [(PowerReading(PowerChannel.CH1, 1e-3, now), 0.0)]
    pm_panel._trace_configs = ((PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0)),)
    pm_panel._trace_started_at_utc = now
    pm_panel._trace_completed_at_utc = now
    pm5020_exports: list[object] = []
    monkeypatch.setattr(pm_panel._trace_export_lifecycle, "start", lambda w, **_kw: pm5020_exports.append(w))

    class CloseDuringPM5020ExportDialog:
        class DialogCode:
            Accepted = 1

        def __init__(self, *_a, **_kw):
            self.export_request = SimpleNamespace(
                directory=tmp_path / "b3", base_name="pm_after_close", csv=True, mat=False, comment=""
            )

        def exec(self):
            pm_panel.close()
            return self.DialogCode.Accepted

    monkeypatch.setattr(pm5020_panel_module, "PowerMonitorExportDialog", CloseDuringPM5020ExportDialog)
    pm_panel._save_traces()
    assert pm_panel._shutdown_requested is True
    assert pm5020_exports == []

    # C (NEW-004): MainWindow._handle_ct400_connect_action_triggered post-modal shutdown guard.
    window_c = _make_window(qtbot, monkeypatch, tmp_path / "c")
    device_c = CT400.__new__(CT400)
    device_c.handle = 101
    device_c.cmd_laser = lambda *_a, **_kw: None
    device_c.close = lambda: setattr(device_c, "handle", None)
    replacement_c = CT400.__new__(CT400)
    replacement_c.handle = 202
    replacement_c.close = lambda: setattr(replacement_c, "handle", None)
    window_c._on_ct400_initialized(device_c)
    lease_c = window_c.device_lease_registry.acquire("ct400-scan", (DeviceResource.CT400,))
    window_c.device_lease_registry.mark_uncertain(lease_c, "uncertain before shutdown")
    window_c._ct400_operation_lease = lease_c
    window_c._ct400_scan_state_uncertain = True
    window_c._ct400_recovery_disconnect_completed = True
    window_c._ct400_cleanup_laser_input = LaserInput.LI_1
    window_c._pending_ct400_device_replacement = replacement_c
    window_c._update_ct400_visuals(CT400Status.RECOVERY_CONFIRMATION_REQUIRED)

    def close_during_safe_state_modal(*_a, **_kw):
        window_c.close()
        qtbot.waitUntil(lambda: window_c._shutdown_complete, timeout=3000)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(main_window_module.QMessageBox, "question", close_during_safe_state_modal)
    window_c._handle_ct400_connect_action_triggered(True)
    # Quarantine must NOT have been released and replacement device must NOT have been adopted.
    assert window_c._ct400_scan_state_uncertain is True
    assert window_c.ct400_device is device_c
    ct_snap = next(item for item in window_c.device_lease_registry.snapshot() if item.resource is DeviceResource.CT400)
    assert ct_snap.state is LeaseState.UNCERTAIN

    # D: Unvisited lazy menu actions during deferred shutdown must stay disabled and never raise AssertionError.
    window_d = _make_window(qtbot, monkeypatch, tmp_path / "d")
    window_d._piezo_operations_in_flight.add("left")
    assert window_d.close() is False
    assert not window_d.pm5020_connect_action.isEnabled()
    assert not window_d.edfa_connect_action.isEnabled()
    window_d._handle_pm5020_connect_action_triggered()
    window_d._handle_edfa_connect_action_triggered()
    window_d._show_ct400_calibration()
    assert window_d._pm5020_panel is None
    assert window_d._edfa_panel is None
    assert window_d._control_panel is None
    window_d._piezo_operations_in_flight.clear()
    window_d.close()
    qtbot.waitUntil(lambda: window_d._shutdown_complete, timeout=3000)


def test_scan_import_shutdown_in_progress_honors_all_pending_flags(qtbot, monkeypatch, tmp_path):
    """IOP-013: Every MainWindow shutdown / pending-close flag must block scan imports."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    assert window._scan_import_shutdown_in_progress() is False
    for flag in (
        "_shutdown_requested",
        "_shutdown_complete",
        "_hardware_cleanup_complete",
        "_pending_scan_close",
        "_pending_scan_import_close",
        "_pending_scan_export_close",
        "_pending_power_monitor_export_close",
        "_pending_init_close",
        "_pending_camera_lifecycle_close",
        "_pending_camera_discovery_close",
        "_pending_ct400_operation_close",
        "_pending_piezo_operation_close",
        "_pending_pm5020_close",
        "_pending_edfa_close",
        "_camera_cleanup_requested",
        "_camera_cleanup_complete",
    ):
        setattr(window, flag, True)
        try:
            assert window._scan_import_shutdown_in_progress() is True, f"Flag {flag} was ignored"
        finally:
            setattr(window, flag, False)


def test_late_init_callbacks_and_worker_stop_during_shutdown(qtbot, monkeypatch, tmp_path):
    """IOP-073/QT-011/NEW-007: Init workers receive cancel/stop and late callbacks ignore results during shutdown."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    calls: list[str] = []

    ct_worker = CT400InitWorker(window.config)
    monkeypatch.setattr(ct_worker, "stop", lambda: calls.append("ct400.stop"))
    pz_worker = PiezoInitWorker(window.config.instruments)
    monkeypatch.setattr(pz_worker, "stop", lambda: calls.append("piezo.stop"))
    cam_worker = CameraInitWorker("cam-1", SimpleNamespace(name="Cam1"))  # type: ignore[arg-type]
    monkeypatch.setattr(cam_worker, "cancel", lambda: calls.append("camera.cancel"))

    tasks = [TaskRunner(ct_worker), TaskRunner(pz_worker), TaskRunner(cam_worker)]
    for task in tasks:
        window._track_init_task(task)

    assert window.close() is False
    assert set(calls) == {"ct400.stop", "piezo.stop", "camera.cancel"}

    # Even with _pending_init_close False, _shutdown_requested True must block late CT400 & piezo callbacks (NEW-007).
    window._pending_init_close = False
    window._active_ct400_init_attempt_id = 7
    late_ct = CT400.__new__(CT400)
    late_ct.handle = 77
    closed_late_ct = []
    late_ct.close = lambda: (closed_late_ct.append(True), setattr(late_ct, "handle", None))
    window._on_ct400_init_task_finished(7, tasks[0], CT400InitOutcome(late_ct, "DISCONNECTED", "late"))
    assert window.ct400_device is None
    assert closed_late_ct == [True]

    disconnected_late_piezo = []
    late_piezo = SimpleNamespace(
        is_connected=lambda: True,
        disconnect=lambda: disconnected_late_piezo.append("left"),
    )
    window._on_piezos_initialized(late_piezo, None)  # type: ignore[arg-type]
    assert window.piezo_left is None
    assert disconnected_late_piezo == ["left"]

    prev_msg = window.statusBar().currentMessage()
    window._on_piezo_init_failed("late piezo failure")
    assert window.statusBar().currentMessage() == prev_msg

    # Release synthetic init tasks so teardown closes cleanly.
    for task in list(window._init_tasks):
        task.worker_thread.finished.emit()
        task.deleteLater()
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)


def test_pm5020_worker_shutdown_quarantines_sync_lease_on_close_error(qtbot):
    """IOP-038B/QT-013B: backend.close() failure during PM5020MonitorWorker.shutdown must quarantine _sync_lease."""
    registry = DeviceLeaseRegistry()
    lease = registry.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))

    class FailingCloseDummyPM(DummyPM5020):
        def close(self):
            raise RuntimeError("close failed during sync shutdown")

    worker = PM5020MonitorWorker(simulator_factory=FailingCloseDummyPM, lease_registry=registry)
    worker.allow_simulated_sync()
    worker.initialize()
    worker._sync_token = 1
    worker._sync_generation = 0
    worker.arm_synchronized(1, 0, lease, BurstAcquisitionConfig())

    worker.shutdown()

    snapshots = {item.resource: item for item in registry.snapshot()}
    assert snapshots[DeviceResource.PM5020].state is LeaseState.UNCERTAIN
    assert snapshots[DeviceResource.CT400].state is LeaseState.UNCERTAIN


def test_power_fetch_worker_ct400_swap_is_thread_safe():
    """NEW-006: Concurrent PowerFetchWorker.set_instrument() and fetch_power() must not race on None."""
    worker = PowerFetchWorker(DummyCT400())
    errors: list[str] = []
    worker.error_occurred.connect(errors.append)
    stop = threading.Event()
    fake = DummyCT400()

    def swap_loop():
        toggle = False
        while not stop.is_set():
            worker.set_instrument(fake if toggle else None)
            toggle = not toggle

    def fetch_loop():
        for _ in range(400):
            worker.fetch_power()

    swapper = threading.Thread(target=swap_loop)
    fetcher = threading.Thread(target=fetch_loop)
    swapper.start()
    fetcher.start()
    fetcher.join(timeout=5.0)
    stop.set()
    swapper.join(timeout=5.0)

    assert not fetcher.is_alive()
    assert not swapper.is_alive()
    assert not any("AttributeError" in msg or "NoneType" in msg for msg in errors)


def test_mainwindow_close_awaits_alignment_panel_async_retirement(qtbot, monkeypatch, tmp_path):
    """F-01: MainWindow must await AlignmentPanel.shutdown_complete before hardware cleanup."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    events: list[str] = []

    class StubAlignmentPanel(QObject):
        shutdown_complete = Signal()

        def __init__(self) -> None:
            super().__init__(window)
            self.shutdown_finished = False
            self._active_mode = None
            self._ct400_operation_state = "IDLE"
            self.cleanup_calls = 0

        def prepare_shutdown(self) -> None:
            events.append("alignment.prepare_shutdown")

        def cleanup(self) -> bool:
            self.cleanup_calls += 1
            events.append("alignment.cleanup")
            return False

        def clear_hardware(self) -> None:
            return None

        def set_start_authorizer(self, _authorizer) -> None:
            return None

        def _update_control_availability(self) -> None:
            return None

        def set_ct400_operation_state(self, state: str) -> None:
            self._ct400_operation_state = state

    stub_alignment = StubAlignmentPanel()
    window._alignment_tab = stub_alignment  # type: ignore[assignment]
    window._lazy_tab_placeholders.pop(2, None)

    device = CT400.__new__(CT400)
    device.handle = 61
    device.cmd_laser = lambda *_a, **_kw: None
    device.close = lambda: (events.append("ct400.close"), setattr(device, "handle", None))
    window._on_ct400_initialized(device)
    window.piezo_left = SimpleNamespace(
        is_connected=lambda: True,
        disconnect=lambda: events.append("piezo.disconnect"),
    )
    window.shutdown_complete.connect(lambda: events.append("window.shutdown_complete"))

    try:
        assert window.close() is False
        qtbot.waitUntil(lambda: window.histogram_control.shutdown_finished, timeout=3000)
        # Re-entering close while alignment retirement is still pending must not double-connect or run hardware cleanup.
        assert window.close() is False
        assert window._alignment_shutdown_signal_connected is True
        assert stub_alignment.cleanup_calls == 1
        assert "Waiting for alignment worker retirement" in window.statusBar().currentMessage()
        assert not window._hardware_cleanup_complete
        assert not window._shutdown_complete
        assert "piezo.disconnect" not in events
        assert "ct400.close" not in events
        assert "window.shutdown_complete" not in events

        stub_alignment.shutdown_finished = True
        stub_alignment.shutdown_complete.emit()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)

        assert events.index("alignment.cleanup") < events.index("piezo.disconnect")
        assert events.index("piezo.disconnect") < events.index("ct400.close")
        assert events.index("ct400.close") < events.index("window.shutdown_complete")
    finally:
        stub_alignment.shutdown_finished = True
        if not window._shutdown_complete:
            stub_alignment.shutdown_complete.emit()
            window.close()
            qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)


def test_shg_organic_pm_cleanup_failure_and_operator_recovery_restores_pm_and_shg(qtbot, monkeypatch, tmp_path):
    """F-02: Organic PM close failure in SHG cleanup recovers cleanly via operator confirmation."""
    window = _make_window(
        qtbot,
        monkeypatch,
        tmp_path,
        extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"},
    )
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    shg = window.shg_tab
    pm = window.pm5020_panel
    discard_calls: list[bool] = []
    factory_calls = 0

    class FailingCloseDummyPM(DummyPM5020):
        def close(self) -> None:
            raise RuntimeError("simulated PM cleanup close failure")

        def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None:
            discard_calls.append(operator_confirmed)
            if operator_confirmed:
                super().close()

    def simulator_factory() -> DummyPM5020:
        nonlocal factory_calls
        factory_calls += 1
        if factory_calls == 1:
            return FailingCloseDummyPM()
        return DummyPM5020()

    pm.worker._simulator_factory = simulator_factory
    finished_spy = QSignalSpy(shg.finished)

    try:
        shg.start_capture(destination_root=tmp_path / "run1")
        qtbot.waitUntil(lambda: finished_spy.count() == 1, timeout=5000)

        assert finished_spy.at(0)[0] is False
        assert not shg.active
        assert shg.quarantined is True
        assert pm.is_quarantined is True
        assert pm.worker._sync_token is not None
        assert pm.worker._sync_lease is not None
        assert pm.worker._backend is not None
        assert not window.pm5020_connect_action.isEnabled()
        assert "error" in window.pm5020_status_label.text().lower()

        assert shg.confirm_operator_recovery(operator_confirmed=True) is True
        qtbot.waitUntil(
            lambda: pm.worker._sync_token is None and pm.worker._sync_lease is None and pm.worker._backend is None,
            timeout=3000,
        )

        assert discard_calls == [True]
        assert not shg.quarantined
        assert not pm.is_quarantined
        assert window.pm5020_connect_action.isEnabled() is True
        assert window.pm5020_connect_action.text() == "Connect PM5020"
        assert "Sim (Off)" in window.pm5020_status_label.text()
        assert pm._activity == "Disconnected"
        assert pm.error_label.text() == ""
        assert pm.error_label.isHidden()

        # Ordinary PM5020 connect succeeds after recovery.
        pm.request_connect()
        qtbot.waitUntil(lambda: pm._backend_state is PM5020State.IDLE, timeout=3000)
        assert window.pm5020_connect_action.text() == "Disconnect PM5020"

        # A second organic SHG capture also succeeds end-to-end and writes an archive.
        shg.start_capture(destination_root=tmp_path / "run2")
        qtbot.waitUntil(lambda: finished_spy.count() == 2, timeout=5000)
        assert finished_spy.at(1)[0] is True
        assert any((tmp_path / "run2").rglob("*"))
    finally:
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_shg_organic_post_quiesce_arm_timeout_and_operator_recovery_refreshes_pm_ui(qtbot, monkeypatch, tmp_path):
    """F-02: Organic post-quiesce arm timeout -> operator recovery refreshes PM menu, status, activity, and error."""
    window = _make_window(
        qtbot,
        monkeypatch,
        tmp_path,
        extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"},
    )
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    shg = window.shg_tab
    pm = window.pm5020_panel
    # Disconnect arm delivery so quiesce succeeds organically, lease reserves, and arm times out.
    pm.sync_arm_requested.disconnect(pm.worker.arm_synchronized)

    try:
        shg.start_capture(destination_root=tmp_path / "arm_timeout")
        qtbot.waitUntil(lambda: shg._pm_quiesced and shg._request is not None, timeout=3000)

        shg._on_timeout()
        qtbot.waitUntil(lambda: not shg.active and pm.worker._sync_token is None, timeout=3000)

        assert shg.quarantined is True
        assert pm.is_quarantined is True
        assert not window.pm5020_connect_action.isEnabled()
        assert "Error" in window.pm5020_status_label.text()
        assert pm._activity == "Recovery required"
        assert bool(pm.error_label.text())
        assert not pm.error_label.isHidden()

        assert shg.confirm_operator_recovery(operator_confirmed=True) is True

        assert not shg.quarantined
        assert not pm.is_quarantined
        assert window.pm5020_connect_action.isEnabled() is True
        assert window.pm5020_connect_action.text() == "Connect PM5020"
        assert "Sim (Off)" in window.pm5020_status_label.text()
        assert pm._activity == "Disconnected"
        assert pm.error_label.text() == ""
        assert pm.error_label.isHidden()
    finally:
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_shg_pre_quiesce_timeout_and_rejected_connect_never_wedge_pm_worker(qtbot, monkeypatch, tmp_path):
    """F-05: Pre-quiesce timeout releases delayed quiesce token and rejected connect clears pending state."""
    window = _make_window(
        qtbot,
        monkeypatch,
        tmp_path,
        extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"},
    )
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    shg = window.shg_tab
    pm = window.pm5020_panel
    close_entered = threading.Event()
    release_close = threading.Event()
    first_backend = True

    class SlowCloseDummyPM(DummyPM5020):
        def close(self) -> None:
            close_entered.set()
            release_close.wait(timeout=3.0)
            super().close()

    def simulator_factory() -> DummyPM5020:
        nonlocal first_backend
        if first_backend:
            first_backend = False
            return SlowCloseDummyPM()
        return DummyPM5020()

    pm.worker._simulator_factory = simulator_factory

    try:
        pm.request_connect()
        qtbot.waitUntil(lambda: pm._backend_state is PM5020State.IDLE, timeout=3000)

        # Start SHG; quiesce blocks in SlowCloseDummyPM.close().
        shg.start_capture(destination_root=tmp_path / "pre_quiesce")
        assert close_entered.wait(timeout=3.0)
        assert shg.active
        assert not shg._pm_quiesced
        assert shg._request is None

        # Pre-quiesce timeout must report accurately (not quarantined) and unwind active state.
        shg._on_timeout()
        assert not shg.active
        assert not shg.quarantined
        assert "before lease reservation" in shg.status_label.text().lower()
        assert "quarantined" not in shg.status_label.text().lower()

        # Releasing the blocked quiesce must NOT leave worker._sync_token wedged.
        quiesced_spy = QSignalSpy(pm.worker.synchronized_quiesced)
        cleaned_spy = QSignalSpy(pm.worker.synchronized_cleaned)
        release_close.set()
        qtbot.waitUntil(
            lambda: (
                quiesced_spy.count() >= 1
                and cleaned_spy.count() >= 1
                and pm.worker._sync_token is None
                and pm._backend_state is PM5020State.DISCONNECTED
            ),
            timeout=3000,
        )

        # Even an orphaned late quiesce arriving after timeout cleanup drained must self-clean via _on_pm_quiesced.
        quiesced_before = quiesced_spy.count()
        cleaned_before = cleaned_spy.count()
        pm.sync_quiesce_requested.emit(999, pm.worker._connection_generation)
        qtbot.waitUntil(
            lambda: (
                quiesced_spy.count() >= quiesced_before + 1
                and cleaned_spy.count() >= cleaned_before + 1
                and pm.worker._sync_token is None
            ),
            timeout=3000,
        )
        # Ensure PM remains completely usable for ordinary connect.
        pm.request_connect()
        qtbot.waitUntil(lambda: pm._backend_state is PM5020State.IDLE, timeout=3000)
        pm.request_disconnect()
        qtbot.waitUntil(lambda: pm._backend_state is PM5020State.DISCONNECTED, timeout=3000)

        # Rejected connect_instrument() while _sync_token is set must clear _connection_request_pending.
        prior_gen = pm.worker._connection_generation
        pm.worker._sync_token = 777
        pm.request_connect()
        assert pm._connection_request_pending is True
        assert window.pm5020_connect_action.text() == "Connecting PM5020…"
        qtbot.waitUntil(lambda: not pm._connection_request_pending, timeout=3000)
        assert window.pm5020_connect_action.text() == "Connect PM5020"
        assert window.pm5020_connect_action.isEnabled() is True
        assert "reserved for synchronized acquisition" in pm.error_label.text().lower()
        assert pm.worker._connection_generation == prior_gen
    finally:
        release_close.set()
        pm.worker._sync_token = None
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_emergency_hardware_safe_state_is_idempotent_after_hardware_first_cleanup(qtbot, monkeypatch, tmp_path):
    """L-04: emergency_hardware_safe_state must return False after hardware-first cleanup even if MATLAB failed."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    laser_disable_calls = 0

    class FailingEngine:
        def quit(self):
            raise RuntimeError("MATLAB native quit failed")

    class ReadyFuture:
        def done(self):
            return True

        def result(self):
            return FailingEngine()

    orig_mgr = window.matlab_engine_manager
    orig_mgr.shutdown()
    orig_mgr.deleteLater()
    mgr = MatlabEngineManager(
        available=True,
        start_engine=lambda background=True: ReadyFuture(),
        poll_interval_ms=10,
        parent=window,
    )
    mgr.state_changed.connect(window._refresh_global_status)
    window.matlab_engine_manager = mgr
    mgr.prewarm()
    qtbot.waitUntil(lambda: mgr.state is MatlabEngineState.READY, timeout=3000)

    # Non-simulated CT400 wrapper whose close() does NOT set handle = None.
    device = CT400.__new__(CT400)
    device.handle = 88

    def fake_cmd_laser(*_args, **kwargs):
        nonlocal laser_disable_calls
        if kwargs.get("enable") is Enable.DISABLE or (len(_args) >= 2 and _args[1] is Enable.DISABLE):
            laser_disable_calls += 1

    device.cmd_laser = fake_cmd_laser
    device.close = lambda: None
    window._on_ct400_initialized(device)
    window._handle_ct400_connection_success("Connected", LaserInput.LI_1)

    try:
        assert window.close() is False
        qtbot.waitUntil(lambda: mgr.state is MatlabEngineState.SHUTDOWN_FAILED, timeout=3000)
        qtbot.waitUntil(lambda: window._hardware_cleanup_complete, timeout=3000)

        assert not window._shutdown_complete
        assert window._hardware_cleanup_complete is True
        assert laser_disable_calls == 1

        # Calling emergency_hardware_safe_state() must be a strict no-op despite retained handle and _shutdown_complete=False.
        assert window.emergency_hardware_safe_state() is False
        assert laser_disable_calls == 1
    finally:
        mgr._failed_disposals.clear()
        mgr._shutdown_complete = True
        if window._plot_widget is not None:
            window._plot_widget._finish_cleanup_if_ready()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)


def test_pm5020_worker_sync_arm_and_retrieve_reject_uncertain_or_cancelled_leases(qtbot):
    """R2-02: arm_synchronized and retrieve_synchronized must reject UNCERTAIN or cancel_requested leases."""
    for invalidate_mode in ("uncertain", "cancel"):
        # 1) arm_synchronized() must reject without instantiating or arming a backend.
        registry_arm = DeviceLeaseRegistry()
        lease_arm = registry_arm.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
        if invalidate_mode == "uncertain":
            registry_arm.mark_uncertain(lease_arm, "quarantined before arm")
        else:
            registry_arm.request_cancel(lease_arm)

        factory_calls = 0

        def tracking_factory() -> DummyPM5020:
            nonlocal factory_calls
            factory_calls += 1
            return DummyPM5020()

        worker_arm = PM5020MonitorWorker(simulator_factory=tracking_factory, lease_registry=registry_arm)
        worker_arm.allow_simulated_sync()
        worker_arm.initialize()
        worker_arm._sync_token = 1
        worker_arm._sync_generation = 0
        armed_spy = QSignalSpy(worker_arm.synchronized_armed)

        worker_arm.arm_synchronized(1, 0, lease_arm, BurstAcquisitionConfig())

        assert armed_spy.count() == 1
        assert armed_spy.at(0)[:3] == [1, 0, False]
        assert "missing active synchronized pm reservation" in armed_spy.at(0)[3].lower()
        assert factory_calls == 0
        assert worker_arm._backend is None
        assert worker_arm._sync_lease is None
        worker_arm.shutdown()

        # 2) retrieve_synchronized() must reject without calling retrieve_burst().
        registry_ret = DeviceLeaseRegistry()
        lease_ret = registry_ret.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
        retrieve_calls = 0

        class SpyBurstDummyPM(DummyPM5020):
            def retrieve_burst(self, *, max_samples=None, cancel_event=None):
                nonlocal retrieve_calls
                retrieve_calls += 1
                return super().retrieve_burst(max_samples=max_samples, cancel_event=cancel_event)

        worker_ret = PM5020MonitorWorker(simulator_factory=SpyBurstDummyPM, lease_registry=registry_ret)
        worker_ret.allow_simulated_sync()
        worker_ret.initialize()
        worker_ret._sync_token = 2
        worker_ret._sync_generation = 0
        arm_ok_spy = QSignalSpy(worker_ret.synchronized_armed)
        worker_ret.arm_synchronized(2, 0, lease_ret, BurstAcquisitionConfig())
        assert arm_ok_spy.count() == 1
        assert arm_ok_spy.at(0) == [2, 0, True, ""]
        assert worker_ret._backend is not None
        assert worker_ret._backend.state is PM5020State.ARMED

        if invalidate_mode == "uncertain":
            registry_ret.mark_uncertain(lease_ret, "quarantined before retrieve")
        else:
            registry_ret.request_cancel(lease_ret)

        data_spy = QSignalSpy(worker_ret.synchronized_data)
        worker_ret.retrieve_synchronized(2, 0)

        assert data_spy.count() == 1
        assert data_spy.at(0)[:3] == [2, 0, None]
        assert "missing active synchronized pm reservation" in data_spy.at(0)[3].lower()
        assert retrieve_calls == 0
        assert worker_ret._backend.state is PM5020State.ARMED
        worker_ret.shutdown()


def test_shg_delayed_quiesce_close_failure_after_pre_quiesce_timeout_updates_pm_and_mainwindow_ui(
    qtbot, monkeypatch, tmp_path
):
    """R2-03: Late quiesce close failure after SHG pre-quiesce timeout must still surface quarantine in PM & MainWindow."""
    window = _make_window(
        qtbot,
        monkeypatch,
        tmp_path,
        extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"},
    )
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    shg = window.shg_tab
    pm = window.pm5020_panel
    close_entered = threading.Event()
    release_close = threading.Event()
    fail_once = True

    class SlowFailingCloseDummyPM(DummyPM5020):
        def close(self) -> None:
            nonlocal fail_once
            if fail_once:
                fail_once = False
                close_entered.set()
                release_close.wait(timeout=3.0)
                self._set_state(PM5020State.ERROR)
                raise RuntimeError("delayed quiesce close failure")
            super().close()

    pm.worker._simulator_factory = SlowFailingCloseDummyPM

    try:
        pm.request_connect()
        qtbot.waitUntil(lambda: pm._backend_state is PM5020State.IDLE and pm._configuration_applied, timeout=3000)

        # Start SHG; quiesce blocks inside SlowFailingCloseDummyPM.close().
        shg.start_capture(destination_root=tmp_path / "late_quiesce_fail")
        assert close_entered.wait(timeout=3.0)
        assert shg.active
        assert not shg._pm_quiesced
        assert shg._request is None

        # Pre-quiesce timeout clears SHG token so subsequent synchronized_quiesced(..., False, ...) is ignored by SHG.
        shg._on_timeout()
        assert not shg.active
        assert shg._token is None
        assert not shg.quarantined
        assert not pm.is_quarantined

        quiesced_spy = QSignalSpy(pm.worker.synchronized_quiesced)
        error_spy = QSignalSpy(pm.worker.error_occurred)
        release_close.set()

        qtbot.waitUntil(
            lambda: (
                quiesced_spy.count() >= 1
                and error_spy.count() >= 1
                and pm.is_quarantined
                and pm._activity == "Recovery required"
                and "delayed quiesce close failure" in pm.error_label.text()
            ),
            timeout=3000,
        )

        assert quiesced_spy.at(0)[2] is False
        assert "delayed quiesce close failure" in quiesced_spy.at(0)[3]
        assert pm.is_quarantined is True
        assert pm._activity == "Recovery required"
        assert not pm.error_label.isHidden()
        assert "Synchronized PM handoff failed: delayed quiesce close failure" in pm.error_label.text()
        assert "recovery" in window.pm5020_connect_action.text().lower()
        assert "error" in window.pm5020_status_label.text().lower()

        snap = pm.worker.pm5020_lease_snapshot()
        assert snap is not None
        assert snap.state is LeaseState.UNCERTAIN
        assert snap.reason is not None and "delayed quiesce close failure" in snap.reason
    finally:
        release_close.set()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)

    # Also verify worker emits Recovery required & error even if failing close() leaves backend state IDLE.
    registry = DeviceLeaseRegistry()

    class IdleFailingCloseDummyPM(DummyPM5020):
        def close(self) -> None:
            raise RuntimeError("close failed while idle")

    worker = PM5020MonitorWorker(simulator_factory=IdleFailingCloseDummyPM, lease_registry=registry)
    worker.allow_simulated_sync()
    worker.initialize()
    worker.connect_instrument("Simulator", "", 1)

    activity_spy = QSignalSpy(worker.activity_state)
    error_spy = QSignalSpy(worker.error_occurred)
    quiesced_spy = QSignalSpy(worker.synchronized_quiesced)

    worker.quiesce_for_synchronized(1, 1)

    snap_idle = worker.pm5020_lease_snapshot()
    assert snap_idle is not None and snap_idle.state is LeaseState.UNCERTAIN
    assert activity_spy.count() >= 1
    assert activity_spy.at(activity_spy.count() - 1)[0] == "Recovery required"
    assert error_spy.count() == 1
    assert "Synchronized PM handoff failed: close failed while idle" in error_spy.at(0)[0]
    assert quiesced_spy.count() == 1
    assert quiesced_spy.at(0) == [1, 1, False, "close failed while idle"]
    worker.shutdown()

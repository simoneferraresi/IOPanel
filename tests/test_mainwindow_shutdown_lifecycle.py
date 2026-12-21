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

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QDialog, QMessageBox, QWidget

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
from logic.shutdown_coordinator import ActiveWorkReason, PendingCloseFlag, ShutdownPhase
from logic.task_runner import TaskRunner
from tests.pure_helpers import make_pm_recording, make_scan_measurement
from tests.qt_helpers import (
    FakeEngine,
    FakeFuture,
    NonSubclassProtocolCT400,
    build_test_mainwindow,
    stub_dialog_exec,
    stub_message_boxes,
)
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


def _make_window(
    qtbot,
    monkeypatch,
    tmp_path: Path,
    extra_instruments: dict | None = None,
    *,
    stub_monitor_thread: bool = True,
) -> MainWindow:
    monkeypatch.setattr(plot_widgets_module, "MATLAB_ENGINE_AVAILABLE", False)
    instruments: dict[str, object] = {"ct400_backend": "simulation"}
    if extra_instruments:
        instruments.update(extra_instruments)
    config = AppConfig.from_ini_dict({"Instruments": instruments})
    config.scan_defaults.input_port = 1
    config.scan_defaults.min_wavelength_nm = 1530
    config.scan_defaults.max_wavelength_nm = 1565
    config.scan_defaults.speed_nm_s = 10
    return build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=config,
        settings_path=tmp_path / "prefs.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=stub_monitor_thread,
    )


def _sample_recording():
    return make_pm_recording(
        detectors=(Detector.DE_1,), elapsed_s=[0.0, 0.1], pout_data=[-10.0, -9.5], detector_data=[[-10.0, -9.5]]
    )


def _sample_scan():
    return make_scan_measurement([1540.0, 1545.0, 1550.0], [[-10.0, -9.0, -8.0]], (Detector.DE_1,), final_pout=-5.0)


def test_matlab_shutdown_failure_executes_hardware_cleanups_and_emergency_safe_state_is_idempotent(
    qtbot, monkeypatch, tmp_path
):
    """IOP-010/QT-007/BLIND-017/L-04: MATLAB quit failure runs all hardware cleanups and keeps safe-state idempotent."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    calls = {"laser_disable": 0, "ct400_close": 0, "piezo_disconnect": 0, "camera_close": 0, "vimba_exit": 0}
    orig_mgr = window.matlab_engine_manager
    orig_mgr.shutdown()
    orig_mgr.deleteLater()
    failing_future = FakeFuture(complete=True, value=FakeEngine(quit_error=RuntimeError("MATLAB native quit failed")))
    mgr = MatlabEngineManager(
        available=True, start_engine=lambda background=True: failing_future, poll_interval_ms=10, parent=window
    )
    mgr.state_changed.connect(window._refresh_global_status)
    window.matlab_engine_manager = mgr
    mgr.prewarm()
    qtbot.waitUntil(lambda: mgr.state is MatlabEngineState.READY, timeout=3000)

    # Non-simulated CT400 wrapper whose close() deliberately leaves handle intact to also prove L-04 idempotency.
    device = CT400.__new__(CT400)
    device.handle = 55

    def fake_cmd_laser(*_args, **kwargs):
        if kwargs.get("enable") is Enable.DISABLE or (len(_args) >= 2 and _args[1] is Enable.DISABLE):
            calls["laser_disable"] += 1

    device.cmd_laser = fake_cmd_laser
    device.close = lambda: calls.__setitem__("ct400_close", calls["ct400_close"] + 1)
    window._on_ct400_initialized(device)
    window.control_panel.input_port.setCurrentIndex(window.control_panel.input_port.findData(LaserInput.LI_1))
    window._handle_ct400_connection_success("Connected", LaserInput.LI_1)
    window.piezo_left = SimpleNamespace(
        is_connected=lambda: True,
        disconnect=lambda: calls.__setitem__("piezo_disconnect", calls["piezo_disconnect"] + 1),
    )
    window.cameras.append(
        SimpleNamespace(
            camera_name="StubCam", close=lambda: calls.__setitem__("camera_close", calls["camera_close"] + 1)
        )
    )
    window.vmb_instance = SimpleNamespace(__exit__=lambda *_a: calls.__setitem__("vimba_exit", calls["vimba_exit"] + 1))

    try:
        assert window.close() is False
        qtbot.waitUntil(lambda: mgr.state is MatlabEngineState.SHUTDOWN_FAILED, timeout=3000)
        qtbot.waitUntil(lambda: window._hardware_cleanup_complete, timeout=3000)
        expected = {"laser_disable": 1, "ct400_close": 1, "piezo_disconnect": 1, "camera_close": 1, "vimba_exit": 1}
        assert not window._shutdown_complete and calls == expected
        # Re-invoking close and emergency_hardware_safe_state must remain strict no-ops (L-04).
        assert window.close() is False and calls == expected
        assert window.emergency_hardware_safe_state() is False and calls["laser_disable"] == 1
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
        assert manager.state is MatlabEngineState.SHUTDOWN_FAILED and failures.count() == 1
        assert "prior disposal failure" in failures.at(0)[0]
    finally:
        manager.deleteLater()


def test_shutdown_suppresses_alignment_modals(qtbot, monkeypatch, tmp_path):
    """IOP-008/QT-004: Alignment modals must be suppressed once shutdown starts."""
    modals: list[tuple[str, str]] = []
    for method in ("information", "warning", "critical"):
        monkeypatch.setattr(
            alignment_panel_module.QMessageBox,
            method,
            lambda _parent, title, _text, *_a, method=method, **_kw: modals.append((method, title)),
        )
    window = _make_window(qtbot, monkeypatch, tmp_path)
    entered, release_power = threading.Event(), threading.Event()

    class SlowCT400(DummyCT400):
        def get_all_powers(self):
            entered.set()
            release_power.wait(timeout=3.0)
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
    window.piezo_left = window.piezo_right = stub_piezo
    align = window.alignment_tab
    window._sync_alignment_hardware()

    try:
        align.align_button.setChecked(True)
        align.toggle_alignment(True)
        assert entered.wait(timeout=3.0)
        assert window.close() is False and window._pending_ct400_operation_close
        align.on_worker_error("late worker error during shutdown")
        release_power.set()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)
        assert modals == []
    finally:
        release_power.set()


def test_scan_stop_failure_in_close_event_suppresses_modal_and_resumes_close(qtbot, monkeypatch, tmp_path):
    """IOP-008/BLIND-018 Mode B: Sync ScanStop failure inside closeEvent must not show modal or lose close."""
    modals: list[str] = []
    monkeypatch.setattr(
        control_panel_module.QMessageBox, "critical", lambda _p, title, *_a, **_kw: modals.append(title)
    )
    window = _make_window(qtbot, monkeypatch, tmp_path)
    scan_started, release_scan = threading.Event(), threading.Event()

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
        assert window.close() is False and modals == [] and window._pending_ct400_operation_close
    finally:
        release_scan.set()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)
    assert modals == []


def test_deferred_piezo_close_suppresses_modal_blocks_unvisited_lazy_menus_and_survives_sync_resume(
    qtbot, monkeypatch, tmp_path
):
    """BLIND-018 Mode B + IOP-008 + lazy-menu guard: sync piezo failure inside closeEvent suppresses modal & resumes."""
    modals: list[str] = []
    monkeypatch.setattr(main_window_module.QMessageBox, "critical", lambda _p, title, *_a, **_kw: modals.append(title))
    window = _make_window(qtbot, monkeypatch, tmp_path)
    window._piezo_operations_in_flight.add("left")
    orig_defer = window._defer_close_for_active_work

    def defer_then_check_and_sync_fail(event):
        deferred = orig_defer(event)
        if deferred and "left" in window._piezo_operations_in_flight:
            assert window._pending_piezo_operation_close
            assert not window.pm5020_connect_action.isEnabled() and not window.edfa_connect_action.isEnabled()
            window._handle_pm5020_connect_action_triggered()
            window._handle_edfa_connect_action_triggered()
            window._show_ct400_calibration()
            assert window._pm5020_panel is None and window._edfa_panel is None and window._control_panel is None
            # Trigger piezo failure synchronously while closeEvent() is still on the C++ call stack.
            window._on_piezo_connection_failed("left", "simulated piezo failure")
        return deferred

    monkeypatch.setattr(window, "_defer_close_for_active_work", defer_then_check_and_sync_fail)
    window.show()
    assert window.close() is False
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)
    assert (
        modals == [] and window._pm5020_panel is None and window._edfa_panel is None and window._control_panel is None
    )


def test_monitor_laser_disable_failure_suppresses_modal_during_shutdown_while_quarantining(
    qtbot, monkeypatch, tmp_path
):
    """IOP-008 + PR-03 parity: Failed monitor laser disable during shutdown suppresses modal but still quarantines."""
    monitor_modals: list[str] = []
    monkeypatch.setattr(
        control_panel_module.QMessageBox, "warning", lambda _p, title, *_a, **_kw: monitor_modals.append(title)
    )
    monkeypatch.setattr(main_window_module.QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    window = _make_window(qtbot, monkeypatch, tmp_path, stub_monitor_thread=False)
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
    assert monitor_modals == [] and window._ct400_scan_state_uncertain is True
    ct_snap = next(item for item in window.device_lease_registry.snapshot() if item.resource is DeviceResource.CT400)
    assert ct_snap.state is LeaseState.UNCERTAIN


def test_scanning_close_race_defers_until_scan_thread_finished_completes(qtbot, monkeypatch, tmp_path):
    """IOP-035/QT-005/BLIND-016: Close while scan_thread already exited but _scan_thread_finished queued must defer."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    events: list[tuple[str, str, bool]] = []
    device = DummyCT400(scan_duration=0)
    device.scan_wait_end = lambda: ScanWaitResult(0, "")
    orig_close = device.close
    device.close = lambda: (
        events.append(("ct400.close", window._ct400_operation_state.name, window.control_panel.scanning)),
        orig_close(),
    )[1]
    window._on_ct400_initialized(device)
    window.is_ct400_connected_state = True
    cp = window.control_panel
    cp._start_scan()
    scan_thread, scan_worker = cp.scan_thread, cp.scan_worker
    assert scan_thread is not None and scan_worker is not None
    worker_done, thread_done = threading.Event(), threading.Event()
    scan_worker.finished.connect(worker_done.set, Qt.ConnectionType.DirectConnection)
    scan_thread.finished.connect(thread_done.set, Qt.ConnectionType.DirectConnection)
    assert worker_done.wait(timeout=3.0) and thread_done.wait(timeout=3.0)
    while scan_thread.isRunning():
        thread_done.wait(timeout=0.002)
    assert (
        not scan_thread.isRunning()
        and cp.scanning is True
        and window._ct400_operation_state is CT400OperationState.SCANNING
    )

    assert window.close() is False and not window._shutdown_complete and events == []
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)
    assert events == [("ct400.close", "IDLE", False)]


def test_post_modal_toctou_guards_across_edfa_exporters_and_ct400_connect(qtbot, monkeypatch, tmp_path):
    """IOP-009/QT-006/BLIND-019/NEW-004: Closing during modals must block post-modal dispatch everywhere."""
    # Chain A1 (EDFA) -> B1 (PM trace export) -> B2 (Scan export) -> C (CT400 safe-state confirm -> close) on 1 MainWindow.
    window = _make_window(
        qtbot,
        monkeypatch,
        tmp_path / "chained",
        extra_instruments={"edfa_backend": "physical", "edfa_gpib_resource_name": "GPIB0::16::INSTR"},
    )
    connect_calls: list[str] = []
    edfa = EDFAReadOnlyPanel(
        parent=window,
        backend_mode="physical",
        resource_name="GPIB0::16::INSTR",
        worker=EDFAMonitorWorker(physical_factory=lambda res, *_a: (connect_calls.append(res), DummyEDFA())[1]),
    )
    window._edfa_panel = edfa

    rec = _sample_recording()
    window._handle_power_monitor_recording_started(rec.settings)
    window._handle_power_monitor_recording_completed(rec)
    trace = window.power_monitor_trace_widget
    assert trace is not None
    pm_exports: list[object] = []
    monkeypatch.setattr(trace._power_monitor_export_lifecycle, "start", lambda w, **_kw: pm_exports.append(w))

    plot = window.plot_widget
    plot.set_measurement(_sample_scan())
    scan_exports: list[object] = []
    monkeypatch.setattr(plot._scan_export_lifecycle, "start", lambda w, **_kw: scan_exports.append(w))

    device_c = CT400.__new__(CT400)
    device_c.handle = 101
    device_c.cmd_laser = lambda *_a, **_kw: None
    device_c.close = lambda: setattr(device_c, "handle", None)
    replacement_c = CT400.__new__(CT400)
    replacement_c.handle = 202
    replacement_c.close = lambda: setattr(replacement_c, "handle", None)
    window._on_ct400_initialized(device_c)
    lease_c = window.device_lease_registry.acquire("ct400-scan", (DeviceResource.CT400,))
    window.device_lease_registry.mark_uncertain(lease_c, "uncertain before shutdown")
    window._ct400_operation_lease = lease_c
    window._ct400_scan_state_uncertain = window._ct400_recovery_disconnect_completed = True
    window._ct400_cleanup_laser_input = LaserInput.LI_1
    window._pending_ct400_device_replacement = replacement_c
    window._update_ct400_visuals(CT400Status.RECOVERY_CONFIRMATION_REQUIRED)

    stub_dialog_exec(
        monkeypatch,
        plot_widgets_module,
        "PowerMonitorExportDialog",
        request_factory=lambda *_a, **_kw: SimpleNamespace(
            directory=tmp_path, base_name="after_close", csv=True, mat=False, comment=""
        ),
        on_exec=plot.save_scan_data,
    )
    stub_dialog_exec(
        monkeypatch,
        plot_widgets_module,
        "ScanExportDialog",
        request_factory=lambda *_a, **_kw: SimpleNamespace(
            directory=tmp_path,
            base_name="scan_after_close",
            csv=True,
            mat=False,
            fig=False,
            fig_preference=False,
            comment="",
        ),
        on_exec=lambda: window._handle_ct400_connect_action_triggered(True),
    )

    question_steps = iter(
        [
            lambda: trace.save_recording(),
            lambda: (window.close(), qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)),
        ]
    )

    def stepped_question(*_a, **_kw):
        next(question_steps)()
        return QMessageBox.StandardButton.Yes

    with monkeypatch.context() as mp:
        mp.setattr(QMessageBox, "question", stepped_question)
        edfa.request_connect()

    assert edfa._shutdown_requested is True and not edfa.task.worker_thread.isRunning() and connect_calls == []
    assert trace._closing_for_power_monitor_export is True and pm_exports == []
    assert scan_exports == []
    assert window._ct400_scan_state_uncertain is True and window.ct400_device is device_c
    ct_snap = next(item for item in window.device_lease_registry.snapshot() if item.resource is DeviceResource.CT400)
    assert ct_snap.state is LeaseState.UNCERTAIN

    # A2: Standalone EDFAReadOnlyPanel.close() during connect modal.
    standalone_calls: list[str] = []
    edfa_standalone = EDFAReadOnlyPanel(
        backend_mode="physical",
        resource_name="GPIB0::16::INSTR",
        worker=EDFAMonitorWorker(physical_factory=lambda res, *_a: (standalone_calls.append(res), DummyEDFA())[1]),
    )
    qtbot.addWidget(edfa_standalone)
    with monkeypatch.context() as mp:
        mp.setattr(
            edfa_panel_module.QMessageBox,
            "question",
            lambda *_a, **_kw: (edfa_standalone.close(), QMessageBox.StandardButton.Yes)[1],
        )
        edfa_standalone.request_connect()
    assert (
        edfa_standalone._shutdown_requested is True
        and not edfa_standalone.task.worker_thread.isRunning()
        and standalone_calls == []
    )

    # B3: Standalone PM5020Panel._save_traces() post-modal guard.
    pm_panel = PM5020Panel(backend_mode="simulation")
    qtbot.addWidget(pm_panel)
    now = datetime.now(UTC)
    pm_panel._trace_samples = [(PowerReading(PowerChannel.CH1, 1e-3, now), 0.0)]
    pm_panel._trace_configs = ((PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0)),)
    pm_panel._trace_started_at_utc = pm_panel._trace_completed_at_utc = now
    pm5020_exports: list[object] = []
    monkeypatch.setattr(pm_panel._trace_export_lifecycle, "start", lambda w, **_kw: pm5020_exports.append(w))
    stub_dialog_exec(
        monkeypatch,
        pm5020_panel_module,
        "PowerMonitorExportDialog",
        request_factory=lambda *_a, **_kw: SimpleNamespace(
            directory=tmp_path, base_name="pm_after_close", csv=True, mat=False, comment=""
        ),
        on_exec=pm_panel.close,
    )
    pm_panel._save_traces()
    assert pm_panel._shutdown_requested is True and pm5020_exports == []


def test_scan_import_shutdown_in_progress_honors_all_pending_flags():
    """IOP-013: Every MainWindow shutdown / pending-close flag must block scan imports."""
    fake = SimpleNamespace()
    assert MainWindow._scan_import_shutdown_in_progress(fake) is False  # type: ignore[arg-type]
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
        setattr(fake, flag, True)
        try:
            assert MainWindow._scan_import_shutdown_in_progress(fake) is True, f"Flag {flag} was ignored"  # type: ignore[arg-type]
        finally:
            setattr(fake, flag, False)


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
    assert window.close() is False and set(calls) == {"ct400.stop", "piezo.stop", "camera.cancel"}

    window._pending_init_close = False
    window._active_ct400_init_attempt_id = 7
    late_ct = CT400.__new__(CT400)
    late_ct.handle = 77
    closed_late_ct: list[bool] = []
    late_ct.close = lambda: (closed_late_ct.append(True), setattr(late_ct, "handle", None))
    window._on_ct400_init_task_finished(7, tasks[0], CT400InitOutcome(late_ct, "DISCONNECTED", "late"))
    assert window.ct400_device is None and closed_late_ct == [True]

    disconnected_late_piezo: list[str] = []
    late_piezo = SimpleNamespace(is_connected=lambda: True, disconnect=lambda: disconnected_late_piezo.append("left"))
    window._on_piezos_initialized(late_piezo, None)  # type: ignore[arg-type]
    assert window.piezo_left is None and disconnected_late_piezo == ["left"]

    prev_msg = window.statusBar().currentMessage()
    window._on_piezo_init_failed("late piezo failure")
    assert window.statusBar().currentMessage() == prev_msg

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
    worker._sync_token, worker._sync_generation = 1, 0
    worker.arm_synchronized(1, 0, lease, BurstAcquisitionConfig())
    worker.shutdown()
    snapshots = {item.resource: item for item in registry.snapshot()}
    assert snapshots[DeviceResource.PM5020].state is LeaseState.UNCERTAIN
    assert snapshots[DeviceResource.CT400].state is LeaseState.UNCERTAIN


@pytest.mark.parametrize("invalidate_mode", ["uncertain", "cancel"])
def test_pm5020_worker_sync_arm_and_retrieve_reject_uncertain_or_cancelled_leases(qtbot, invalidate_mode):
    """R2-02: arm_synchronized and retrieve_synchronized must reject UNCERTAIN or cancel_requested leases."""
    reg_arm = DeviceLeaseRegistry()
    lease_arm = reg_arm.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
    (
        reg_arm.mark_uncertain(lease_arm, "quarantined")
        if invalidate_mode == "uncertain"
        else reg_arm.request_cancel(lease_arm)
    )
    factory_calls = 0

    def tracking_factory() -> DummyPM5020:
        nonlocal factory_calls
        factory_calls += 1
        return DummyPM5020()

    w_arm = PM5020MonitorWorker(simulator_factory=tracking_factory, lease_registry=reg_arm)
    w_arm.allow_simulated_sync()
    w_arm.initialize()
    w_arm._sync_token, w_arm._sync_generation = 1, 0
    armed_spy = QSignalSpy(w_arm.synchronized_armed)
    w_arm.arm_synchronized(1, 0, lease_arm, BurstAcquisitionConfig())
    assert armed_spy.count() == 1 and armed_spy.at(0)[:3] == [1, 0, False]
    assert "missing active synchronized pm reservation" in armed_spy.at(0)[3].lower()
    assert factory_calls == 0 and w_arm._backend is None and w_arm._sync_lease is None
    w_arm.shutdown()

    reg_ret = DeviceLeaseRegistry()
    lease_ret = reg_ret.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
    retrieve_calls = 0

    class SpyBurstDummyPM(DummyPM5020):
        def retrieve_burst(self, *, max_samples=None, cancel_event=None):
            nonlocal retrieve_calls
            retrieve_calls += 1
            return super().retrieve_burst(max_samples=max_samples, cancel_event=cancel_event)

    w_ret = PM5020MonitorWorker(simulator_factory=SpyBurstDummyPM, lease_registry=reg_ret)
    w_ret.allow_simulated_sync()
    w_ret.initialize()
    w_ret._sync_token, w_ret._sync_generation = 2, 0
    arm_ok_spy = QSignalSpy(w_ret.synchronized_armed)
    w_ret.arm_synchronized(2, 0, lease_ret, BurstAcquisitionConfig())
    assert arm_ok_spy.count() == 1 and arm_ok_spy.at(0) == [2, 0, True, ""]
    assert w_ret._backend is not None and w_ret._backend.state is PM5020State.ARMED
    (
        reg_ret.mark_uncertain(lease_ret, "quarantined")
        if invalidate_mode == "uncertain"
        else reg_ret.request_cancel(lease_ret)
    )
    data_spy = QSignalSpy(w_ret.synchronized_data)
    w_ret.retrieve_synchronized(2, 0)
    assert data_spy.count() == 1 and data_spy.at(0)[:3] == [2, 0, None]
    assert "missing active synchronized pm reservation" in data_spy.at(0)[3].lower()
    assert retrieve_calls == 0 and w_ret._backend.state is PM5020State.ARMED
    w_ret.shutdown()


def test_power_fetch_worker_ct400_swap_is_thread_safe():
    """NEW-006: Concurrent PowerFetchWorker.set_instrument() and fetch_power() must not race on None."""
    worker = PowerFetchWorker(DummyCT400())
    errors: list[str] = []
    worker.error_occurred.connect(errors.append)
    stop, started = threading.Event(), threading.Event()
    fake, swap_count = DummyCT400(), 0

    def swap_loop():
        nonlocal swap_count
        toggle = False
        started.set()
        while not stop.is_set():
            worker.set_instrument(fake if toggle else None)
            toggle = not toggle
            swap_count += 1
            time.sleep(0)  # noqa: TID251

    def fetch_loop():
        started.wait(timeout=2.0)
        for _ in range(150):
            worker.fetch_power()
            time.sleep(0)  # noqa: TID251

    swapper, fetcher = threading.Thread(target=swap_loop), threading.Thread(target=fetch_loop)
    swapper.start()
    fetcher.start()
    fetcher.join(timeout=5.0)
    stop.set()
    swapper.join(timeout=5.0)

    assert not fetcher.is_alive() and not swapper.is_alive() and swap_count > 10
    assert not any("AttributeError" in msg or "NoneType" in msg for msg in errors)


def test_mainwindow_close_awaits_alignment_panel_async_retirement(qtbot, monkeypatch, tmp_path):
    """F-01: MainWindow must await AlignmentPanel.shutdown_complete before hardware cleanup."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    events: list[str] = []

    class StubAlignmentPanel(QObject):
        shutdown_complete = Signal()

        def __init__(self) -> None:
            super().__init__(window)
            self.shutdown_finished, self._active_mode, self._ct400_operation_state, self.cleanup_calls = (
                False,
                None,
                "IDLE",
                0,
            )

        def prepare_shutdown(self) -> None:
            events.append("alignment.prepare_shutdown")

        def cleanup(self) -> bool:
            self.cleanup_calls += 1
            events.append("alignment.cleanup")
            return False

        def clear_hardware(self) -> None:
            pass

        def set_start_authorizer(self, _authorizer) -> None:
            pass

        @property
        def active_mode(self):
            return self._active_mode

        @property
        def ct400_operation_state(self) -> str:
            return self._ct400_operation_state

        def refresh_control_availability(self) -> None:
            pass

        def _update_control_availability(self) -> None:
            self.refresh_control_availability()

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
    window.piezo_left = SimpleNamespace(is_connected=lambda: True, disconnect=lambda: events.append("piezo.disconnect"))
    window.shutdown_complete.connect(lambda: events.append("window.shutdown_complete"))

    try:
        assert window.close() is False and window.close() is False
        assert window._alignment_shutdown_signal_connected is True and stub_alignment.cleanup_calls == 1
        assert "Waiting for alignment worker retirement" in window.statusBar().currentMessage()
        assert not window._hardware_cleanup_complete and not window._shutdown_complete
        assert (
            "piezo.disconnect" not in events
            and "ct400.close" not in events
            and "window.shutdown_complete" not in events
        )

        stub_alignment.shutdown_finished = True
        stub_alignment.shutdown_complete.emit()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)
        assert (
            events.index("alignment.cleanup")
            < events.index("piezo.disconnect")
            < events.index("ct400.close")
            < events.index("window.shutdown_complete")
        )
    finally:
        stub_alignment.shutdown_finished = True
        if not window._shutdown_complete:
            stub_alignment.shutdown_complete.emit()
            window.close()
            qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)


def test_shg_organic_pm_cleanup_failure_and_timeout_operator_recovery_restores_pm_and_shg(qtbot, monkeypatch, tmp_path):
    """F-02/IOP-010/IOP-038D: Organic PM close failure & arm timeout quarantine both, block EDFA lazy build, and recover."""
    window = _make_window(
        qtbot, monkeypatch, tmp_path, extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"}
    )
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    shg, pm, action = window.shg_tab, window.pm5020_panel, window.pm5020_connect_action
    discard_calls: list[bool] = []

    class FailCloseOnceDummyPM(DummyPM5020):
        def close(self) -> None:
            self._set_state(PM5020State.ERROR)
            raise OSError("simulated PM sync close failure")

        def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None:
            discard_calls.append(operator_confirmed)
            if operator_confirmed:
                super().close()

    use_fail = {"once": True}
    pm.worker._simulator_factory = lambda: (
        (use_fail.__setitem__("once", False), FailCloseOnceDummyPM())[1] if use_fail["once"] else DummyPM5020()
    )
    finished_spy = QSignalSpy(shg.finished)
    arm_entered, release_arm = threading.Event(), threading.Event()

    def _assert_recovered() -> None:
        assert not shg.quarantined and not pm.is_quarantined and action.isEnabled() is True
        assert action.text() == "Connect PM5020" and "Sim (Off)" in window.pm5020_status_label.text()
        assert pm._activity == "Disconnected" and pm.error_label.text() == "" and pm.error_label.isHidden()

    try:
        # 1) Organic cleanup_synchronized() close failure -> quarantine -> block start & lazy EDFA -> recover.
        shg.start_capture(destination_root=tmp_path / "run1")
        qtbot.waitUntil(lambda: finished_spy.count() == 1, timeout=5000)
        assert (
            finished_spy.at(0)[0] is False and not shg.active and shg.quarantined is True and pm.is_quarantined is True
        )
        assert (
            shg.quarantined_request is not None and pm.worker._sync_token is not None and pm.worker._backend is not None
        )
        assert (
            not action.isEnabled()
            and window.pm5020_status_label.text() == "PM5020: Error"
            and not pm.error_label.isHidden()
        )
        assert all(item.state is LeaseState.UNCERTAIN for item in window.device_lease_registry.snapshot())

        shg.start_capture(destination_root=tmp_path / "blocked")
        assert not shg.active and "quarantined" in shg.status_label.text().lower() and window._edfa_panel is None

        assert shg.confirm_operator_recovery(operator_confirmed=True) is True
        qtbot.waitUntil(
            lambda: pm.worker._sync_token is None and pm.worker._sync_lease is None and pm.worker._backend is None,
            timeout=3000,
        )
        assert discard_calls == [True] and shg.quarantined_request is None
        assert all(item.state is None and item.owner is None for item in window.device_lease_registry.snapshot())
        _assert_recovered()

        # 2) Organic post-quiesce SlowArmDummyPM arm timeout -> quarantine -> recover -> PM connect & SHG archive succeed.
        class SlowArmDummyPM(DummyPM5020):
            def start_burst(self) -> None:
                arm_entered.set()
                release_arm.wait(timeout=3.0)
                super().start_burst()

        use_slow = {"once": True}
        pm.worker._simulator_factory = lambda: (
            (use_slow.__setitem__("once", False), SlowArmDummyPM())[1] if use_slow["once"] else DummyPM5020()
        )
        shg.start_capture(destination_root=tmp_path / "run2")
        qtbot.waitUntil(arm_entered.is_set, timeout=3000)
        shg._on_timeout()
        release_arm.set()
        qtbot.waitUntil(lambda: finished_spy.count() == 2 and pm.worker._sync_token is None, timeout=5000)
        assert (
            finished_spy.at(1)[0] is False and not shg.active and shg.quarantined is True and pm.is_quarantined is True
        )
        assert not action.isEnabled() and window.pm5020_status_label.text() == "PM5020: Error"
        assert pm._activity == "Recovery required" and bool(pm.error_label.text()) and not pm.error_label.isHidden()

        assert shg.confirm_operator_recovery(operator_confirmed=True) is True
        qtbot.waitUntil(lambda: pm.worker._sync_token is None and pm.worker._backend is None, timeout=3000)
        _assert_recovered()

        pm.request_connect()
        qtbot.waitUntil(lambda: pm._backend_state is PM5020State.IDLE, timeout=3000)
        assert action.text() == "Disconnect PM5020"
        pm.request_disconnect()
        qtbot.waitUntil(lambda: pm._backend_state is PM5020State.DISCONNECTED, timeout=3000)

        shg.start_capture(destination_root=tmp_path / "run3")
        qtbot.waitUntil(lambda: finished_spy.count() == 3, timeout=5000)
        assert finished_spy.at(2)[0] is True and any((tmp_path / "run3").rglob("*"))
    finally:
        release_arm.set()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_shg_pre_quiesce_timeout_rejected_connect_and_delayed_quiesce_close_failure(qtbot, monkeypatch, tmp_path):
    """F-05 + R2-03: Pre-quiesce timeout unwinds cleanly, rejected connect resets, and late close failure quarantines."""
    window = _make_window(
        qtbot, monkeypatch, tmp_path, extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"}
    )
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    shg, pm = window.shg_tab, window.pm5020_panel
    close_entered, release_close = threading.Event(), threading.Event()
    mode = {"fail_close": False, "armed": True}

    class SlowCloseDummyPM(DummyPM5020):
        def close(self) -> None:
            if mode["armed"]:
                mode["armed"] = False
                close_entered.set()
                release_close.wait(timeout=3.0)
                if mode["fail_close"]:
                    self._set_state(PM5020State.ERROR)
                    raise RuntimeError("delayed quiesce close failure")
            super().close()

    pm.worker._simulator_factory = SlowCloseDummyPM

    try:
        # 1) Clean pre-quiesce timeout unwinds without quarantine, self-cleans delayed & orphaned quiesce, and clears rejected connect.
        pm.request_connect()
        qtbot.waitUntil(lambda: pm._backend_state is PM5020State.IDLE, timeout=3000)
        shg.start_capture(destination_root=tmp_path / "pre_quiesce")
        assert close_entered.wait(timeout=3.0) and shg.active and not shg._pm_quiesced and shg._request is None
        shg._on_timeout()
        assert not shg.active and not shg.quarantined
        assert (
            "before lease reservation" in shg.status_label.text().lower()
            and "quarantined" not in shg.status_label.text().lower()
        )

        quiesced_spy, cleaned_spy = (
            QSignalSpy(pm.worker.synchronized_quiesced),
            QSignalSpy(pm.worker.synchronized_cleaned),
        )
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
        qb, cb = quiesced_spy.count(), cleaned_spy.count()
        pm.sync_quiesce_requested.emit(999, pm.worker._connection_generation)
        qtbot.waitUntil(
            lambda: quiesced_spy.count() >= qb + 1 and cleaned_spy.count() >= cb + 1 and pm.worker._sync_token is None,
            timeout=3000,
        )

        prior_gen = pm.worker._connection_generation
        pm.worker._sync_token = 777
        pm.request_connect()
        assert pm._connection_request_pending is True and window.pm5020_connect_action.text() == "Connecting PM5020…"
        qtbot.waitUntil(lambda: not pm._connection_request_pending, timeout=3000)
        assert (
            window.pm5020_connect_action.text() == "Connect PM5020" and window.pm5020_connect_action.isEnabled() is True
        )
        assert "reserved for synchronized acquisition" in pm.error_label.text().lower()
        assert pm.worker._connection_generation == prior_gen
        pm.worker._sync_token = None

        # 2) R2-03: Late quiesce close failure after pre-quiesce timeout surfaces quarantine in PM & MainWindow UI.
        close_entered.clear()
        release_close.clear()
        mode["fail_close"] = True
        mode["armed"] = True
        pm.request_connect()
        qtbot.waitUntil(lambda: pm._backend_state is PM5020State.IDLE and pm._configuration_applied, timeout=3000)
        shg.start_capture(destination_root=tmp_path / "late_quiesce_fail")
        assert close_entered.wait(timeout=3.0) and shg.active and not shg._pm_quiesced and shg._request is None
        shg._on_timeout()
        assert not shg.active and shg._token is None and not shg.quarantined and not pm.is_quarantined

        qb2, error_spy = quiesced_spy.count(), QSignalSpy(pm.worker.error_occurred)
        release_close.set()
        qtbot.waitUntil(
            lambda: (
                quiesced_spy.count() >= qb2 + 1
                and error_spy.count() >= 1
                and pm.is_quarantined
                and pm._activity == "Recovery required"
                and "delayed quiesce close failure" in pm.error_label.text()
            ),
            timeout=3000,
        )
        assert quiesced_spy.at(qb2)[2] is False and "delayed quiesce close failure" in quiesced_spy.at(qb2)[3]
        assert (
            not pm.error_label.isHidden()
            and "Synchronized PM handoff failed: delayed quiesce close failure" in pm.error_label.text()
        )
        assert (
            "recovery" in window.pm5020_connect_action.text().lower()
            and "error" in window.pm5020_status_label.text().lower()
        )
        snap = pm.worker.pm5020_lease_snapshot()
        assert (
            snap is not None
            and snap.state is LeaseState.UNCERTAIN
            and snap.reason is not None
            and "delayed quiesce close failure" in snap.reason
        )
    finally:
        release_close.set()
        pm.worker._sync_token = None
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)

    # Worker emits Recovery required & error even if failing close() leaves backend state IDLE.
    registry = DeviceLeaseRegistry()

    class IdleFailingCloseDummyPM(DummyPM5020):
        def close(self) -> None:
            raise RuntimeError("close failed while idle")

    worker = PM5020MonitorWorker(simulator_factory=IdleFailingCloseDummyPM, lease_registry=registry)
    worker.allow_simulated_sync()
    worker.initialize()
    worker.connect_instrument("Simulator", "", 1)
    act_spy, err_spy, q_spy = (
        QSignalSpy(worker.activity_state),
        QSignalSpy(worker.error_occurred),
        QSignalSpy(worker.synchronized_quiesced),
    )
    worker.quiesce_for_synchronized(1, 1)
    snap_idle = worker.pm5020_lease_snapshot()
    assert snap_idle is not None and snap_idle.state is LeaseState.UNCERTAIN
    assert act_spy.count() >= 1 and act_spy.at(act_spy.count() - 1)[0] == "Recovery required"
    assert err_spy.count() == 1 and "Synchronized PM handoff failed: close failed while idle" in err_spy.at(0)[0]
    assert q_spy.count() == 1 and q_spy.at(0) == [1, 1, False, "close failed while idle"]
    worker.shutdown()


def test_mainwindow_shutdown_coordinator_delegation_and_public_host_facades(qtbot, monkeypatch, tmp_path):
    """IOP-013 / IOP-056: MainWindow delegates shutdown state to ShutdownCoordinator and exposes lazy-safe public facades."""
    window = _make_window(
        qtbot,
        monkeypatch,
        tmp_path,
        extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"},
    )
    coord = window.shutdown_coordinator
    assert coord.phase is ShutdownPhase.OPEN
    assert not window.is_shutdown_requested()
    assert not window.is_shutdown_in_progress()
    assert not window.is_shutdown_complete()

    # Compatibility property shims read and mutate the single ShutdownCoordinator source of truth.
    window._pending_edfa_close = True
    assert coord.is_pending(PendingCloseFlag.EDFA) is True
    assert window.is_shutdown_in_progress() is True
    assert window._scan_import_shutdown_in_progress() is True
    window._pending_edfa_close = False
    assert coord.is_pending(PendingCloseFlag.EDFA) is False
    assert window.is_shutdown_in_progress() is False

    # Public host facades must never trigger lazy tab construction.
    assert window.initialized_pm5020_panel() is None
    assert window.is_edfa_disconnected() is True
    assert window._edfa_panel is None and window._pm5020_panel is None
    assert window._control_panel is None and window._alignment_tab is None
    assert window.is_ct400_campaign_active() is False

    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    snap = window.ct400_connection_snapshot()
    assert snap.device is window.ct400_device
    assert snap.operation_state_name == "IDLE"
    assert snap.next_connect_speed_nm_s == 10
    assert window.is_ct400_available_for_new_operation() is True

    # Synchronized UI projection facades stay lazy-safe when scan/alignment tabs are unopened.
    window.begin_synchronized_acquisition_ui()
    assert window._control_panel is None and window._alignment_tab is None
    assert window.histogram_control.ct400_operation_state == "SYNCHRONIZED"
    assert not window.ct400_connect_action.isEnabled()

    window.restore_synchronized_ct400_ui()
    window.refresh_synchronized_status_ui(refresh_ct400_visuals=True)
    assert window._control_panel is None and window._alignment_tab is None
    assert window.histogram_control.ct400_operation_state == "IDLE"

    # Timeout and MATLAB failure hooks record diagnostics on ShutdownCoordinator.
    window._on_pm5020_shutdown_timeout("pm timeout")
    window._on_edfa_shutdown_timeout("edfa timeout")
    window._report_matlab_shutdown_failure("matlab error")
    assert coord.deferral_timeouts == {
        ActiveWorkReason.PM5020: "pm timeout",
        ActiveWorkReason.EDFA: "edfa timeout",
    }
    assert coord.matlab_shutdown_failed is True and coord.matlab_shutdown_error == "matlab error"

    # Normal close transitions coordinator cleanly to COMPLETE.
    coord.reset()
    window.close()
    qtbot.waitUntil(lambda: window.is_shutdown_complete(), timeout=3000)
    assert coord.phase is ShutdownPhase.COMPLETE and window._shutdown_complete is True


def test_live_laser_exit_safety_alerts_bypass_modal_suppression_during_shutdown(qtbot, monkeypatch, tmp_path):
    """S-VETO-5: All 3 live-laser exit alerts must still fire when shutdown_requested is True."""
    alerts: list[tuple[str, str, bool]] = []
    window_ref: list[MainWindow] = []

    def _capture_warning(_parent, title: str, text: str, *_a, **_kw):
        alerts.append((title, text, window_ref[0].is_shutdown_requested()))
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "warning", _capture_warning)

    # Alert 1: "CT400 State Uncertain" when configured/connected input is unknown at shutdown.
    w1 = _make_window(qtbot, monkeypatch, tmp_path / "unknown-input", extra_instruments={"ct400_backend": "physical"})
    window_ref[:] = [w1]
    dev_unknown = NonSubclassProtocolCT400(simulated=False, connected=True)
    w1.ct400_device = dev_unknown
    w1.is_ct400_connected_state = True
    w1.close()
    qtbot.waitUntil(lambda: w1.is_shutdown_complete(), timeout=3000)
    assert [(t, req) for t, _msg, req in alerts] == [("CT400 State Uncertain", True)]
    assert dict(w1.shutdown_coordinator.hardware_cleanup_errors).get("ct400_disable_input")

    # Alerts 2 & 3: "Laser Disable Not Confirmed" and "CT400 Resource Close Failed" during same shutdown.
    alerts.clear()
    w2 = _make_window(
        qtbot, monkeypatch, tmp_path / "disable-close-fail", extra_instruments={"ct400_backend": "physical"}
    )
    window_ref[:] = [w2]

    class _FailingShutdownCT400(NonSubclassProtocolCT400):
        def cmd_laser(self, laser_input, enable, wavelength, power):
            super().cmd_laser(laser_input, enable, wavelength, power)
            if enable is Enable.DISABLE:
                raise RuntimeError("injected disable failure")

        def close(self):
            self.close_calls += 1
            raise RuntimeError("injected close failure")

    dev_fail = _FailingShutdownCT400(simulated=False, connected=True)
    w2.ct400_device = dev_fail
    w2.ct400_connect_action.setEnabled(True)
    w2.ct400_connect_action.setChecked(False)
    w2.ct400_connect_action.trigger()
    qtbot.waitUntil(
        lambda: (
            w2.ct400_connection_snapshot().connected_laser_input is not None
            and w2.ct400_connection_snapshot().operation_state_name == "IDLE"
        ),
        timeout=3000,
    )
    w2.close()
    qtbot.waitUntil(lambda: w2.is_shutdown_complete(), timeout=3000)
    assert [(t, req) for t, _msg, req in alerts] == [
        ("Laser Disable Not Confirmed", True),
        ("CT400 Resource Close Failed", True),
    ]
    errors = dict(w2.shutdown_coordinator.hardware_cleanup_errors)
    assert "injected disable failure" in errors["ct400_disable_input"]
    assert "injected close failure" in errors["ct400_close"]


def test_uncoordinated_child_modal_rejected_before_camera_panel_teardown(qtbot, monkeypatch, tmp_path):
    """S-MAJOR-2: Uncoordinated child QDialog is rejected in shutdown guards strictly before camera panel teardown."""
    window = _make_window(qtbot, monkeypatch, tmp_path / "modal-order")
    events: list[str] = []

    class _StubCameraPanel(QWidget):
        conversion_shutdown_complete = Signal()

        def __init__(self, parent: QWidget) -> None:
            super().__init__(parent)
            self.camera = None
            self.auto_operation_active = False
            self.mode_change_active = False
            self.is_conversion_shutdown_complete = True

        def get_controls_visible(self) -> bool:
            return False

        def prepare_camera_shutdown(self) -> None:
            events.append("panel-prepare-shutdown")

        def teardown_conversion_pipeline(self) -> None:
            events.append("panel-teardown")

        def deleteLater(self) -> None:
            events.append("panel-deleteLater")
            super().deleteLater()

    panel = _StubCameraPanel(window.camera_container)
    window.camera_layout.addWidget(panel)
    window.camera_panels["cam-modal"] = panel  # type: ignore[assignment]

    uncoordinated_dialog = QDialog(window)
    uncoordinated_dialog.rejected.connect(lambda: events.append("child-modal-rejected"))
    uncoordinated_dialog.show()
    qtbot.waitUntil(uncoordinated_dialog.isVisible, timeout=2000)

    campaign_visible_before_coordinated_shutdown: list[bool] = []
    campaign_action = next(
        a for a in window.instrument_menu.actions() if a.objectName() == "ct400SupervisedCampaignAction"
    )
    campaign_action.trigger()
    coordinated_dialogs = [d for d in window.findChildren(QDialog) if d is not uncoordinated_dialog and d.isVisible()]
    assert len(coordinated_dialogs) == 1
    campaign_dialog = coordinated_dialogs[0]
    orig_request_shutdown = campaign_dialog.request_shutdown

    def _trace_campaign_shutdown() -> None:
        campaign_visible_before_coordinated_shutdown.append(campaign_dialog.isVisible())
        events.append("campaign-request-shutdown")
        orig_request_shutdown()

    monkeypatch.setattr(campaign_dialog, "request_shutdown", _trace_campaign_shutdown)

    window.close()
    qtbot.waitUntil(lambda: window.is_shutdown_complete(), timeout=3000)
    assert "child-modal-rejected" in events and "panel-deleteLater" in events
    assert events.index("child-modal-rejected") < events.index("campaign-request-shutdown")
    assert events.index("child-modal-rejected") < events.index("panel-deleteLater")
    assert uncoordinated_dialog.result() == QDialog.DialogCode.Rejected
    assert campaign_visible_before_coordinated_shutdown == [True]


def test_isolated_per_domain_hardware_cleanup_records_all_errors_without_aborting_siblings(
    qtbot, monkeypatch, tmp_path
):
    """S-MAJOR-8 / D18: Faults in any hardware cleanup domain are recorded without aborting sibling cleanup."""
    stub_message_boxes(monkeypatch)
    attempted: list[str] = []

    def _failing_piezo(name: str):
        def _disconnect() -> None:
            attempted.append(name)
            raise RuntimeError(f"{name} fault")

        return SimpleNamespace(is_connected=lambda: True, disconnect=_disconnect)

    class _FaultingCT400(NonSubclassProtocolCT400):
        def cmd_laser(self, laser_input, enable, wavelength, power):
            super().cmd_laser(laser_input, enable, wavelength, power)
            if enable is Enable.DISABLE:
                attempted.append("ct400_disable_input")
                raise RuntimeError("ct400 disable fault")

        def close(self):
            attempted.append("ct400_close")
            raise RuntimeError("ct400 close fault")

    def _failing_camera_close() -> None:
        attempted.append("camera_cam-fault")
        raise RuntimeError("camera close fault")

    def _failing_vimba_exit(*_args) -> None:
        attempted.append("vimba_system")
        raise RuntimeError("vimba exit fault")

    window = _make_window(
        qtbot, monkeypatch, tmp_path / "d18-physical", extra_instruments={"ct400_backend": "physical"}
    )
    window.piezo_left = _failing_piezo("piezo_left")  # type: ignore[assignment]
    window.piezo_right = _failing_piezo("piezo_right")  # type: ignore[assignment]
    window.cameras.append(  # type: ignore[arg-type]
        SimpleNamespace(identifier="cam-fault", camera_name="FaultCam", close=_failing_camera_close)
    )
    window.vmb_instance = SimpleNamespace(__exit__=_failing_vimba_exit)

    ct_dev = _FaultingCT400(simulated=False, connected=True)
    window.ct400_device = ct_dev
    window.ct400_connect_action.setEnabled(True)
    window.ct400_connect_action.setChecked(False)
    window.ct400_connect_action.trigger()
    qtbot.waitUntil(
        lambda: (
            window.ct400_connection_snapshot().connected_laser_input is not None
            and window.ct400_connection_snapshot().operation_state_name == "IDLE"
        ),
        timeout=3000,
    )
    window.close()
    qtbot.waitUntil(lambda: window.is_shutdown_complete(), timeout=3000)

    expected_stages = (
        "camera_cam-fault",
        "piezo_left",
        "piezo_right",
        "ct400_disable_input",
        "ct400_close",
        "vimba_system",
    )
    assert set(attempted) == set(expected_stages)
    recorded = dict(window.shutdown_coordinator.hardware_cleanup_errors)
    for stage in expected_stages:
        assert stage in recorded, f"Missing recorded cleanup error for {stage}: {recorded}"

    # Verify connected DummyCT400.close() failures are also recorded cleanly under ct400_close.
    w_sim = _make_window(qtbot, monkeypatch, tmp_path / "d18-dummy")
    dummy = DummyCT400(scan_duration=0)
    monkeypatch.setattr(dummy, "close", lambda: (_ for _ in ()).throw(RuntimeError("dummy close fault")))
    w_sim.ct400_device = dummy
    w_sim.is_ct400_connected_state = True
    w_sim.close()
    qtbot.waitUntil(lambda: w_sim.is_shutdown_complete(), timeout=3000)
    assert dict(w_sim.shutdown_coordinator.hardware_cleanup_errors).get("ct400_close") == "dummy close fault"

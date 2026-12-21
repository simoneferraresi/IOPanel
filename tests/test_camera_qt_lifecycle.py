"""Qt lifecycle, Vimba async startup, conversion shutdown, recovery watchdog, discovery, and diagnostic pipeline tests."""

from __future__ import annotations

import argparse
import gc
import json
import sys
import threading
from threading import get_ident
from types import SimpleNamespace

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent, QPixmap
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QWidget

from config_model import CameraConfig
from hardware import camera as camera_module
from hardware import camera_init_worker
from hardware.camera_init_worker import CameraInitWorker
from hardware.camera_recovery_worker import CameraRecoveryWorker
from hardware.simulated_camera import SimulatedCamera
from logic.task_runner import BaseWorker, TaskRunner
from tests.pure_helpers import FakeDevice, FakeFeature, make_gate
from tests.qt_helpers import (
    FastSimulatedCamera,
    build_test_mainwindow,
    cleanup_module_widget,
    ensure_histogram_worker_stopped,
    make_in_memory_config,
    make_sim_camera_config,
    native_window_roots,
    qt_thread_stopped,
    runner_stopped,
)
from tools import camera_display_characterize as display_diagnostic
from tools.camera_display_characterize import DiagnosticCameraWindow, InstrumentedCameraPanel, validate_args
from ui import discovery_dialog as discovery_mod
from ui import main_window as main_window_module
from ui.camera_widgets import AutoOpWorker, CameraPanel
from ui.main_window import MainWindow


def _build_camera_window(
    qtbot, monkeypatch, config=None, *, disable_lazy_init=True, stub_monitor_thread=True, show=False
):
    return build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=config or make_in_memory_config(),
        disable_lazy_init=disable_lazy_init,
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=stub_monitor_thread,
        stub_vimba=False,
        show=show,
    )


def _vimba_window(qtbot, monkeypatch, system):
    from hardware import camera as camera_module

    monkeypatch.setattr(camera_module, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(
        camera_module, "VmbSystem", type("FakeVmbSystem", (), {"get_instance": staticmethod(lambda: system)})
    )
    monkeypatch.setattr(main_window_module.MainWindow, "_init_ct400_lazy", lambda _s: None)
    cfg = make_in_memory_config(
        cameras={
            "camera-1": CameraConfig(identifier="camera-1", enabled=True, name="Physical fixture", backend="vimba")
        }
    )
    return _build_camera_window(qtbot, monkeypatch, cfg, disable_lazy_init=False, show=True)


def _blocking_vimba_system(entered, release, *, enter_threads=None, exits=None):
    class BlockingSystem:
        def __enter__(self):
            if enter_threads is not None:
                enter_threads.append(threading.get_ident())
            entered.set()
            assert release.wait(timeout=5), "test startup was not released"
            return self

        def __exit__(self, *_a):
            if exits is not None:
                exits.append(True)

    return BlockingSystem()


# =============================================================================
# 1. Vimba Async Startup & Conversion Shutdown Lifecycle
# =============================================================================


def test_vimba_native_startup_does_not_block_gui_and_gates_camera_workers(qtbot, monkeypatch):
    entered, release = make_gate()
    enter_threads, exit_calls, cameras_started = [], [], []
    window = _vimba_window(
        qtbot, monkeypatch, _blocking_vimba_system(entered, release, enter_threads=enter_threads, exits=exit_calls)
    )
    gui_tid = threading.get_ident()
    monkeypatch.setattr(window, "_init_cameras_lazy", lambda: cameras_started.append(True))
    try:
        window._begin_lazy_init()
        qtbot.waitUntil(entered.is_set, timeout=2000)
        assert len(enter_threads) == 1 and enter_threads[0] != gui_tid
        assert window._vimba_init_task is not None and window.vmb_instance is None and not cameras_started
        callbacks: list[str] = []
        QTimer.singleShot(0, lambda: callbacks.append("gui responsive"))
        qtbot.waitUntil(lambda: bool(callbacks), timeout=1000)
        assert not cameras_started
        release.set()
        qtbot.waitUntil(lambda: bool(cameras_started), timeout=3000)
        assert window.vmb_instance is not None and window._vimba_init_task is None and window._init_tasks == set()
        assert cameras_started == [True] and not exit_calls
    finally:
        release.set()
        window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=4000)
    assert exit_calls == [True]


def test_close_during_vimba_startup_defers_native_teardown_and_never_starts_cameras(qtbot, monkeypatch):
    entered, release = make_gate()
    exits, cameras_started = [], []
    window = _vimba_window(qtbot, monkeypatch, _blocking_vimba_system(entered, release, exits=exits))
    monkeypatch.setattr(window, "_init_cameras_lazy", lambda: cameras_started.append(True))
    try:
        window._begin_lazy_init()
        qtbot.waitUntil(entered.is_set, timeout=2000)
        assert window.close() is False and window._pending_init_close and not window._shutdown_complete
        assert exits == [] and not cameras_started
    finally:
        release.set()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)
    assert exits == [True] and cameras_started == [] and window._vimba_init_task is None and window._init_tasks == set()


def test_vimba_startup_failure_is_nonmodal_and_still_initializes_failure_placeholders(qtbot, monkeypatch):
    cameras_started: list[bool] = []

    class FailingSystem:
        def __enter__(self):
            raise RuntimeError("simulated transport-layer failure")

        def __exit__(self, *_a):
            raise AssertionError("failed context was never entered")

    window = _vimba_window(qtbot, monkeypatch, FailingSystem())
    monkeypatch.setattr(window, "_init_cameras_lazy", lambda: cameras_started.append(True))
    window._begin_lazy_init()
    qtbot.waitUntil(lambda: bool(cameras_started), timeout=3000)
    assert window.vmb_instance is None and window._vimba_init_task is None and window._init_tasks == set()
    assert cameras_started == [True] and "Vimba X startup failed" in window.statusBar().currentMessage()
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=4000)


def _block_frame_conversion(monkeypatch, worker, *, events=None):
    entered, release = make_gate()
    orig_process = worker.process_frame

    def blocked(frame):
        entered.set()
        assert release.wait(5)
        if events is not None:
            events.append("conversion-returned")
        return orig_process(frame)

    monkeypatch.setattr(worker, "process_frame", blocked)
    return entered, release


def test_close_retains_blocked_converter_until_native_return(qtbot, monkeypatch):
    panel = CameraPanel(None, "Blocked", CameraConfig(identifier="blocked", name="Blocked"))
    qtbot.addWidget(panel)
    panel.show()
    panel.set_camera(SimulatedCamera("blocked", width=8, height=8))
    worker, thread = panel.conversion_worker, panel.conversion_thread
    worker.is_mono = False
    worker.set_active(True)
    entered, release = _block_frame_conversion(monkeypatch, worker)
    worker.submit_frame(np.zeros((8, 8, 3), dtype=np.uint8))
    qtbot.waitUntil(entered.is_set)
    heartbeat: list[bool] = []
    QTimer.singleShot(0, lambda: heartbeat.append(True))
    try:
        assert not panel.close() and not panel._conversion_shutdown_complete
        assert panel.conversion_worker is worker and thread.isRunning()
        qtbot.waitUntil(lambda: heartbeat == [True])
        assert panel.isVisible()
    finally:
        release.set()
        qtbot.waitUntil(lambda: not thread.isRunning())
    qtbot.waitUntil(lambda: panel._conversion_shutdown_complete)
    assert panel.conversion_worker is None and panel._latest_qimage is None and panel.close()


def test_mainwindow_retains_panel_and_camera_system_during_conversion(qtbot, monkeypatch):
    window = _build_camera_window(qtbot, monkeypatch)
    config = CameraConfig(identifier="blocked", name="Blocked", backend="simulation")
    camera = SimulatedCamera("blocked", width=8, height=8)
    panel = window._create_camera_panel(None, config)
    window.camera_layout.addWidget(panel)
    panel.set_camera(camera)
    window.camera_panels[config.identifier] = panel
    window.cameras.append(camera)
    worker, thread = panel.conversion_worker, panel.conversion_thread
    worker.is_mono = False
    worker.set_active(True)
    events, orig_close = [], camera.close
    entered, release = _block_frame_conversion(monkeypatch, worker, events=events)
    monkeypatch.setattr(camera, "close", lambda: (events.append("producer-stopped"), orig_close())[1])
    monkeypatch.setattr(window, "_cleanup_vimbasystem", lambda: events.append("system-closed"))
    worker.submit_frame(np.zeros((8, 8, 3), dtype=np.uint8))
    qtbot.waitUntil(entered.is_set)
    window.show()
    try:
        assert not window.close()
        qtbot.waitUntil(lambda: panel._conversion_shutdown_requested)
        assert events == ["producer-stopped"] and panel.conversion_worker is worker and thread.isRunning()
        assert window.cameras == [camera] and not window._camera_cleanup_complete and not window.close()
    finally:
        release.set()
        qtbot.waitUntil(lambda: window._shutdown_complete)
    assert events == ["producer-stopped", "conversion-returned", "system-closed"] and not window.cameras


def test_closed_placeholder_rejects_late_camera_assignment(qtbot):
    panel = CameraPanel(None, "Late", CameraConfig(identifier="late", name="Late"))
    qtbot.addWidget(panel)
    assert panel.close()
    panel.set_camera(SimulatedCamera("late", width=8, height=8))
    assert panel.camera is None and panel.conversion_thread is None


# =============================================================================
# 2. Watchdog, Recovery Worker, Auto-Op Ownership & MainWindow Deferred Close
# =============================================================================


def _reset_no_worker_panel(panel: CameraPanel, identifier: str) -> None:
    panel.hide()
    for timer in (panel.watchdog_timer, panel._resize_timer, panel._parameter_update_timer):
        timer.stop()
    if panel.camera is not None:
        try:
            panel.camera.disconnected.disconnect(panel._cancel_pending_parameter_updates)
        except (TypeError, RuntimeError):
            pass
    panel.camera = panel._latest_pixmap = panel._controls_available_state = None
    panel.config = CameraConfig(identifier=identifier, enabled=True, name=identifier.title(), backend="simulation")
    panel.camera_identifier, panel._panel_title = identifier, identifier.title()
    for attr in (
        "_camera_error_active",
        "_automatic_recovery_used",
        "_recovery_active",
        "_recovery_failed",
        "_auto_op_active",
        "_camera_mode_change_active",
        "_panel_closing",
        "_camera_shutdown_prepared",
    ):
        setattr(panel, attr, False)
    panel._pending_parameter_updates.clear()
    panel.exposure_btn.setEnabled(True)
    panel.gain_btn.setEnabled(True)
    panel.clear_status_indicators()
    panel.video_label.setPixmap(QPixmap())
    panel.video_label.setText("")
    panel.video_label.setStyleSheet("background-color: transparent; color: grey;")
    panel._update_control_availability()


@pytest.fixture(scope="module")
def shared_no_worker_panel(qapp):
    prev_roots = native_window_roots(qapp)
    panel = CameraPanel(
        None, "Shared", CameraConfig(identifier="probe", enabled=True, name="Probe", backend="simulation")
    )
    panel._start_conversion_worker = lambda: None  # type: ignore[method-assign]
    try:
        yield panel
    finally:
        _reset_no_worker_panel(panel, "probe")
        cleanup_module_widget(panel, qapp, prev_roots)


def _use_no_worker_panel(panel: CameraPanel, camera: SimulatedCamera) -> CameraPanel:
    _reset_no_worker_panel(panel, camera.identifier)
    panel.set_camera(camera)
    panel.show()
    return panel


def test_watchdog_recovery_latch_and_no_frame_guard(shared_no_worker_panel):
    # 1. Watchdog dispatches recovery request once and disables controls until fresh frame arrives.
    p = _use_no_worker_panel(shared_no_worker_panel, SimulatedCamera(identifier="probe", width=8, height=8))
    reqs = QSignalSpy(p.recovery_requested)
    p.watchdog_timer.timeout.emit()
    assert reqs.count() == 1 and reqs.at(0)[0] == "probe"
    assert p._recovery_active and not p.watchdog_timer.isActive() and not p.controls_container.isEnabled()
    p.recovery_failed("failed")
    p.watchdog_timer.timeout.emit()
    assert reqs.count() == 1 and not p.watchdog_timer.isActive()
    p.process_new_frame_data(np.zeros((8, 8), dtype=np.uint8))
    assert p.watchdog_timer.isActive()
    p.watchdog_timer.timeout.emit()
    assert reqs.count() == 2

    # 2. Recovery success without frames does not retry automatically and marks camera unavailable.
    p2 = _use_no_worker_panel(shared_no_worker_panel, SimulatedCamera(identifier="no-frames", width=8, height=8))
    reqs2 = QSignalSpy(p2.recovery_requested)
    p2.watchdog_timer.timeout.emit()
    p2.recovery_succeeded()
    p2.watchdog_timer.timeout.emit()
    assert reqs2.count() == 1 and p2._recovery_failed and "unavailable" in p2.video_label.text().lower()
    assert not p2.controls_container.isEnabled()


def test_physical_camera_retained_by_gui_has_application_thread_affinity(qtbot, monkeypatch):
    app, observed = QCoreApplication.instance(), {}

    class FakePhysicalCamera(QObject):
        def __init__(self, **kw):
            super().__init__()
            self.identifier, self.camera_name, self.is_mono = kw["identifier"], kw["camera_name"], True
            observed["initial_thread_is_application"] = self.thread() == app.thread()

        def open(self):
            observed["open_thread_name"] = QThread.currentThread().objectName()
            return True

        def close(self):
            return None

    monkeypatch.setattr(camera_init_worker, "VimbaCam", FakePhysicalCamera)
    config = CameraConfig(identifier="physical-probe", enabled=True, name="Physical probe", backend="vimba")
    worker = CameraInitWorker(config.identifier, config)
    results, task = QSignalSpy(worker.camera_initialized), TaskRunner(worker)
    task.worker_thread.setObjectName("camera-init-worker-thread")
    task.start()
    qtbot.waitUntil(lambda: results.count() == 1, timeout=2000)
    assert not observed["initial_thread_is_application"] and observed["open_thread_name"] == "camera-init-worker-thread"
    assert results.at(0)[1].thread() == app.thread()
    qtbot.waitUntil(lambda: runner_stopped(task), timeout=2000)


@pytest.mark.parametrize(
    ("outcome", "expected_ok", "expected_msg"),
    [(True, True, ""), (False, False, "failed"), ("raise", False, "injected recovery exception")],
    ids=["success", "false", "exception"],
)
def test_recovery_worker_emits_truthful_result_task_ref_and_finished_once(outcome, expected_ok, expected_msg):
    identifier = f"worker-{outcome}"
    cam = SimulatedCamera(identifier=identifier, width=8, height=8)
    cam.recover_once = (
        (lambda: (_ for _ in ()).throw(RuntimeError("injected recovery exception")))
        if outcome == "raise"
        else (lambda: outcome)
    )
    worker = CameraRecoveryWorker(cam, identifier)
    task = TaskRunner(worker, auto_start_run=False) if outcome is True else None
    if task is not None:
        worker.task = task
    results, finished = QSignalSpy(worker.recovery_finished), QSignalSpy(worker.finished)
    worker.run()
    assert results.count() == 1 and results.at(0)[0] == identifier and results.at(0)[1] is expected_ok
    assert expected_msg in results.at(0)[2].lower() and results.at(0)[3] is task and finished.count() == 1
    assert worker.task is None


def test_panel_serializes_auto_ops_suppresses_watchdog_and_releases_on_error(
    qtbot, monkeypatch, shared_no_worker_panel
):
    p = _use_no_worker_panel(shared_no_worker_panel, SimulatedCamera(identifier="auto", width=8, height=8))
    started: list[object] = []
    monkeypatch.setattr(p._thread_pool, "start", started.append)
    p.watchdog_timer.start()
    p.recovery_started()
    p._start_auto_op("auto_exposure")
    assert started == []
    p.recovery_failed("recovery active guard probe")
    p.process_new_frame_data(np.zeros((8, 8), dtype=np.uint8))

    p._start_auto_op("auto_exposure")
    p._start_auto_op("auto_gain")
    assert len(started) == 1 and p.auto_operation_active and not p.watchdog_timer.isActive()
    assert not p.exposure_btn.isEnabled() and not p.gain_btn.isEnabled()
    p.handle_auto_finished("auto_exposure")
    assert not p.auto_operation_active and p.watchdog_timer.isActive()

    monkeypatch.setattr("ui.camera_widgets.QTimer.singleShot", lambda *_a: None)
    err_cam = SimulatedCamera(identifier="auto-error", width=8, height=8)
    err_cam.set_auto_exposure_once = lambda: (_ for _ in ()).throw(RuntimeError("injected auto-operation error"))
    p2 = _use_no_worker_panel(shared_no_worker_panel, err_cam)
    p2._auto_op_active = True
    p2.watchdog_timer.stop()
    done = QSignalSpy(p2.auto_operation_finished)
    AutoOpWorker(err_cam, "auto_exposure", p2).run()
    qtbot.waitUntil(lambda: done.count() == 1, timeout=2000)
    assert not p2.auto_operation_active and p2.exposure_btn.isEnabled() and p2.gain_btn.isEnabled()


def test_mainwindow_owns_one_recovery_per_camera_and_defers_close(qtbot, monkeypatch):
    monkeypatch.setattr(CameraPanel, "_start_conversion_worker", lambda _p: None)
    started: list[object] = []

    class FakeThreadSignals(QObject):
        finished = Signal()

    class FakeTaskRunner:
        def __init__(self, worker):
            self.worker, self.worker_thread = worker, FakeThreadSignals()

        def start(self):
            started.append(self)

    window = _build_camera_window(qtbot, monkeypatch)
    cameras = []
    for identifier in ("first", "second"):
        cam = SimulatedCamera(identifier=identifier, width=8, height=8)
        panel = window._create_camera_panel(
            None, CameraConfig(identifier=identifier, enabled=True, name=identifier, backend="simulation")
        )
        panel.set_camera(cam)
        window.camera_panels[identifier] = panel
        cameras.append(cam)
    window.cameras.extend(cameras)

    from ui.shell import camera_controller as camera_ctrl_module

    monkeypatch.setattr(camera_ctrl_module, "TaskRunner", FakeTaskRunner)
    window._request_camera_recovery("first")
    original = window._camera_recovery_tasks["first"]
    window._request_camera_recovery("first")
    window._request_camera_recovery("second")
    assert len(started) == 2 and len(window._camera_recovery_tasks) == 2
    window._on_camera_recovery_result("first", True, "", original)
    assert window._camera_recovery_tasks["first"] is original

    replacement = FakeTaskRunner(CameraRecoveryWorker(cameras[0], "first"))
    window._camera_recovery_tasks["first"] = replacement
    window._on_camera_recovery_thread_finished("first", original)
    assert window._camera_recovery_tasks["first"] is replacement

    scheduled: list[object] = []
    monkeypatch.setattr(main_window_module.QTimer, "singleShot", lambda _d, *a: scheduled.append(a[-1]))
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and window._pending_camera_lifecycle_close

    window._on_camera_recovery_thread_finished("first", replacement)
    assert "first" not in window._camera_recovery_tasks and not scheduled
    window._on_camera_recovery_thread_finished("second", window._camera_recovery_tasks["second"])
    assert not window._camera_recovery_tasks and len(scheduled) == 1


def _assert_deferred_close_waits_for_cleanup(qtbot, monkeypatch, request, identifier, camera=None):
    monkeypatch.setattr(CameraPanel, "_start_conversion_worker", lambda _p: None)
    window = _build_camera_window(qtbot, monkeypatch, stub_monitor_thread=False)
    histogram_thread = window.histogram_control.power_fetch_thread
    request.addfinalizer(lambda: ensure_histogram_worker_stopped(window))
    cfg = CameraConfig(identifier=identifier, enabled=True, name=identifier.title(), backend="simulation")
    panel = window._create_camera_panel(None, cfg)
    cam = camera or SimulatedCamera(identifier=identifier, width=8, height=8)
    panel.set_camera(cam)
    window.camera_panels[cfg.identifier] = panel
    window.cameras.append(cam)
    window._connect_camera_signals(cam, panel)
    cleanup_events, scheduled, orig_cleanup = [], [], window._cleanup_cameras
    monkeypatch.setattr(window, "_cleanup_cameras", lambda: (cleanup_events.append("camera"), orig_cleanup())[1])
    monkeypatch.setattr(window, "_cleanup_vimbasystem", lambda: cleanup_events.append("vimba"))
    monkeypatch.setattr(main_window_module.QTimer, "singleShot", lambda _d, *a: scheduled.append(a[-1]))
    return window, panel, histogram_thread, cleanup_events, scheduled


def _finish_deferred_close_assertions(qtbot, window, histogram_thread, cleanup_events, scheduled):
    assert len(scheduled) == 1 and cleanup_events == []
    scheduled[0]()
    qtbot.waitUntil(lambda: window.histogram_control.shutdown_finished)
    scheduled[-1]()
    assert cleanup_events == ["camera", "vimba"] and qt_thread_stopped(histogram_thread)


def test_mainwindow_defers_shutdown_for_active_auto_operation(qtbot, monkeypatch, request):
    window, panel, histogram_thread, cleanup_events, scheduled = _assert_deferred_close_waits_for_cleanup(
        qtbot, monkeypatch, request, "auto-close"
    )
    panel._auto_op_active = True
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and window._pending_camera_lifecycle_close
    panel.handle_auto_finished("auto_exposure")
    _finish_deferred_close_assertions(qtbot, window, histogram_thread, cleanup_events, scheduled)


def test_shutdown_cancels_and_waits_for_recovery_thread_before_camera_and_vimba_cleanup(qtbot, monkeypatch, request):
    """QT-009 / BLIND-011: _request_camera_recovery marks active & clears stale cancel; close cancels & awaits thread."""
    cam = SimulatedCamera(identifier="gated-recovery", width=8, height=8)
    cam._discovery_cancel_event.set()
    entered, release = make_gate()
    cancelled_in_worker = threading.Event()

    def _cancellable_recovery():
        entered.set()
        if cam._discovery_cancel_event.wait(timeout=5.0):
            cancelled_in_worker.set()
        release.wait(timeout=5.0)
        return False

    cam.recover_once = _cancellable_recovery
    window, panel, histogram_thread, cleanup_events, scheduled = _assert_deferred_close_waits_for_cleanup(
        qtbot, monkeypatch, request, "gated-recovery", camera=cam
    )
    assert panel._recovery_active is False
    window._request_camera_recovery("gated-recovery")
    assert panel._recovery_active is True and not cam._discovery_cancel_event.is_set()
    qtbot.waitUntil(entered.is_set, timeout=5000)

    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and cleanup_events == []
    qtbot.waitUntil(cancelled_in_worker.is_set, timeout=2000)
    assert cleanup_events == []
    release.set()
    qtbot.waitUntil(lambda: "gated-recovery" not in window._camera_recovery_tasks, timeout=5000)
    _finish_deferred_close_assertions(qtbot, window, histogram_thread, cleanup_events, scheduled)


# =============================================================================
# 3. Native Destruction Affinity, TaskRunner Retirement & Simulated Camera
# =============================================================================


class _FinishingWorker(BaseWorker):
    @Slot()
    def run(self):
        self.finished.emit()


@pytest.mark.parametrize("outcome", ["failed", "cancel-before-open", "cancel-after-open", "exception"])
def test_unadopted_camera_native_destruction_returns_to_gui(qtbot, monkeypatch, outcome):
    gui_thread, destroyed_on = get_ident(), []

    class FailedCamera(QObject):
        def __init__(self, **_kw):
            super().__init__()
            self.destroyed.connect(lambda: destroyed_on.append(get_ident()), Qt.ConnectionType.DirectConnection)
            if outcome == "cancel-before-open":
                worker.cancel()

        def open(self):
            if outcome == "exception":
                raise RuntimeError("simulated open failure")
            if outcome == "cancel-after-open":
                worker.cancel()
                return True
            return False

        def close(self):
            pass

    monkeypatch.setattr(camera_init_worker, "VimbaCam", FailedCamera)
    cfg = CameraConfig(identifier="failed-camera", name="Failed camera", backend="vimba")
    worker = CameraInitWorker(cfg.identifier, cfg)
    TaskRunner(worker).start()
    qtbot.waitUntil(lambda: bool(destroyed_on))
    assert destroyed_on == [gui_thread]


def test_task_runner_native_ownership_gui_destruction_queued_command_and_retired_timer(qtbot, qapp, monkeypatch):
    # 1. Native ownership until deferred delete + GUI-thread worker destruction.
    task0 = TaskRunner(_FinishingWorker())
    assert task0.parent() is not None and task0.worker_thread.parent() is task0 and task0.worker.parent() is task0
    assert task0.worker.thread() == qapp.thread()
    task0.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    w1, destroyed_on = _FinishingWorker(), []
    w1.destroyed.connect(
        lambda: destroyed_on.append(QThread.currentThread() == qapp.thread()), Qt.ConnectionType.DirectConnection
    )
    TaskRunner(w1).start()
    qtbot.waitUntil(lambda: bool(destroyed_on))
    assert destroyed_on == [True]

    # 2. Stopped worker does not replay queued commands on GUI thread.
    entered, release = make_gate()
    calls, destroyed = [], []

    class GatedWorker(BaseWorker):
        @Slot()
        def run(self):
            entered.set()
            try:
                assert release.wait(3)
            finally:
                self.finished.emit()

        @Slot()
        def command(self):
            calls.append(QThread.currentThread() == qapp.thread())

    w2 = GatedWorker()
    w2.destroyed.connect(lambda: destroyed.append(True))
    TaskRunner(w2).start()
    try:
        assert entered.wait(2) and QMetaObject.invokeMethod(w2, "command", Qt.ConnectionType.QueuedConnection)
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(destroyed))
    assert calls == []

    # 3. Retired worker QTimer stops and cannot restart work on GUI thread.
    timer_calls, retired = [], []

    class TimerWorker(_FinishingWorker):
        def __init__(self):
            super().__init__()
            self.timer = QTimer(self)
            self.timer.timeout.connect(lambda: timer_calls.append(True))

        @Slot()
        def run(self):
            self.timer.start(1)
            self.finished.emit()

    w3 = TimerWorker()
    t3 = TaskRunner(w3)
    t3.worker_thread.finished.connect(
        lambda: retired.append((w3.timer.isActive(), w3.timer.thread() == qapp.thread())),
        Qt.ConnectionType.QueuedConnection,
    )
    t3.start()
    qtbot.waitUntil(lambda: bool(retired))
    assert retired == [(False, True)] and timer_calls == []

    # 4. Feedback singleShot cancelled safely on native panel destruction.
    panel = CameraPanel(None, "Feedback", CameraConfig(identifier="feedback", name="Feedback"))
    qtbot.addWidget(panel)
    orig_ss = QTimer.singleShot
    monkeypatch.setattr(QTimer, "singleShot", lambda _d, *a: orig_ss(0, *a))
    panel.handle_auto_result("auto_exposure", 100)
    panel.close()
    panel.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(panel)
    QCoreApplication.processEvents()


def test_close_before_startup_timer_and_placeholder_creation_before_workers(qtbot, monkeypatch):
    starts: list[str] = []
    monkeypatch.setattr(MainWindow, "_init_ct400_lazy", lambda _s: starts.append("ct400"))
    monkeypatch.setattr(MainWindow, "_init_cameras_lazy", lambda _s: starts.append("camera"))
    w1 = _build_camera_window(qtbot, monkeypatch, make_sim_camera_config(2), disable_lazy_init=False)
    w1.close()
    qtbot.waitUntil(lambda: w1._shutdown_complete)
    w1._begin_lazy_init()
    assert starts == []

    monkeypatch.undo()
    w2 = _build_camera_window(qtbot, monkeypatch, make_sim_camera_config(2))
    panels_at_start: list[set[str]] = []
    monkeypatch.setattr(TaskRunner, "start", lambda _t: panels_at_start.append(set(w2.camera_panels)))
    w2._init_cameras_lazy()
    assert panels_at_start == [{"simulated-top", "simulated-bottom"}, {"simulated-top", "simulated-bottom"}]
    w2._init_tasks.clear()
    w2.close()


def test_simulated_camera_init_conversion_fps_throttle_and_error_recovery(qtbot, monkeypatch):
    # 1. CameraInitWorker opens SimulatedCamera without Vimba and moves to GUI thread.
    monkeypatch.setattr(camera_module, "VIMBA_AVAILABLE", False)
    cfg = CameraConfig(identifier="sim-top", name="Top", backend="simulation")
    worker = CameraInitWorker(cfg.identifier, cfg)
    initialized = QSignalSpy(worker.camera_initialized)
    TaskRunner(worker).start()
    qtbot.waitUntil(lambda: initialized.count() == 1, timeout=1500)
    inst = initialized.at(0)[1]
    assert isinstance(inst, SimulatedCamera) and inst.camera_name == "Top [SIMULATED]"
    assert inst.thread() == QApplication.instance().thread() and inst.open()
    frames = QSignalSpy(inst.new_frame)
    qtbot.waitUntil(lambda: frames.count() >= 1, timeout=1500)
    assert frames.at(0)[0].shape == (48, 64)
    ft = inst._frame_thread
    inst.close()
    assert ft is not None and not ft.is_alive()

    # 2. Simulated frames reach CameraPanel conversion worker with exact pixel values & clean shutdown.
    cam = FastSimulatedCamera("sim-panel", width=8, height=6)
    panel = CameraPanel(
        None, "Test [SIMULATED]", CameraConfig(identifier="sim-panel", name="Test", backend="simulation")
    )
    qtbot.addWidget(panel)
    panel.show()
    panel.set_camera(cam)
    raw_frames, converted = QSignalSpy(cam.new_frame), QSignalSpy(panel.conversion_worker.image_ready)
    assert cam.open()
    qtbot.waitUntil(lambda: raw_frames.count() >= 2 and converted.count() >= 2, timeout=1500)
    r0, r1, im0 = raw_frames.at(0)[0], raw_frames.at(1)[0], converted.at(0)[0]
    assert cam.frame_buffer.buffer.maxlen == 1 and r0.shape == (6, 8) and r0.dtype == np.uint8
    assert [int(r0[y, x]) for y, x in ((0, 0), (0, 7), (5, 0), (5, 7))] == [24, 88, 152, 216]
    assert [int(r1[y, x]) for y, x in ((0, 0), (0, 7), (5, 0), (5, 7))] == [28, 92, 156, 220]
    assert (
        (im0.width(), im0.height()) == (8, 6) and im0.pixelColor(0, 0).red() == 24 and im0.pixelColor(7, 5).red() == 216
    )
    qtbot.waitUntil(lambda: panel._latest_pixmap is not None)
    ft2 = cam._frame_thread
    cam.close()
    panel.close()
    qtbot.waitUntil(lambda: panel._conversion_shutdown_complete)
    assert not cam.is_streaming and ft2 is not None and not ft2.is_alive() and not panel.conversion_thread.isRunning()

    # 3. FPS signal is throttled below raw frame rate; error stops stream and recovers on reopen.
    fps_cam = SimulatedCamera("sim-fps", width=8, height=6, frame_interval=0.001)
    f_spy, fps_spy = QSignalSpy(fps_cam.new_frame), QSignalSpy(fps_cam.fps_updated)
    vals = iter([None, None, None, 12.5, None])
    fps_cam.frame_monitor.update = lambda: next(vals, None)
    assert fps_cam.open()
    try:
        qtbot.waitUntil(lambda: f_spy.count() >= 5 and fps_spy.count() >= 1, timeout=1500)
        assert f_spy.count() > fps_spy.count() and fps_spy.count() == 1 and fps_spy.at(0)[0] == 12.5
    finally:
        fps_cam.close()

    err_cam = FastSimulatedCamera("sim-recover", fail_after_frames=1)
    errs = QSignalSpy(err_cam.error)
    assert err_cam.open()
    qtbot.waitUntil(lambda: errs.count() >= 1, timeout=1500)
    assert errs.at(0)[0] == "Simulated camera acquisition failure" and not err_cam.is_streaming
    err_cam.fail_after_frames = None
    ok_frames = QSignalSpy(err_cam.new_frame)
    assert err_cam.open()
    qtbot.waitUntil(lambda: ok_frames.count() >= 1, timeout=1500)
    ft3 = err_cam._frame_thread
    err_cam.close()
    assert ft3 is not None and not ft3.is_alive() and not err_cam.is_streaming


# =============================================================================
# 4. Camera Discovery Dialog & MainWindow Teardown Coupling
# =============================================================================


def test_camera_discovery_unavailable_copy_close_escape_and_gui_thread_destruction(qtbot, qapp, monkeypatch):
    """IOP-055 / IOP-006 / QT-001 / BLIND-015: Unavailable copy, close/Escape cancel, and GUI-thread worker teardown."""
    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", False)
    unavail = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(unavail)
    item = unavail.table.item(0, 0)
    assert item is not None and "camera extra" not in item.text().lower() and "vimba x sdk" in item.text().lower()

    # Close button and Escape both cancel discovery and defer destruction cleanly.
    entered, release = make_gate()
    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(
        discovery_mod.VimbaCam,
        "list_cameras",
        staticmethod(lambda *, on_update=None, cancel_event=None: (entered.set(), release.wait(3.0), [])[2]),
    )
    dlg1 = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(dlg1)
    assert entered.wait(timeout=2.0)
    box = dlg1.findChild(QDialogButtonBox)
    assert box is not None
    close_btn = box.button(QDialogButtonBox.StandardButton.Close)
    assert close_btn is not None
    close_btn.click()
    assert dlg1._discovery_cancel_event.is_set() and dlg1.discovery_active
    release.set()
    qtbot.waitUntil(lambda: not dlg1.discovery_active, timeout=3000)

    entered.clear()
    release.clear()
    dlg2 = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(dlg2)
    dlg2.show()
    assert entered.wait(timeout=2.0)
    QTest.keyClick(dlg2, Qt.Key.Key_Escape)
    assert dlg2._discovery_cancel_event.is_set() and dlg2.discovery_active
    release.set()
    qtbot.waitUntil(lambda: not dlg2.discovery_active and not dlg2.isVisible(), timeout=3000)

    # Worker instances are destroyed strictly on GUI thread (2 iterations).
    gui_tid, counts = threading.get_ident(), {"gui": 0, "bg": 0}
    orig_cls = discovery_mod._CameraDiscoveryWorker

    class TrackedWorker(orig_cls):
        def __del__(self):
            counts["gui" if threading.get_ident() == gui_tid else "bg"] += 1

    monkeypatch.setattr(discovery_mod, "_CameraDiscoveryWorker", TrackedWorker)
    for _ in range(2):
        e, r = make_gate()
        monkeypatch.setattr(
            discovery_mod.VimbaCam,
            "list_cameras",
            staticmethod(lambda *, on_update=None, cancel_event=None, _e=e, _r=r: (_e.set(), _r.wait(1.0), [])[2]),
        )
        dlg = discovery_mod.CameraDiscoveryDialog()
        qtbot.addWidget(dlg)
        assert e.wait(timeout=2.0)
        dlg.reject()
        r.set()
        qtbot.waitUntil(lambda d=dlg: not d.discovery_active, timeout=3000)
        dlg.close()
        dlg.deleteLater()

    def _destroyed():
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        return counts["gui"] + counts["bg"] >= 2

    qtbot.waitUntil(_destroyed, timeout=3000)
    assert counts["bg"] == 0 and counts["gui"] >= 2


def test_mainwindow_close_defers_vimba_exit_until_camera_discovery_finishes(qtbot, monkeypatch, tmp_path):
    """IOP-006 / QT-001: MainWindow waits for active discovery retirement before VmbSystem.__exit__."""
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        settings_path=tmp_path / "prefs.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
    )
    vmb_exited, observed, (entered, release) = threading.Event(), [], make_gate()
    window.vmb_instance = SimpleNamespace(__exit__=lambda *_a: vmb_exited.set())
    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(
        discovery_mod.VimbaCam,
        "list_cameras",
        staticmethod(
            lambda *, on_update=None, cancel_event=None: (
                entered.set(),
                release.wait(3.0),
                observed.append(vmb_exited.is_set()),
                [],
            )[3]
        ),
    )
    dialog = discovery_mod.CameraDiscoveryDialog(window)
    assert entered.wait(timeout=2.0)
    try:
        assert window.close() is False and not window._shutdown_complete and not vmb_exited.is_set()
        assert dialog._discovery_cancel_event.is_set()
    finally:
        release.set()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)
    assert observed == [False] and vmb_exited.is_set()


def test_mainwindow_discovery_dialog_delete_later_idle_close_and_post_close_refresh_guard(
    qtbot, qapp, monkeypatch, tmp_path
):
    """IOP-006 / ARCH-007 / F-03: Repeated dialog opens deleteLater; idle dialog closes on MainWindow close & blocks refresh."""
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        settings_path=tmp_path / "prefs.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
    )
    vmb_exited, list_calls, calls_after_exit = threading.Event(), [0], []
    window.vmb_instance = SimpleNamespace(__exit__=lambda *_a: vmb_exited.set())

    def _quick_list(*, on_update=None, cancel_event=None):
        list_calls[0] += 1
        if vmb_exited.is_set():
            calls_after_exit.append(True)
        if on_update is not None:
            on_update([])
        return []

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(_quick_list))

    # 1. Repeated _show_camera_discovery_dialog() calls deleteLater closed dialogs without leaking children.
    with monkeypatch.context() as mp:
        mp.setattr(discovery_mod.CameraDiscoveryDialog, "exec", lambda self: (self.reject(), 0)[1])
        for _ in range(2):
            window._show_camera_discovery_dialog()
    qtbot.waitUntil(
        lambda: (
            qapp.processEvents(),
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete),
            len(window.findChildren(discovery_mod.CameraDiscoveryDialog)) == 0,
        )[2],
        timeout=3000,
    )

    # 2. Idle open dialog closes/disables on MainWindow close and blocks post-exit refreshes & late dialogs.
    calls_before = list_calls[0]
    dialog = discovery_mod.CameraDiscoveryDialog(window)
    dialog.show()
    qtbot.waitUntil(lambda: not dialog.discovery_active and dialog.refresh_button.isEnabled(), timeout=3000)
    assert dialog.isVisible() and list_calls[0] == calls_before + 1

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)
    assert vmb_exited.is_set() and not dialog.isVisible() and not dialog.refresh_button.isEnabled() and dialog._closing
    dialog.refresh_button.click()
    dialog.populate_table()
    assert list_calls[0] == calls_before + 1 and calls_after_exit == [] and not dialog.discovery_active

    late_dialog = discovery_mod.CameraDiscoveryDialog(window)
    assert list_calls[0] == calls_before + 1 and calls_after_exit == []
    assert not late_dialog.discovery_active and not late_dialog.refresh_button.isEnabled()
    late_dialog.deleteLater()


# =============================================================================
# 5. Display Diagnostic Pipeline & Shutdown Lifecycle Tests (PR-15 / W3-02)
# =============================================================================


class _DisplayEnum:
    def __init__(self, name: str):
        self.name = name

    def get_name(self) -> str:
        return self.name


class _DisplayCam(FakeDevice):
    def __init__(self):
        self.operation_log: list[tuple[str, object]] = []
        raw = {
            "Width": (1292, (4, 1292)),
            "Height": (964, (4, 964)),
            "OffsetX": (0, (0, 1288)),
            "OffsetY": (0, (0, 960)),
            "WidthMax": (1292, None),
            "HeightMax": (964, None),
            "AcquisitionFrameRateAbs": (90.0, (1.0, 120.0)),
            "AcquisitionFrameRateEnable": (False, None),
            "AcquisitionMode": (_DisplayEnum("MultiFrame"), None),
            "TriggerMode": (_DisplayEnum("On"), None),
            "ExposureAuto": (_DisplayEnum("Continuous"), None),
            "GainAuto": (_DisplayEnum("Once"), None),
            "Gamma": (0.5, (0.0, 4.0)),
            "PixelFormat": (_DisplayEnum("Mono8"), None),
        }
        enum_names = {"AcquisitionMode", "TriggerMode", "ExposureAuto", "GainAuto", "PixelFormat"}
        feats: dict[str, FakeFeature] = {}
        for name, (val, bounds) in raw.items():
            f = FakeFeature(val, bounds, 1)
            if name == "AcquisitionFrameRateAbs":
                f.get_range = lambda: (1.0, self.rate_maximum())  # type: ignore[method-assign]

            def _set(v, _n=name, _f=f):
                self.operation_log.append((_n, v))
                if _n == "AcquisitionFrameRateAbs":
                    if float(v) > self.rate_maximum():
                        raise ValueError("frame rate is illegal in current configuration")
                    _f.value = float(v)
                elif _n in enum_names:
                    _f.value = _DisplayEnum(str(v))
                else:
                    _f.value = v

            f.set = _set  # type: ignore[method-assign]
            feats[name] = f
        super().__init__(feats, device_id="DEV_TEST")

    def get_model(self) -> str:
        return "Fake camera"

    def rate_maximum(self) -> float:
        return (
            60.0
            if self.features["PixelFormat"].get().get_name() == "RGB8" and self.features["Height"].get() < 964
            else 120.0
        )

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None


def test_display_diagnostic_validates_nan_and_latches_changed_rate_before_write(qapp, monkeypatch, tmp_path):
    del qapp
    args = argparse.Namespace(
        camera_id=["DEV_1"],
        roi=None,
        camera_roi=[],
        maximize_frame_rate_for_roi=False,
        authorize_settings_changes=False,
        duration=float("nan"),
        window_size=(960, 720),
        output=None,
    )
    with pytest.raises(SystemExit):
        validate_args(argparse.ArgumentParser(), args)

    cam = _DisplayCam()
    rate_at_roi_restore: list[float] = []
    orig_h_set = cam.features["Height"].set
    cam.features["Height"].set = (  # type: ignore[method-assign]
        lambda v: (
            rate_at_roi_restore.append(float(cam.features["AcquisitionFrameRateAbs"].get())) if v > 480 else None,
            orig_h_set(v),
        )[1]
    )
    orig_r_set, calls = cam.features["AcquisitionFrameRateAbs"].set, {"n": 0}

    def _mismatch_first_rate(val):
        calls["n"] += 1
        orig_r_set(val)
        if calls["n"] == 1:
            cam.features["AcquisitionFrameRateAbs"].value = float(val) - 1.0

    cam.features["AcquisitionFrameRateAbs"].set = _mismatch_first_rate  # type: ignore[method-assign]

    class _Sig:
        def __init__(self):
            self.slots: list[object] = []

        def connect(self, slot, *_a):
            self.slots.append(slot)

        def disconnect(self, slot):
            self.slots.remove(slot)

    class _FakeDiagCam:
        def __init__(self, identifier, camera_name=None):
            self.identifier, self.device, self.is_streaming, self.is_mono = identifier, None, False, True
            self.frame_monitor = SimpleNamespace(get_fps=lambda: 1.0)
            self.new_frame, self.fps_updated = _Sig(), _Sig()

        def open(self):
            self.device, self.is_streaming = cam, True
            return True

        def get_roi(self):
            return display_diagnostic.read_roi(self.device)

        def get_frame_rate_capability(self):
            return {
                "feature": display_diagnostic.inspect_feature(
                    self.device, display_diagnostic.FEATURE_ALIASES["frame_rate"]
                )
            }

        def close(self):
            self.device, self.is_streaming = None, False

    class _FakeDiagPanel(QWidget):
        def __init__(self, *_a, **_kw):
            super().__init__()
            self.video_label = QLabel(self)
            self.conversion_worker = SimpleNamespace(
                submitted_frames=0, converted_frames=0, coalesced_frames=0, max_pending_frames=0
            )
            self.conversion_thread = None
            self.coalesced_images = self.max_pending_images = 0
            self.accepted_image_timestamps, self.presentation_timestamps, self._latest_pixmap = [], [], object()

        def set_camera(self, c):
            self.camera = c

    system = SimpleNamespace(entered=False, exited=False)
    system.__enter__ = lambda: setattr(system, "entered", True) or system
    system.__exit__ = lambda *_a: setattr(system, "exited", True)
    system.get_instance = lambda: system
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(VmbSystem=system))
    monkeypatch.setattr(display_diagnostic, "wait_for_cameras_by_id", lambda *_a, **_k: {"DEV_TEST": cam})
    monkeypatch.setattr(display_diagnostic, "VimbaCam", _FakeDiagCam)
    monkeypatch.setattr(display_diagnostic, "CameraPanel", _FakeDiagPanel)
    monkeypatch.setattr(display_diagnostic, "InstrumentedCameraPanel", _FakeDiagPanel)

    output = tmp_path / "main-path.json"
    status = display_diagnostic.main(
        [
            "--camera-id",
            "DEV_TEST",
            "--roi",
            "1292x480",
            "--maximize-frame-rate-for-roi",
            "--authorize-settings-changes",
            "--duration",
            "0.01",
            "--output",
            str(output),
        ]
    )
    result = json.loads(output.read_text(encoding="utf-8"))
    assert status != 0 and system.exited and result["measurement_error"] is not None
    assert rate_at_roi_restore and rate_at_roi_restore[0] <= 90.0
    assert result["restoration"]["roi_confirmed"] is True and result["restoration"]["frame_rate_confirmed"] is True


def test_bounded_shutdown_defers_diagnostic_window_and_orders_producers_before_consumers(qapp, qtbot, monkeypatch):
    events: list[str] = []
    cam_ids = ["sim-top", "sim-side"]
    cameras = {cid: SimulatedCamera(cid, width=16, height=12, frame_interval=0.01) for cid in cam_ids}
    panels = {cid: InstrumentedCameraPanel(None, cid, CameraConfig(identifier=cid, name=cid)) for cid in cam_ids}
    for cid in cam_ids:
        panels[cid].set_camera(cameras[cid])
    outer = DiagnosticCameraWindow(list(panels.values()))
    qtbot.addWidget(outer)
    outer.show()

    entered, release = make_gate()
    target = panels[cam_ids[0]]
    assert target.conversion_worker is not None
    orig_proc = target.conversion_worker.process_frame
    monkeypatch.setattr(
        target.conversion_worker, "process_frame", lambda f: (entered.set(), release.wait(2.0), orig_proc(f))[2]
    )

    for cid in cam_ids:
        orig_prep, orig_close = panels[cid].prepare_camera_shutdown, cameras[cid].close
        monkeypatch.setattr(
            panels[cid],
            "prepare_camera_shutdown",
            lambda _c=cid, _o=orig_prep: (events.append(f"prepare:{_c}"), _o())[1],
        )
        monkeypatch.setattr(
            cameras[cid], "close", lambda _c=cid, _o=orig_close: (events.append(f"camera_close:{_c}"), _o())[1]
        )

    outer_close_obs: list[tuple[bool, bool, bool]] = []
    orig_outer_close = outer.close

    def _wrapped_outer_close():
        events.append("outer_close")
        res = orig_outer_close()
        outer_close_obs.append(
            (res, outer.isVisible(), bool(target.conversion_thread and target.conversion_thread.isRunning()))
        )
        return res

    monkeypatch.setattr(outer, "close", _wrapped_outer_close)
    for cam in cameras.values():
        cam.open()
    try:
        assert entered.wait(2.0), "conversion worker never started processing a frame"
        QTimer.singleShot(0, release.set)
        cameras_closed, threads_stopped, cleanup_errors = display_diagnostic._shutdown_display_pipelines(
            qapp, panels=panels, cameras=cameras, outer=outer, timeout_seconds=5.0
        )
    finally:
        release.set()

    # DiagnosticCameraWindow refused close while child converter was busy, then drained cleanly.
    assert outer_close_obs and outer_close_obs[0] == (False, True, True)
    assert (
        cleanup_errors == []
        and cameras_closed == dict.fromkeys(cam_ids, True)
        and threads_stopped == dict.fromkeys(cam_ids, True)
    )
    for cid in cam_ids:
        assert cameras[cid]._frame_thread is None and not cameras[cid].is_streaming
        assert panels[cid]._conversion_shutdown_complete and panels[cid].conversion_thread is not None
        assert not panels[cid].conversion_thread.isRunning()
    assert not outer.isVisible() and outer.close_errors == []
    assert max(events.index(f"prepare:{c}") for c in cam_ids) < min(events.index(f"camera_close:{c}") for c in cam_ids)
    assert max(events.index(f"camera_close:{c}") for c in cam_ids) < events.index("outer_close")

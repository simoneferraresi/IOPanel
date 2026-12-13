"""Qt lifecycle, Vimba async startup, conversion shutdown, recovery watchdog, and simulated camera tests."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from threading import get_ident
from types import SimpleNamespace

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent, QPixmap
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from config_model import CameraConfig
from hardware import camera as camera_module
from hardware import camera_init_worker
from hardware.camera_init_worker import CameraInitWorker
from hardware.camera_recovery_worker import CameraRecoveryWorker
from hardware.simulated_camera import SimulatedCamera
from logic.task_runner import BaseWorker, TaskRunner
from tests.pure_helpers import make_gate
from tests.qt_helpers import (
    FastSimulatedCamera,
    build_test_mainwindow,
    cleanup_module_widget,
    ensure_histogram_worker_stopped,
    make_in_memory_config,
    make_sim_camera_config,
    qt_thread_stopped,
    runner_stopped,
)
from tools import camera_display_characterize as display_diagnostic
from tools.camera_display_characterize import DiagnosticCameraWindow, InstrumentedCameraPanel, validate_args
from tools.qt_test_lifecycle import native_window_roots
from ui import camera_widgets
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
    monkeypatch.setattr(main_window_module, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(
        main_window_module, "VmbSystem", type("FakeVmbSystem", (), {"get_instance": staticmethod(lambda: system)})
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


def test_vimba_native_startup_does_not_block_gui_and_gates_camera_workers(qtbot, monkeypatch):
    entered, release = make_gate()
    enter_threads, exit_calls, cameras_started = [], [], []
    window = _vimba_window(
        qtbot, monkeypatch, _blocking_vimba_system(entered, release, enter_threads=enter_threads, exits=exit_calls)
    )
    gui_thread_id = threading.get_ident()
    monkeypatch.setattr(window, "_init_cameras_lazy", lambda: cameras_started.append(True))
    try:
        window._begin_lazy_init()
        qtbot.waitUntil(entered.is_set, timeout=2000)
        assert len(enter_threads) == 1 and enter_threads[0] != gui_thread_id
        assert window._vimba_init_task is not None and window.vmb_instance is None and not cameras_started
        callbacks = []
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
    cameras_started = []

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


def _block_cvt_color(monkeypatch, *, events=None):
    entered, release = make_gate()
    native_convert = camera_widgets.cv2.cvtColor

    def blocked(*args):
        entered.set()
        assert release.wait(5)
        if events is not None:
            events.append("conversion-returned")
        return native_convert(*args)

    monkeypatch.setattr(camera_widgets.cv2, "cvtColor", blocked)
    return entered, release


def test_close_retains_blocked_converter_until_native_return(qtbot, monkeypatch):
    panel = CameraPanel(None, "Blocked", CameraConfig(identifier="blocked", name="Blocked"))
    qtbot.addWidget(panel)
    panel.show()
    panel.set_camera(SimulatedCamera("blocked", width=8, height=8))
    worker, thread = panel.conversion_worker, panel.conversion_thread
    worker.is_mono = False
    worker.set_active(True)
    entered, release = _block_cvt_color(monkeypatch)
    worker.submit_frame(np.zeros((8, 8, 3), dtype=np.uint8))
    qtbot.waitUntil(entered.is_set)
    heartbeat = []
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
    entered, release = _block_cvt_color(monkeypatch, events=events)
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


def test_placeholder_assignment_watchdog_dispatches_recovery_request(shared_no_worker_panel):
    panel = _use_no_worker_panel(shared_no_worker_panel, SimulatedCamera(identifier="probe", width=8, height=8))
    requests = QSignalSpy(panel.recovery_requested)
    panel.watchdog_timer.timeout.emit()
    assert requests.count() == 1 and requests.at(0)[0] == "probe"
    assert panel._recovery_active and not panel.watchdog_timer.isActive() and not panel.controls_container.isEnabled()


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
    worker = camera_init_worker.CameraInitWorker(config.identifier, config)
    results, task = QSignalSpy(worker.camera_initialized), TaskRunner(worker)
    task.worker_thread.setObjectName("camera-init-worker-thread")
    task.start()
    qtbot.waitUntil(lambda: results.count() == 1, timeout=2000)
    assert not observed["initial_thread_is_application"] and observed["open_thread_name"] == "camera-init-worker-thread"
    assert results.at(0)[1].thread() == app.thread()
    qtbot.waitUntil(lambda: runner_stopped(task), timeout=2000)


def test_watchdog_allows_one_attempt_until_a_fresh_frame(shared_no_worker_panel):
    panel = _use_no_worker_panel(shared_no_worker_panel, SimulatedCamera(identifier="latch", width=8, height=8))
    requests = QSignalSpy(panel.recovery_requested)
    panel.watchdog_timer.timeout.emit()
    panel.recovery_failed("failed")
    panel.watchdog_timer.timeout.emit()
    assert requests.count() == 1 and not panel.watchdog_timer.isActive()
    panel.process_new_frame_data(np.zeros((8, 8), dtype=np.uint8))
    assert panel.watchdog_timer.isActive()
    panel.watchdog_timer.timeout.emit()
    assert requests.count() == 2


def test_success_without_frames_does_not_retry_automatically(shared_no_worker_panel):
    panel = _use_no_worker_panel(shared_no_worker_panel, SimulatedCamera(identifier="no-frames", width=8, height=8))
    requests = QSignalSpy(panel.recovery_requested)
    panel.watchdog_timer.timeout.emit()
    panel.recovery_succeeded()
    panel.watchdog_timer.timeout.emit()
    assert requests.count() == 1 and panel._recovery_failed and "unavailable" in panel.video_label.text().lower()
    assert not panel.controls_container.isEnabled()


@pytest.mark.parametrize(
    ("outcome", "expected_ok", "expected_msg"),
    [(True, True, ""), (False, False, "failed"), ("raise", False, "injected recovery exception")],
    ids=["success", "false", "exception"],
)
def test_recovery_worker_emits_truthful_result_and_finished_once(outcome, expected_ok, expected_msg):
    identifier = f"worker-{outcome}"
    camera = SimulatedCamera(identifier=identifier, width=8, height=8)
    camera.recover_once = (
        (lambda: (_ for _ in ()).throw(RuntimeError("injected recovery exception")))
        if outcome == "raise"
        else (lambda: outcome)
    )
    worker = CameraRecoveryWorker(camera, identifier)
    results, finished = QSignalSpy(worker.recovery_finished), QSignalSpy(worker.finished)
    worker.run()
    assert results.count() == 1 and results.at(0)[0] == identifier and results.at(0)[1] is expected_ok
    assert expected_msg in results.at(0)[2].lower() and results.at(0)[3] is None and finished.count() == 1


def test_recovery_worker_emits_and_clears_task_runner_reference():
    camera = SimulatedCamera(identifier="task-worker", width=8, height=8)
    camera.recover_once = lambda: True
    worker = CameraRecoveryWorker(camera, "task-worker")
    task = TaskRunner(worker, auto_start_run=False)
    worker.task = task
    results, finished = QSignalSpy(worker.recovery_finished), QSignalSpy(worker.finished)
    worker.run()
    assert results.count() == 1 and results.at(0) == ["task-worker", True, "", task]
    assert worker.task is None and finished.count() == 1


def test_panel_serializes_auto_exposure_and_gain_and_suppresses_watchdog(monkeypatch, shared_no_worker_panel):
    panel = _use_no_worker_panel(shared_no_worker_panel, SimulatedCamera(identifier="auto", width=8, height=8))
    started = []
    monkeypatch.setattr(panel._thread_pool, "start", started.append)
    panel.watchdog_timer.start()
    panel.recovery_started()
    panel._start_auto_op("auto_exposure")
    assert started == []
    panel.recovery_failed("recovery active guard probe")
    panel.process_new_frame_data(np.zeros((8, 8), dtype=np.uint8))

    panel._start_auto_op("auto_exposure")
    panel._start_auto_op("auto_gain")
    assert len(started) == 1 and panel.auto_operation_active and not panel.watchdog_timer.isActive()
    assert not panel.exposure_btn.isEnabled() and not panel.gain_btn.isEnabled()

    panel.handle_auto_finished("auto_exposure")
    assert not panel.auto_operation_active and panel.watchdog_timer.isActive()


def test_auto_operation_error_releases_panel_ownership(qtbot, monkeypatch, shared_no_worker_panel):
    monkeypatch.setattr("ui.camera_widgets.QTimer.singleShot", lambda *_a: None)
    camera = SimulatedCamera(identifier="auto-error", width=8, height=8)
    camera.set_auto_exposure_once = lambda: (_ for _ in ()).throw(RuntimeError("injected auto-operation error"))
    panel = _use_no_worker_panel(shared_no_worker_panel, camera)
    panel._auto_op_active = True
    panel.watchdog_timer.stop()
    completion = QSignalSpy(panel.auto_operation_finished)
    AutoOpWorker(camera, "auto_exposure", panel).run()
    qtbot.waitUntil(lambda: completion.count() == 1, timeout=2000)
    assert not panel.auto_operation_active and panel.exposure_btn.isEnabled() and panel.gain_btn.isEnabled()


def test_mainwindow_owns_one_recovery_per_camera_and_defers_close(qtbot, monkeypatch):
    monkeypatch.setattr(CameraPanel, "_start_conversion_worker", lambda _p: None)
    started = []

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
        camera = SimulatedCamera(identifier=identifier, width=8, height=8)
        panel = window._create_camera_panel(
            None, CameraConfig(identifier=identifier, enabled=True, name=identifier, backend="simulation")
        )
        panel.set_camera(camera)
        window.camera_panels[identifier] = panel
        cameras.append(camera)
    window.cameras.extend(cameras)

    monkeypatch.setattr(main_window_module, "TaskRunner", FakeTaskRunner)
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

    scheduled = []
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


def test_shutdown_waits_for_recovery_thread_finished_before_camera_and_vimba_cleanup(qtbot, monkeypatch, request):
    camera = SimulatedCamera(identifier="gated-recovery", width=8, height=8)
    entered, release = make_gate()
    camera.recover_once = lambda: (entered.set() or True) and release.wait(timeout=10)
    window, _panel, histogram_thread, cleanup_events, scheduled = _assert_deferred_close_waits_for_cleanup(
        qtbot, monkeypatch, request, "gated-recovery", camera=camera
    )
    window._request_camera_recovery("gated-recovery")
    qtbot.waitUntil(entered.is_set, timeout=5000)
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and cleanup_events == []
    release.set()
    qtbot.waitUntil(lambda: "gated-recovery" not in window._camera_recovery_tasks, timeout=5000)
    _finish_deferred_close_assertions(qtbot, window, histogram_thread, cleanup_events, scheduled)


def test_mainwindow_request_camera_recovery_marks_panel_active_and_close_cancels_discovery(qtbot, monkeypatch, request):
    """QT-009 / BLIND-011: _request_camera_recovery calls recovery_started(); close cancels discovery."""
    monkeypatch.setattr(CameraPanel, "_start_conversion_worker", lambda _panel: None)
    window = _build_camera_window(qtbot, monkeypatch, stub_monitor_thread=False)
    histogram_thread = window.histogram_control.power_fetch_thread
    request.addfinalizer(lambda: ensure_histogram_worker_stopped(window))

    config = CameraConfig(identifier="cancel-rec", enabled=True, name="CancelRec", backend="simulation")
    camera = SimulatedCamera(identifier=config.identifier, width=8, height=8)
    # Seed a stale cancelled event to verify _request_camera_recovery clears it before starting.
    camera._discovery_cancel_event.set()
    entered = threading.Event()
    cancelled_in_worker = threading.Event()

    def cancellable_recovery():
        entered.set()
        if camera._discovery_cancel_event.wait(timeout=5.0):
            cancelled_in_worker.set()
        return False

    camera.recover_once = cancellable_recovery
    panel = window._create_camera_panel(None, config)
    panel.set_camera(camera)
    window.camera_panels[config.identifier] = panel
    window.cameras.append(camera)
    window._connect_camera_signals(camera, panel)
    monkeypatch.setattr(window, "_cleanup_vimbasystem", lambda: None)

    assert panel._recovery_active is False
    window._request_camera_recovery(config.identifier)
    assert panel._recovery_active is True
    assert not camera._discovery_cancel_event.is_set()
    qtbot.waitUntil(entered.is_set, timeout=3000)

    # Closing the window must immediately set _discovery_cancel_event so recovery exits without waiting.
    window.close()
    qtbot.waitUntil(cancelled_in_worker.is_set, timeout=2000)
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)
    assert qt_thread_stopped(histogram_thread)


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
    worker = camera_init_worker.CameraInitWorker(cfg.identifier, cfg)
    TaskRunner(worker).start()
    qtbot.waitUntil(lambda: bool(destroyed_on))
    assert destroyed_on == [gui_thread]


def test_task_worker_native_destruction_runs_on_owning_gui_thread(qtbot, qapp):
    worker, destroyed_on = _FinishingWorker(), []
    worker.destroyed.connect(
        lambda: destroyed_on.append(QThread.currentThread() == qapp.thread()), Qt.ConnectionType.DirectConnection
    )
    TaskRunner(worker).start()
    qtbot.waitUntil(lambda: bool(destroyed_on))
    assert destroyed_on == [True]


def test_task_runner_has_native_owner_until_deferred_thread_destruction(qapp):
    task = TaskRunner(_FinishingWorker())
    assert task.parent() is not None and task.worker_thread.parent() is task and task.worker.parent() is task
    assert task.worker.thread() == qapp.thread()
    task.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_stopped_worker_does_not_replay_queued_hardware_commands_on_gui(qtbot, qapp):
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

    worker = GatedWorker()
    worker.destroyed.connect(lambda: destroyed.append(True))
    TaskRunner(worker).start()
    try:
        assert entered.wait(2) and QMetaObject.invokeMethod(worker, "command", Qt.ConnectionType.QueuedConnection)
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(destroyed))
    assert calls == []


def test_feedback_callback_is_cancelled_by_native_panel_destruction(qtbot, monkeypatch):
    panel = CameraPanel(None, "Feedback", CameraConfig(identifier="feedback", name="Feedback"))
    qtbot.addWidget(panel)
    orig = QTimer.singleShot
    monkeypatch.setattr(QTimer, "singleShot", lambda _d, *a: orig(0, *a))
    panel.handle_auto_result("auto_exposure", 100)
    panel.close()
    panel.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(panel)
    QCoreApplication.processEvents()


def test_retired_worker_timers_cannot_restart_hardware_work_on_gui(qtbot, qapp):
    calls, retired = [], []

    class TimerWorker(_FinishingWorker):
        def __init__(self):
            super().__init__()
            self.timer = QTimer(self)
            self.timer.timeout.connect(lambda: calls.append(True))

        @Slot()
        def run(self):
            self.timer.start(1)
            self.finished.emit()

    worker = TimerWorker()
    task = TaskRunner(worker)
    task.worker_thread.finished.connect(
        lambda: retired.append((worker.timer.isActive(), worker.timer.thread() == qapp.thread())),
        Qt.ConnectionType.QueuedConnection,
    )
    task.start()
    qtbot.waitUntil(lambda: bool(retired))
    assert retired == [(False, True)] and calls == []


def test_close_before_startup_timer_cannot_initialize_hardware(qtbot, monkeypatch):
    starts = []
    monkeypatch.setattr(MainWindow, "_init_ct400_lazy", lambda _s: starts.append("ct400"))
    monkeypatch.setattr(MainWindow, "_init_cameras_lazy", lambda _s: starts.append("camera"))
    window = _build_camera_window(
        qtbot, monkeypatch, make_sim_camera_config(2), disable_lazy_init=False, stub_monitor_thread=True
    )
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete)
    window._begin_lazy_init()
    assert starts == []


def test_all_camera_placeholders_exist_before_first_worker_starts(qtbot, monkeypatch):
    window = _build_camera_window(qtbot, monkeypatch, make_sim_camera_config(2))
    panels_at_start = []
    monkeypatch.setattr(TaskRunner, "start", lambda _t: panels_at_start.append(set(window.camera_panels)))
    window._init_cameras_lazy()
    assert panels_at_start == [{"simulated-top", "simulated-bottom"}, {"simulated-top", "simulated-bottom"}]
    window._init_tasks.clear()
    window.close()


def test_camera_init_worker_explicitly_opens_simulator_without_vimba(qtbot, monkeypatch):
    monkeypatch.setattr(camera_module, "VIMBA_AVAILABLE", False)
    cfg = CameraConfig(identifier="sim-top", name="Top", backend="simulation")
    worker = CameraInitWorker(cfg.identifier, cfg)
    initialized = QSignalSpy(worker.camera_initialized)
    TaskRunner(worker).start()
    qtbot.waitUntil(lambda: initialized.count() == 1, timeout=1500)
    instance = initialized.at(0)[1]
    assert isinstance(instance, SimulatedCamera) and instance.camera_name == "Top [SIMULATED]"
    assert instance.thread() == QApplication.instance().thread() and instance.open()
    frames = QSignalSpy(instance.new_frame)
    qtbot.waitUntil(lambda: frames.count() >= 1, timeout=1500)
    assert frames.at(0)[0].shape == (48, 64)
    frame_thread = instance._frame_thread
    instance.close()
    assert frame_thread is not None and not frame_thread.is_alive()


def test_simulated_frames_reach_existing_panel_conversion_path(qtbot):
    cam = FastSimulatedCamera("sim-panel", width=8, height=6)
    panel = CameraPanel(
        None, "Test [SIMULATED]", CameraConfig(identifier="sim-panel", name="Test", backend="simulation")
    )
    qtbot.addWidget(panel)
    panel.show()
    panel.set_camera(cam)
    raw_frames, converted_frames = QSignalSpy(cam.new_frame), QSignalSpy(panel.conversion_worker.image_ready)

    assert cam.open()
    qtbot.waitUntil(lambda: raw_frames.count() >= 2 and converted_frames.count() >= 2, timeout=1500)
    first_raw, second_raw, first_image = raw_frames.at(0)[0], raw_frames.at(1)[0], converted_frames.at(0)[0]
    assert cam.frame_buffer.buffer.maxlen == 1 and first_raw.shape == (6, 8) and first_raw.dtype == np.uint8
    assert [int(first_raw[y, x]) for y, x in ((0, 0), (0, 7), (5, 0), (5, 7))] == [24, 88, 152, 216]
    assert [int(second_raw[y, x]) for y, x in ((0, 0), (0, 7), (5, 0), (5, 7))] == [28, 92, 156, 220]
    assert (first_image.width(), first_image.height()) == (8, 6)
    assert first_image.pixelColor(0, 0).red() == 24 and first_image.pixelColor(7, 5).red() == 216

    qtbot.waitUntil(lambda: panel._latest_pixmap is not None)
    frame_thread = cam._frame_thread
    cam.close()
    panel.close()
    qtbot.waitUntil(lambda: panel._conversion_shutdown_complete)
    assert not cam.is_streaming and frame_thread is not None and not frame_thread.is_alive()
    assert not panel.conversion_thread.isRunning()


def test_simulated_fps_signal_is_throttled_below_raw_frame_rate(qtbot):
    cam = SimulatedCamera("sim-fps", width=8, height=6, frame_interval=0.001)
    raw_frames, fps_updates = QSignalSpy(cam.new_frame), QSignalSpy(cam.fps_updated)
    values = iter([None, None, None, 12.5, None])
    cam.frame_monitor.update = lambda: next(values, None)
    assert cam.open()
    try:
        qtbot.waitUntil(lambda: raw_frames.count() >= 5 and fps_updates.count() >= 1, timeout=1500)
        assert raw_frames.count() > fps_updates.count() and fps_updates.count() == 1 and fps_updates.at(0)[0] == 12.5
    finally:
        cam.close()


def test_simulator_error_can_be_recovered_and_closed(qtbot):
    instance = FastSimulatedCamera("sim-recover", fail_after_frames=1)
    errors = QSignalSpy(instance.error)
    assert instance.open()
    qtbot.waitUntil(lambda: errors.count() >= 1, timeout=1500)
    assert errors.at(0)[0] == "Simulated camera acquisition failure" and not instance.is_streaming
    instance.fail_after_frames = None
    frames = QSignalSpy(instance.new_frame)
    assert instance.open()
    qtbot.waitUntil(lambda: frames.count() >= 1, timeout=1500)
    frame_thread = instance._frame_thread
    instance.close()
    assert frame_thread is not None and not frame_thread.is_alive() and not instance.is_streaming


def test_camera_discovery_dialog_unavailable_copy_has_no_camera_extra(qtbot, monkeypatch):
    """IOP-055: Unavailable Vimba copy must not refer to the removed camera extra."""
    from ui import discovery_dialog as discovery_mod

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", False)
    dialog = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(dialog)
    item = dialog.table.item(0, 0)
    assert item is not None
    text = item.text()
    assert "camera extra" not in text.lower()
    assert "vimba x sdk" in text.lower()


def test_camera_discovery_close_button_and_escape_cancel_and_retire_cleanly(qtbot, monkeypatch):
    """IOP-006/QT-001: Close button and Escape must set _discovery_cancel_event and defer destruction."""
    import threading

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QDialogButtonBox

    from ui import discovery_dialog as discovery_mod

    entered = threading.Event()
    release = threading.Event()

    def blocking_list(*, on_update=None, cancel_event=None):
        entered.set()
        release.wait(timeout=3.0)
        return []

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(blocking_list))

    dlg1 = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(dlg1)
    assert entered.wait(timeout=2.0)
    box = dlg1.findChild(QDialogButtonBox)
    assert box is not None
    close_btn = box.button(QDialogButtonBox.StandardButton.Close)
    assert close_btn is not None
    close_btn.click()
    assert dlg1._discovery_cancel_event.is_set()
    assert dlg1.discovery_active
    release.set()
    qtbot.waitUntil(lambda: not dlg1.discovery_active, timeout=3000)

    entered.clear()
    release.clear()
    dlg2 = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(dlg2)
    dlg2.show()
    assert entered.wait(timeout=2.0)
    QTest.keyClick(dlg2, Qt.Key.Key_Escape)
    assert dlg2._discovery_cancel_event.is_set()
    assert dlg2.discovery_active
    release.set()
    qtbot.waitUntil(lambda: not dlg2.discovery_active, timeout=3000)
    qtbot.waitUntil(lambda: not dlg2.isVisible(), timeout=3000)


def test_mainwindow_close_defers_vimba_exit_until_camera_discovery_finishes(qtbot, monkeypatch, tmp_path):
    """IOP-006/QT-001: MainWindow must wait for camera discovery retirement before VmbSystem.__exit__."""
    import threading

    from PySide6.QtCore import QSettings

    from app_settings import AppSettings
    from config_model import AppConfig
    from ui import discovery_dialog as discovery_mod
    from ui import main_window as main_window_module
    from ui import plot_widgets as plot_widgets_module

    monkeypatch.setattr(main_window_module.MainWindow, "_begin_lazy_init", lambda _self: None)
    monkeypatch.setattr(plot_widgets_module, "MATLAB_ENGINE_AVAILABLE", False)
    settings = AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    window = main_window_module.MainWindow(AppConfig(instruments={"ct400_backend": "simulation"}), settings=settings)
    qtbot.addWidget(window)

    vmb_exited = threading.Event()
    observed_exit_during_discovery: list[bool] = []
    entered = threading.Event()
    release = threading.Event()

    class FakeVmb:
        def __exit__(self, *_args):
            vmb_exited.set()

    def blocking_list(*, on_update=None, cancel_event=None):
        entered.set()
        release.wait(timeout=3.0)
        observed_exit_during_discovery.append(vmb_exited.is_set())
        return []

    window.vmb_instance = FakeVmb()
    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(blocking_list))

    dialog = discovery_mod.CameraDiscoveryDialog(window)
    assert entered.wait(timeout=2.0)
    try:
        assert window.close() is False
        assert not window._shutdown_complete
        assert not vmb_exited.is_set()
        assert dialog._discovery_cancel_event.is_set()
    finally:
        release.set()

    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)
    assert observed_exit_during_discovery == [False]
    assert vmb_exited.is_set()


def test_show_camera_discovery_dialog_does_not_leak_dialog_children(qtbot, qapp, monkeypatch, tmp_path):
    """IOP-006/ARCH-007 Pt 2: Repeated _show_camera_discovery_dialog() calls must deleteLater closed dialogs."""
    from PySide6.QtCore import QCoreApplication, QEvent, QSettings

    from app_settings import AppSettings
    from config_model import AppConfig
    from ui import discovery_dialog as discovery_mod
    from ui import main_window as main_window_module
    from ui import plot_widgets as plot_widgets_module

    monkeypatch.setattr(main_window_module.MainWindow, "_begin_lazy_init", lambda _self: None)
    monkeypatch.setattr(plot_widgets_module, "MATLAB_ENGINE_AVAILABLE", False)
    settings = AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    window = main_window_module.MainWindow(AppConfig(instruments={"ct400_backend": "simulation"}), settings=settings)
    qtbot.addWidget(window)
    window.vmb_instance = object()

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(lambda **_kw: []))
    monkeypatch.setattr(discovery_mod.CameraDiscoveryDialog, "exec", lambda self: (self.reject(), 0)[1])

    for _ in range(3):
        window._show_camera_discovery_dialog()

    def _no_dialog_children():
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        return len(window.findChildren(discovery_mod.CameraDiscoveryDialog)) == 0

    qtbot.waitUntil(_no_dialog_children, timeout=3000)


def test_camera_discovery_worker_destroys_only_on_gui_thread(qtbot, qapp, monkeypatch):
    """BLIND-015: TaskRunner + retire_worker_on_thread_finish must destroy discovery workers strictly on GUI thread."""
    import gc
    import threading

    from PySide6.QtCore import QCoreApplication, QEvent

    from ui import discovery_dialog as discovery_mod

    gui_tid = threading.get_ident()
    bg_destroys = 0
    gui_destroys = 0
    orig_worker_cls = discovery_mod._CameraDiscoveryWorker

    class TrackedWorker(orig_worker_cls):
        def __del__(self):
            nonlocal bg_destroys, gui_destroys
            if threading.get_ident() == gui_tid:
                gui_destroys += 1
            else:
                bg_destroys += 1

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod, "_CameraDiscoveryWorker", TrackedWorker)

    for _ in range(5):
        entered = threading.Event()
        release = threading.Event()
        monkeypatch.setattr(
            discovery_mod.VimbaCam,
            "list_cameras",
            staticmethod(
                lambda *, on_update=None, cancel_event=None, e=entered, r=release: (e.set(), r.wait(1.0), [])[2]
            ),
        )
        dlg = discovery_mod.CameraDiscoveryDialog()
        qtbot.addWidget(dlg)
        assert entered.wait(timeout=2.0)
        dlg.reject()
        release.set()
        qtbot.waitUntil(lambda d=dlg: not d.discovery_active, timeout=3000)
        dlg.close()
        dlg.deleteLater()

    def _all_destroyed():
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        return gui_destroys + bg_destroys >= 5

    qtbot.waitUntil(_all_destroyed, timeout=3000)
    assert bg_destroys == 0
    assert gui_destroys >= 5


def test_mainwindow_close_closes_idle_camera_discovery_dialog_and_blocks_post_close_refresh(
    qtbot, monkeypatch, tmp_path
):
    """F-03: Open idle CameraDiscoveryDialog must close/disable on MainWindow close and block post-exit refresh."""
    import threading

    from PySide6.QtCore import QSettings

    from app_settings import AppSettings
    from config_model import AppConfig
    from ui import discovery_dialog as discovery_mod
    from ui import main_window as main_window_module
    from ui import plot_widgets as plot_widgets_module

    monkeypatch.setattr(main_window_module.MainWindow, "_begin_lazy_init", lambda _self: None)
    monkeypatch.setattr(plot_widgets_module, "MATLAB_ENGINE_AVAILABLE", False)
    settings = AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    window = main_window_module.MainWindow(AppConfig(instruments={"ct400_backend": "simulation"}), settings=settings)
    qtbot.addWidget(window)

    vmb_exited = threading.Event()
    list_calls = 0
    calls_after_exit: list[bool] = []

    class FakeVmb:
        def __exit__(self, *_args):
            vmb_exited.set()

    def quick_list(*, on_update=None, cancel_event=None):
        nonlocal list_calls
        list_calls += 1
        if vmb_exited.is_set():
            calls_after_exit.append(True)
        if on_update is not None:
            on_update([])
        return []

    window.vmb_instance = FakeVmb()
    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(quick_list))

    dialog = discovery_mod.CameraDiscoveryDialog(window)
    dialog.show()
    qtbot.waitUntil(lambda: not dialog.discovery_active and dialog.refresh_button.isEnabled(), timeout=3000)
    assert dialog.isVisible()
    assert list_calls == 1

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)

    assert vmb_exited.is_set()
    assert not dialog.isVisible()
    assert not dialog.refresh_button.isEnabled()
    assert dialog._closing is True

    dialog.refresh_button.click()
    dialog.populate_table()
    assert list_calls == 1
    assert calls_after_exit == []
    assert not dialog.discovery_active

    late_dialog = discovery_mod.CameraDiscoveryDialog(window)
    assert list_calls == 1
    assert calls_after_exit == []
    assert not late_dialog.discovery_active
    assert not late_dialog.refresh_button.isEnabled()
    late_dialog.deleteLater()


# =============================================================================
# Display Diagnostic Pipeline & Shutdown Lifecycle Tests (PR-15 / W3-02)
# =============================================================================


class _DisplayEnumEntry:
    def __init__(self, name: str):
        self.name = name

    def get_name(self) -> str:
        return self.name


class _DisplayFakeFeature:
    def __init__(self, cam, name: str, value, minimum=None, maximum=None):
        self.camera = cam
        self.name = name
        self.value = value
        self.minimum = minimum
        self.maximum = maximum
        self.fail_restore = False
        self.readable = True

    def is_readable(self) -> bool:
        return self.readable

    def is_writeable(self) -> bool:
        return True

    def get(self):
        if not self.readable:
            raise RuntimeError("feature is unreadable")
        return self.value

    def get_range(self):
        if self.name == "AcquisitionFrameRateAbs":
            return (1.0, self.camera.rate_maximum())
        if self.minimum is not None and self.maximum is not None:
            return (self.minimum, self.maximum)
        raise RuntimeError("enumeration has no numeric range")

    def get_increment(self) -> int:
        return 1

    def set(self, value):
        self.camera.operation_log.append((self.name, value))
        if self.fail_restore:
            self.fail_restore = False
            raise RuntimeError("injected Gamma write failure")
        if self.name == "AcquisitionFrameRateAbs":
            if float(value) > self.camera.rate_maximum():
                self.camera.illegal_rate_attempts.append(
                    (
                        float(value),
                        self.camera.get_feature_by_name("PixelFormat").get().get_name(),
                        self.camera.get_feature_by_name("Height").get(),
                    )
                )
                raise ValueError("frame rate is illegal in current configuration")
            self.camera.rate_write_log.append(
                (
                    float(value),
                    self.camera.get_feature_by_name("PixelFormat").get().get_name(),
                    self.camera.get_feature_by_name("Height").get(),
                )
            )
            self.value = float(value)
        elif self.name in {"AcquisitionMode", "TriggerMode", "ExposureAuto", "GainAuto", "PixelFormat"}:
            self.value = _DisplayEnumEntry(str(value))
        else:
            self.value = value


class _DisplayFakeGenICamCamera:
    def __init__(self):
        self.rate_write_log = []
        self.illegal_rate_attempts = []
        self.rate_range_heights = []
        self.operation_log = []
        self.features = {}
        values = {
            "Width": (1292, 4, 1292),
            "Height": (964, 4, 964),
            "OffsetX": (0, 0, 1288),
            "OffsetY": (0, 0, 960),
            "WidthMax": (1292, None, None),
            "HeightMax": (964, None, None),
            "AcquisitionFrameRateAbs": (90.0, 1.0, 120.0),
            "AcquisitionFrameRateEnable": (False, None, None),
            "AcquisitionMode": (_DisplayEnumEntry("MultiFrame"), None, None),
            "TriggerMode": (_DisplayEnumEntry("On"), None, None),
            "ExposureAuto": (_DisplayEnumEntry("Continuous"), None, None),
            "GainAuto": (_DisplayEnumEntry("Once"), None, None),
            "Gamma": (0.5, 0.0, 4.0),
            "PixelFormat": (_DisplayEnumEntry("Mono8"), None, None),
            "Gain": (7.0, 0.0, 24.0),
            "ExposureTimeAbs": (1000.0, 10.0, 100000.0),
        }
        for name, (value, minimum, maximum) in values.items():
            self.features[name] = _DisplayFakeFeature(self, name, value, minimum, maximum)

    def get_feature_by_name(self, name: str):
        return self.features[name]

    def get_model(self) -> str:
        return "Fake camera"

    def rate_maximum(self) -> float:
        pixel = self.features["PixelFormat"].get().get_name()
        height = self.features["Height"].get()
        self.rate_range_heights.append(height)
        return 60.0 if pixel == "RGB8" and height < 964 else 120.0


class _DisplayFakeSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot, *_args):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.slots.remove(slot)


class _DisplayFakeDiagnosticPanel(QWidget):
    def __init__(self, *_args, **_kwargs):
        super().__init__()
        self.video_label = QLabel(self)
        self.conversion_worker = SimpleNamespace(
            submitted_frames=0, converted_frames=0, coalesced_frames=0, max_pending_frames=0
        )
        self.conversion_thread = None
        self.coalesced_images = 0
        self.max_pending_images = 0
        self.accepted_image_timestamps = []
        self.presentation_timestamps = []
        self._latest_pixmap = object()

    def set_camera(self, cam):
        self.camera = cam


def _run_fake_display_main(monkeypatch, tmp_path, cam: _DisplayFakeGenICamCamera, *, duration: str = "0.01"):
    camera_states = {"DEV_TEST": cam}

    class _FakeDiagnosticCamera:
        def __init__(self, identifier, camera_name=None):
            self.identifier = identifier
            self.device = None
            self.is_streaming = False
            self.is_mono = True
            self.frame_monitor = SimpleNamespace(get_fps=lambda: 1.0)
            self.new_frame = _DisplayFakeSignal()
            self.fps_updated = _DisplayFakeSignal()

        def open(self):
            self.device = camera_states.get(self.identifier, cam)
            self.is_streaming = True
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
            self.device = None
            self.is_streaming = False

    system = SimpleNamespace(entered=False, exited=False)

    def system_enter():
        system.entered = True
        return system

    def system_exit(*_args):
        system.exited = True

    system.__enter__ = system_enter
    system.__exit__ = system_exit
    system.get_instance = lambda: system

    cam.__enter__ = lambda: cam  # type: ignore[attr-defined]
    cam.__exit__ = lambda *_args: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(VmbSystem=system))
    monkeypatch.setattr(display_diagnostic, "wait_for_cameras_by_id", lambda *_a, **_k: {"DEV_TEST": cam})
    monkeypatch.setattr(display_diagnostic, "VimbaCam", _FakeDiagnosticCamera)
    monkeypatch.setattr(display_diagnostic, "CameraPanel", _DisplayFakeDiagnosticPanel)
    monkeypatch.setattr(display_diagnostic, "InstrumentedCameraPanel", _DisplayFakeDiagnosticPanel)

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
            duration,
            "--output",
            str(output),
        ]
    )
    return status, json.loads(output.read_text(encoding="utf-8")), system


def test_diagnostic_camera_window_defers_close_until_child_panels_finish_conversion(qtbot, monkeypatch):
    cam = SimulatedCamera("diag-defer-close", width=16, height=12, frame_interval=0.01)
    panel = InstrumentedCameraPanel(None, cam.identifier, CameraConfig(identifier=cam.identifier, name=cam.identifier))
    panel.set_camera(cam)
    outer = DiagnosticCameraWindow([panel])
    qtbot.addWidget(outer)
    outer.show()

    entered = threading.Event()
    release = threading.Event()
    assert panel.conversion_worker is not None
    original_process = panel.conversion_worker.process_frame

    def blocking_process(frame):
        entered.set()
        release.wait(2.0)
        original_process(frame)

    monkeypatch.setattr(panel.conversion_worker, "process_frame", blocking_process)
    cam.open()
    try:
        assert entered.wait(2.0), "conversion worker never started processing a frame"
        panel.prepare_camera_shutdown()
        cam.close()

        # Window close MUST be refused while child conversion thread is still running.
        assert outer.close() is False
        assert outer.isVisible()
        assert panel.conversion_thread is not None and panel.conversion_thread.isRunning()
    finally:
        release.set()

    qtbot.waitUntil(
        lambda: (
            not outer.isVisible()
            and panel._conversion_shutdown_complete
            and panel.conversion_thread is not None
            and not panel.conversion_thread.isRunning()
        ),
        timeout=3000,
    )
    assert outer.close_errors == []


def test_main_single_marks_changed_rate_before_setting_rate_and_rejects_nan_duration(qapp, monkeypatch, tmp_path):
    del qapp
    parser = argparse.ArgumentParser()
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
        validate_args(parser, args)

    cam = _DisplayFakeGenICamCamera()
    rate_at_roi_restore: list[float] = []
    original_height_set = cam.features["Height"].set

    def track_height_set(value):
        if value > 480:
            rate_at_roi_restore.append(float(cam.features["AcquisitionFrameRateAbs"].get()))
        return original_height_set(value)

    cam.features["Height"].set = track_height_set
    # Simulate a readback mismatch AFTER the hardware accepted the higher frame rate.
    original_rate_set = cam.features["AcquisitionFrameRateAbs"].set
    rate_calls = {"n": 0}

    def mismatch_on_first_max_rate(value):
        rate_calls["n"] += 1
        original_rate_set(value)
        if rate_calls["n"] == 1:
            cam.features["AcquisitionFrameRateAbs"].value = float(value) - 1.0

    cam.features["AcquisitionFrameRateAbs"].set = mismatch_on_first_max_rate
    status, result, system = _run_fake_display_main(monkeypatch, tmp_path, cam)
    assert status != 0
    assert system.exited
    assert result["measurement_error"] is not None
    # Because changed_rate was latched before writing the rate, restoration lowered the
    # rate back down to <=90.0 before restoring Height=964.
    assert rate_at_roi_restore and rate_at_roi_restore[0] <= 90.0
    assert result["restoration"]["roi_confirmed"] is True
    assert result["restoration"]["frame_rate_confirmed"] is True


@pytest.mark.parametrize("dual_mode", [False, True], ids=["single", "dual"])
def test_bounded_shutdown_helper_orders_producers_before_consumers_with_inflight_conversion(
    qapp, qtbot, monkeypatch, dual_mode
):
    events: list[str] = []
    cam_ids = ["sim-top", "sim-side"] if dual_mode else ["sim-single"]
    cameras = {cid: SimulatedCamera(cid, width=16, height=12, frame_interval=0.01) for cid in cam_ids}
    panels = {cid: InstrumentedCameraPanel(None, cid, CameraConfig(identifier=cid, name=cid)) for cid in cam_ids}
    for cid in cam_ids:
        panels[cid].set_camera(cameras[cid])

    outer = DiagnosticCameraWindow(list(panels.values())) if dual_mode else None
    if outer is not None:
        qtbot.addWidget(outer)
        outer.show()
    else:
        only_panel = panels[cam_ids[0]]
        qtbot.addWidget(only_panel)
        only_panel.show()

    entered = threading.Event()
    release = threading.Event()
    target_panel = panels[cam_ids[0]]
    assert target_panel.conversion_worker is not None
    original_process = target_panel.conversion_worker.process_frame

    def blocking_process(frame):
        entered.set()
        release.wait(2.0)
        original_process(frame)

    monkeypatch.setattr(target_panel.conversion_worker, "process_frame", blocking_process)

    # Record strict prepare -> camera.close -> widget.close ordering.
    for cid in cam_ids:
        panel = panels[cid]
        orig_prepare = panel.prepare_camera_shutdown

        def _wrapped_prepare(_cid=cid, _orig=orig_prepare):
            events.append(f"prepare:{_cid}")
            return _orig()

        monkeypatch.setattr(panel, "prepare_camera_shutdown", _wrapped_prepare)

        cam = cameras[cid]
        orig_cam_close = cam.close

        def _wrapped_cam_close(_cid=cid, _orig=orig_cam_close):
            events.append(f"camera_close:{_cid}")
            return _orig()

        monkeypatch.setattr(cam, "close", _wrapped_cam_close)

    if outer is not None:
        orig_outer_close = outer.close

        def _wrapped_outer_close():
            events.append("outer_close")
            return orig_outer_close()

        monkeypatch.setattr(outer, "close", _wrapped_outer_close)
    else:
        only_panel = panels[cam_ids[0]]
        orig_panel_close = only_panel.close

        def _wrapped_panel_close():
            events.append(f"panel_close:{cam_ids[0]}")
            return orig_panel_close()

        monkeypatch.setattr(only_panel, "close", _wrapped_panel_close)

    for cam in cameras.values():
        cam.open()

    releaser: threading.Thread | None = None
    try:
        assert entered.wait(2.0), "conversion worker never started processing a frame"

        def _release_soon() -> None:
            time.sleep(0.05)
            release.set()

        releaser = threading.Thread(target=_release_soon, daemon=True)
        releaser.start()

        cameras_closed, threads_stopped, cleanup_errors = display_diagnostic._shutdown_display_pipelines(
            qapp,
            panels=panels,
            cameras=cameras,
            outer=outer,
            timeout_seconds=5.0,
        )
    finally:
        release.set()
        if releaser is not None:
            releaser.join(timeout=2.0)

    assert cleanup_errors == []
    assert cameras_closed == {cid: True for cid in cam_ids}
    assert threads_stopped == {cid: True for cid in cam_ids}
    for cid in cam_ids:
        assert cameras[cid]._frame_thread is None
        assert not cameras[cid].is_streaming
        assert panels[cid]._conversion_shutdown_complete is True
        assert panels[cid].conversion_thread is not None
        assert not panels[cid].conversion_thread.isRunning()
    if outer is not None:
        assert not outer.isVisible()
        assert outer.close_errors == []
        close_idx = events.index("outer_close")
    else:
        assert not panels[cam_ids[0]].isVisible()
        close_idx = events.index(f"panel_close:{cam_ids[0]}")

    prepare_indices = [events.index(f"prepare:{cid}") for cid in cam_ids]
    cam_close_indices = [events.index(f"camera_close:{cid}") for cid in cam_ids]
    assert max(prepare_indices) < min(cam_close_indices)
    assert max(cam_close_indices) < close_idx

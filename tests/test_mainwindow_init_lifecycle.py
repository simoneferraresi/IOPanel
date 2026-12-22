"""Consolidated MainWindow deferred-init shutdown and init-worker lifecycle tests."""

from __future__ import annotations

import json
import sys
import time
from threading import Event
from types import SimpleNamespace
from typing import ClassVar

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread
from PySide6.QtGui import QCloseEvent, QGuiApplication
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QWidget

from config_model import AppConfig, CameraConfig
from hardware import ct400_init_worker, piezo_init_worker
from hardware.ct400_init_worker import CT400InitOutcome, CT400InitWorker
from hardware.dummy_ct400 import DummyCT400
from hardware.simulated_camera import SimulatedCamera
from logic.shutdown_coordinator import PendingCloseFlag
from logic.task_runner import BaseWorker, TaskRunner
from tests.qt_helpers import (
    build_test_mainwindow,
    ensure_histogram_worker_stopped,
    make_in_memory_config,
    make_settings,
    module_widget_scope,
    qt_thread_stopped,
    runner_stopped,
    stub_message_boxes,
)
from ui import main_window as main_window_module


def _config(backend: str = "physical") -> AppConfig:
    return make_in_memory_config(ct400_backend=backend)  # type: ignore[arg-type]


def _fresh_window(qtbot, monkeypatch, tmp_path, request=None, *, config=None, stub_monitor_thread=True):
    kw: dict[str, object] = {
        "config": config or _config("simulation"),
        "settings_path": tmp_path / "init-lifecycle.ini",
    }
    if not stub_monitor_thread:
        kw["stub_monitor_thread"] = False
    w = build_test_mainwindow(qtbot, monkeypatch, **kw)
    if request is not None and not stub_monitor_thread:
        request.addfinalizer(lambda: ensure_histogram_worker_stopped(w))
    return w


def _task(w):
    t = TaskRunner(BaseWorker())
    w.shutdown_orchestrator.track_init_task(t)
    return t


def _reset_init_window(w) -> None:
    w.ct400_controller.error_reset_timer.stop()
    w._lazy_init_timer.stop()
    w.services.init_tasks.clear()
    for a in ("ct400_device", "piezo_left", "piezo_right", "ct400_task", "piezo_task"):
        setattr(w, a, None)
    w.ct400_controller.init_tracker.active_init_attempt_id = None
    w.ct400_controller.init_tracker.latest_finished_attempt_id = 0
    w.shutdown_coordinator.set_pending(PendingCloseFlag.INIT, False)
    w.shutdown_coordinator.shutdown_requested = False
    w.piezo_alignment_controller.piezo_discovery_pending = False
    w._lazy_init_started = False
    w.histogram_control.ct400 = None
    w.statusBar().clearMessage()


class _MockPiezo:
    fail_second, fail_disconnect = False, False
    created: ClassVar[list[_MockPiezo]] = []
    ports: ClassVar[list[str]] = []

    @staticmethod
    def find_devices(_p):
        if _MockPiezo.ports:
            return _MockPiezo.ports
        raise AssertionError("Active DLL/COM probing forbidden")

    def __init__(self, _path):
        if self.fail_second and self.created:
            raise RuntimeError("right controller construction failed")
        self.connected, self.disconnected = True, False
        self.created.append(self)

    def is_connected(self):
        return self.connected

    def disconnect(self):
        if self.fail_disconnect:
            raise RuntimeError("left controller disconnect failed")
        self.disconnected, self.connected = True, False


@pytest.fixture(scope="module")
def shared_init_window(qapp, tmp_path_factory):
    def _build():
        s = make_settings(tmp_path_factory.mktemp("mod-init") / "i.ini")
        return build_test_mainwindow(qapp, config=_config("physical"), settings=s, register_qtbot=False)

    with module_widget_scope(qapp, _build) as w:
        yield w


@pytest.fixture
def init_window(shared_init_window):
    _reset_init_window(shared_init_window)
    yield shared_init_window
    _reset_init_window(shared_init_window)


@pytest.mark.parametrize(
    ("backend", "dll_present", "ctor_mode", "expected_state"),
    [
        ("physical", False, "unused", None),
        ("simulation", False, "unused", None),
        ("physical", True, "handled_error", "UNAVAILABLE"),
        ("physical", True, "unexpected_error", None),
    ],
    ids=["missing-dll", "simulation", "handled-error", "unexpected-error"],
)
def test_ct400_init_worker_fallback_outcomes_emit_dummy_and_finished_once(
    monkeypatch, tmp_path, backend, dll_present, ctor_mode, expected_state
):
    worker = CT400InitWorker(_config(backend))
    if backend == "physical" and dll_present:
        dll = tmp_path / "fake.dll"
        dll.touch()
        monkeypatch.setattr(CT400InitWorker, "_find_dll", lambda _w: dll)
        exc = ct400_init_worker.CT400Error("fake init fail") if ctor_mode == "handled_error" else RuntimeError("fake")
        monkeypatch.setattr(ct400_init_worker, "CT400", lambda _p: (_ for _ in ()).throw(exc))
    elif backend == "physical":
        monkeypatch.setattr(worker, "_find_dll", lambda: None)
    results, finished = QSignalSpy(worker.initialization_completed), QSignalSpy(worker.finished)
    worker.run()
    assert results.count() == 1 and isinstance(results.at(0)[0].device, DummyCT400) and finished.count() == 1
    if expected_state is not None:
        assert results.at(0)[0].state_name == expected_state


def test_ct400_missing_dll_stops_taskrunner_thread(qtbot, monkeypatch):
    worker = CT400InitWorker(_config())
    monkeypatch.setattr(worker, "_find_dll", lambda: None)
    results, task = QSignalSpy(worker.initialization_completed), TaskRunner(worker)
    task.start()
    qtbot.waitUntil(lambda: results.count() == 1, timeout=2000)
    qtbot.waitUntil(lambda: runner_stopped(task), timeout=2000)


def test_ct400_successful_fake_constructor_and_stop_before_run(monkeypatch, tmp_path):
    dll_path = tmp_path / "fake.dll"
    dll_path.touch()
    expected_device = object()
    monkeypatch.setattr(CT400InitWorker, "_find_dll", lambda _worker: dll_path)
    monkeypatch.setattr(ct400_init_worker, "CT400", lambda _path: expected_device)
    worker = CT400InitWorker(_config())
    results, finished = QSignalSpy(worker.initialization_completed), QSignalSpy(worker.finished)
    worker.run()
    assert results.count() == 1 and results.at(0)[0].device is expected_device
    assert results.at(0)[0].state_name == "DISCONNECTED" and finished.count() == 1

    cancelled = CT400InitWorker(_config())
    monkeypatch.setattr(cancelled, "_find_dll", lambda: (_ for _ in ()).throw(AssertionError("discovery called")))
    c_results, c_finished = QSignalSpy(cancelled.initialization_completed), QSignalSpy(cancelled.finished)
    cancelled.stop()
    cancelled.run()
    assert c_results.count() == 1 and c_results.at(0)[0].device is None
    assert c_results.at(0)[0].cancelled is True and c_finished.count() == 1


def _cam_cfg(name: str = "late-camera") -> CameraConfig:
    return CameraConfig(
        identifier=name, enabled=True, name=name, backend="simulation", simulation_width=8, simulation_height=8
    )


def _reset_piezo_mock(*, fail_second: bool = False, fail_disconnect: bool = False, ports: list[str] | None = None):
    _MockPiezo.created, _MockPiezo.fail_second, _MockPiezo.fail_disconnect, _MockPiezo.ports = (
        [],
        fail_second,
        fail_disconnect,
        ports or [],
    )


def test_piezo_passive_discovery_and_missing_or_stopped_paths(monkeypatch, tmp_path):
    missing = piezo_init_worker.PiezoInitWorker(_config().instruments)
    m_fail, m_done = QSignalSpy(missing.initialization_failed), QSignalSpy(missing.finished)
    missing.run()
    assert m_fail.count() == 1 and m_done.count() == 1

    dll_path = tmp_path / "fake.dll"
    dll_path.touch()
    stopped = piezo_init_worker.PiezoInitWorker(_config().instruments)
    s_res, s_fail, s_done = (
        QSignalSpy(stopped.piezos_initialized),
        QSignalSpy(stopped.initialization_failed),
        QSignalSpy(stopped.finished),
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            piezo_init_worker, "enumerate_piezo_ports", lambda: (_ for _ in ()).throw(AssertionError("discovery"))
        )
        stopped.stop()
        stopped.run()
    assert s_res.count() == 0 and s_fail.count() == 0 and s_done.count() == 1

    cfg = _config().instruments.model_copy(
        update={"piezo_dll_path": str(dll_path), "piezo_left_serial": "COM3", "piezo_right_serial": "COM5"}
    )
    _reset_piezo_mock()
    monkeypatch.setattr(piezo_init_worker, "PiezoController", _MockPiezo)
    monkeypatch.setattr(
        piezo_init_worker,
        "enumerate_piezo_ports",
        lambda: [SimpleNamespace(device="com3"), SimpleNamespace(device="COM8")],
    )
    w = piezo_init_worker.PiezoInitWorker(cfg)
    results, finished = QSignalSpy(w.piezos_initialized), QSignalSpy(w.finished)
    w.run()
    assert results.count() == 1 and results.at(0)[0] is not None and results.at(0)[1] is None
    assert finished.count() == 1 and len(_MockPiezo.created) == 1
    monkeypatch.setattr(piezo_init_worker, "enumerate_piezo_ports", lambda: (_ for _ in ()).throw(RuntimeError("fake")))
    failing = piezo_init_worker.PiezoInitWorker(cfg)
    f_fail, f_done = QSignalSpy(failing.initialization_failed), QSignalSpy(failing.finished)
    failing.run()
    assert f_fail.count() == 1 and f_done.count() == 1


@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["clean-rollback", "cleanup-failure-logged"])
def test_piezo_right_constructor_failure_cleans_up_left_controller(monkeypatch, tmp_path, caplog, cleanup_fails):
    dll_path = tmp_path / "fake.dll"
    dll_path.touch()
    cfg = _config().instruments.model_copy(
        update={"piezo_dll_path": str(dll_path), "piezo_left_serial": "L", "piezo_right_serial": "R"}
    )
    _reset_piezo_mock(fail_second=True, fail_disconnect=cleanup_fails, ports=["L", "R"])
    monkeypatch.setattr(piezo_init_worker, "PiezoController", _MockPiezo)
    monkeypatch.setattr(
        piezo_init_worker, "enumerate_piezo_ports", lambda: [SimpleNamespace(device="L"), SimpleNamespace(device="R")]
    )
    w = piezo_init_worker.PiezoInitWorker(cfg)
    res, fail, done = QSignalSpy(w.piezos_initialized), QSignalSpy(w.initialization_failed), QSignalSpy(w.finished)
    w.run()
    assert res.count() == 0 and fail.count() == 1 and done.count() == 1
    assert fail.at(0)[0] == "An unexpected error occurred: right controller construction failed"
    if cleanup_fails:
        assert "Failed to clean up partially initialized left Piezo controller" in caplog.text
        assert "left controller disconnect failed" in caplog.text
    else:
        assert _MockPiezo.created[0].disconnected is True


def test_mainwindow_deferred_hardware_startup_and_offline_piezo_skip(monkeypatch, init_window):
    orig_begin = main_window_module.MainWindow.begin_lazy_init
    w = init_window
    for serial, exp in ((None, ["ct400", "camera"]), ("COM3", ["piezo", "ct400", "camera"])):
        calls: list[str] = []
        w._lazy_init_started = False
        w.piezo_task = None
        with monkeypatch.context() as mp:
            mp.setattr(
                w,
                "config",
                make_in_memory_config(instruments_overrides={"piezo_left_serial": serial} if serial else None),
            )
            mp.setattr(w.piezo_alignment_controller, "init_piezos_lazy", lambda calls=calls: calls.append("piezo"))
            mp.setattr(
                w.ct400_controller.init_coordinator, "init_ct400_lazy", lambda calls=calls: calls.append("ct400")
            )
            mp.setattr(w.camera_controller, "init_cameras_lazy", lambda calls=calls: calls.append("camera"))
            mp.setattr(w.camera_controller, "start_vimbasystem", lambda calls=calls: calls.append("vimba"))
            orig_begin(w)
            orig_begin(w)
        assert calls == exp and (serial is not None or w.piezo_task is None)


@pytest.mark.parametrize(
    ("attr", "init_fn"),
    [
        ("ct400_task", lambda w: w.ct400_controller.init_coordinator.init_ct400_lazy()),
        ("piezo_task", lambda w: w.piezo_alignment_controller.init_piezos_lazy()),
    ],
)
def test_mainwindow_clears_finished_init_task_and_refresh_restarts(qtbot, monkeypatch, init_window, attr, init_fn):
    w = init_window
    monkeypatch.setattr(ct400_init_worker.CT400InitWorker, "_find_dll", lambda _self: None)
    stub_message_boxes(monkeypatch)
    try:
        init_fn(w)
        first = getattr(w, attr)
        assert w.services.init_tasks.contains(first)
        destroyed = QSignalSpy(first.worker_thread.destroyed)
        qtbot.waitUntil(lambda: getattr(w, attr) is None, timeout=3000)
        assert not w.services.init_tasks.contains(first)
        qtbot.waitUntil(lambda: destroyed.count() == 1, timeout=3000)
        w._on_refresh_instruments_triggered()
        rep = getattr(w, attr)
        assert rep is not None and rep is not first
        qtbot.waitUntil(lambda: getattr(w, attr) is None and not w.services.init_tasks.has_active, timeout=3000)
    finally:
        qtbot.waitUntil(lambda: not w.services.init_tasks.has_active, timeout=3000)


def test_old_init_task_completion_cannot_clear_newer_task(init_window):
    w, old_task, cur = init_window, object(), TaskRunner(BaseWorker())
    w.ct400_task = w.piezo_task = cur
    w.services.init_tasks.add(cur)
    attempt_id = w.ct400_controller.init_tracker.begin_attempt()
    try:
        w.ct400_controller.init_coordinator.on_init_task_finished(attempt_id - 1, old_task)
        w.piezo_alignment_controller.on_piezo_init_task_finished(old_task)
        w.shutdown_orchestrator.on_init_task_thread_finished(old_task)
        assert w.ct400_task is cur and w.piezo_task is cur and w.services.init_tasks.contains(cur)
        w.ct400_controller.init_coordinator.on_init_task_finished(attempt_id, cur)
        w.piezo_alignment_controller.on_piezo_init_task_finished(cur)
        w.shutdown_orchestrator.on_init_task_thread_finished(cur)
        assert w.ct400_task is None and w.piezo_task is None and not w.services.init_tasks.contains(cur)
    finally:
        cur.deleteLater()


def test_hardware_initialization_tasks_are_registered_before_start(monkeypatch, init_window):
    w, started = init_window, []
    cams = {i: _cam_cfg(i) for i in ("camera-one", "camera-two")}
    monkeypatch.setattr(w, "config", make_in_memory_config(cameras=cams))
    monkeypatch.setattr(
        TaskRunner,
        "start",
        lambda t: started.append(t) if w.services.init_tasks.contains(t) else pytest.fail("unreg"),
    )
    w.ct400_controller.init_coordinator.init_ct400_lazy()
    w.piezo_alignment_controller.init_piezos_lazy()
    w.camera_controller.init_cameras_lazy()
    assert len(started) == 4 and w.ct400_task in started and w.piezo_task in started
    assert all(task in started for task in w.services.init_tasks.snapshot())
    cam_tasks = [t for t in started if t not in {w.ct400_task, w.piezo_task}]
    assert len(cam_tasks) == 2 and all(t.worker.__class__.__name__ == "CameraInitWorker" for t in cam_tasks)
    for task in list(w.services.init_tasks.snapshot()):
        task.worker_thread.finished.emit()
    assert not w.services.init_tasks.has_active


@pytest.mark.parametrize("role", ["ct400", "piezo"])
def test_close_defers_for_ct400_or_piezo_task_without_stopping_thread(qtbot, monkeypatch, request, tmp_path, role):
    w = _fresh_window(qtbot, monkeypatch, tmp_path, request)
    task, calls = _task(w), []
    setattr(w, f"{role}_task", task)
    setattr(w, f"{role}_init_thread", task.worker_thread)
    monkeypatch.setattr(task.worker_thread, "isRunning", lambda: True)
    monkeypatch.setattr(task.worker_thread, "quit", lambda: calls.append("quit"))
    monkeypatch.setattr(task.worker_thread, "wait", lambda *_args: calls.append("wait") or False)
    monkeypatch.setattr(task.worker_thread, "terminate", lambda: calls.append("terminate"))
    event = QCloseEvent()
    w.closeEvent(event)
    assert not event.isAccepted() and w.shutdown_coordinator.is_pending(PendingCloseFlag.INIT) and calls == []
    w.histogram_control.cleanup_worker_thread()
    qtbot.waitUntil(lambda: w.histogram_control.shutdown_finished)
    task.worker_thread.finished.emit()
    qtbot.waitUntil(w.is_shutdown_complete)


def _hook_close_cleanups(w, monkeypatch, *, cam_label="camera", vimba_val="vimba"):
    cams, vimba, sched, orig = [], [], [], w.camera_controller.cleanup_cameras
    monkeypatch.setattr(
        w.camera_controller,
        "cleanup_cameras",
        lambda: (cams.append(cam_label() if callable(cam_label) else cam_label), orig())[1],
    )
    monkeypatch.setattr(w.camera_controller, "cleanup_vimbasystem", lambda: vimba.append(vimba_val))
    monkeypatch.setattr(main_window_module.QTimer, "singleShot", lambda delay, *a: sched.append((delay, a[-1])))
    return cams, vimba, sched


def test_camera_init_defers_cleanup_until_last_thread_finished(qtbot, monkeypatch, request, tmp_path):
    w = _fresh_window(qtbot, monkeypatch, tmp_path, request)
    tasks = [_task(w) for _ in range(3)]
    camera_cleanups, vimba_cleanups, scheduled = _hook_close_cleanups(w, monkeypatch)
    event = QCloseEvent()
    w.closeEvent(event)
    assert not event.isAccepted() and camera_cleanups == [] and vimba_cleanups == []
    tasks[0].worker.finished.emit()
    assert w.services.init_tasks.count == 3 and scheduled == []
    for idx, remaining in ((0, 2), (1, 1), (2, 0)):
        tasks[idx].worker_thread.finished.emit()
        assert w.services.init_tasks.count == remaining and (not remaining or scheduled == [])
    assert len(scheduled) == 1 and scheduled[0][0] == 0
    w.shutdown_orchestrator.on_init_task_thread_finished(tasks[2])
    assert len(scheduled) == 1
    scheduled[0][1]()
    qtbot.waitUntil(lambda: w.histogram_control.shutdown_finished)
    scheduled[-1][1]()
    assert (
        camera_cleanups == ["camera"]
        and vimba_cleanups == ["vimba"]
        and not w.shutdown_coordinator.is_pending(PendingCloseFlag.INIT)
    )


def test_simulated_camera_result_during_pending_close_is_cleaned(qtbot, monkeypatch, request, tmp_path):
    cam_cfg = _cam_cfg("late-camera")
    cfg = make_in_memory_config(cameras={"late-camera": cam_cfg})
    w = _fresh_window(qtbot, monkeypatch, tmp_path, request, config=cfg, stub_monitor_thread=False)
    task = _task(w)
    camera = SimulatedCamera(identifier="late-camera", camera_name="Late camera", width=8, height=8)
    panel = w.camera_controller.create_camera_panel(None, cam_cfg)
    w.camera_panels["late-camera"] = panel
    w.camera_container.layout().addWidget(panel)
    cams, vimba, sched = _hook_close_cleanups(w, monkeypatch, cam_label=lambda: len(w.cameras), vimba_val=True)
    w.show()
    assert not w.close() and w.shutdown_coordinator.is_pending(PendingCloseFlag.INIT) and camera.open()
    w.camera_controller.on_camera_initialized("late-camera", camera, cam_cfg)
    assert w.cameras == [] and not camera.is_streaming and cams == [] and vimba == []
    task.worker_thread.finished.emit()
    assert not w.services.init_tasks.contains(task) and len(sched) == 1 and sched[0][1]() is False
    qtbot.waitUntil(lambda: w.histogram_control.shutdown_finished)
    assert sched[-1][1]() is True and w.cameras == [] and not camera.is_streaming
    assert cams == [0] and vimba == [True] and not w.shutdown_coordinator.is_pending(PendingCloseFlag.INIT)
    assert qt_thread_stopped(w.histogram_control.power_fetch_thread)


def test_refresh_and_direct_init_are_blocked_while_init_close_pending(monkeypatch, init_window):
    window, starts = init_window, []
    window.shutdown_coordinator.set_pending(PendingCloseFlag.INIT, True)
    monkeypatch.setattr(TaskRunner, "start", lambda _task: starts.append("started"))
    window._on_refresh_instruments_triggered()
    window.ct400_controller.init_coordinator.init_ct400_lazy()
    window.piezo_alignment_controller.init_piezos_lazy()
    assert starts == []


class _FakePhysicalCT400:
    handle, close_calls, laser_calls = 1, 0, 0

    def close(self):
        self.close_calls += 1


def test_close_defers_active_ct400_retry_until_terminal_thread_boundary(qtbot, monkeypatch, request, tmp_path):
    entered, release, worker_runs, stop_requests, candidates = Event(), Event(), [], [], []

    class BlockingCT400InitWorker(CT400InitWorker):
        def run(self):
            entered.set()
            release.wait()
            candidates.append(c := _FakePhysicalCT400())
            self._terminal_outcome = CT400InitOutcome(c, "DISCONNECTED", "Fake CT400 initialized.")
            self.initialization_completed.emit(self._terminal_outcome)
            self.finished.emit()
            worker_runs.append("finished")

        def stop(self):
            stop_requests.append("stop")
            super().stop()

    monkeypatch.setattr(ct400_init_worker, "CT400InitWorker", BlockingCT400InitWorker)
    w = _fresh_window(qtbot, monkeypatch, tmp_path, request, config=_config("physical"), stub_monitor_thread=False)
    task_starts, orig_start = [], TaskRunner.start
    monkeypatch.setattr(TaskRunner, "start", lambda t: (task_starts.append(t), orig_start(t))[1])
    w.ct400_controller.init_coordinator.retry_initialization()
    task = w.ct400_task
    assert task is not None and entered.wait(2)
    assert (
        w.close() is False
        and w.shutdown_coordinator.is_pending(PendingCloseFlag.INIT)
        and task.worker_thread.isRunning()
    )
    msg = w.statusBar().currentMessage()
    w.ct400_controller.init_coordinator.retry_initialization()
    assert (
        w.statusBar().currentMessage() == msg
        and task_starts == [task]
        and stop_requests == ["stop"]
        and not worker_runs
    )
    release.set()
    qtbot.waitUntil(lambda: qt_thread_stopped(task.worker_thread), timeout=3000)
    qtbot.waitUntil(lambda: w.shutdown_coordinator.camera_cleanup_complete, timeout=3000)
    c0 = candidates[0]
    assert w.ct400_controller.init_tracker.active_init_attempt_id is None and w.ct400_device is None
    assert c0.close_calls == 1 and c0.laser_calls == 0 and worker_runs == ["finished"]
    assert stop_requests == ["stop"] and qt_thread_stopped(w.histogram_control.power_fetch_thread)


def test_stress_child_error_path_bounded_drain_and_real_mainwindow_cleanup(qapp, monkeypatch, tmp_path, capsys):
    from tools import qt_stall_stress_child as stress_child

    config_path = tmp_path / "simulation.ini"
    config_path.write_text(
        "[App]\nname = Qt stress diagnostic\n\n"
        "[Instruments]\nct400_backend = simulation\nct400_dll_path = unavailable-in-diagnostic.dll\n\n"
        "[Camera:Top]\nidentifier = simulated-top\nenabled = true\nname = Top camera\n"
        "backend = simulation\nsimulation_width = 16\nsimulation_height = 12\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("IOPANEL_QT_STRESS_CONFIG", str(config_path))
    monkeypatch.setenv("IOPANEL_QT_STRESS_CYCLES", "1")
    monkeypatch.setattr(stress_child.ct400_init_worker.CT400InitWorker, "_find_dll", lambda _worker: None)
    monkeypatch.setattr(stress_child.camera_controller.CameraLifecycleController, "start_vimbasystem", lambda _c: None)
    monkeypatch.setattr(stress_child.matlab_fig_export, "MATLAB_ENGINE_AVAILABLE", False)

    # 1) Synthetic _FakeMainWindow error path with multi-pump close drain.
    created: list[SimpleNamespace] = []
    pumps_after_close = 0

    class _FakeMainWindow:
        def __init__(self, _config, *, settings=None) -> None:
            self.tasks = [
                SimpleNamespace(
                    worker_thread=SimpleNamespace(running=True, isRunning=lambda: self.tasks[0].worker_thread.running)
                )
            ]
            self.services = SimpleNamespace(init_tasks=SimpleNamespace(snapshot=lambda: tuple(self.tasks)))
            self.shutdown_done = self.close_called = self.delete_later_called = False
            created.append(self)  # type: ignore[arg-type]

        def show(self) -> None:
            raise RuntimeError("injected cycle failure")

        def close(self) -> bool:
            self.close_called = True
            return False

        def is_shutdown_complete(self) -> bool:
            return self.shutdown_done

        def deleteLater(self) -> None:
            self.delete_later_called = True

    class _AppProxy:
        def processEvents(self) -> None:
            nonlocal pumps_after_close
            qapp.processEvents()
            if created and created[-1].close_called:
                pumps_after_close += 1
                if pumps_after_close >= 3:
                    created[-1].tasks[0].worker_thread.running = False
                    created[-1].shutdown_done = True

    with monkeypatch.context() as mp:
        mp.setattr(stress_child.QApplication, "instance", staticmethod(lambda: _AppProxy()))
        mp.setattr(stress_child.main_window_module, "MainWindow", _FakeMainWindow)
        rc = stress_child.main()

    assert rc == 1 and len(created) == 1
    win = created[0]
    assert win.close_called and win.shutdown_done and not win.tasks[0].worker_thread.isRunning()
    assert pumps_after_close >= 3 and win.delete_later_called
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert any(ev.get("event") == "cycle_failed" and "injected cycle failure" in ev.get("error", "") for ev in events)

    # 2) Real MainWindow post-show failure path runs cleanly in-process via QApplication.instance().
    orig_show = main_window_module.MainWindow.show

    def failing_show(self):
        orig_show(self)
        raise RuntimeError("injected post-show failure")

    with monkeypatch.context() as mp:
        mp.setattr(main_window_module.MainWindow, "show", failing_show)
        rc_real = stress_child.main()
    assert rc_real == 1
    real_events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert any(
        ev.get("event") == "cycle_failed" and "injected post-show failure" in ev.get("error", "") for ev in real_events
    )

    # 3) Bounded drain on stuck thread and deleted-QThread safety.
    pumps, close_calls = [0], [0]

    class _StuckWindow:
        services: ClassVar[SimpleNamespace] = SimpleNamespace(
            init_tasks=SimpleNamespace(
                snapshot=lambda: (SimpleNamespace(worker_thread=SimpleNamespace(isRunning=lambda: True)),)
            )
        )

        def is_shutdown_complete(self) -> bool:
            return False

        def close(self) -> bool:
            close_calls[0] += 1
            return False

    started = time.monotonic()
    completed = stress_child._drain_window_close(
        _StuckWindow(), SimpleNamespace(processEvents=lambda: pumps.__setitem__(0, pumps[0] + 1)), timeout_s=0.02
    )
    assert completed is False and close_calls[0] == 1 and pumps[0] >= 1 and (time.monotonic() - started) < 2.0

    dead_thread = QThread()
    dead_thread.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(dead_thread)
    retired_calls = [0]
    retired = SimpleNamespace(
        services=SimpleNamespace(
            init_tasks=SimpleNamespace(snapshot=lambda: (SimpleNamespace(worker_thread=dead_thread),))
        ),
        is_shutdown_complete=lambda: True,
        close=lambda: (retired_calls.__setitem__(0, retired_calls[0] + 1), True)[1],
    )
    assert stress_child._has_active_init_tasks(retired) is False
    assert stress_child._drain_window_close(retired, qapp, timeout_s=0.5) is True and retired_calls[0] == 1


def test_conftest_double_qapp_and_leaked_qthread_runtime_guards(qapp, qtbot):
    assert QApplication.instance() is qapp
    for app_cls in (QApplication, QGuiApplication, QCoreApplication):
        pat = f"Never construct {app_cls.__name__} directly"
        with pytest.raises(RuntimeError, match=pat):
            app_cls()
        with pytest.raises(RuntimeError, match=pat):
            app_cls([])
        with pytest.raises(RuntimeError, match=pat):
            type.__call__(app_cls, [])

    conftest_mod = sys.modules.get("tests.conftest")
    if conftest_mod is None:
        from tests import conftest as conftest_mod

    class _HoldWorker(BaseWorker):
        pass

    owner = QWidget()
    qtbot.addWidget(owner)
    reparented_runner = TaskRunner(_HoldWorker(), auto_start_run=False)
    reparented_runner.worker_thread.setObjectName("deliberate-reparented-runner")
    reparented_runner.worker_thread.setParent(owner)
    loose_parent = QObject()
    loose_thread = QThread(loose_parent)
    loose_thread.setObjectName("deliberate-loose-thread")

    try:
        reparented_runner.start()
        loose_thread.start()
        legacy_visible = {t.objectName() for t in qapp.findChildren(QThread) if t.isRunning()}
        assert "deliberate-reparented-runner" not in legacy_visible and "deliberate-loose-thread" not in legacy_visible
        detected = conftest_mod._find_leaked_qthreads(qapp)
        assert "deliberate-reparented-runner" in detected and "deliberate-loose-thread" in detected
    finally:
        reparented_runner.stop()
        loose_thread.quit()
        assert loose_thread.wait(2000)
        qtbot.waitUntil(
            lambda: (
                not shiboken6.isValid(reparented_runner.worker_thread)
                or not reparented_runner.worker_thread.isRunning()
            ),
            timeout=3000,
        )
    assert conftest_mod._find_leaked_qthreads(qapp) == []

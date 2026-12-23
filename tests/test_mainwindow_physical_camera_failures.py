import threading

from PySide6.QtGui import QCloseEvent

from hardware import camera as camera_module
from hardware import camera_init_worker
from hardware.simulated_camera import SimulatedCamera
from logic.config_model import CameraConfig
from logic.shutdown_coordinator import PendingCloseFlag
from logic.task_runner import TaskRunner
from tests.qt_helpers import (
    FastSimulatedCamera,
    build_test_mainwindow,
    make_in_memory_config,
    runner_stopped,
)
from ui import ct400_init_coordinator
from ui.shell import camera_controller


def _build_cam_window(qtbot, monkeypatch, config, *, disable_lazy_init=True, show=False):
    kw: dict[str, object] = {"stub_vimba": False}
    if not disable_lazy_init:
        kw["disable_lazy_init"] = False
    if show:
        kw["show"] = True
    return build_test_mainwindow(qtbot, monkeypatch, config=config, **kw)


def _start_with_config(qtbot, monkeypatch, cameras, *, show=False):
    config = make_in_memory_config(
        instruments_overrides={"ct400_dll_path": "unavailable-in-test-environment.dll"},
        cameras=cameras,
        app_name="Camera failure integration test",
    )
    monkeypatch.setattr(camera_init_worker, "SimulatedCamera", FastSimulatedCamera)
    vimba_start_attempts = []
    monkeypatch.setattr(
        camera_controller.CameraLifecycleController,
        "start_vimbasystem",
        lambda c: (vimba_start_attempts.append(True), c.init_cameras_lazy())[1],
    )
    return _build_cam_window(qtbot, monkeypatch, config, disable_lazy_init=False, show=show), vimba_start_attempts


def _wait_for_camera_tasks(qtbot, window):
    qtbot.waitUntil(lambda: all(runner_stopped(task) for task in window.services.init_tasks.snapshot()), timeout=4000)


def test_mainwindow_reports_configured_camera_when_vimba_is_unavailable(qtbot, monkeypatch):
    monkeypatch.setattr(camera_module, "VIMBA_AVAILABLE", False)
    window, vimba_start_attempts = _start_with_config(
        qtbot,
        monkeypatch,
        {"physical-camera-1": {"enabled": True, "name": "Lab camera"}},
    )
    qtbot.waitUntil(lambda: "physical-camera-1" in window.camera_panels, timeout=4000)
    qtbot.waitUntil(
        lambda: "Failed to Open" in window.camera_panels["physical-camera-1"].video_label.text(), timeout=4000
    )
    _wait_for_camera_tasks(qtbot, window)

    assert vimba_start_attempts == [True] and not window.cameras
    label_text = window.camera_panels["physical-camera-1"].video_label.text()
    assert "Lab camera" in label_text and "[SIMULATED]" not in label_text
    window.close()


def test_mainwindow_keeps_simulated_camera_when_physical_initialization_fails(qtbot, monkeypatch):
    monkeypatch.setattr(camera_module, "VIMBA_AVAILABLE", True)
    open_attempts = []

    def fail_physical_open(camera):
        open_attempts.append(camera.identifier)
        camera.error.emit("injected physical camera open failure")
        return False

    monkeypatch.setattr(camera_module.VimbaCam, "open", fail_physical_open)
    window, vimba_start_attempts = _start_with_config(
        qtbot,
        monkeypatch,
        {
            "simulated-top": {
                "enabled": True,
                "name": "Simulated top",
                "backend": "simulation",
                "simulation_width": 16,
                "simulation_height": 12,
            },
            "physical-camera-2": {"enabled": True, "name": "Physical camera"},
        },
        show=True,
    )
    qtbot.waitUntil(lambda: len(window.cameras) == 1, timeout=4000)
    qtbot.waitUntil(
        lambda: "Failed to Open" in window.camera_panels["physical-camera-2"].video_label.text(), timeout=4000
    )
    _wait_for_camera_tasks(qtbot, window)

    assert vimba_start_attempts == [True] and open_attempts == ["physical-camera-2"] and len(window.cameras) == 1
    assert isinstance(window.cameras[0], SimulatedCamera)
    assert "[SIMULATED]" in window.camera_panels["simulated-top"].title_label.text()
    assert "Physical camera" in window.camera_panels["physical-camera-2"].video_label.text()
    qtbot.waitUntil(window.camera_panels["simulated-top"].has_rendered_frame, timeout=2000)
    pm = window.camera_panels["simulated-top"].display_bridge.get_compat_pixmap()
    assert pm is not None and not pm.isNull()

    frame_thread = window.cameras[0].frame_thread
    window.close()
    qtbot.waitUntil(lambda: not frame_thread.is_alive(), timeout=1500)
    qtbot.waitUntil(window.is_shutdown_complete, timeout=5000)
    assert not window.cameras


def test_close_cancels_camera_init_while_discovery_is_waiting(qtbot, monkeypatch):
    poll_started = threading.Event()

    class FakeVmbSystem:
        @staticmethod
        def get_instance():
            return type("FakeSystem", (), {"get_all_cameras": lambda _s: (poll_started.set(), [])[1]})()

    monkeypatch.setattr(camera_module, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(camera_module, "VmbSystem", FakeVmbSystem)
    window = _build_cam_window(qtbot, monkeypatch, make_in_memory_config(ct400_backend="simulation"))
    config = CameraConfig(identifier="physical-wait", name="Physical wait")
    worker = camera_init_worker.CameraInitWorker(config.identifier, config)
    initialized = []
    worker.camera_initialized.connect(lambda *args: initialized.append(args))
    task = TaskRunner(worker)
    window.shutdown_orchestrator.track_init_task(task)
    task.start()

    qtbot.waitUntil(poll_started.is_set, timeout=1500)
    event = QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and worker._cancel_event.is_set()
    qtbot.waitUntil(
        lambda: not window.services.init_tasks.contains(task) and window.shutdown_coordinator.camera_cleanup_complete,
        timeout=3000,
    )
    assert (
        runner_stopped(task) and not window.shutdown_coordinator.is_pending(PendingCloseFlag.INIT) and initialized == []
    )


def test_mainwindow_starts_offline_with_all_cameras_disabled(qtbot, monkeypatch):
    config = make_in_memory_config(
        cameras={"disabled-camera": {"enabled": False, "name": "Disabled camera", "backend": "vimba"}},
        app_name="Disabled cameras startup test",
    )
    monkeypatch.setattr(ct400_init_coordinator.CT400InitCoordinator, "init_ct400_lazy", lambda _c: None)
    monkeypatch.setattr(
        camera_controller.CameraLifecycleController,
        "start_vimbasystem",
        lambda _c: (_ for _ in ()).throw(AssertionError("Vimba must not start")),
    )
    from hardware import camera_init_worker as camera_init_worker_module

    monkeypatch.setattr(
        camera_init_worker_module,
        "CameraInitWorker",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("camera worker must not start")),
    )

    window = _build_cam_window(qtbot, monkeypatch, config, disable_lazy_init=False)
    qtbot.waitUntil(
        lambda: any(a.text() == "No enabled cameras found in config" for a in window.cameras_menu.actions()),
        timeout=2000,
    )
    placeholder = next(a for a in window.cameras_menu.actions() if a.text() == "No enabled cameras found in config")
    assert not placeholder.isEnabled() and not window.services.init_tasks.has_active
    window.close()

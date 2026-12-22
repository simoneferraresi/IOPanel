"""End-to-end MainWindow simulated-camera streaming, watchdog recovery, and cleanup integration tests."""

from __future__ import annotations

import threading

import numpy as np
import shiboken6
from PySide6.QtCore import QCoreApplication
from PySide6.QtTest import QSignalSpy

from hardware import camera_init_worker
from hardware.camera_capabilities import ROI
from hardware.dummy_ct400 import DummyCT400
from hardware.simulated_camera import SimulatedCamera
from logic.ct400_state_machine import CT400OperationState
from logic.matlab_engine_manager import MatlabEngineState
from tests.qt_helpers import FastSimulatedCamera, build_test_mainwindow, make_sim_camera_config, runner_stopped
from ui import camera_widgets as camera_widgets_module
from ui.shell import camera_controller


def _start_main_window(
    qtbot,
    monkeypatch,
    tmp_path,
    fail_after_frames=None,
    camera_count=1,
    *,
    stub_log_console=True,
    show=True,
):
    config = make_sim_camera_config(camera_count)
    vimba_starts: list[bool] = []
    monkeypatch.setattr(
        camera_controller.CameraLifecycleController, "start_vimbasystem", lambda _c: vimba_starts.append(True)
    )
    observed_errors: list[QSignalSpy] = []
    connect = camera_controller.CameraLifecycleController.connect_camera_signals
    monkeypatch.setattr(
        camera_controller.CameraLifecycleController,
        "connect_camera_signals",
        lambda c, cam, p: (observed_errors.append(QSignalSpy(cam.error)), connect(c, cam, p)),
    )
    cam_cls = (
        FastSimulatedCamera
        if fail_after_frames is None
        else lambda *a, **kw: FastSimulatedCamera(*a, fail_after_frames=fail_after_frames, **kw)
    )
    monkeypatch.setattr(camera_init_worker, "SimulatedCamera", cam_cls)
    kw: dict[str, object] = {"disable_lazy_init": False, "stub_vimba": False}
    if not stub_log_console:
        kw["stub_log_console"] = False
    if show:
        kw["show"] = True
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=config,
        settings_path=tmp_path / "simulation-ui.ini",
        **kw,
    )
    window.integration_observed_errors = observed_errors  # type: ignore[attr-defined]
    qtbot.waitUntil(lambda: window._lazy_init_started and len(window.cameras) == camera_count, timeout=4000)
    qtbot.waitUntil(lambda: isinstance(window.ct400_device, DummyCT400), timeout=4000)
    if camera_count == 0:
        assert window.camera_panels == {} and not window.services.init_tasks.has_active
    qtbot.waitUntil(lambda: all(runner_stopped(task) for task in window.services.init_tasks.snapshot()), timeout=4000)
    assert not vimba_starts
    return window


def _close_window_and_check_cleanup(window, qtbot):
    cameras, panels = list(window.cameras), list(window.camera_panels.values())
    frame_threads = [c._frame_thread for c in cameras]
    ct400_task = window.ct400_task
    window.close()
    qtbot.waitUntil(window.is_shutdown_complete)
    assert all(t is not None for t in frame_threads)
    qtbot.waitUntil(lambda: all(not t.is_alive() for t in frame_threads), timeout=1500)
    assert all(not c.is_streaming for c in cameras) and not window.cameras
    assert runner_stopped(ct400_task) and all(runner_stopped(task) for task in window.services.init_tasks.snapshot())
    assert all(not shiboken6.isValid(p.conversion_thread) or not p.conversion_thread.isRunning() for p in panels)
    window.close()
    assert not window.cameras and all(not t.is_alive() for t in frame_threads)


def test_mainwindow_loads_simulation_frames_and_tracks_global_status_lifecycle(qtbot, monkeypatch, tmp_path):
    window = _start_main_window(qtbot, monkeypatch, tmp_path, camera_count=2, stub_log_console=False)
    camera_instance = window.cameras[0]
    panel = window.camera_panels[camera_instance.identifier]
    raw_frames = QSignalSpy(camera_instance.new_frame)

    assert isinstance(camera_instance, SimulatedCamera) and "[SIMULATED]" in panel.title_label.text()
    cameras_menu = next(a.menu() for a in window.menuBar().actions() if a.text().replace("&", "") == "Cameras")
    camera_actions = [a.text() for a in cameras_menu.actions() if a.isVisible()]
    assert any("Discover Cameras" in label for label in camera_actions) and not any(
        "Controls" in label for label in camera_actions
    )

    qtbot.waitUntil(lambda: raw_frames.count() >= 2, timeout=2000)
    first, second = raw_frames.at(0)[0], raw_frames.at(1)[0]
    assert first.shape == second.shape == (12, 16) and first.dtype == second.dtype == np.uint8
    assert np.array_equal(second, (first.astype(np.uint16) + 4).astype(np.uint8))

    qtbot.waitUntil(panel.has_rendered_frame, timeout=2000)
    latest_pm = panel.display_bridge.get_compat_pixmap()
    assert latest_pm is not None and not latest_pm.isNull() and (latest_pm.width(), latest_pm.height()) == (16, 12)
    displayed = latest_pm.toImage()
    assert displayed.pixelColor(15, 0).red() - displayed.pixelColor(0, 0).red() == 64
    assert panel.video_label.pixmap() is not None and not panel.video_label.pixmap().isNull()

    # Global status lifecycle without triggering MATLAB startup or hardware commands.
    manager = window.plot_widget.matlab_engine_manager
    monkeypatch.setattr(manager, "request_engine", lambda: (_ for _ in ()).throw(AssertionError("no MATLAB startup")))
    window.chrome_controller.refresh_global_status()
    assert window.ct400_status_label.text() == "CT400: SIMULATED"
    assert window.cameras_status_label.text() == "Cameras: Simulated"
    assert window.activity_status_label.text() == "Activity: Idle"
    for state, label in (
        (MatlabEngineState.STARTING, "MATLAB: Starting"),
        (MatlabEngineState.FAILED, "MATLAB: Failed"),
    ):
        manager._set_state(state)
        assert window.matlab_status_label.text() == label
    for op, expected in (
        (CT400OperationState.SCANNING, "Activity: Scanning"),
        (CT400OperationState.MONITORING, "Activity: Monitoring"),
        (CT400OperationState.ALIGNMENT, "Activity: Aligning"),
        (CT400OperationState.IDLE, "Activity: Idle"),
    ):
        if window.ct400_connection_snapshot().operation_state_name != "IDLE":
            window.ct400_controller.set_operation_state(CT400OperationState.IDLE)
        window.ct400_controller.set_operation_state(op)
        assert window.activity_status_label.text() == expected

    panel.recovery_started()
    assert (
        window.cameras_status_label.text() == "Cameras: Recovering"
        and window.cameras_status_label.property("status") == "busy"
    )
    panel.recovery_failed("test failure")
    assert window.cameras_status_label.text() == "Cameras: Mixed"
    panel.recovery_succeeded()
    panel.process_new_frame_data()
    assert window.cameras_status_label.text() == "Cameras: Simulated"

    _close_window_and_check_cleanup(window, qtbot)
    assert not window.log_console._timer.isActive() and not window.log_console_dock.isVisible()


def test_mainwindow_closes_each_panel_once_after_stopping_its_camera(qtbot, monkeypatch, tmp_path):
    window = _start_main_window(qtbot, monkeypatch, tmp_path, camera_count=2, show=False)
    cameras = {c.identifier: c for c in window.cameras}
    observed: list[tuple[str, bool, bool, bool]] = []
    from ui import camera_widgets as camera_widgets_module

    original_close_event = camera_widgets_module.CameraPanel.closeEvent

    def record_close_event(panel, event):
        cam = panel.camera
        t = cam._frame_thread
        observed.append(
            (
                panel.camera_identifier,
                not cam.is_streaming,
                t is None or not t.is_alive(),
                panel.is_conversion_shutdown_complete,
            )
        )
        original_close_event(panel, event)

    monkeypatch.setattr(camera_widgets_module.CameraPanel, "closeEvent", record_close_event)
    top, side = window.camera_panels["simulated-top"], window.camera_panels["simulated-bottom"]
    window.close()
    window.close()
    qtbot.waitUntil(window.is_shutdown_complete)
    assert observed == [(top.camera_identifier, True, True, True), (side.camera_identifier, True, True, True)]
    assert not any(c.is_streaming for c in cameras.values())
    assert top.is_conversion_shutdown_complete and side.is_conversion_shutdown_complete
    for p in (top, side):
        assert not shiboken6.isValid(p.conversion_thread) or not p.conversion_thread.isRunning()


def test_camera_cleanup_attempts_peer_after_one_close_failure(qtbot, monkeypatch, tmp_path):
    window = _start_main_window(qtbot, monkeypatch, tmp_path, camera_count=2, show=False)
    first, second = window.cameras
    orig_first, orig_second = first.close, second.close
    attempts: list[str] = []

    def failing_close():
        attempts.append(first.identifier)
        orig_first()
        raise RuntimeError("injected close failure after producer stopped")

    monkeypatch.setattr(first, "close", failing_close)
    monkeypatch.setattr(second, "close", lambda: (attempts.append(second.identifier), orig_second())[1])
    panels = list(window.camera_panels.values())
    window.camera_controller.cleanup_cameras()
    qtbot.waitUntil(lambda: window.shutdown_coordinator.camera_cleanup_complete)
    assert attempts == [first.identifier, second.identifier] and all(not c._frame_thread for c in (first, second))
    assert all(
        p.conversion_thread is not None
        and (not shiboken6.isValid(p.conversion_thread) or not p.conversion_thread.isRunning())
        for p in panels
    )
    window.close()


def test_mainwindow_displays_camera_error_recovers_and_shuts_down(qtbot, monkeypatch, tmp_path):
    window = _start_main_window(qtbot, monkeypatch, tmp_path, fail_after_frames=1, show=True)
    camera_instance = window.cameras[0]
    panel = window.camera_panels[camera_instance.identifier]
    assert camera_instance.fail_after_frames == 1

    error_spy = window.integration_observed_errors[0]
    qtbot.waitUntil(lambda: error_spy.count() >= 1, timeout=2500)
    qtbot.waitUntil(lambda: panel.recovery_state.camera_error_active, timeout=1000)
    assert panel.video_label.text() == "Simulated camera acquisition failure" and not camera_instance.is_streaming

    camera_instance.fail_after_frames = None
    recovered_frames = QSignalSpy(camera_instance.new_frame)
    assert camera_instance.open()
    qtbot.waitUntil(lambda: recovered_frames.count() >= 1, timeout=2000)
    qtbot.waitUntil(panel.has_rendered_frame, timeout=2000)
    rec_pm = panel.display_bridge.get_compat_pixmap()
    assert rec_pm is not None and not rec_pm.isNull()
    _close_window_and_check_cleanup(window, qtbot)


def test_simulated_acquisition_failure_recovers_once_through_watchdog(qtbot, monkeypatch, tmp_path):
    window = _start_main_window(qtbot, monkeypatch, tmp_path, show=True)
    camera_instance = window.cameras[0]
    panel = window.camera_panels[camera_instance.identifier]
    recovery_requests = QSignalSpy(panel.recovery_requested)
    panel.recovery_requested.connect(
        lambda _cid: panel.watchdog_timer.setInterval(camera_widgets_module.CAMERA_WATCHDOG_INTERVAL_MS)
    )
    recovered, orig_open = threading.Event(), camera_instance.open
    monkeypatch.setattr(
        camera_instance,
        "open",
        lambda: (setattr(camera_instance, "fail_after_frames", None), recovered.set(), orig_open())[2],
    )
    camera_instance.fail_after_frames = 1
    qtbot.waitUntil(lambda: panel.recovery_state.camera_error_active and not camera_instance.is_streaming, timeout=2500)
    assert recovery_requests.count() == 0 and panel.watchdog_timer.isActive()
    panel.watchdog_timer.start(20)

    qtbot.waitUntil(recovered.is_set, timeout=3000)
    resumed_frames = QSignalSpy(camera_instance.new_frame)
    qtbot.waitUntil(lambda: resumed_frames.count() >= 1, timeout=3000)
    qtbot.waitUntil(
        lambda: camera_instance.identifier not in window.camera_controller.camera_recovery_tasks, timeout=2000
    )
    assert not panel.recovery_state.recovery_active and recovery_requests.count() == 1
    qtbot.waitUntil(lambda: not panel.recovery_state.camera_error_active, timeout=1000)
    assert (
        camera_instance.is_streaming
        and not panel.recovery_state.recovery_active
        and not panel.recovery_state.automatic_recovery_used
    )
    assert camera_instance.identifier not in window.camera_controller.camera_recovery_tasks
    _close_window_and_check_cleanup(window, qtbot)


def test_two_simulated_cameras_independent_gear_controls_resize_cinema_and_maximize(qtbot, monkeypatch, tmp_path):
    window = _start_main_window(qtbot, monkeypatch, tmp_path, camera_count=2)
    top, bottom = window.camera_panels["simulated-top"], window.camera_panels["simulated-bottom"]
    first_camera, second_camera = window.cameras
    panels = [top, bottom]

    # Independent gear controls never interrupt live camera frame production.
    assert top.settings_button.isVisible() and bottom.settings_button.isVisible()
    assert top.screenshot_btn.isVisible() and bottom.screenshot_btn.isVisible()
    assert len(top.view_mode_buttons) == len(bottom.view_mode_buttons) == 5
    first_count = first_camera._frame_count
    top.settings_button.click()
    assert top.controls_visible and not bottom.controls_visible and top.view_mode_selector.isVisible()
    qtbot.waitUntil(lambda: first_camera._frame_count > first_count, timeout=1500)
    bottom.settings_button.click()
    assert bottom.controls_visible and top.controls_visible
    second_count = second_camera._frame_count
    top.settings_button.click()
    assert not top.controls_visible and bottom.controls_visible
    qtbot.waitUntil(lambda: second_camera._frame_count > second_count, timeout=1500)
    bottom.settings_button.click()

    features = {"width_max": {"value": 1292}, "height_max": {"value": 964}}
    features.update({k: {"minimum": 0, "increment": 1} for k in ("offset_x", "offset_y")})
    caps = {"features": features}
    for index, panel in enumerate(panels):
        panel.config.backend = "vimba"
        h = 964 if index == 0 else 480
        panel.camera.get_roi = lambda _h=h: ROI(1292, _h, 0, (964 - _h) // 2)
        panel.camera.get_capabilities = lambda: caps
        panel.camera.apply_view_mode = lambda *_args, **_kwargs: None
        panel._refresh_view_mode_from_camera()
    qtbot.waitUntil(lambda: all(p.has_rendered_frame() for p in panels), timeout=2000)

    window.resize(1400, 900)
    QCoreApplication.processEvents()
    for panel in panels:
        panel.set_controls_visibility(True)
        QCoreApplication.processEvents()
        assert panel.view_mode_selector.isVisible()
        assert [panel.view_mode_buttons[h].text() for h in (964, 720, 480, 240, 120)] == [
            "Full",
            "720",
            "480",
            "240",
            "120",
        ]
        assert all(b.isVisible() for b in panel.view_mode_buttons.values())
        assert panel.view_mode_button_group.checkedId() == (964 if panel is panels[0] else 480)
        assert (
            panel.screenshot_btn.isVisible()
            and panel.settings_button.isVisible()
            and panel.controls_container.isVisible()
        )
        panel.set_controls_visibility(False)
        pm = panel.display_bridge.get_compat_pixmap()
        assert not panel.controls_container.isVisible() and pm is not None and (pm.width(), pm.height()) == (16, 12)

    was_visible = window.control_container.isVisible()
    window.toggle_cinema_mode()
    assert window.control_container.isVisible() is not was_visible
    for panel in panels:
        panel.set_controls_visibility(True)
        assert panel.view_mode_selector.isVisible()
    window.resize(1000, 700)
    window.toggle_cinema_mode()
    QCoreApplication.processEvents()
    assert window.control_container.isVisible() is was_visible

    window.showMaximized()
    QCoreApplication.processEvents()
    assert window.isMaximized()
    assert all(p.video_container.isVisible() and p.view_mode_selector.isVisible() for p in panels)
    _close_window_and_check_cleanup(window, qtbot)

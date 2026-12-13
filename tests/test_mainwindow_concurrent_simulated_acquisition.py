"""Camera-enabled MainWindow concurrent CT400 scan + live simulated camera streaming tests."""

from __future__ import annotations

import threading

import numpy as np
import pytest
from PySide6.QtCore import Qt, QThread
from PySide6.QtTest import QSignalSpy

from hardware import camera_init_worker, ct400_init_worker
from hardware.ct400_types import Detector, LaserInput
from hardware.dummy_ct400 import DummyCT400
from hardware.simulated_camera import SimulatedCamera
from tests.qt_helpers import (
    FastSimulatedCamera,
    GatedDummyCT400,
    build_test_mainwindow,
    fake_physical_ct400,
    make_sim_camera_config,
    qt_thread_stopped,
)
from ui import control_panel as control_panel_module
from ui import main_window as main_window_module


def _start_application(qtbot, monkeypatch, tmp_path, scan_error=None):
    dialog_messages = []
    for method in ("critical", "warning"):
        monkeypatch.setattr(control_panel_module.QMessageBox, method, lambda *a: dialog_messages.append(a[-1]))
    config = make_sim_camera_config(1, app_name="Concurrent acquisition integration test")
    monkeypatch.setattr(
        ct400_init_worker.CT400InitWorker,
        "_find_dll",
        lambda _w: (_ for _ in ()).throw(AssertionError("physical CT400 discovery attempted for simulation")),
    )
    progression_gate = threading.Event()
    monkeypatch.setattr(
        ct400_init_worker, "DummyCT400", lambda: GatedDummyCT400(progression_gate, scan_error=scan_error)
    )
    monkeypatch.setattr(camera_init_worker, "SimulatedCamera", FastSimulatedCamera)
    vimba_start_attempts = []
    monkeypatch.setattr(
        main_window_module.MainWindow, "_start_vimbasystem", lambda _w: vimba_start_attempts.append(True)
    )

    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=config,
        settings_path=tmp_path / "concurrent-ui.ini",
        disable_lazy_init=False,
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
        stub_vimba=False,
        show=True,
    )
    qtbot.waitUntil(lambda: isinstance(window.ct400_device, DummyCT400), timeout=4000)
    qtbot.waitUntil(lambda: window.control_panel.scan_btn.isEnabled(), timeout=2000)
    assert not vimba_start_attempts

    panel = window.control_panel
    panel.initial_wl.setText("1550.0")
    panel.final_wl.setText("1550.004")
    panel.resolution.setText("1")
    qtbot.waitUntil(lambda: len(window.cameras) == 1, timeout=4000)
    camera = window.cameras[0]
    assert isinstance(camera, SimulatedCamera)
    frame_spy = QSignalSpy(camera.new_frame)
    qtbot.waitUntil(lambda: frame_spy.count() >= 2, timeout=2000)
    qtbot.waitUntil(lambda: window.camera_panels[camera.identifier]._latest_pixmap is not None, timeout=2000)
    return window, progression_gate, frame_spy, dialog_messages


def _start_scan_during_stream(qtbot, window, frame_spy):
    control, camera = window.control_panel, window.cameras[0]
    camera_panel = window.camera_panels[camera.identifier]
    initial_pixel = camera_panel._latest_pixmap.toImage().pixelColor(0, 0).value()
    frame_count = frame_spy.count()
    qtbot.mouseClick(control.scan_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: (
            control.scanning
            and control.scan_thread is not None
            and control.scan_thread.isRunning()
            and window.ct400_device._is_scanning
        ),
        timeout=2500,
    )
    assert control.scan_btn.property("scanning") is True
    qtbot.waitUntil(
        lambda: (
            frame_spy.count() >= frame_count + 2
            and control.scanning
            and window.ct400_device._is_scanning
            and camera_panel._latest_pixmap.toImage().pixelColor(0, 0).value() != initial_pixel
        ),
        timeout=3000,
    )
    return frame_count


def test_mainwindow_scan_updates_real_plot_while_camera_frames_continue(qtbot, monkeypatch, tmp_path):
    window, progression_gate, frame_spy, dialog_messages = _start_application(qtbot, monkeypatch, tmp_path)
    camera = window.cameras[0]
    camera_thread, camera_panel, control, dummy = (
        camera._frame_thread,
        window.camera_panels[camera.identifier],
        window.control_panel,
        window.ct400_device,
    )

    try:
        assert "SIMULATED" in window.ct400_status_label.text() and "[SIMULATED]" in camera_panel.title_label.text()
        control.motor_speed.setText("7")
        control.power_unit.setCurrentText("dBm")
        control.laser_power.setText("3")
        set_scan_calls = []
        original_set_scan = dummy.set_scan
        dummy.set_scan = lambda *a: (set_scan_calls.append(a), original_set_scan(*a))[1]
        _start_scan_during_stream(qtbot, window, frame_spy)
        control.resolution.setText("999")
        control.motor_speed.setText("99")
        control.power_unit.setCurrentText("mW")
        control.laser_power.setText("42")
        assert not dialog_messages and dummy._is_scanning
        assert np.isclose(dummy._scan_min_wavelength, 1550.0) and np.isclose(dummy._scan_max_wavelength, 1550.004)
        assert dummy._sampling_resolution_pm == 1

        frames_during_scan, scan_thread = frame_spy.count(), control.scan_thread
        progression_gate.set()
        qtbot.waitUntil(lambda: not control.scanning, timeout=3000)
        assert control.scan_btn.property("scanning") is False
        qtbot.waitUntil(lambda: qt_thread_stopped(scan_thread), timeout=1500)

        m = window.plot_widget.current_measurement
        assert m is not None
        assert (
            m.settings.requested_start_wavelength_nm,
            m.settings.requested_end_wavelength_nm,
            m.settings.requested_resolution_pm,
        ) == (1550.0, 1550.004, 1)
        assert (
            m.settings.requested_speed_nm_s,
            m.settings.entered_laser_power,
            m.settings.entered_laser_power_unit,
        ) == ("7", "3", "dBm")
        assert m.settings.laser_power_mw == pytest.approx(10**0.3) and set_scan_calls[0][0] == pytest.approx(10**0.3)
        assert m.detectors == (Detector.DE_1,) and m.detector_unit is None and m.simulated is True

        expected_wl = 1550.0 + np.arange(5) * 0.001
        expected_powers = -10 * np.exp(-((expected_wl - 1550.002) ** 2) / (2 * (0.004 / 6) ** 2)) - 30
        np.testing.assert_allclose(window.plot_widget.current_wavelengths, expected_wl)
        assert window.plot_widget.current_powers.shape == (5,)
        np.testing.assert_allclose(window.plot_widget.current_powers, expected_powers)
        assert window.plot_widget.current_output_power == -20.0
        assert "SIMULATED CT400 DATA" in window.plot_widget.plot_widget.getPlotItem().titleLabel.text
        px, py = window.plot_widget.detector_plot_items[Detector.DE_1].getData()
        np.testing.assert_allclose(px, expected_wl)
        np.testing.assert_allclose(py, window.plot_widget.current_powers)
        qtbot.waitUntil(lambda: frame_spy.count() > frames_during_scan, timeout=1500)
        assert camera.is_streaming and not dummy._is_scanning
    finally:
        progression_gate.set()
        window.close()

    qtbot.waitUntil(lambda: not camera_thread.is_alive(), timeout=1500)
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=4000)
    assert window._camera_cleanup_complete
    assert not window.cameras


def test_scan_failure_is_reported_while_camera_keeps_streaming(qtbot, monkeypatch, tmp_path):
    window, progression_gate, frame_spy, dialog_messages = _start_application(
        qtbot, monkeypatch, tmp_path, scan_error="controlled DummyCT400 failure"
    )
    camera = window.cameras[0]
    camera_thread, dummy, control = camera._frame_thread, window.ct400_device, window.control_panel

    try:
        _start_scan_during_stream(qtbot, window, frame_spy)
        scan_thread, frames_during_scan = control.scan_thread, frame_spy.count()
        progression_gate.set()
        qtbot.waitUntil(lambda: bool(dialog_messages) and not control.scanning, timeout=2500)
        qtbot.waitUntil(lambda: qt_thread_stopped(scan_thread) and control.scan_thread is None, timeout=1500)
        assert "controlled DummyCT400 failure" in dialog_messages[0]
        qtbot.waitUntil(lambda: frame_spy.count() > frames_during_scan, timeout=1500)
        assert camera.is_streaming and not dummy._is_scanning and window.plot_widget.current_wavelengths is None
    finally:
        progression_gate.set()
        window.close()

    qtbot.waitUntil(lambda: not camera_thread.is_alive(), timeout=1500)
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=4000)


def test_cancel_and_close_stop_scan_without_stopping_camera_early(qtbot, monkeypatch, tmp_path):
    window, progression_gate, frame_spy, dialog_messages = _start_application(qtbot, monkeypatch, tmp_path)
    camera = window.cameras[0]
    camera_thread, camera_panel, dummy, control = (
        camera._frame_thread,
        window.camera_panels[camera.identifier],
        window.ct400_device,
        window.control_panel,
    )

    _start_scan_during_stream(qtbot, window, frame_spy)
    cancelled_scan_thread, frames_before_cancel = control.scan_thread, frame_spy.count()
    qtbot.mouseClick(control.scan_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: qt_thread_stopped(cancelled_scan_thread) and control.scan_thread is None, timeout=2500)
    assert not dialog_messages and camera.is_streaming and not dummy._is_scanning
    qtbot.waitUntil(lambda: frame_spy.count() > frames_before_cancel, timeout=1500)

    _start_scan_during_stream(qtbot, window, frame_spy)
    active_scan_thread, frames_before_close = control.scan_thread, frame_spy.count()
    close_during_wait, physical_events, stops_before_close = [], [], dummy.stop_scan_calls
    physical_device = fake_physical_ct400(physical_events)

    def _running():
        return not qt_thread_stopped(active_scan_thread)

    physical_device.dll.CT400_Close = lambda h: (
        close_during_wait.append(_running()),
        physical_events.append(("close", h)),
        0,
    )[-1]
    physical_device.cmd_laser = lambda **kw: physical_events.append(("disable_during_scan", _running(), kw))
    window.ct400_device = physical_device
    window.is_ct400_connected_state = True
    window._ct400_cleanup_laser_input = LaserInput(window.config.scan_defaults.input_port)
    scan_terminations, orig_terminate = [], QThread.terminate
    monkeypatch.setattr(
        QThread,
        "terminate",
        lambda t: (scan_terminations.append(True) if t is active_scan_thread else None, orig_terminate(t))[1],
    )

    window.close()
    assert (
        window.isVisible()
        and dummy.stop_scan_calls == stops_before_close + 1
        and close_during_wait == []
        and control.scanning
    )
    progression_gate.set()

    qtbot.waitUntil(
        lambda: qt_thread_stopped(active_scan_thread) and not camera_thread.is_alive() and bool(close_during_wait),
        timeout=1500,
    )
    assert frame_spy.count() >= frames_before_close and close_during_wait == [False]
    assert physical_events[0][:2] == ("disable_during_scan", False) and physical_events[1] == ("close", 73)
    assert scan_terminations == [] and not dummy._is_scanning and not dummy._laser_enabled
    assert not camera.is_streaming and not window.cameras and qt_thread_stopped(camera_panel.conversion_thread)

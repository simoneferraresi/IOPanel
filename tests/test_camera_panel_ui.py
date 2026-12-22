"""CameraPanel display pipeline, parameter/gain coalescing, view modes, screenshots, and ParameterControl UI tests."""

from __future__ import annotations

import gc
import sys
import weakref
from pathlib import Path

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QMetaMethod, QObject, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from config_model import CameraConfig
from hardware.camera import VimbaCam
from hardware.camera_capabilities import ROI, FeatureCapability
from hardware.simulated_camera import SimulatedCamera
from tests.pure_helpers import CountingDevice, CountingFeature, FakeDevice, FakeFeature
from tests.qt_helpers import FastSimulatedCamera, make_settings, module_widget_scope
from ui import camera_widgets
from ui.camera_widgets import (
    VIEW_MODES,
    AutoOpWorker,
    CameraPanel,
    CameraViewportWidget,
    ImageConversionWorker,
    ParameterControl,
    ParameterControlSpec,
    PinnedFrame,
)


def _reset_panel_flags(panel: CameraPanel) -> None:
    panel._camera_shutdown_prepared = False
    rs = panel.recovery_state
    rs.panel_closing = rs.recovery_active = rs.recovery_failed = False
    rs.auto_op_active = rs.mode_change_active = False
    panel._controls_available_state = None


def _reset_display_panel(panel: CameraPanel) -> CameraPanel:
    panel.hide()
    for timer in (panel._resize_timer, panel.controls_container.param_debouncer.timer, panel.watchdog_timer):
        timer.stop()
    for state in list(panel._button_flash_states.values()):
        state[0].stop()
    panel._button_flash_states.clear()
    panel.exposure_btn.setStyleSheet("")
    panel.gain_btn.setStyleSheet("")
    if panel.camera is not None:
        try:
            panel.camera.disconnected.disconnect(panel._cancel_pending_parameter_updates)
        except (TypeError, RuntimeError):
            pass
    panel.camera = None
    panel._panel_title = "Display"
    panel.config = CameraConfig(identifier="display", name="Display", backend="simulation")
    _reset_panel_flags(panel)
    panel.display_bridge.set_compat_pixmap(None)
    panel.display_bridge.latest_qimage = None
    panel.display_bridge.last_frame_size = None
    panel.display_bridge.notification_pending = False
    panel.recovery_state.camera_error_active = False
    panel.video_label._aspect_ratio = None
    panel.coalesced_images = panel.max_pending_images = 0
    panel.viewport.set_fps(0.0)
    panel.video_label.setPixmap(QPixmap())
    panel.video_label.setText("")
    panel.video_label.setStyleSheet("background-color: transparent; color: grey;")
    panel.set_controls_visibility(False)
    panel.clear_status_indicators()
    panel._update_control_availability()
    panel.resize(320, 240)
    if panel.settings is not None:
        panel.settings._settings.clear()
        panel.settings._settings.sync()
    return panel


@pytest.fixture(scope="module")
def shared_display_panel(qapp, tmp_path_factory):
    with module_widget_scope(
        qapp,
        lambda: CameraPanel(
            None,
            "Display",
            CameraConfig(identifier="display", name="Display", backend="simulation"),
            settings=make_settings(tmp_path_factory.mktemp("cam-panel-display") / "settings.ini"),
        ),
        before_close=_reset_display_panel,
    ) as panel:
        yield panel


def _module_panel(qapp, title: str, cfg: CameraConfig):
    def _detach(panel: CameraPanel) -> None:
        panel.camera = None

    with module_widget_scope(qapp, lambda: CameraPanel(None, title, cfg), before_close=_detach) as panel:
        yield panel


@pytest.fixture(scope="module")
def shared_gain_panel(qapp):
    yield from _module_panel(qapp, "Fake", CameraConfig(identifier="fake-camera", name="Fake"))


@pytest.fixture(scope="module")
def shared_physical_panel(qapp):
    yield from _module_panel(
        qapp, "Physical", CameraConfig(identifier="physical-test", name="Physical", backend="vimba")
    )


# =============================================================================
# 1. Conversion Mailbox, Bit-Depth Formats, Display Scaling & Screenshots
# =============================================================================


def test_conversion_mailbox_and_gui_display_coalescing(qtbot, monkeypatch, shared_display_panel):
    worker = ImageConversionWorker(is_mono=True, camera_name="mailbox")
    worker.set_active(True)
    processed: list[int] = []
    monkeypatch.setattr(worker, "process_frame", lambda frame: processed.append(int(frame[0, 0])))
    for gen in range(1000):
        worker.submit_frame(np.full((1, 1), gen % 256, dtype=np.uint8))
    qtbot.waitUntil(lambda: len(processed) == 1)
    assert processed == [999 % 256] and worker.submitted_frames == 1000
    assert worker.coalesced_frames == 999 and worker.max_pending_frames == 1

    panel = _reset_display_panel(shared_display_panel)
    panel.show()
    displayed: list[QImage] = []
    monkeypatch.setattr(panel, "_display_converted_image", displayed.append)
    notes = QSignalSpy(panel._display_image_ready)
    for gen in range(100):
        img = QImage(1, 1, QImage.Format.Format_Grayscale8)
        img.fill(gen)
        panel._accept_converted_image(img)
    assert notes.count() == 1 and panel.coalesced_images == 99 and panel.max_pending_images == 1
    qtbot.waitUntil(lambda: len(displayed) == 1)
    assert displayed[0].pixelColor(0, 0).red() == 99


def test_image_conversion_worker_supports_all_pixel_formats_and_rejects_invalid():
    """IOP-029 / SCI-008 / TEST-004: Explicit bit-depth & channel conversion without byte-interleaving."""
    mono_worker, converted, errors = ImageConversionWorker(is_mono=True, camera_name="bitdepth"), [], []
    mono_worker.image_ready.connect(converted.append, Qt.ConnectionType.DirectConnection)
    mono_worker.conversion_error.connect(errors.append, Qt.ConnectionType.DirectConnection)

    mono_worker.process_frame(np.full((4, 6, 1), 180, dtype=np.uint8))
    assert converted[-1].format() == QImage.Format.Format_Grayscale8 and converted[-1].pixelColor(2, 2).red() == 180

    mono_worker.process_frame(np.full((4, 6), 0xABAB, dtype=np.uint16))
    assert converted[-1].format() == QImage.Format.Format_Grayscale16 and (
        converted[-1].width(),
        converted[-1].height(),
    ) == (6, 4)
    assert converted[-1].pixelColor(2, 2).red() == 0xAB and converted[-1].pixelColor(3, 2).red() == 0xAB

    mono_worker.process_frame(np.full((4, 6, 1), 0x4C4C, dtype=np.uint16))
    assert converted[-1].format() == QImage.Format.Format_Grayscale16 and converted[-1].pixelColor(1, 1).red() == 0x4C

    color_worker, c_out, c_err = ImageConversionWorker(is_mono=False, camera_name="color"), [], []
    color_worker.image_ready.connect(c_out.append, Qt.ConnectionType.DirectConnection)
    color_worker.conversion_error.connect(c_err.append, Qt.ConnectionType.DirectConnection)

    bgr8 = np.zeros((2, 3, 3), dtype=np.uint8)
    bgr8[:, :, 0] = 255
    color_worker.process_frame(bgr8)
    assert c_out[-1].format() == QImage.Format.Format_BGR888 and c_out[-1].pixelColor(1, 1).blue() == 255
    assert c_out[-1].pixelColor(1, 1).red() == 0

    bgr16 = np.zeros((4, 6, 3), dtype=np.uint16)
    bgr16[:, :, 0], bgr16[:, :, 1], bgr16[:, :, 2] = 0x1000, 0x8000, 0xF000
    color_worker.process_frame(bgr16)
    px = c_out[-1].pixelColor(2, 2)
    assert c_out[-1].format() == QImage.Format.Format_BGR888 and (px.red(), px.green(), px.blue()) == (0xF0, 0x80, 0x10)

    bgra8 = np.zeros((4, 6, 4), dtype=np.uint8)
    bgra8[:, :, 0], bgra8[:, :, 1], bgra8[:, :, 2], bgra8[:, :, 3] = 20, 100, 220, 255
    color_worker.process_frame(bgra8)
    px_a = c_out[-1].pixelColor(2, 2)
    assert c_out[-1].format() == QImage.Format.Format_RGB32 and (
        px_a.red(),
        px_a.green(),
        px_a.blue(),
        px_a.alpha(),
    ) == (220, 100, 20, 255)
    assert errors == [] and c_err == []

    mono_worker.process_frame(np.zeros((4, 6), dtype=np.float32))
    color_worker.process_frame(np.zeros((4, 6, 2), dtype=np.uint8))
    assert len(errors) == 1 and len(c_err) == 1


@pytest.mark.parametrize(
    ("pixel_format", "expected_qt_format"),
    [
        ("Mono8_3D", QImage.Format.Format_Grayscale8),
        ("Mono16", QImage.Format.Format_Grayscale16),
        ("Bgr8", QImage.Format.Format_BGR888),
        ("Bgr16", QImage.Format.Format_BGR888),
        ("Bgra8", QImage.Format.Format_RGB32),
    ],
)
def test_simulated_camera_pixel_formats_end_to_end(pixel_format, expected_qt_format):
    """IOP-029 / TEST-004: SimulatedCamera supports explicit multi-bit-depth/color pixel formats."""
    cam = SimulatedCamera(f"sim-{pixel_format}", width=12, height=8, pixel_format=pixel_format)
    worker, converted, errors = ImageConversionWorker(is_mono=bool(cam.is_mono), camera_name=cam.camera_name), [], []
    worker.image_ready.connect(converted.append, Qt.ConnectionType.DirectConnection)
    worker.conversion_error.connect(errors.append, Qt.ConnectionType.DirectConnection)
    worker.process_frame(cam._make_frame(0))
    assert errors == [] and len(converted) == 1 and converted[0].format() == expected_qt_format
    assert (converted[0].width(), converted[0].height()) == (12, 8)


def test_display_pixmap_orientation_style_once_fast_scaling_and_aspect_ratio(monkeypatch, shared_display_panel):
    """IOP-051 / NEW-005: Native orientation/ROI dimensions, single style write, >30 FPS FastTransformation & aspect update."""
    panel = _reset_display_panel(shared_display_panel)
    style_updates, orig_style = [], panel.video_label.setStyleSheet
    monkeypatch.setattr(panel.video_label, "setStyleSheet", lambda s: (style_updates.append(s), orig_style(s))[1])

    img = QImage(32, 16, QImage.Format.Format_RGB888)
    img.fill(Qt.GlobalColor.black)
    img.setPixelColor(0, 0, Qt.GlobalColor.red)
    img.setPixelColor(31, 15, Qt.GlobalColor.blue)
    for _ in range(3):
        panel._display_converted_image(img)
    assert style_updates == ["background-color: transparent;"]
    latest_pm = panel.display_bridge.get_compat_pixmap()
    assert latest_pm is not None and (latest_pm.width(), latest_pm.height()) == (32, 16)
    pix_img = latest_pm.toImage()
    assert pix_img.pixelColor(0, 0).red() > 200 and pix_img.pixelColor(31, 15).blue() > 200

    roi_img = QImage(32, 12, QImage.Format.Format_Grayscale8)
    roi_img.fill(127)
    panel._display_converted_image(roi_img)
    roi_pm = panel.display_bridge.get_compat_pixmap()
    assert roi_pm is not None and (roi_pm.width(), roi_pm.height()) == (32, 12)

    panel.resize(640, 480)
    panel.show()
    img_full = QImage(1292, 964, QImage.Format.Format_Grayscale8)
    img_full.fill(100)
    panel._display_converted_image(img_full)
    assert panel.viewport.aspect_ratio == pytest.approx(1292 / 964)
    img_roi = QImage(1292, 240, QImage.Format.Format_Grayscale8)
    img_roi.fill(140)
    panel._display_converted_image(img_roi)
    assert panel.viewport.aspect_ratio == pytest.approx(1292 / 240)

    panel.update_fps(25.0)
    assert panel.viewport.uses_smooth_transform is True
    panel.update_fps(30.0)
    assert panel.viewport.uses_smooth_transform is True
    panel.update_fps(60.0)
    assert panel.viewport.uses_smooth_transform is False


def test_screenshots_native_roi_atomic_tag_failure_and_recovery_snapshot(monkeypatch, tmp_path, shared_display_panel):
    panel = _reset_display_panel(shared_display_panel)
    panel._panel_title = "[SIMULATED] Alignment Cam"
    panel.config = CameraConfig(identifier="sim-cam", name="Alignment Cam", backend="simulation")
    panel.resize(240, 160)
    panel.show()

    # 1. Overlay button saves native ROI without GUI overlay, atomically with [SIMULATED] filename tag.
    image = QImage(64, 24, QImage.Format.Format_RGB888)
    image.fill(Qt.GlobalColor.darkBlue)
    panel._display_converted_image(image)
    panel.update_fps(30.4)
    panel._delayed_display_update()
    dest, defaults = tmp_path / "native-roi.png", []
    monkeypatch.setattr(
        camera_widgets.QFileDialog,
        "getSaveFileName",
        lambda _p, _c, init_path, _f: defaults.append(init_path) or (str(dest), "PNG Images (*.png)"),
    )
    panel.screenshot_btn.click()
    assert Path(defaults[0]).name.startswith("[SIMULATED]_Alignment_Cam_")
    assert dest.is_file() and not list(tmp_path.glob(".iopanel-shot-*"))
    saved = QImage(str(dest))
    assert (saved.width(), saved.height()) == (64, 24) and saved.pixelColor(10, 10) == image.pixelColor(10, 10)
    assert panel.video_label.pixmap() is not None and panel.video_label.pixmap().width() != saved.width()
    orig_bytes = dest.read_bytes()

    # 2. Failed pixmap.save preserves existing destination and cleans temp sibling.
    panel.display_bridge.set_compat_pixmap(
        type("_FailPm", (), {"isNull": lambda _s: False, "save": lambda _s, _p: False})()  # type: ignore[arg-type]
    )
    panel.take_screenshot()
    assert dest.read_bytes() == orig_bytes and not list(tmp_path.glob(".iopanel-shot-*"))

    # 3. Pre-dialog pixmap snapshot survives recovery clearing latest pixmap while modal dialog is open.
    pm = QPixmap(10, 10)
    pm.fill(QColor("crimson"))
    panel.display_bridge.set_compat_pixmap(pm)
    rec_dest = tmp_path / "snapshot_survives_recovery.png"
    monkeypatch.setattr(
        camera_widgets.QFileDialog,
        "getSaveFileName",
        lambda *_a: (panel.recovery_started(), (str(rec_dest), "PNG"))[1],
    )
    panel.take_screenshot()
    assert not panel.has_rendered_frame() and rec_dest.is_file()
    rec_img = QImage(str(rec_dest))
    assert (rec_img.width(), rec_img.height()) == (10, 10) and rec_img.pixelColor(5, 5).red() > 150


def test_camera_take_screenshot_guards_closing_and_window_shutdown_before_and_after_dialog(
    qtbot, monkeypatch, tmp_path
):
    """W2-04: take_screenshot bails out before and after QFileDialog when panel/window is shutting down."""

    class _ShutdownHost(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.shutdown_requested = False

        def is_shutdown_requested(self) -> bool:
            return self.shutdown_requested

    host = _ShutdownHost()
    qtbot.addWidget(host)
    panel = CameraPanel(
        None,
        "[SIMULATED] Shutdown Cam",
        CameraConfig(identifier="sim-shutdown-cam", name="Shutdown Cam", backend="simulation"),
        parent=host,
    )
    QVBoxLayout(host).addWidget(panel)
    pm = QPixmap(8, 8)
    pm.fill(QColor("steelblue"))
    panel.display_bridge.set_compat_pixmap(pm)
    dest, calls = tmp_path / "should_not_exist.png", [0]

    monkeypatch.setattr(
        camera_widgets.QFileDialog,
        "getSaveFileName",
        lambda *_a: (calls.__setitem__(0, calls[0] + 1), (str(dest), "PNG"))[1],
    )
    panel.recovery_state.panel_closing = True
    panel.take_screenshot()
    panel.recovery_state.panel_closing, host.shutdown_requested = False, True
    panel.take_screenshot()
    assert calls[0] == 0

    host.shutdown_requested = False
    for post_action in (
        lambda: setattr(panel.recovery_state, "panel_closing", True),
        lambda: setattr(host, "shutdown_requested", True),
    ):
        panel.recovery_state.panel_closing = host.shutdown_requested = False
        monkeypatch.setattr(
            camera_widgets.QFileDialog,
            "getSaveFileName",
            lambda *_a, _act=post_action: (calls.__setitem__(0, calls[0] + 1), _act(), (str(dest), "PNG"))[2],
        )
        panel.take_screenshot()
        assert not dest.exists() and not list(tmp_path.glob(".iopanel-shot-*"))
    assert calls[0] == 2


def test_panel_shutdown_and_simulated_stream_mailbox_bounds(qtbot):
    cam = FastSimulatedCamera("rate-60", width=16, height=12)
    panel = CameraPanel(None, "Rate 60", CameraConfig(identifier="rate-60", name="Rate 60"))
    qtbot.addWidget(panel)
    panel.show()
    panel.set_camera(cam)
    worker, thread = panel.conversion_worker, panel.conversion_thread
    assert cam.open()
    try:
        qtbot.waitUntil(lambda: cam._frame_count >= 4 and panel.has_rendered_frame(), timeout=2000)
        assert worker.max_pending_frames <= 1 and panel.max_pending_images <= 1
    finally:
        cam.close()
    worker.submit_frame(np.zeros((12, 16), dtype=np.uint8))
    panel.close()
    qtbot.waitUntil(lambda: panel.is_conversion_shutdown_complete)
    assert (
        thread is not None
        and not thread.isRunning()
        and worker._latest_frame is None
        and panel.recovery_state.panel_closing
    )


# =============================================================================
# 2. Gain / Parameter Coalescing, Lifecycle Cancellation & Panel Feedback
# =============================================================================


def _gain_device(gain_supported: bool = True) -> FakeDevice:
    features: dict[str, FakeFeature] = {
        "Gamma": FakeFeature(1.0, (0.1, 4.0), 0.01),
        "ExposureTimeAbs": FakeFeature(5000.0, (10.0, 100000.0), 1.0),
        "ExposureAuto": FakeFeature("Off"),
        "GainAuto": FakeFeature("Once"),
    }
    if gain_supported:
        features["Gain"] = FakeFeature(5.0, (2.0, 22.0), 0.1)
    return FakeDevice(features, device_id="fake-camera")


def _attach_gain_device(panel: CameraPanel, device: FakeDevice) -> tuple[VimbaCam, CameraPanel]:
    if panel.camera is not None:
        try:
            panel.camera.disconnected.disconnect(panel._cancel_pending_parameter_updates)
        except (TypeError, RuntimeError):
            pass
    panel.controls_container.param_debouncer.timer.stop()
    panel.controls_container.param_debouncer.pending_updates.clear()
    _reset_panel_flags(panel)
    cam = VimbaCam("fake-camera", camera_name="Fake")
    cam.device = device
    panel.camera = cam
    cam.disconnected.connect(panel._cancel_pending_parameter_updates)
    panel._update_controls_from_camera()
    panel._update_control_availability()
    return cam, panel


def test_manual_gain_coalescing_readback_unsupported_and_lifecycle_cancellation(monkeypatch, shared_gain_panel):
    # 1. Range, auto-gain disable, slider coalescing & identical-value dedup.
    device = _gain_device()
    cam, panel = _attach_gain_device(shared_gain_panel, device)
    assert panel.gain_control.isEnabled() and panel.gain_control.min_val == 2.0 and panel.gain_control.max_val == 22.0
    assert panel.gain_control.edit.text() == "5.00"
    panel._handle_parameter_changed("gain", 8.0)
    assert device.features["Gain"].set_calls == 1 and cam.gain_db == 8.0 and device.features["GainAuto"].value == "Off"
    assert cam.set_auto_gain_once() and device.features["GainAuto"].value == "Once"

    slider = panel.gain_control.slider
    slider.setSliderDown(True)
    for pos in range(150, 751, 30):
        slider.setValue(pos)
    assert device.features["Gain"].set_calls == 1
    slider.setSliderDown(False)
    assert device.features["Gain"].set_calls == 2 and device.features["Gain"].value == panel.gain_control.value()

    device2 = _gain_device()
    _, panel = _attach_gain_device(shared_gain_panel, device2)
    panel.gain_control.slider.setSliderDown(True)
    for _ in range(3):
        panel._handle_parameter_changed("gain", 8.0)
    panel.gain_control.slider.setSliderDown(False)
    assert device2.features["Gain"].set_calls == 1 and device2.features["Gain"].value == 8.0

    # 2. Write failure reads back hardware value (direct + drag); unsupported feature disables control.
    orig_ss = QTimer.singleShot
    monkeypatch.setattr(QTimer, "singleShot", lambda _d, *a: orig_ss(0, *a))
    for via_drag in (False, True):
        f_dev = _gain_device()
        f_cam, panel = _attach_gain_device(shared_gain_panel, f_dev)
        f_dev.features["Gain"].fail_write = True
        if via_drag:
            panel.gain_control.slider.setSliderDown(True)
            panel.gain_control.slider.setValue(650)
            panel.gain_control.slider.setSliderDown(False)
        else:
            panel._handle_parameter_changed("gain", 9.0)
        QCoreApplication.processEvents()
        assert (
            f_dev.features["Gain"].set_calls == 1 and f_cam.gain_db == 5.0 and panel.gain_control.edit.text() == "5.00"
        )

    _attach_gain_device(shared_gain_panel, _gain_device(gain_supported=False))
    assert not panel.gain_control.isEnabled()

    # 3. Pending drag updates are cancelled on shutdown, recovery, disconnect, and camera replacement.
    for trigger in ("shutdown", "recovery", "disconnect", "replace"):
        t_dev = _gain_device()
        t_cam, panel = _attach_gain_device(shared_gain_panel, t_dev)
        panel.gain_control.slider.setSliderDown(True)
        panel.gain_control.slider.setValue(650)
        debouncer = panel.controls_container.param_debouncer
        assert debouncer.pending_updates
        if trigger == "shutdown":
            panel.prepare_camera_shutdown()
        elif trigger == "recovery":
            panel.recovery_started()
            panel.gain_control.slider.setSliderDown(False)
        elif trigger == "disconnect":
            t_cam.disconnected.emit()
        else:
            rep = VimbaCam("fake-camera-2", camera_name="Fake2")
            rep.device = _gain_device()
            panel.camera = rep
            panel.gain_control.slider.setSliderDown(False)
        assert not debouncer.pending_updates and not debouncer.timer.isActive()
        panel._flush_pending_parameter_updates()
        assert t_dev.features["Gain"].set_calls == 0


def test_two_panels_keep_dragged_gain_updates_isolated(qtbot):
    def _make_gain_panel(dev):
        c = VimbaCam("fake-camera", camera_name="Fake")
        c.device = dev
        p = CameraPanel(c, "Fake", CameraConfig(identifier="fake-camera", name="Fake"))
        qtbot.addWidget(p)
        return p

    first_dev, second_dev = _gain_device(), _gain_device()
    p1, p2 = _make_gain_panel(first_dev), _make_gain_panel(second_dev)
    for slider, pos in ((p1.gain_control.slider, 700), (p2.gain_control.slider, 300)):
        slider.setSliderDown(True)
        slider.setValue(pos)
    p1.gain_control.slider.setSliderDown(False)
    assert first_dev.features["Gain"].set_calls == 1 and second_dev.features["Gain"].set_calls == 0
    assert p2.controls_container.param_debouncer.pending_updates
    p2.gain_control.slider.setSliderDown(False)
    assert (
        second_dev.features["Gain"].set_calls == 1
        and first_dev.features["Gain"].value != second_dev.features["Gain"].value
    )
    p1.close()
    p2.close()


# =============================================================================
# 3. View Modes, Controls Drawer, Zero-Storm Refresh & ParameterControl
# =============================================================================


class _FakePhysicalViewCamera:
    identifier, camera_name, is_streaming, is_open = "physical-test", "Physical", True, True

    def __init__(self, roi: ROI):
        self.roi, self.apply_calls, self.restore_calls = roi, [], []
        self.calls = dict.fromkeys(("get_roi", "get_capabilities", "get_frame_rate_capability"), 0)

    def get_roi(self):
        self.calls["get_roi"] += 1
        return self.roi

    def get_frame_rate_capability(self):
        self.calls["get_frame_rate_capability"] += 1
        return {
            "feature": FeatureCapability("AcquisitionFrameRate", True, True, True, "float", 30.0, 1.0, 30.0),
            "enable_feature": FeatureCapability("AcquisitionFrameRateEnable", False, False, False),
        }

    def get_capabilities(self):
        self.calls["get_capabilities"] += 1
        features = {"width_max": {"value": 1292}, "height_max": {"value": 964}}
        features.update({k: {"minimum": 0, "increment": 1} for k in ("offset_x", "offset_y")})
        return {"features": features}

    def apply_view_mode(self, width, height, maximize_rate=True):
        self.apply_calls.append((width, height, maximize_rate))
        self.roi = ROI(width, height, 0, (964 - height) // 2)
        return {"roi": self.roi, "aspect_ratio": width / height, "roi_cap_fps": 60.0, "frame_rate_fps": 60.0}

    def restore_view_mode_baseline(self, baseline):
        assert self.is_open
        self.restore_calls.append(baseline)


def _attach_physical_camera(panel: CameraPanel, cam: _FakePhysicalViewCamera) -> CameraPanel:
    panel.hide()
    panel.set_controls_visibility(False)
    panel.view_mode_state.baseline, panel.view_mode_state.changed = None, False
    _reset_panel_flags(panel)
    panel.camera = cam
    panel._refresh_view_mode_from_camera()
    panel._update_control_availability()
    return panel


def test_camera_controls_drawer_segmented_selector_roi_mapping_and_accessibility(
    shared_display_panel, shared_physical_panel
):
    # 1. Local overlay icons and collapsed settings drawer.
    dp = _reset_display_panel(shared_display_panel)
    dp.show()
    layout = dp.overlay_actions.layout()
    assert layout.indexOf(dp.screenshot_btn) == 0 and layout.indexOf(dp.settings_button) == 1
    assert not dp.screenshot_btn.icon().isNull() and dp.screenshot_btn.toolTip() == "Save camera screenshot"
    assert dp.screenshot_btn.accessibleName() == "Save camera screenshot"
    assert (
        not dp.settings_button.icon().isNull()
        and dp.settings_button.isCheckable()
        and not dp.settings_button.isChecked()
    )
    assert dp.controls_container.isHidden() and dp.settings_drawer.isHidden() and not hasattr(dp, "view_mode_status")
    assert not any(k in lbl.text() for lbl in dp.findChildren(QLabel) for k in ("ROI", "Aspect", "ROI cap"))
    dp.settings_button.click()
    assert dp.controls_container.isVisible() and dp.settings_drawer.isVisible()
    assert dp.controls_container.isAncestorOf(dp.view_mode_selector)
    assert all(dp.settings_drawer.isAncestorOf(c) for c in (dp.exposure_control, dp.gain_control, dp.gamma_control))

    # 2. Five accessible presets, known & custom ROI refresh without apply I/O, compact centered geometry & Space key.
    cam = _FakePhysicalViewCamera(ROI(1292, 964, 0, 0))
    pp = _attach_physical_camera(shared_physical_panel, cam)
    assert [pp.view_mode_buttons[h].text() for h, *_ in VIEW_MODES] == ["Full", "720", "480", "240", "120"]
    assert [pp.view_mode_buttons[h].accessibleName() for h, *_ in VIEW_MODES] == [
        "Full camera mode — 1292 by 964",
        "720 crop — 1292 by 720",
        "480 crop — 1292 by 480",
        "240 crop — 1292 by 240",
        "120 crop — 1292 by 120",
    ]
    assert pp.view_mode_button_group.exclusive() and pp.view_mode_button_group.checkedId() == 964
    assert pp.view_mode_custom_label.isHidden()
    pp.view_mode_buttons[720].click()
    assert pp.view_mode_button_group.checkedId() == 720 and pp.view_mode_apply.isEnabled()
    assert sum(b.isChecked() for b in pp.view_mode_buttons.values()) == 1

    cam.roi = ROI(1292, 480, 0, 242)
    pp._refresh_view_mode_from_camera()
    assert pp.view_mode_button_group.checkedId() == 480 and not pp.view_mode_apply.isEnabled() and cam.apply_calls == []

    cam.roi = ROI(1280, 900, 0, 0)
    pp._refresh_view_mode_from_camera()
    assert pp.view_mode_button_group.checkedId() == -1 and pp.view_mode_custom_label.text() == "Custom"
    assert not pp.view_mode_custom_label.isHidden() and not pp.view_mode_apply.isEnabled() and cam.apply_calls == []
    assert all(not b.isChecked() for b in pp.view_mode_buttons.values())

    pp = _attach_physical_camera(shared_physical_panel, _FakePhysicalViewCamera(ROI(1292, 964, 0, 0)))
    pp.resize(900, 500)
    pp.show()
    pp.settings_button.click()
    QCoreApplication.processEvents()
    assert pp.view_mode_selector.width() == 215 and pp.view_mode_apply.width() == 68
    assert all(pp.view_mode_buttons[h].height() == 28 for h, *_ in VIEW_MODES)
    assert pp.view_mode_buttons[964].focusPolicy() != Qt.FocusPolicy.NoFocus
    left = pp.view_mode_label.mapTo(pp.controls_container, pp.view_mode_label.rect().topLeft()).x()
    right = pp.view_mode_apply.mapTo(pp.controls_container, pp.view_mode_apply.rect().topRight()).x()
    assert abs((left + right) / 2 - pp.controls_container.rect().center().x()) <= 2
    pp.view_mode_buttons[720].setFocus()
    QTest.keyClick(pp.view_mode_buttons[720], Qt.Key.Key_Space)
    assert pp.view_mode_button_group.checkedId() == 720 and pp.view_mode_apply.isEnabled()
    pp.resize(380, 430)
    QCoreApplication.processEvents()
    assert all(b.isVisible() for b in pp.view_mode_buttons.values())
    assert pp.view_mode_apply.geometry().right() < pp.controls_container.width()


def test_pending_selection_has_zero_camera_io_and_apply_is_explicit(qtbot):
    cam = _FakePhysicalViewCamera(ROI(1292, 964, 0, 0))
    panel = CameraPanel(None, "Physical", CameraConfig(identifier="physical-test", name="Physical", backend="vimba"))
    qtbot.addWidget(panel)
    panel.camera = cam
    panel._refresh_view_mode_from_camera()
    before = cam.calls.copy()

    panel.view_mode_buttons[240].click()
    assert panel.view_mode_button_group.checkedId() == 240 and panel.view_mode_apply.isEnabled()
    assert cam.calls == before and cam.apply_calls == [] and not panel.recovery_state.mode_change_active
    assert not hasattr(panel, "_active_view_mode_worker")
    panel.view_mode_buttons[964].click()
    assert (
        panel.view_mode_button_group.checkedId() == 964
        and not panel.view_mode_apply.isEnabled()
        and cam.calls == before
    )

    panel.view_mode_buttons[240].click()
    panel.view_mode_apply.click()
    qtbot.waitUntil(lambda: not panel.recovery_state.mode_change_active, timeout=3000)
    assert cam.apply_calls == [(1292, 240, True)] and panel.view_mode_button_group.checkedId() == 240
    assert cam.roi == ROI(1292, 240, 0, 362) and panel.view_mode_state.current_roi == cam.roi
    assert not panel.view_mode_apply.isEnabled()
    panel.close()
    assert len(cam.restore_calls) == 1


def test_view_mode_shutdown_missing_rate_recovery_order_and_closing_guards(monkeypatch, shared_physical_panel):
    """QT-009 / NEW-005: Baseline restored once, missing rate aborts, recovery_started precedes emit, closing guards."""
    # 1. Baseline restore idempotent on repeated prepare_camera_shutdown().
    cam1 = _FakePhysicalViewCamera(ROI(1292, 964, 0, 0))
    pp = _attach_physical_camera(shared_physical_panel, cam1)
    pp.view_mode_buttons[480].click()
    pp.view_mode_state.baseline, pp.view_mode_state.changed = {"roi": cam1.roi, "rate": 30.0}, True
    pp.prepare_camera_shutdown()
    pp.prepare_camera_shutdown()
    assert len(cam1.restore_calls) == 1 and pp.recovery_state.panel_closing

    # 2. Missing frame-rate capability refuses to start mode worker.
    cam2 = _FakePhysicalViewCamera(ROI(1292, 964, 0, 0))
    pp = _attach_physical_camera(shared_physical_panel, cam2)
    pp.view_mode_buttons[720].click()
    monkeypatch.setattr(cam2, "get_frame_rate_capability", lambda: None)
    feedback: list[str] = []
    monkeypatch.setattr(pp, "_show_view_mode_feedback", feedback.append)
    pp._apply_selected_view_mode()
    assert feedback == ["Cannot read frame-rate baseline"] and pp.view_mode_state.baseline is None
    assert not pp.recovery_state.mode_change_active and not pp.view_mode_state.changed

    # 3. Failure calls recovery_started() BEFORE emitting recovery_requested & clears worker; stray frame cannot clear failure.
    cam3 = _FakePhysicalViewCamera(ROI(1292, 964, 0, 0))
    cam3.is_streaming = False
    pp = _attach_physical_camera(shared_physical_panel, cam3)
    pp.recovery_state.mode_change_active, pp._active_view_mode_worker = True, object()
    observed: list[tuple[bool, bool, object]] = []
    cb = lambda _cid: observed.append(
        (pp.recovery_state.recovery_active, pp.recovery_state.recovery_failed, pp._active_view_mode_worker)
    )
    pp.recovery_requested.connect(cb)
    try:
        pp._finish_view_mode_change(None, "Stream restart failed")
        assert (
            pp._active_view_mode_worker is None
            and observed == [(True, False, None)]
            and pp.recovery_state.recovery_active
        )
        pp.recovery_state.recovery_failed = True
        pp.process_new_frame_data(np.zeros((8, 8), dtype=np.uint8))
        assert pp.recovery_state.recovery_failed is True
    finally:
        pp.recovery_requested.disconnect(cb)

    # 4. panel_closing suppresses recovery/watchdog side effects while still emitting auto_operation_finished.
    pp = _attach_physical_camera(shared_physical_panel, cam3)
    pp.recovery_state.mode_change_active, pp._active_view_mode_worker = True, object()
    pp.recovery_state.auto_op_active = pp.recovery_state.panel_closing = True
    pp.watchdog_timer.stop()
    rec_spy, auto_spy = QSignalSpy(pp.recovery_requested), QSignalSpy(pp.auto_operation_finished)
    pp._finish_view_mode_change(None, "Stream failed during close")
    assert pp._active_view_mode_worker is None and not pp.recovery_state.mode_change_active and rec_spy.count() == 0
    assert not pp.watchdog_timer.isActive() and auto_spy.count() == 1
    pp.handle_auto_result("auto_exposure", 1234.0)
    pp.handle_auto_error("auto_exposure", "closing error")
    pp.handle_auto_finished("auto_exposure")
    assert not pp.auto_operation_active and not pp.watchdog_timer.isActive() and auto_spy.count() == 2


def test_camera_panel_gamma_range_before_value_none_gain_flash_and_zero_sdk_storm(
    qtbot, monkeypatch, shared_display_panel, shared_physical_panel
):
    """SCI-008 / IOP-037 / IOP-021 / PERF-003: Gamma range order, None gain, flash timer reuse, & 0-SDK-call cached attach."""
    # 1. Auto error preserves feedback; 25 rapid flashes reuse 1 timer & restore baseline stylesheet.
    dp = _reset_display_panel(shared_display_panel)
    dp.handle_auto_error("auto_exposure", "camera detached")
    dp.handle_auto_error("auto_gain", "camera detached")
    assert dp.exposure_status.text() == "✗" and dp.gain_status.text() == "✗"

    baseline = "background-color: #fafafa; border: 1px solid #ccc;"
    dp.exposure_btn.setStyleSheet(baseline)
    for i in range(25):
        dp._flash_button_feedback(dp.exposure_btn, success=(i % 2 == 0))
    assert dp.exposure_btn.findChildren(QTimer) == [] and len(dp._button_flash_states) == 1
    flash_timer = next(iter(dp._button_flash_states.values()))[0]
    assert flash_timer.isSingleShot() and flash_timer.isActive() and flash_timer.interval() == 500
    flash_timer.start(1)
    qtbot.waitUntil(lambda: dp.exposure_btn.styleSheet() == baseline, timeout=2000)
    assert dp.exposure_btn.findChildren(QTimer) == []

    # 2. Gamma setRange runs before setValue; get_gain() -> None disables gain cleanly.
    class _GammaNoneGainStub(QObject):
        disconnected = Signal()
        new_frame = Signal(np.ndarray)
        identifier = "gamma-none-gain"
        camera_name = "Gamma None Gain"
        is_mono = True
        is_streaming = True
        is_simulated = False
        pixel_format = "Mono8"
        flip_horizontal = False
        flip_handled_by_viewport = True
        exposure_us = 10000.0
        gamma = 3.2
        gain_db = 0.0

        def get_gain(self):
            return None

        def get_feature_range(self, name: str):
            return (0.2, 4.0) if name == "Gamma" else (10.0, 100000.0) if "Exposure" in name else (0.0, 24.0)

        def is_feature_writable(self, _name: str) -> bool:
            return False

        def get_feature_capability(self, _name: str):
            return None

    monkeypatch.setattr(dp, "_start_conversion_worker", lambda: None)
    stub_cam = _GammaNoneGainStub()
    dp.set_camera(stub_cam)
    assert dp.gamma_control.min_val == pytest.approx(0.2) and dp.gamma_control.max_val == pytest.approx(4.0)
    assert dp.gamma_control.value() == pytest.approx(3.2, abs=0.005) and dp.gamma_control.edit.text() == "3.20"
    assert dp.gain_control.isEnabled() is False

    # 3. Cached VimbaCam metadata costs 0 GUI-thread SDK calls on set_camera() & refresh; cold refresh <= 30.
    device = CountingDevice(
        {
            "ExposureTime": CountingFeature(10000.0, (10.0, 100000.0), 1.0),
            "ExposureAuto": CountingFeature("Off", entries=("Off", "Once")),
            "Gain": CountingFeature(5.0, (0.0, 24.0), 0.1),
            "GainAuto": CountingFeature("Off", entries=("Off", "Once")),
            "Gamma": CountingFeature(1.2, (0.4, 2.4), 0.01),
            "Width": CountingFeature(1292, (1, 1292), 1),
            "Height": CountingFeature(964, (1, 964), 1),
            "OffsetX": CountingFeature(0, (0, 1292), 1),
            "OffsetY": CountingFeature(0, (0, 964), 1),
            "WidthMax": CountingFeature(1292),
            "HeightMax": CountingFeature(964),
        },
        device_id="DEV_COUNT",
    )
    vcam = VimbaCam("DEV_COUNT", camera_name="Counted")
    vcam.device = device
    vcam.refresh_settings_cache()
    device.reset_sdk_calls()

    pp = shared_physical_panel
    pp.camera = None
    monkeypatch.setattr(pp, "_start_conversion_worker", lambda: None)
    _reset_panel_flags(pp)
    try:
        pp.set_camera(vcam)
        assert device.sdk_calls == 0
        pp._refresh_view_mode_from_camera()
        pp._refresh_view_mode_from_camera()
        assert device.sdk_calls == 0
        vcam.invalidate_capability_caches()
        pp._refresh_view_mode_from_camera()
        assert 0 < device.sdk_calls <= 30
    finally:
        pp.camera = None


def test_parameter_control_endpoints_non_finite_validator_and_rapid_feedback(qtbot):
    """NEW-005 / BLIND-002 / IOP-037: Linear/log round-trip, NaN/Inf/bool rejection, setRange validator & stylesheet restore."""
    lin = ParameterControl(
        ParameterControlSpec(name="Zero-based", min_val=0.0, max_val=100.0, initial_val=50.0, scale="linear")
    )
    qtbot.addWidget(lin)
    assert lin.slider.value() == 500 and lin.value() == 50.0 and lin.edit.text() == "50"
    for val, pos in ((0.0, 0), (100.0, 1000)):
        lin.setValue(val)
        assert lin.slider.value() == pos and lin.value() == val
    lin.edit.setText("75")
    qtbot.keyClick(lin.edit, Qt.Key.Key_Enter)
    assert lin.slider.value() == 750 and lin.value() == 75.0 and lin.edit.text() == "75"

    spy = QSignalSpy(lin.valueChanged)
    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        lin.setValue(bad)  # type: ignore[arg-type]
        assert lin.value() == 75.0
    assert spy.count() == 0
    lin.setRange(0.2, 4.0)
    validator = lin.edit.validator()
    assert validator is not None and validator.bottom() == 0.2 and validator.top() == 4.0
    lin.setValue(3.5)
    assert abs(lin.value() - 3.5) < 0.005

    log = ParameterControl(
        ParameterControlSpec(name="Log", min_val=10.0, max_val=1000.0, initial_val=100.0, scale="log")
    )
    qtbot.addWidget(log)
    assert log.slider.value() == 500 and log.value() == 100.0
    for val, pos in ((10.0, 0), (1000.0, 1000)):
        log.setValue(val)
        assert log.slider.value() == pos and log.value() == val
    log.edit.setStyleSheet("color: #112233;")
    for _ in range(10):
        log.visual_feedback(True, duration_ms=1)
    assert "#e0ffe0" in log.edit.styleSheet()
    qtbot.waitUntil(lambda: log.edit.styleSheet() == "color: #112233;", timeout=2000)


def test_auto_op_worker_deleted_panel_and_prestart_conversion_teardown(qtbot):
    """NEW-001 / PR-04 / NEW-005: AutoOpWorker checks shiboken6.isValid; teardown waits for pre-start thread finish."""
    cam = SimulatedCamera("deleted-panel", width=8, height=8)
    panel = CameraPanel(None, "Deleted", CameraConfig(identifier="deleted-panel", name="Deleted", backend="simulation"))
    worker = AutoOpWorker(cam, "auto_exposure", panel)
    panel.close()
    qtbot.waitUntil(lambda: panel.is_conversion_shutdown_complete, timeout=2000)
    shiboken6.delete(panel)
    assert not shiboken6.isValid(panel)
    worker.run()

    class _PreStartThread(QObject):
        started = Signal()
        finished = Signal()
        quit_calls = 0

        def isRunning(self) -> bool:
            return False

        def quit(self) -> None:
            self.quit_calls += 1

    p2 = CameraPanel(None, "PreStart", CameraConfig(identifier="prestart", name="PreStart", backend="simulation"))
    qtbot.addWidget(p2)
    fake_t = _PreStartThread()
    p2.conversion_thread = fake_t  # type: ignore[assignment]
    p2.conversion_pipeline.thread_started, p2.conversion_pipeline.thread_finished = True, False
    fake_t.started.connect(p2._on_conversion_thread_started)
    fake_t.finished.connect(p2._finish_conversion_shutdown)

    p2.teardown_conversion_pipeline()
    assert not p2.is_conversion_shutdown_complete and fake_t.quit_calls == 1
    fake_t.started.emit()
    assert fake_t.quit_calls == 2 and not p2.is_conversion_shutdown_complete
    fake_t.finished.emit()
    assert p2.is_conversion_shutdown_complete
    p2.close()


def test_perf_a6_zero_copy_pinned_frame_formats_hflip_weakref_and_zero_cv2(qtbot, tmp_path, monkeypatch):
    """PERF-A6: Zero-copy PinnedFrame parity across all formats, opaque alpha=0, H-flip, weakref lifetime & zero cv2."""
    # Block any cv2 import throughout PERF-A6 even if an earlier hardware.camera test loaded cv2 in the same partition.
    monkeypatch.setitem(sys.modules, "cv2", None)
    # 1. Zero-copy format parity including Mono8_3D, alpha=0x00 Bgra8/Rgba8, Rgb8, 16-bit, and non-contiguous slices.
    cases: list[tuple[bool, str, np.ndarray, QImage.Format, tuple[int, int, int, int]]] = [
        (True, "Mono8", np.full((3, 5), 173, dtype=np.uint8), QImage.Format.Format_Grayscale8, (173, 173, 173, 255)),
        (
            True,
            "Mono8_3D",
            np.full((3, 5, 1), 91, dtype=np.uint8),
            QImage.Format.Format_Grayscale8,
            (91, 91, 91, 255),
        ),
        (
            True,
            "Mono16",
            np.full((3, 5), 0x7A7A, dtype=np.uint16),
            QImage.Format.Format_Grayscale16,
            (0x7A, 0x7A, 0x7A, 255),
        ),
        (
            False,
            "Bgr8",
            np.broadcast_to(np.array([20, 100, 220], dtype=np.uint8), (3, 5, 3)).copy(),
            QImage.Format.Format_BGR888,
            (220, 100, 20, 255),
        ),
        (
            False,
            "Rgb8",
            np.broadcast_to(np.array([220, 100, 20], dtype=np.uint8), (3, 5, 3)).copy(),
            QImage.Format.Format_RGB888,
            (220, 100, 20, 255),
        ),
        (
            False,
            "Bgra8",
            np.broadcast_to(np.array([20, 100, 220, 0], dtype=np.uint8), (3, 5, 4)).copy(),
            QImage.Format.Format_RGB32,
            (220, 100, 20, 255),
        ),
        (
            False,
            "Rgba8",
            np.broadcast_to(np.array([220, 100, 20, 0], dtype=np.uint8), (3, 5, 4)).copy(),
            QImage.Format.Format_RGBX8888,
            (220, 100, 20, 255),
        ),
        (
            False,
            "Bgr16",
            np.broadcast_to(np.array([0x1400, 0x6400, 0xDC00], dtype=np.uint16), (3, 5, 3)).copy(),
            QImage.Format.Format_BGR888,
            (0xDC, 0x64, 0x14, 255),
        ),
        (
            False,
            "Bgra16",
            np.broadcast_to(np.array([0x1400, 0x6400, 0xDC00, 0x0000], dtype=np.uint16), (3, 5, 4)).copy(),
            QImage.Format.Format_RGB32,
            (0xDC, 0x64, 0x14, 255),
        ),
    ]
    for is_mono, fmt_name, arr, expected_qt_fmt, expected_rgba in cases:
        worker = ImageConversionWorker(is_mono=is_mono, camera_name=f"perf-{fmt_name}", pixel_format=fmt_name)
        frames: list[PinnedFrame] = []
        errors: list[str] = []
        worker.frame_ready.connect(frames.append, Qt.ConnectionType.DirectConnection)
        worker.conversion_error.connect(errors.append, Qt.ConnectionType.DirectConnection)
        worker.process_frame(arr)
        assert errors == [] and len(frames) == 1
        pinned = frames[0]
        assert pinned.image.format() == expected_qt_fmt
        px = pinned.image.pixelColor(2, 1)
        assert (px.red(), px.green(), px.blue(), px.alpha()) == expected_rgba

    # Non-contiguous strided slice must still render pixel-exact via C_CONTIGUOUS guard.
    strided_base = np.zeros((4, 8, 3), dtype=np.uint8)
    strided_base[:, ::2, :] = [15, 85, 240]
    strided_slice = strided_base[:, ::2, :]
    assert not strided_slice.flags["C_CONTIGUOUS"]
    strided_worker = ImageConversionWorker(is_mono=False, camera_name="strided", pixel_format="Bgr8")
    strided_frames: list[PinnedFrame] = []
    strided_worker.frame_ready.connect(strided_frames.append, Qt.ConnectionType.DirectConnection)
    strided_worker.process_frame(strided_slice)
    assert len(strided_frames) == 1 and strided_frames[0].backing_owner is not None
    assert strided_frames[0].backing_owner.flags["C_CONTIGUOUS"]
    spx = strided_frames[0].image.pixelColor(1, 1)
    assert (spx.red(), spx.green(), spx.blue()) == (240, 85, 15)

    # 2. QPainter H-flip maps 4x1 source into exact QRect(2, 0, 4, 1) columns [2, 3, 4, 5] and keeps FPS unflipped.
    viewport = CameraViewportWidget()
    qtbot.addWidget(viewport)
    viewport.show_fps = False
    viewport.set_fps(60.0)
    assert viewport.uses_smooth_transform is False
    strip = np.array(
        [[[255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 255, 255]]],
        dtype=np.uint8,
    )
    strip_img = QImage(strip.data, 4, 1, int(strip.strides[0]), QImage.Format.Format_RGB888)
    flipped_frame = PinnedFrame(image=strip_img, backing_owner=strip, pixel_format="Rgb8", flip_horizontal=True)
    canvas = QImage(8, 1, QImage.Format.Format_RGB888)
    canvas.fill(QColor(0, 0, 0))
    painter = QPainter(canvas)
    try:
        dst_rect = viewport.paint_frame_to(painter, QRect(0, 0, 8, 1), flipped_frame)
    finally:
        painter.end()
    assert dst_rect == QRect(2, 0, 4, 1)
    observed_cols = [
        (canvas.pixelColor(x, 0).red(), canvas.pixelColor(x, 0).green(), canvas.pixelColor(x, 0).blue())
        for x in range(8)
    ]
    assert observed_cols == [
        (0, 0, 0),
        (0, 0, 0),
        (255, 255, 255),
        (0, 0, 255),
        (0, 255, 0),
        (255, 0, 0),
        (0, 0, 0),
        (0, 0, 0),
    ]

    # FPS overlay painted after painter.restore() must match an unflipped canvas pixel-for-pixel.
    viewport.show_fps = True
    viewport.set_fps(24.0)
    blank = np.zeros((32, 120, 3), dtype=np.uint8)
    blank_img = QImage(blank.data, 120, 32, int(blank.strides[0]), QImage.Format.Format_RGB888)
    ref_canvas = QImage(120, 32, QImage.Format.Format_RGB888)
    flip_canvas = QImage(120, 32, QImage.Format.Format_RGB888)
    for target_canvas, do_flip in ((ref_canvas, False), (flip_canvas, True)):
        target_canvas.fill(QColor(0, 0, 0))
        p = QPainter(target_canvas)
        try:
            viewport.paint_frame_to(
                p,
                QRect(0, 0, 120, 32),
                PinnedFrame(image=blank_img, backing_owner=blank, pixel_format="Rgb8", flip_horizontal=do_flip),
            )
        finally:
            p.end()
    assert flip_canvas == ref_canvas

    # 3. Single-flip end-to-end (NOT double-flipped!) for BOTH SimulatedCamera and VimbaCam through CameraPanel + save_latest_frame().
    sim_flip = SimulatedCamera("sim-flip-e2e", width=4, height=2, flip_horizontal=True, frame_interval=0.005)
    assert sim_flip.flip_handled_by_viewport is True
    raw_sim_frames: list[np.ndarray] = []
    sim_flip.new_frame.connect(raw_sim_frames.append, Qt.ConnectionType.DirectConnection)
    sim_panel = CameraPanel(
        None, "Sim Flip [SIMULATED]", CameraConfig(identifier="sim-flip-e2e", name="Sim Flip", backend="simulation")
    )
    qtbot.addWidget(sim_panel)
    sim_panel.show()
    sim_panel.set_camera(sim_flip)
    assert sim_panel.conversion_worker is not None
    assert not sim_panel.conversion_worker.isSignalConnected(
        QMetaMethod.fromSignal(sim_panel.conversion_worker.image_ready)
    )
    assert sim_flip.open()
    try:
        qtbot.waitUntil(lambda: bool(raw_sim_frames) and sim_panel.has_rendered_frame(), timeout=2000)
    finally:
        sim_flip.close()
    # Raw emitted frame must be UNFLIPPED (right - left == +64 mod 256); saved image must be SINGLE-FLIPPED (left - right == +64 mod 256).
    assert (int(raw_sim_frames[0][0, 3]) - int(raw_sim_frames[0][0, 0])) % 256 == 64
    sim_saved_path = tmp_path / "sim-flipped-save.png"
    assert sim_panel.save_latest_frame(sim_saved_path)
    sim_saved = QImage(str(sim_saved_path))
    assert (sim_saved.pixelColor(0, 0).red() - sim_saved.pixelColor(3, 0).red()) % 256 == 64
    sim_panel.close()
    qtbot.waitUntil(lambda: sim_panel.is_conversion_shutdown_complete, timeout=2000)

    vimba_flip = VimbaCam("vimba-flip-e2e", camera_name="Vimba Flip", flip_horizontal=True)
    vimba_flip.is_mono = False
    vimba_flip.settings.pixel_format = "Rgb8"
    assert vimba_flip.flip_handled_by_viewport is True and vimba_flip.pixel_format == "Rgb8"
    vimba_panel = CameraPanel(
        None, "Vimba Flip", CameraConfig(identifier="vimba-flip-e2e", name="Vimba Flip", backend="vimba")
    )
    qtbot.addWidget(vimba_panel)
    vimba_panel.show()
    vimba_panel.set_camera(vimba_flip)
    assert vimba_panel.conversion_worker is not None
    assert not vimba_panel.conversion_worker.isSignalConnected(
        QMetaMethod.fromSignal(vimba_panel.conversion_worker.image_ready)
    )
    vimba_flip.new_frame.emit(strip.copy())
    qtbot.waitUntil(vimba_panel.has_rendered_frame, timeout=2000)
    vimba_saved_path = tmp_path / "vimba-flipped-save.png"
    assert vimba_panel.save_latest_frame(vimba_saved_path)
    vimba_saved = QImage(str(vimba_saved_path))
    vimba_saved_cols = [
        (vimba_saved.pixelColor(x, 0).red(), vimba_saved.pixelColor(x, 0).green(), vimba_saved.pixelColor(x, 0).blue())
        for x in range(4)
    ]
    assert vimba_saved_cols == [(255, 255, 255), (0, 0, 255), (0, 255, 0), (255, 0, 0)]
    vimba_panel.close()
    qtbot.waitUntil(lambda: vimba_panel.is_conversion_shutdown_complete, timeout=2000)

    # 4. weakref.ref(arr) stays alive while PinnedFrame lives and collects once PinnedFrame is released.
    for is_mono, fmt_name, shape in (
        (True, "Mono8", (6, 8)),
        (True, "Mono8_3D", (6, 8, 1)),
        (False, "Bgr8", (6, 8, 3)),
    ):
        own_worker = ImageConversionWorker(is_mono=is_mono, camera_name=f"own-{fmt_name}", pixel_format=fmt_name)
        captured: list[PinnedFrame] = []
        own_worker.frame_ready.connect(captured.append, Qt.ConnectionType.DirectConnection)
        arr = np.full(shape, 77, dtype=np.uint8)
        ref = weakref.ref(arr)
        own_worker.process_frame(arr)
        del arr
        gc.collect()
        assert len(captured) == 1 and ref() is not None
        assert captured[0].backing_owner is not None
        assert captured[0].image.pixelColor(0, 0).red() == 77
        captured.clear()
        gc.collect()
        assert ref() is None

    # 5. Zero cv2 imported or referenced on camera driver/controls/UI/worker/presenter path.
    assert sys.modules.get("cv2") is None
    for mod_name in (
        "hardware.camera_frame_utils",
        "hardware.camera_controls",
        "hardware.camera",
        "hardware.simulated_camera",
        "logic.camera_presenter",
        "ui.camera_workers",
        "ui.camera_viewport",
        "ui.camera_widgets",
    ):
        mod = sys.modules.get(mod_name)
        assert mod is not None and "cv2" not in vars(mod)

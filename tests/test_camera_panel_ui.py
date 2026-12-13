"""CameraPanel display pipeline, parameter/gain coalescing, view modes, and ParameterControl UI tests."""

from __future__ import annotations

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication, Qt, QTimer
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QLabel

from config_model import CameraConfig
from hardware.camera import VimbaCam
from hardware.camera_capabilities import ROI, FeatureCapability
from tests.pure_helpers import FakeDevice, FakeFeature
from tests.qt_helpers import FastSimulatedCamera, cleanup_module_widget, make_settings
from tools.qt_test_lifecycle import native_window_roots
from ui.camera_widgets import VIEW_MODES, CameraPanel, ImageConversionWorker, ParameterControl


def _reset_panel_flags(panel: CameraPanel) -> None:
    for attr in (
        "_camera_shutdown_prepared",
        "_panel_closing",
        "_recovery_active",
        "_recovery_failed",
        "_auto_op_active",
        "_camera_mode_change_active",
    ):
        setattr(panel, attr, False)
    panel._controls_available_state = None


def _reset_display_panel(panel: CameraPanel) -> CameraPanel:
    panel.hide()
    for timer in (panel._resize_timer, panel._parameter_update_timer, panel.watchdog_timer):
        timer.stop()
    panel._latest_pixmap = panel._latest_qimage = panel.video_label._aspect_ratio = None
    panel._display_notification_pending = panel._camera_error_active = False
    panel.coalesced_images = panel.max_pending_images = 0
    panel._current_fps = 0.0
    panel.video_label.setPixmap(QPixmap())
    panel.video_label.setText("")
    panel.video_label.setStyleSheet("background-color: transparent; color: grey;")
    panel.set_controls_visibility(False)
    panel.clear_status_indicators()
    panel.resize(320, 240)
    if panel.settings is not None:
        panel.settings._settings.clear()
        panel.settings._settings.sync()
    return panel


@pytest.fixture(scope="module")
def shared_display_panel(qapp, tmp_path_factory):
    prev_roots = native_window_roots(qapp)
    panel = CameraPanel(
        None,
        "Display",
        CameraConfig(identifier="display", name="Display", backend="simulation"),
        settings=make_settings(tmp_path_factory.mktemp("cam-panel-display") / "settings.ini"),
    )
    try:
        yield panel
    finally:
        _reset_display_panel(panel)
        cleanup_module_widget(panel, qapp, prev_roots)


def _module_panel(qapp, title: str, cfg: CameraConfig):
    prev_roots = native_window_roots(qapp)
    panel = CameraPanel(None, title, cfg)
    try:
        yield panel
    finally:
        panel.camera = None
        cleanup_module_widget(panel, qapp, prev_roots)


@pytest.fixture(scope="module")
def shared_gain_panel(qapp):
    yield from _module_panel(qapp, "Fake", CameraConfig(identifier="fake-camera", name="Fake"))


@pytest.fixture(scope="module")
def shared_physical_panel(qapp):
    yield from _module_panel(
        qapp, "Physical", CameraConfig(identifier="physical-test", name="Physical", backend="vimba")
    )


def test_conversion_mailbox_coalesces_to_latest_frame(qtbot, monkeypatch):
    worker = ImageConversionWorker(is_mono=True, camera_name="mailbox")
    worker.set_active(True)
    processed = []
    monkeypatch.setattr(worker, "process_frame", lambda frame: processed.append(int(frame[0, 0])))
    for generation in range(1000):
        worker.submit_frame(np.full((1, 1), generation % 256, dtype=np.uint8))
    qtbot.waitUntil(lambda: len(processed) == 1)
    assert processed == [999 % 256] and worker.submitted_frames == 1000
    assert worker.coalesced_frames == 999 and worker.max_pending_frames == 1


def test_color_conversion_preserves_bgr_to_rgb_interpretation():
    worker, converted = ImageConversionWorker(is_mono=False, camera_name="color"), []
    worker.image_ready.connect(converted.append, Qt.ConnectionType.DirectConnection)
    frame = np.zeros((2, 3, 3), dtype=np.uint8)
    frame[:, :, 0] = 255  # BGR blue
    worker.process_frame(frame)
    assert len(converted) == 1 and converted[0].format() == QImage.Format.Format_RGB888
    assert converted[0].pixelColor(1, 1).blue() == 255 and converted[0].pixelColor(1, 1).red() == 0


def test_converted_image_notifications_coalesce_before_gui_display(qtbot, monkeypatch, shared_display_panel):
    panel = _reset_display_panel(shared_display_panel)
    panel.show()
    displayed = []
    monkeypatch.setattr(panel, "_display_converted_image", displayed.append)
    notifications = QSignalSpy(panel._display_image_ready)
    for generation in range(100):
        image = QImage(1, 1, QImage.Format.Format_Grayscale8)
        image.fill(generation)
        panel._accept_converted_image(image)
    assert notifications.count() == 1 and panel.coalesced_images == 99 and panel.max_pending_images == 1
    qtbot.waitUntil(lambda: len(displayed) == 1)
    assert displayed[0].pixelColor(0, 0).red() == 99


def test_full_resolution_screenshot_pixmap_keeps_orientation_and_color(shared_display_panel):
    panel = _reset_display_panel(shared_display_panel)
    image = QImage(32, 16, QImage.Format.Format_RGB888)
    image.fill(Qt.GlobalColor.black)
    image.setPixelColor(0, 0, Qt.GlobalColor.red)
    image.setPixelColor(31, 15, Qt.GlobalColor.blue)
    panel._display_converted_image(image)
    assert panel._latest_pixmap is not None
    assert (panel._latest_pixmap.width(), panel._latest_pixmap.height()) == (32, 16)
    img = panel._latest_pixmap.toImage()
    assert img.pixelColor(0, 0).red() > 200 and img.pixelColor(31, 15).blue() > 200


def test_roi_screenshot_source_keeps_native_acquired_dimensions(shared_display_panel):
    panel = _reset_display_panel(shared_display_panel)
    image = QImage(32, 12, QImage.Format.Format_Grayscale8)
    image.fill(127)
    panel._display_converted_image(image)
    assert panel._latest_pixmap is not None
    assert (panel._latest_pixmap.width(), panel._latest_pixmap.height()) == (32, 12)


def test_consecutive_frames_only_apply_transparent_style_once(monkeypatch, shared_display_panel):
    panel = _reset_display_panel(shared_display_panel)
    style_updates, orig = [], panel.video_label.setStyleSheet
    monkeypatch.setattr(panel.video_label, "setStyleSheet", lambda s: (style_updates.append(s), orig(s))[1])
    image = QImage(16, 12, QImage.Format.Format_Grayscale8)
    image.fill(127)
    for _ in range(5):
        panel._display_converted_image(image)
    assert style_updates == ["background-color: transparent;"]


def test_overlay_screenshot_button_saves_native_roi_without_gui_overlay(monkeypatch, tmp_path, shared_display_panel):
    panel = _reset_display_panel(shared_display_panel)
    panel.resize(240, 160)
    panel.show()
    image = QImage(64, 24, QImage.Format.Format_RGB888)
    image.fill(Qt.GlobalColor.darkBlue)
    panel._display_converted_image(image)
    panel.update_fps(30.4)
    panel._delayed_display_update()
    output = tmp_path / "native-roi.png"
    monkeypatch.setattr(
        "ui.camera_widgets.QFileDialog.getSaveFileName", lambda *_a, **_kw: (str(output), "PNG Images (*.png)")
    )

    panel.screenshot_btn.click()
    saved = QImage(str(output))
    assert (saved.width(), saved.height()) == (64, 24)
    assert saved.pixelColor(0, 0) == image.pixelColor(0, 0) and saved.pixelColor(10, 10) == image.pixelColor(10, 10)
    assert panel.video_label.pixmap() is not None and panel.video_label.pixmap().width() != saved.width()


def test_panel_shutdown_drops_pending_frame_and_stops_conversion_thread(qtbot):
    panel = CameraPanel(None, "Shutdown", CameraConfig(identifier="shutdown", name="Shutdown"))
    qtbot.addWidget(panel)
    panel.show()
    panel.set_camera(FastSimulatedCamera("shutdown", width=32, height=16))
    worker, thread = panel.conversion_worker, panel.conversion_thread
    worker.submit_frame(np.zeros((16, 32), dtype=np.uint8))
    panel.close()
    qtbot.waitUntil(lambda: panel._conversion_shutdown_complete)
    assert thread is not None and not thread.isRunning() and worker._latest_frame is None and panel._panel_closing


def test_simulated_camera_stream_keeps_presentation_mailboxes_bounded(qtbot):
    camera = FastSimulatedCamera("rate-60", width=16, height=12)
    panel = CameraPanel(None, "Rate 60", CameraConfig(identifier="rate-60", name="Rate 60"))
    qtbot.addWidget(panel)
    panel.show()
    panel.set_camera(camera)
    assert camera.open()
    try:
        qtbot.waitUntil(lambda: camera._frame_count >= 4 and panel._latest_pixmap is not None, timeout=2000)
        assert panel.conversion_worker.max_pending_frames <= 1 and panel.max_pending_images <= 1
    finally:
        camera.close()
        panel.close()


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
    panel._parameter_update_timer.stop()
    panel._pending_parameter_updates.clear()
    _reset_panel_flags(panel)
    camera = VimbaCam("fake-camera", camera_name="Fake")
    camera.device = device
    panel.camera = camera
    camera.disconnected.connect(panel._cancel_pending_parameter_updates)
    panel._update_controls_from_camera()
    panel._update_control_availability()
    return camera, panel


def _gain_panel(device, qtbot):
    camera = VimbaCam("fake-camera", camera_name="Fake")
    camera.device = device
    panel = CameraPanel(camera, "Fake", CameraConfig(identifier="fake-camera", name="Fake"))
    qtbot.addWidget(panel)
    return camera, panel


def test_manual_gain_uses_camera_range_and_disables_auto_gain(shared_gain_panel):
    device = _gain_device()
    camera, panel = _attach_gain_device(shared_gain_panel, device)
    assert panel.gain_control.isEnabled() and panel.gain_control.min_val == 2.0 and panel.gain_control.max_val == 22.0
    assert panel.gain_control.edit.text() == "5.00"
    panel._handle_parameter_changed("gain", 8.0)
    assert (
        device.features["Gain"].set_calls == 1 and camera.gain_db == 8.0 and device.features["GainAuto"].value == "Off"
    )
    assert camera.set_auto_gain_once() and device.features["GainAuto"].value == "Once"


@pytest.mark.parametrize("via_drag", [False, True])
def test_gain_write_failure_reads_back_camera_value(monkeypatch, via_drag, shared_gain_panel):
    orig = QTimer.singleShot
    monkeypatch.setattr(QTimer, "singleShot", lambda _d, *a: orig(0, *a))
    device = _gain_device()
    camera, panel = _attach_gain_device(shared_gain_panel, device)
    gain = device.features["Gain"]
    gain.fail_write = True
    if via_drag:
        panel.gain_control.slider.setSliderDown(True)
        panel.gain_control.slider.setValue(650)
        panel.gain_control.slider.setSliderDown(False)
    else:
        panel._handle_parameter_changed("gain", 9.0)
    QCoreApplication.processEvents()
    assert gain.set_calls == 1 and camera.gain_db == 5.0 and panel.gain_control.edit.text() == "5.00"


def test_manual_gain_control_is_disabled_when_feature_is_unsupported(shared_gain_panel):
    _camera, panel = _attach_gain_device(shared_gain_panel, _gain_device(gain_supported=False))
    assert not panel.gain_control.isEnabled()


def test_slider_drag_coalesces_gain_writes_and_applies_latest_value(shared_gain_panel):
    device = _gain_device()
    _camera, panel = _attach_gain_device(shared_gain_panel, device)
    gain, slider = device.features["Gain"], panel.gain_control.slider
    slider.setSliderDown(True)
    for position in range(150, 751, 30):
        slider.setValue(position)
    assert gain.set_calls == 0
    slider.setSliderDown(False)
    assert gain.set_calls == 1 and gain.value == panel.gain_control.value()


@pytest.mark.parametrize("trigger", ["shutdown", "recovery", "disconnect"])
def test_pending_slider_change_is_cancelled_on_lifecycle_transition(qtbot, trigger):
    device = _gain_device()
    camera, panel = _gain_panel(device, qtbot)
    gain = device.features["Gain"]
    panel.gain_control.slider.setSliderDown(True)
    panel.gain_control.slider.setValue(650)
    assert panel._pending_parameter_updates
    if trigger == "shutdown":
        panel.prepare_camera_shutdown()
    elif trigger == "recovery":
        panel.recovery_started()
        panel.gain_control.slider.setSliderDown(False)
    else:
        camera.disconnected.emit()
    assert not panel._pending_parameter_updates and not panel._parameter_update_timer.isActive()
    panel._flush_pending_parameter_updates()
    assert gain.set_calls == 0
    panel.close()


def test_pending_slider_change_is_discarded_when_camera_changes(qtbot):
    device = _gain_device()
    _camera, panel = _gain_panel(device, qtbot)
    old_gain = device.features["Gain"]
    panel.gain_control.slider.setSliderDown(True)
    panel.gain_control.slider.setValue(600)
    replacement, replacement_panel = _gain_panel(_gain_device(), qtbot)
    panel.camera = replacement
    panel.gain_control.slider.setSliderDown(False)
    panel._flush_pending_parameter_updates()
    assert old_gain.set_calls == 0 and replacement_panel.camera is replacement
    panel.close()
    replacement_panel.close()


def test_two_panels_keep_dragged_gain_updates_isolated(qtbot):
    first_dev, second_dev = _gain_device(), _gain_device()
    _, first_panel = _gain_panel(first_dev, qtbot)
    _, second_panel = _gain_panel(second_dev, qtbot)
    first_slider, second_slider = first_panel.gain_control.slider, second_panel.gain_control.slider
    for slider, pos in ((first_slider, 700), (second_slider, 300)):
        slider.setSliderDown(True)
        slider.setValue(pos)
    first_slider.setSliderDown(False)
    assert first_dev.features["Gain"].set_calls == 1 and second_dev.features["Gain"].set_calls == 0
    assert second_panel._pending_parameter_updates
    second_slider.setSliderDown(False)
    assert (
        second_dev.features["Gain"].set_calls == 1
        and first_dev.features["Gain"].value != second_dev.features["Gain"].value
    )
    first_panel.close()
    second_panel.close()


def test_repeated_identical_drag_values_write_once(shared_gain_panel):
    device = _gain_device()
    _camera, panel = _attach_gain_device(shared_gain_panel, device)
    panel.gain_control.slider.setSliderDown(True)
    for _ in range(3):
        panel._handle_parameter_changed("gain", 8.0)
    panel.gain_control.slider.setSliderDown(False)
    assert device.features["Gain"].set_calls == 1 and device.features["Gain"].value == 8.0


class _FakePhysicalViewCamera:
    identifier, camera_name, is_streaming, is_open = "physical-test", "Physical", True, True

    def __init__(self, roi):
        self.roi, self.apply_calls, self.restore_calls = roi, [], []
        self.calls = {name: 0 for name in ("get_roi", "get_capabilities", "get_frame_rate_capability")}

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


def _attach_physical_camera(panel: CameraPanel, camera: _FakePhysicalViewCamera) -> CameraPanel:
    panel.hide()
    panel.set_controls_visibility(False)
    panel._view_mode_baseline, panel._view_mode_changed = None, False
    _reset_panel_flags(panel)
    panel.camera = camera
    panel._refresh_view_mode_from_camera()
    panel._update_control_availability()
    return panel


def _physical_panel(qtbot, camera):
    panel = CameraPanel(None, "Physical", CameraConfig(identifier="physical-test", name="Physical", backend="vimba"))
    qtbot.addWidget(panel)
    panel.camera = camera
    panel._refresh_view_mode_from_camera()
    return panel


def test_camera_controls_keep_feed_local_overlay_and_collapsed_settings_drawer(shared_display_panel):
    panel = _reset_display_panel(shared_display_panel)
    panel.show()
    layout = panel.overlay_actions.layout()
    assert layout.indexOf(panel.screenshot_btn) == 0 and layout.indexOf(panel.settings_button) == 1
    assert not panel.screenshot_btn.icon().isNull() and panel.screenshot_btn.toolTip() == "Save camera screenshot"
    assert panel.screenshot_btn.accessibleName() == "Save camera screenshot"
    assert not panel.settings_button.icon().isNull() and panel.settings_button.isCheckable()
    assert not panel.settings_button.isChecked()
    assert panel.controls_container.isHidden() and panel.settings_drawer.isHidden()
    assert not hasattr(panel, "view_mode_status")
    assert not any(k in lbl.text() for lbl in panel.findChildren(QLabel) for k in ("ROI", "Aspect", "ROI cap"))

    panel.settings_button.click()
    assert panel.controls_container.isVisible() and panel.settings_drawer.isVisible()
    assert panel.controls_container.isAncestorOf(panel.view_mode_selector)
    for c in (panel.exposure_control, panel.gain_control, panel.gamma_control):
        assert panel.settings_drawer.isAncestorOf(c)


def test_segmented_selector_has_five_accessible_exclusive_presets(shared_physical_panel):
    panel = _attach_physical_camera(shared_physical_panel, _FakePhysicalViewCamera(ROI(1292, 964, 0, 0)))
    assert [panel.view_mode_buttons[h].text() for h, *_ in VIEW_MODES] == ["Full", "720", "480", "240", "120"]
    assert [panel.view_mode_buttons[h].accessibleName() for h, *_ in VIEW_MODES] == [
        "Full camera mode — 1292 by 964",
        "720 crop — 1292 by 720",
        "480 crop — 1292 by 480",
        "240 crop — 1292 by 240",
        "120 crop — 1292 by 120",
    ]
    assert panel.view_mode_button_group.exclusive() and panel.view_mode_button_group.checkedId() == 964
    panel.view_mode_buttons[720].click()
    assert panel.view_mode_button_group.checkedId() == 720 and panel.view_mode_apply.isEnabled()
    assert sum(b.isChecked() for b in panel.view_mode_buttons.values()) == 1


def test_startup_refresh_maps_known_rois_and_custom_roi(shared_physical_panel):
    panel = _attach_physical_camera(shared_physical_panel, _FakePhysicalViewCamera(ROI(1292, 964, 0, 0)))
    assert panel.view_mode_button_group.checkedId() == 964 and panel.view_mode_custom_label.isHidden()

    panel.camera = _FakePhysicalViewCamera(ROI(1292, 480, 0, 242))
    panel._refresh_view_mode_from_camera()
    assert panel.view_mode_button_group.checkedId() == 480

    panel.camera = _FakePhysicalViewCamera(ROI(1280, 900, 0, 0))
    panel._refresh_view_mode_from_camera()
    assert panel.view_mode_button_group.checkedId() == -1 and panel.view_mode_custom_label.text() == "Custom"
    assert not panel.view_mode_custom_label.isHidden() and not panel.view_mode_apply.isEnabled()
    assert all(not b.isChecked() for b in panel.view_mode_buttons.values())


def test_pending_selection_has_zero_camera_io_and_apply_is_explicit(qtbot):
    camera = _FakePhysicalViewCamera(ROI(1292, 964, 0, 0))
    panel = _physical_panel(qtbot, camera)
    before = camera.calls.copy()

    panel.view_mode_buttons[240].click()
    assert panel.view_mode_button_group.checkedId() == 240 and panel.view_mode_apply.isEnabled()
    assert camera.calls == before and camera.apply_calls == [] and not panel._camera_mode_change_active
    assert not hasattr(panel, "_active_view_mode_worker")

    panel.view_mode_buttons[964].click()
    assert panel.view_mode_button_group.checkedId() == 964 and not panel.view_mode_apply.isEnabled()
    assert camera.calls == before and camera.apply_calls == []

    panel.view_mode_buttons[240].click()
    panel.view_mode_apply.click()
    qtbot.waitUntil(lambda: not panel._camera_mode_change_active, timeout=3000)
    assert camera.apply_calls == [(1292, 240, True)] and panel.view_mode_button_group.checkedId() == 240
    assert camera.roi == ROI(1292, 240, 0, 362) and panel._current_roi == camera.roi
    assert not panel.view_mode_apply.isEnabled()
    panel.close()
    assert len(camera.restore_calls) == 1


def test_hardware_refresh_updates_selector_without_apply_transaction(shared_physical_panel):
    camera = _FakePhysicalViewCamera(ROI(1292, 964, 0, 0))
    panel = _attach_physical_camera(shared_physical_panel, camera)
    applies_before = list(camera.apply_calls)
    camera.roi = ROI(1292, 720, 0, 122)
    panel._refresh_view_mode_from_camera()
    assert panel.view_mode_button_group.checkedId() == 720 and camera.apply_calls == applies_before
    assert not panel.view_mode_apply.isEnabled()

    camera.roi = ROI(1280, 900, 0, 0)
    panel._refresh_view_mode_from_camera()
    assert panel.view_mode_button_group.checkedId() == -1 and not panel.view_mode_custom_label.isHidden()
    assert not panel.view_mode_apply.isEnabled() and camera.apply_calls == applies_before


def test_segmented_selector_stays_compact_centered_and_keyboard_accessible(shared_physical_panel):
    panel = _attach_physical_camera(shared_physical_panel, _FakePhysicalViewCamera(ROI(1292, 964, 0, 0)))
    panel.resize(900, 500)
    panel.show()
    panel.settings_button.click()
    QCoreApplication.processEvents()

    assert panel.view_mode_selector.width() == 215 and panel.view_mode_apply.width() == 68
    assert all(panel.view_mode_buttons[h].height() == 28 for h, *_ in VIEW_MODES)
    assert panel.view_mode_buttons[964].focusPolicy() != Qt.FocusPolicy.NoFocus
    left = panel.view_mode_label.mapTo(panel.controls_container, panel.view_mode_label.rect().topLeft()).x()
    right = panel.view_mode_apply.mapTo(panel.controls_container, panel.view_mode_apply.rect().topRight()).x()
    assert abs((left + right) / 2 - panel.controls_container.rect().center().x()) <= 2

    panel.view_mode_buttons[720].setFocus()
    QTest.keyClick(panel.view_mode_buttons[720], Qt.Key.Key_Space)
    assert panel.view_mode_button_group.checkedId() == 720 and panel.view_mode_apply.isEnabled()

    panel.resize(380, 430)
    QCoreApplication.processEvents()
    assert all(b.isVisible() for b in panel.view_mode_buttons.values())
    assert panel.view_mode_apply.geometry().right() < panel.controls_container.width()


def test_prepare_camera_shutdown_restores_baseline_once_before_close(qtbot):
    camera = _FakePhysicalViewCamera(ROI(1292, 964, 0, 0))
    panel = _physical_panel(qtbot, camera)
    panel.view_mode_buttons[480].click()
    panel._view_mode_baseline, panel._view_mode_changed = {"roi": camera.roi, "rate": 30.0}, True
    panel.prepare_camera_shutdown()
    panel.prepare_camera_shutdown()
    assert len(camera.restore_calls) == 1 and panel._panel_closing
    panel.close()


def test_missing_frame_rate_capability_does_not_start_mode_worker(monkeypatch, shared_physical_panel):
    camera = _FakePhysicalViewCamera(ROI(1292, 964, 0, 0))
    panel = _attach_physical_camera(shared_physical_panel, camera)
    panel.view_mode_buttons[720].click()
    monkeypatch.setattr(camera, "get_frame_rate_capability", lambda: None)
    feedback: list[str] = []
    monkeypatch.setattr(panel, "_show_view_mode_feedback", feedback.append)
    panel._apply_selected_view_mode()
    assert feedback == ["Cannot read frame-rate baseline"] and panel._view_mode_baseline is None
    assert not panel._camera_mode_change_active and not panel._view_mode_changed


@pytest.mark.parametrize(
    ("name", "min_val", "max_val", "initial_val", "scale", "edit_text", "expected_slider"),
    [("Zero-based", 0.0, 100.0, 50.0, "linear", "75", 750), ("Log", 10.0, 1000.0, 100.0, "log", None, None)],
    ids=["linear", "log"],
)
def test_parameter_control_slider_endpoints_edit_and_round_trip(
    qtbot, name, min_val, max_val, initial_val, scale, edit_text, expected_slider
):
    widget = ParameterControl(name=name, min_val=min_val, max_val=max_val, initial_val=initial_val, scale=scale)
    qtbot.addWidget(widget)
    assert widget.slider.value() == 500 and widget.value() == initial_val
    if scale == "linear":
        assert widget.edit.text() == "50"
    for val, pos in ((min_val, 0), (max_val, 1000)):
        widget.setValue(val)
        assert widget.slider.value() == pos and widget.value() == val
    if edit_text is not None:
        widget.edit.setText(edit_text)
        qtbot.keyClick(widget.edit, Qt.Key.Key_Enter)
        assert widget.slider.value() == expected_slider and widget.value() == float(edit_text)
        assert widget.edit.text() == edit_text


def test_auto_error_after_camera_detaches_preserves_feedback(shared_display_panel):
    panel = _reset_display_panel(shared_display_panel)
    panel.handle_auto_error("auto_exposure", "camera detached")
    assert panel.exposure_status.text() == "✗"
    panel.handle_auto_error("auto_gain", "camera detached")
    assert panel.gain_status.text() == "✗"


def test_camera_take_screenshot_is_atomic_tags_simulated_and_preserves_existing_on_failure(
    qtbot, monkeypatch, tmp_path
):
    from pathlib import Path

    from PySide6.QtGui import QColor

    from ui import camera_widgets

    panel = CameraPanel(
        None,
        "[SIMULATED] Alignment Cam",
        CameraConfig(identifier="sim-cam", name="Alignment Cam", backend="simulation"),
    )
    qtbot.addWidget(panel)
    pixmap = QPixmap(8, 8)
    pixmap.fill(QColor("steelblue"))
    panel._latest_pixmap = pixmap

    dest = tmp_path / "shot.png"
    default_paths: list[str] = []
    monkeypatch.setattr(
        camera_widgets.QFileDialog,
        "getSaveFileName",
        lambda _parent, _caption, initial_path, _filter: default_paths.append(initial_path) or (str(dest), "PNG"),
    )

    panel.take_screenshot()

    assert Path(default_paths[0]).name.startswith("[SIMULATED]_Alignment_Cam_")
    assert dest.is_file() and dest.stat().st_size > 0
    original_bytes = dest.read_bytes()
    assert not list(tmp_path.glob(".iopanel-shot-*"))

    # If pixmap.save fails, existing file stays intact and sibling temp file is removed.
    class _FailingPixmap:
        def isNull(self):
            return False

        def save(self, _path):
            return False

    panel._latest_pixmap = _FailingPixmap()  # type: ignore[assignment]
    panel.take_screenshot()

    assert dest.read_bytes() == original_bytes
    assert not list(tmp_path.glob(".iopanel-shot-*"))


def test_camera_take_screenshot_guards_closing_and_window_shutdown_before_and_after_dialog(
    qtbot, monkeypatch, tmp_path
):
    """W2-04: take_screenshot must bail out before and after QFileDialog when panel/window is shutting down."""
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from ui import camera_widgets

    host = QWidget()
    host._shutdown_requested = False  # type: ignore[attr-defined]
    qtbot.addWidget(host)
    panel = CameraPanel(
        None,
        "[SIMULATED] Shutdown Cam",
        CameraConfig(identifier="sim-shutdown-cam", name="Shutdown Cam", backend="simulation"),
        parent=host,
    )
    layout = QVBoxLayout(host)
    layout.addWidget(panel)
    pixmap = QPixmap(8, 8)
    pixmap.fill(QColor("steelblue"))
    panel._latest_pixmap = pixmap

    dest = tmp_path / "should_not_exist.png"
    dialog_calls = 0

    def fail_or_count_dialog(*_args):
        nonlocal dialog_calls
        dialog_calls += 1
        return str(dest), "PNG"

    monkeypatch.setattr(camera_widgets.QFileDialog, "getSaveFileName", fail_or_count_dialog)

    # 1) Pre-dialog _panel_closing returns early without opening dialog.
    panel._panel_closing = True
    panel.take_screenshot()
    assert dialog_calls == 0

    # 2) Pre-dialog top-level _shutdown_requested returns early without opening dialog.
    panel._panel_closing = False
    host._shutdown_requested = True  # type: ignore[attr-defined]
    panel.take_screenshot()
    assert dialog_calls == 0

    # 3) Post-dialog _panel_closing aborts before saving.
    host._shutdown_requested = False  # type: ignore[attr-defined]

    def dialog_sets_panel_closing(*_args):
        nonlocal dialog_calls
        dialog_calls += 1
        panel._panel_closing = True
        return str(dest), "PNG"

    monkeypatch.setattr(camera_widgets.QFileDialog, "getSaveFileName", dialog_sets_panel_closing)
    panel.take_screenshot()
    assert dialog_calls == 1
    assert not dest.exists()
    assert not list(tmp_path.glob(".iopanel-shot-*"))

    # 4) Post-dialog top-level _shutdown_requested aborts before saving.
    panel._panel_closing = False

    def dialog_sets_window_shutdown(*_args):
        nonlocal dialog_calls
        dialog_calls += 1
        host._shutdown_requested = True  # type: ignore[attr-defined]
        return str(dest), "PNG"

    monkeypatch.setattr(camera_widgets.QFileDialog, "getSaveFileName", dialog_sets_window_shutdown)
    panel.take_screenshot()
    assert dialog_calls == 2
    assert not dest.exists()
    assert not list(tmp_path.glob(".iopanel-shot-*"))

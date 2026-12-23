"""Camera display panel facade composing viewport, controls drawer, workers, and pure presenter (Layer 3C)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, override

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import QSignalBlocker, QSize, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QFont, QImage, QPixmap
from PySide6.QtWidgets import QFileDialog, QFrame, QLabel, QSizePolicy, QVBoxLayout, QWidget

from hardware.camera_capabilities import ROI
from logic import camera_presenter
from logic.camera_presenter import (
    VIEW_MODES,
    CameraControlSnapshot,
    CameraPanelCompatMixin,
    CameraRecoveryStateMachine,
    CameraStatusSnapshot,
    ParameterControlSpec,
)
from logic.config_model import CameraConfig
from ui import camera_viewport, camera_workers
from ui import constants as ui_constants
from ui.app_settings import AppSettings
from ui.camera_controls_drawer import CameraControlsDrawer, ParameterControl
from ui.camera_viewport import CameraViewportWidget
from ui.camera_workers import AutoOpWorker, ImageConversionWorker, PinnedFrame, ViewModeSignals, ViewModeWorker
from ui.primitives.lifecycle import DeferredCloseGuard, is_widget_shutting_down

logger = logging.getLogger("LabApp.camera_widgets")

CAMERA_WATCHDOG_INTERVAL_MS = ui_constants.CAMERA_WATCHDOG_INTERVAL_MS

__all__ = [
    "CAMERA_WATCHDOG_INTERVAL_MS",
    "VIEW_MODES",
    "AutoOpWorker",
    "CameraControlSnapshot",
    "CameraControlsDrawer",
    "CameraPanel",
    "CameraRecoveryStateMachine",
    "CameraStatusSnapshot",
    "CameraViewportWidget",
    "ImageConversionWorker",
    "ParameterControl",
    "ParameterControlSpec",
    "PinnedFrame",
    "QFileDialog",
    "QTimer",
    "ViewModeSignals",
    "ViewModeWorker",
    "create_camera_error_placeholder",
    "time",
]


def create_camera_error_placeholder(message: str, parent: QWidget | None = None) -> QWidget:
    """Create a consistent warning card placeholder for invalid or unconfigured camera entries."""
    placeholder = QFrame(parent)
    placeholder.setObjectName("cameraErrorPlaceholder")
    placeholder.setStyleSheet(
        "QFrame#cameraErrorPlaceholder { border: 1px solid #ffcdd2; border-radius: 5px; background-color: #ffebee; }"
        "QLabel { color: #c62828; font-weight: normal; background: transparent; }"
    )
    placeholder.setMinimumSize(220, 120)
    placeholder.setMaximumWidth(350)
    placeholder.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
    layout = QVBoxLayout(placeholder)
    layout.setContentsMargins(10, 10, 10, 10)
    layout.setSpacing(5)
    icon_label = QLabel()
    try:
        std_icon = (parent or placeholder).style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MessageBoxWarning)
        if not std_icon.isNull():
            icon_label.setPixmap(std_icon.pixmap(QSize(32, 32)))
    except Exception as exc:  # noqa: BLE001 - best-effort platform icon lookup.
        logger.warning("Could not load standard warning icon: %s", exc)
        icon_label.setText("⚠️")
        icon_label.setFont(QFont("Segoe UI Symbol", 20))
    icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    text_label = QLabel(message)
    text_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    text_label.setWordWrap(True)
    layout.addWidget(icon_label)
    layout.addWidget(text_label)
    placeholder.setToolTip(f"Camera Initialization Error: {message.replace('\n', ' ')}")
    return placeholder


class CameraPanel(CameraPanelCompatMixin, QFrame):
    """Main camera display panel composing viewport, controls drawer, and zero-copy worker."""

    maximize_requested = Signal()
    recovery_requested = Signal(str)
    auto_operation_finished = Signal()
    status_changed = Signal()
    _display_image_ready = Signal()
    conversion_shutdown_complete = Signal()

    def __init__(
        self,
        camera: Any | None,
        title: str,
        config: CameraConfig,
        parent: QWidget | None = None,
        settings: AppSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self.camera: Any | None = camera
        self.config, self._panel_title, self.settings = config, title, settings
        self.camera_identifier = config.identifier
        self.last_save_dir = settings.camera_screenshot_directory(config.identifier) if settings else Path.cwd()
        self.recovery_state = CameraRecoveryStateMachine()
        self._close_guard = DeferredCloseGuard(self)
        self.conversion_pipeline = camera_workers.ConversionPipelineManager(self)
        self.display_bridge = camera_viewport.CameraFrameDisplayBridge()
        self._camera_shutdown_prepared, self._controls_available_state = False, None
        self._display_size_cache: QtCore.QSize | None = None
        self._last_resize_time, self.controls_visible, self._thread_pool = 0.0, False, QThreadPool.globalInstance()
        self._display_image_ready.connect(self._display_latest_converted_image, Qt.ConnectionType.QueuedConnection)
        self._resize_timer = camera_viewport.make_single_shot_timer(
            self, ui_constants.CAMERA_RESIZE_UPDATE_DELAY_MS, self._delayed_display_update
        )
        self.watchdog_timer = camera_viewport.make_single_shot_timer(
            self, CAMERA_WATCHDOG_INTERVAL_MS, self._on_watchdog_timeout
        )
        self._flasher = camera_viewport.ButtonFeedbackFlasher(self)
        self._button_flash_states = self._flasher.states
        self._build_layout()
        if camera is not None:
            camera.disconnected.connect(self.cancel_pending_parameter_updates)
        self.controls_container.setVisible(self.controls_visible)
        self.clear_status_indicators()
        self.refresh_view_mode()

    def _build_layout(self) -> None:
        obj_name = f"cameraPanel_{self.camera.identifier if self.camera else self._panel_title.replace(' ', '_')}"
        self.main_layout, self.title_label = camera_viewport.configure_camera_panel_frame(
            self, object_name=obj_name, title=self._panel_title, is_simulation=self.config.backend == "simulation"
        )
        drawer = CameraControlsDrawer(camera_presenter.extract_camera_control_snapshot(self.camera), self)
        self._controls_drawer = self.controls_container = drawer
        self.view_mode_state, self._param_debouncer = drawer.view_mode_state, drawer.param_debouncer
        self._parameter_update_timer = drawer.param_debouncer.timer
        self._pending_parameter_updates = drawer.param_debouncer.pending_updates
        for attr in CameraControlsDrawer.WIDGET_ATTRS:
            setattr(self, attr, getattr(drawer, attr))
        drawer.connect_handlers(
            on_selection=self._update_view_mode_availability,
            on_apply=self._apply_selected_view_mode,
            on_param=self._handle_parameter_changed,
            on_flush=self._flush_pending_parameter_updates,
            on_auto=self._start_auto_op,
        )
        self.main_layout.addWidget(drawer)
        msg = (
            ui_constants.MSG_CAMERA_WAITING
            if self.camera
            else ui_constants.MSG_CAMERA_CONNECTING.format(self._panel_title)
        )
        area = camera_viewport.CameraVideoArea(
            initial_message=msg,
            controls_visible=self.controls_visible,
            on_screenshot=self.take_screenshot,
            on_toggle_controls=self.set_controls_visibility,
            parent=self,
        )
        self.video_container: QWidget = area
        self.viewport, self.video_label, self.overlay_actions = area.viewport, area.viewport, area.overlay_actions
        self.screenshot_btn, self.settings_button = area.screenshot_btn, area.settings_button
        self.main_layout.addWidget(area, stretch=1)

    panel_title = property(lambda self: self._panel_title)
    active_view_mode_worker = property(lambda self: getattr(self, "_active_view_mode_worker", None))
    button_flash_states = property(lambda self: self._button_flash_states)
    resize_timer = property(lambda self: self._resize_timer)
    auto_operation_active = property(lambda self: self.recovery_state.auto_op_active)
    is_conversion_shutdown_complete = property(lambda self: self.conversion_pipeline.shutdown_complete)

    @property
    def _conversion_close_pending(self) -> bool:
        return self._close_guard.close_pending

    @_conversion_close_pending.setter
    def _conversion_close_pending(self, pending: bool) -> None:
        self._close_guard.mark_close_pending() if pending else self._close_guard.clear_close_pending()

    def camera_status_snapshot(self) -> CameraStatusSnapshot:
        """Return a pure read-only snapshot of panel streaming, recovery, and frame state."""
        return self.recovery_state.status_snapshot(
            has_camera=self.camera is not None,
            is_streaming=bool(getattr(self.camera, "is_streaming", False)),
            has_rendered_frame=self.has_rendered_frame(),
        )

    def _emit_status_update(self) -> None:
        self.update_control_availability()
        self.status_changed.emit()

    def set_camera(self, camera: Any) -> None:
        """Attach a live camera instance, start its conversion worker, and refresh controls."""
        if self.recovery_state.panel_closing or self.camera is not None:
            if self.camera is not None:
                logger.warning("CameraPanel for %s is already assigned a camera.", self._panel_title)
            return
        self.camera = camera
        camera.disconnected.connect(self.cancel_pending_parameter_updates)
        self.cancel_pending_parameter_updates()
        self.status_changed.emit()
        self.setObjectName(f"cameraPanel_{camera.identifier}")
        self._start_conversion_worker()
        self.conversion_pipeline.sync_source(camera)
        self._set_presentation_enabled(self.isVisible())
        self._update_controls_from_camera()
        self.refresh_view_mode()
        self.update_control_availability()

    def update_control_availability(self) -> None:
        available = self.recovery_state.controls_available
        if self._controls_available_state == available:
            return
        self._controls_available_state = available
        self.controls_container.setEnabled(available)
        self._update_view_mode_availability()

    def arm_watchdog(self) -> None:
        if self.recovery_state.can_arm_watchdog(has_camera=self.camera is not None, is_visible=self.isVisible()):
            self.watchdog_timer.start()

    def _show_recovery_warning(self, message: str, *, clear_frame: bool = True) -> None:
        self.watchdog_timer.stop()
        self.viewport.show_status("warning", message, clear_frame=clear_frame)
        self._emit_status_update()

    def _on_watchdog_timeout(self) -> None:
        action = self.recovery_state.on_watchdog_timeout(
            has_camera=self.camera is not None, is_visible=self.isVisible()
        )
        if action == "mark_unavailable":
            self._show_recovery_warning("Camera unavailable: no frames after recovery", clear_frame=False)
        elif action == "request_recovery":
            self.recovery_started()
            if self.camera is not None:
                self.recovery_requested.emit(self.camera.identifier)

    def recovery_started(self) -> None:
        self.cancel_pending_parameter_updates()
        self.recovery_state.begin_recovery()
        self.display_bridge.set_compat_pixmap(None)
        self._show_recovery_warning("Recovering camera…")

    def recovery_succeeded(self) -> None:
        if not self.recovery_state.complete_recovery_success():
            return
        self.conversion_pipeline.sync_source(self.camera)
        self.viewport.setText("Camera reopened; waiting for frames…")
        self.refresh_view_mode()
        self._emit_status_update()
        self.arm_watchdog()

    def recovery_failed(self, message: str) -> None:
        if self.recovery_state.complete_recovery_failure():
            self._show_recovery_warning(message or "Camera recovery failed")

    def _start_conversion_worker(self) -> None:
        self.conversion_pipeline.start(
            self.camera,
            panel_title=self._panel_title,
            on_frame=self._accept_converted_image,
            on_error=self._handle_conversion_error,
            on_started=self._on_conversion_thread_started,
            on_finished=self._finish_conversion_shutdown,
        )

    def _on_conversion_thread_started(self) -> None:
        self.conversion_pipeline.on_thread_started()

    def _update_controls_from_camera(self) -> None:
        if self.camera is not None:
            self._controls_drawer.apply_snapshot(camera_presenter.extract_camera_control_snapshot(self.camera))

    def refresh_view_mode(self, *, roi: ROI | None = None) -> None:
        self.view_mode_state.refresh(self.camera, backend=self.config.backend, busy=self.recovery_state.busy, roi=roi)

    def _update_view_mode_availability(self, *_args: object) -> None:
        self.view_mode_state.update_availability(
            self.camera, backend=self.config.backend, busy=self.recovery_state.busy
        )

    def _apply_selected_view_mode(self) -> None:
        if self.recovery_state.panel_closing or self.camera is None or self.recovery_state.mode_change_active:
            return
        self.cancel_pending_parameter_updates()
        worker = self.view_mode_state.create_worker(
            self.camera,
            on_missing_baseline=self._show_view_mode_feedback,
            signal_parent=self,
            on_finished=self._finish_view_mode_change,
        )
        if worker is None:
            return
        self.recovery_state.mode_change_active = True
        self.watchdog_timer.stop()
        self.viewport.setText("Applying camera mode…")
        self.update_control_availability()
        self._active_view_mode_worker: ViewModeWorker | None = worker
        self._thread_pool.start(worker)

    def _finish_view_mode_change(self, result: Any, error: str) -> None:
        self.recovery_state.mode_change_active = False
        if hasattr(self, "_active_view_mode_worker"):
            self._active_view_mode_worker = None
        if self.recovery_state.panel_closing:
            self.auto_operation_finished.emit()
            return
        if result is not None:
            self.recovery_state.camera_error_active = False
            self.display_bridge.set_compat_pixmap(None)
            self.display_bridge.last_frame_size = None
            self.conversion_pipeline.sync_source(self.camera)
            self.view_mode_state.apply_success_result(
                result,
                camera=self.camera,
                viewport=self.viewport,
                backend=self.config.backend,
                busy=self.recovery_state.busy,
            )
        else:
            self.settings_button.setChecked(True)
            self._show_view_mode_feedback(f"Mode change failed: {error}")
            if self.camera is not None and not self.camera.is_streaming:
                self.recovery_started()
                self.recovery_requested.emit(self.camera.identifier)
        self.update_control_availability()
        self.arm_watchdog()
        self.auto_operation_finished.emit()

    def _show_view_mode_feedback(self, message: str) -> None:
        self._controls_drawer.show_view_mode_feedback(message)

    def _handle_parameter_changed(self, name: str, value: float) -> None:
        self._param_debouncer.handle_change(
            name,
            value,
            self.camera,
            can_apply=self.recovery_state.can_accept_user_control(has_camera=self.camera is not None),
        )

    def _flush_pending_parameter_updates(self) -> None:
        self._param_debouncer.flush(
            self.camera, can_apply_fn=lambda c: self.recovery_state.can_accept_user_control(has_camera=c is not None)
        )

    def cancel_pending_parameter_updates(self) -> None:
        self._param_debouncer.cancel()

    def handle_camera_error_message(self, message: str) -> None:
        self.recovery_state.camera_error_active = True
        self.viewport.show_status("warning", message)
        self.status_changed.emit()

    def set_controls_visibility(self, visible: bool) -> None:
        self.controls_visible = bool(visible)
        self._controls_drawer.set_drawer_visible(self.controls_visible)
        with QSignalBlocker(self.settings_button):
            self.settings_button.setChecked(self.controls_visible)
        if self.controls_visible:
            self._update_view_mode_availability()
        if self.settings is not None:
            self.settings.set_camera_controls_visible(self.camera_identifier, self.controls_visible)

    def get_controls_visible(self) -> bool:
        return self.controls_visible

    def _is_screenshot_shutting_down(self) -> bool:
        return is_widget_shutting_down(
            self, self.recovery_state.panel_closing, self.conversion_pipeline.shutdown_requested
        )

    def take_screenshot(self) -> None:
        """Capture the current native-resolution frame and save it atomically."""
        ctx = camera_viewport.ScreenshotPromptContext(
            self._panel_title,
            self.camera,
            self.last_save_dir,
            time.strftime("%Y%m%d-%H%M%S"),
            QFileDialog,
            self.settings,
            self.camera_identifier,
        )
        saved_dir = camera_viewport.capture_panel_screenshot(
            self,
            self.display_bridge.snapshot_for_save(),
            ctx,
            is_shutting_down=self._is_screenshot_shutting_down,
            on_feedback=lambda ok: self._flash_button_feedback(self.screenshot_btn, success=ok),
        )
        if saved_dir is not None:
            self.last_save_dir = saved_dir

    def _flash_button_feedback(self, button: QWidget, success: bool) -> None:
        self._flasher.flash(button, success)

    def _start_auto_op(self, op_type: str) -> None:
        if not self.recovery_state.can_accept_user_control(has_camera=self.camera is not None):
            return
        self.cancel_pending_parameter_updates()
        if not self._controls_drawer.begin_auto_op(op_type):
            return
        self.recovery_state.auto_op_active = True
        self.watchdog_timer.stop()
        self.update_control_availability()
        self._thread_pool.start(AutoOpWorker(self.camera, op_type, self))

    @Slot(str)
    def handle_auto_finished(self, op_type: str) -> None:
        del op_type
        self.recovery_state.auto_op_active = False
        if not self.recovery_state.panel_closing:
            self._controls_drawer.set_auto_buttons_enabled(True)
            self.update_control_availability()
            self.arm_watchdog()
        self.auto_operation_finished.emit()

    @Slot(str, float)
    def handle_auto_result(self, op_type: str, result_value: float) -> None:
        if self.recovery_state.panel_closing or not camera_presenter.is_finite_number(result_value):
            return
        self._controls_drawer.schedule_auto_outcome(
            self, op_type, success=True, value=result_value, clear_cb=self.clear_status_indicators, timer_cls=QTimer
        )

    @Slot(str, str)
    def handle_auto_error(self, op_type: str, error_str: str) -> None:
        if self.recovery_state.panel_closing:
            return
        logger.error("Auto operation '%s' failed: %s", op_type, error_str)
        reverted = camera_presenter.read_auto_revert_value(
            self.camera, op_type, auto_exposure_key=ui_constants.OP_AUTO_EXPOSURE
        )
        self._controls_drawer.schedule_auto_outcome(
            self, op_type, success=False, value=reverted, clear_cb=self.clear_status_indicators, timer_cls=QTimer
        )

    def clear_status_indicators(self, control: str | None = None) -> None:
        self._controls_drawer.clear_status_indicators(control)

    def process_new_frame_data(self, frame: np.ndarray | None = None) -> None:
        del frame
        should_arm, state_changed = self.recovery_state.on_frame_activity()
        if state_changed:
            self._emit_status_update()
        if should_arm:
            self.arm_watchdog()

    def _handle_conversion_error(self, error_msg: str) -> None:
        logger.warning("Failed to process frame for %s: %s", self._panel_title, error_msg)

    def _accept_converted_image(self, payload: PinnedFrame | QImage) -> None:
        if self.display_bridge.accept(payload, closing=self.recovery_state.panel_closing):
            self._display_image_ready.emit()

    def _display_latest_converted_image(self) -> None:
        payload = self.display_bridge.take_pending(closing=self.recovery_state.panel_closing)
        if payload is not None:
            self._display_converted_image(payload)

    def _set_presentation_enabled(self, enabled: bool) -> None:
        self.display_bridge.set_presentation_enabled(
            enabled, closing=self.recovery_state.panel_closing, worker=self.conversion_pipeline.worker
        )

    def _display_converted_image(self, payload: PinnedFrame | QImage) -> None:
        if not self.recovery_state.camera_error_active and not self.display_bridge.display(self.viewport, payload):
            self._delayed_display_update()

    def set_frame_pixmap(self, pixmap: QPixmap | None) -> None:
        self.display_bridge.set_compat_pixmap(pixmap)
        self._delayed_display_update()

    def has_rendered_frame(self) -> bool:
        return self.display_bridge.snapshot_for_save() is not None

    def save_latest_frame(self, path: str | Path) -> bool:
        snapshot = self.display_bridge.snapshot_for_save()
        return False if snapshot is None else camera_workers.save_frame_snapshot(snapshot, Path(path))

    def update_fps(self, fps: float) -> None:
        self.viewport.set_fps(fps)
        self.process_new_frame_data()

    def _delayed_display_update(self) -> None:
        if not self.recovery_state.camera_error_active:
            self.display_bridge.delayed_update(self.viewport)

    @override
    def mouseDoubleClickEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.maximize_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    @override
    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        self._set_presentation_enabled(True)
        self.arm_watchdog()

    @override
    def hideEvent(self, event: QtGui.QHideEvent) -> None:
        super().hideEvent(event)
        self._set_presentation_enabled(False)
        self.watchdog_timer.stop()

    @override
    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        super().resizeEvent(event)
        now = time.monotonic()
        if now - self._last_resize_time > (ui_constants.CAMERA_RESIZE_EVENT_THROTTLE_MS / 1000.0):
            self._display_size_cache = self.viewport.size()
            self._last_resize_time = now
        self._resize_timer.start(ui_constants.CAMERA_RESIZE_UPDATE_DELAY_MS)

    def reset_for_test_reuse(self, *, title: str | None = None, config: CameraConfig | None = None) -> None:
        """Reset transient timers, camera attachment, recovery flags, and display state for test reuse."""
        self.hide()
        for timer in (self._resize_timer, self._param_debouncer.timer, self.watchdog_timer):
            timer.stop()
        self._flasher.stop_all()
        self._button_flash_states.clear()
        if self.camera is not None:
            try:
                self.camera.disconnected.disconnect(self.cancel_pending_parameter_updates)
            except (TypeError, RuntimeError):
                pass
        self.camera = self._controls_available_state = None
        if hasattr(self, "_active_view_mode_worker"):
            del self._active_view_mode_worker
        self._camera_shutdown_prepared = False
        if config is not None:
            self.config, self.camera_identifier = config, config.identifier
        if title is not None:
            self._panel_title = title
        self.recovery_state = CameraRecoveryStateMachine()
        self._param_debouncer.pending_updates.clear()
        self.display_bridge.reset()
        self.viewport.aspect_ratio = None
        self.clear_status_indicators()
        self.update_control_availability()

    def prepare_camera_shutdown(self) -> None:
        """Restore camera view-mode baseline and halt new panel work before producer teardown."""
        if self._camera_shutdown_prepared:
            return
        self._camera_shutdown_prepared = True
        self.recovery_state.panel_closing = True
        self.cancel_pending_parameter_updates()
        self.view_mode_state.restore_baseline_if_needed(self.camera)
        self._set_presentation_enabled(False)
        self.watchdog_timer.stop()
        self._resize_timer.stop()
        self._flasher.stop_all()
        if hasattr(self, "_active_view_mode_worker"):
            self._active_view_mode_worker = None

    def _begin_close_shutdown(self) -> None:
        self.prepare_camera_shutdown()
        self.teardown_conversion_pipeline()

    @override
    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        if self._close_guard.handle_close_event(
            event,
            is_ready_to_close=lambda: self.conversion_pipeline.shutdown_complete,
            begin_shutdown=self._begin_close_shutdown,
        ):
            super().closeEvent(event)

    def teardown_conversion_pipeline(self) -> None:
        """Disconnect and stop the conversion consumer once, even after thread exit."""
        if self.conversion_pipeline.teardown(self.camera):
            self._finish_conversion_shutdown()

    def _finish_conversion_shutdown(self) -> None:
        if self.conversion_pipeline.finish_shutdown():
            self.conversion_shutdown_complete.emit()
            self._close_guard.resume_close_if_pending()

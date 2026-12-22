"""Zero-copy QPainter camera viewport widget with aspect-ratio lock, H-flip, and state-driven QSS."""

from __future__ import annotations

import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, override

import shiboken6
from PySide6.QtCore import QObject, QRect, QSize, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPaintEvent, QPixmap
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QStyle,
    QStyleOption,
    QVBoxLayout,
    QWidget,
)

from logic.camera_presenter import build_default_screenshot_filename
from ui.camera_workers import ImageConversionWorker, PinnedFrame, write_atomic_screenshot
from ui.constants import MSG_CAMERA_WAITING
from ui.primitives.forms import make_icon_tool_button
from ui.primitives.styling import CameraVideoStatus, camera_video_status_qss, dark_overlay_toolbutton_qss
from ui.typography import make_font

ViewportState = CameraVideoStatus | Literal["error"]


def compute_destination_rect(target_rect: QRect, image_size: QSize) -> QRect:
    """Compute a centered, aspect-ratio-preserving destination rectangle inside ``target_rect``."""
    if target_rect.isEmpty() or image_size.isEmpty():
        return QRect()
    scaled = image_size.scaled(target_rect.size(), Qt.AspectRatioMode.KeepAspectRatio)
    left = target_rect.left() + (target_rect.width() - scaled.width()) // 2
    top = target_rect.top() + (target_rect.height() - scaled.height()) // 2
    return QRect(left, top, scaled.width(), scaled.height())


class CameraViewportWidget(QWidget):
    """Aspect-locked video viewport painting ``PinnedFrame.image`` directly via ``QPainter.drawImage``."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._aspect_ratio_value: float | None = None
        self._frame: PinnedFrame | None = None
        self._compat_pixmap: QPixmap | None = None
        self._viewport_state: ViewportState | None = None
        self._applying_state_qss = False
        self._current_fps: float = 0.0
        self._show_fps: bool = True
        self._fps_font = make_font("mono", 10, QFont.Weight.Bold)
        self._fps_color = QColor("lime")
        self._text: str = ""
        self._alignment: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignCenter
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    @property
    def aspect_ratio(self) -> float | None:
        return self._aspect_ratio_value

    @aspect_ratio.setter
    def aspect_ratio(self, value: float | None) -> None:
        self._aspect_ratio_value = value

    @property
    def _aspect_ratio(self) -> float | None:
        return self._aspect_ratio_value

    @_aspect_ratio.setter
    def _aspect_ratio(self, value: float | None) -> None:
        self._aspect_ratio_value = value

    @property
    def viewport_state(self) -> ViewportState | None:
        return self._viewport_state

    @property
    def current_fps(self) -> float:
        return self._current_fps

    @current_fps.setter
    def current_fps(self, fps: float) -> None:
        self.set_fps(fps)

    @property
    def show_fps(self) -> bool:
        return self._show_fps

    @show_fps.setter
    def show_fps(self, visible: bool) -> None:
        self._show_fps = bool(visible)
        self.update()

    @property
    def uses_smooth_transform(self) -> bool:
        """Enable ``SmoothPixmapTransform`` at <= 30 FPS and fast nearest scaling above 30 FPS."""
        return self._current_fps <= 30.0

    def set_fps(self, fps: float) -> None:
        """Update the displayed FPS overlay value and scaling hint."""
        self._current_fps = float(fps)
        if self._frame is not None or self._compat_pixmap is not None:
            self.update()

    def set_aspect_ratio(self, width: int, height: int) -> None:
        """Maintain the aspect ratio ``width / height`` during layout geometry calculations."""
        if height > 0:
            new_ar = width / height
            if self._aspect_ratio_value is None or abs(new_ar - self._aspect_ratio_value) > 1e-6:
                self._aspect_ratio_value = new_ar
                self.updateGeometry()
        else:
            self._aspect_ratio_value = None

    setAspectRatio = set_aspect_ratio

    def _apply_viewport_state(self, state: ViewportState, qss: str) -> None:
        if self._viewport_state == state:
            return
        self._viewport_state = state
        self._applying_state_qss = True
        try:
            self.setStyleSheet(qss)
        finally:
            self._applying_state_qss = False

    @override
    def setStyleSheet(self, styleSheet: str) -> None:
        if not self._applying_state_qss:
            self._viewport_state = None
        super().setStyleSheet(styleSheet)

    def set_frame(self, frame: PinnedFrame | None) -> None:
        """Bind a zero-copy ``PinnedFrame`` for direct ``QPainter.drawImage`` rendering."""
        if frame is None or frame.image.isNull():
            self._frame = None
            self._compat_pixmap = None
            self.update()
            return
        self._frame = frame
        self._compat_pixmap = None
        self._text = ""
        self._apply_viewport_state("active", camera_video_status_qss("active"))
        self.set_aspect_ratio(frame.image.width(), frame.image.height())
        self.update()

    def show_status(self, state: CameraVideoStatus, message: str, *, clear_frame: bool = True) -> None:
        """Display a status message using state-driven QSS without polling ``styleSheet()``."""
        if clear_frame:
            self._frame = None
            self._compat_pixmap = None
        self._text = message
        self._apply_viewport_state(state, camera_video_status_qss(state))
        self.update()

    def setText(self, text: str) -> None:
        """Compatibility setter displaying status text and clearing any live image."""
        self._frame = None
        self._compat_pixmap = None
        self._text = text
        self.update()

    def text(self) -> str:
        """Return the current status message text."""
        return self._text

    def setAlignment(self, alignment: Qt.AlignmentFlag) -> None:
        """Set text alignment for status messages."""
        self._alignment = alignment
        self.update()

    def alignment(self) -> Qt.AlignmentFlag:
        return self._alignment

    def setPixmap(self, pixmap: QPixmap) -> None:
        """Compatibility setter for tests/callers passing a ``QPixmap`` directly."""
        self._frame = None
        self._compat_pixmap = None if pixmap.isNull() else pixmap
        if self._compat_pixmap is not None:
            self._text = ""
        self.update()

    def pixmap(self) -> QPixmap:
        """Lazily synthesize a scaled ``QPixmap`` ONLY when requested explicitly by legacy callers."""
        if self._compat_pixmap is not None:
            return self._compat_pixmap
        if self._frame is None or self._frame.image.isNull():
            return QPixmap()
        image = self._frame.image
        if self._frame.flip_horizontal:
            image = image.flipped(Qt.Orientation.Horizontal)
        target_size = self.size()
        if not target_size.isEmpty() and target_size.width() > 0 and target_size.height() > 0:
            mode = (
                Qt.TransformationMode.SmoothTransformation
                if self.uses_smooth_transform
                else Qt.TransformationMode.FastTransformation
            )
            image = image.scaled(target_size, Qt.AspectRatioMode.KeepAspectRatio, mode)
        return QPixmap.fromImage(image)

    def paint_frame_to(self, painter: QPainter, target_rect: QRect, frame: PinnedFrame) -> QRect:
        """Paint ``frame`` into ``target_rect`` with H-flip and unflipped FPS overlay; return destination rect."""
        dst_rect = compute_destination_rect(target_rect, frame.image.size())
        if dst_rect.isEmpty():
            return dst_rect
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self.uses_smooth_transform)
        if frame.flip_horizontal:
            painter.save()
            painter.translate(2 * dst_rect.left() + dst_rect.width(), 0)
            painter.scale(-1.0, 1.0)
            painter.drawImage(dst_rect, frame.image)
            painter.restore()
        else:
            painter.drawImage(dst_rect, frame.image)
        if self._show_fps:
            self._paint_fps_overlay(painter, dst_rect)
        return dst_rect

    def _paint_fps_overlay(self, painter: QPainter, dst_rect: QRect) -> None:
        painter.setPen(self._fps_color)
        painter.setFont(self._fps_font)
        painter.drawText(dst_rect.left() + 5, dst_rect.top() + 20, f"FPS: {self._current_fps:.1f}")

    def _paint_background(self, painter: QPainter) -> None:
        option = QStyleOption()
        option.initFrom(self)
        style = self.style()
        if style is not None:
            style.drawPrimitive(QStyle.PrimitiveElement.PE_Widget, option, painter, self)

    def _paint_compat_pixmap(self, painter: QPainter, bounds_rect: QRect, pixmap: QPixmap) -> None:
        dst_rect = compute_destination_rect(bounds_rect, pixmap.size())
        if dst_rect.isEmpty():
            return
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self.uses_smooth_transform)
        painter.drawPixmap(dst_rect, pixmap)

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        try:
            self._paint_background(painter)
            bounds = self.contentsRect()
            if self._frame is not None and not self._frame.image.isNull():
                self.paint_frame_to(painter, bounds, self._frame)
            elif self._compat_pixmap is not None and not self._compat_pixmap.isNull():
                self._paint_compat_pixmap(painter, bounds, self._compat_pixmap)
            elif self._text:
                painter.setPen(self.palette().color(self.foregroundRole()))
                painter.drawText(bounds, int(self._alignment) | int(Qt.TextFlag.TextWordWrap), self._text)
        finally:
            painter.end()

    @override
    def hasHeightForWidth(self) -> bool:
        return self._aspect_ratio_value is not None

    @override
    def heightForWidth(self, arg__1: int) -> int:
        if self._aspect_ratio_value is not None and self._aspect_ratio_value > 1e-6:
            return int(arg__1 / self._aspect_ratio_value)
        return super().heightForWidth(arg__1)

    @override
    def sizeHint(self) -> QSize:
        if self.hasHeightForWidth():
            current_hint_width = max(self.width(), 100)
            return QSize(current_hint_width, self.heightForWidth(current_hint_width))
        return super().sizeHint()


class CameraVideoArea(QWidget):
    """Video viewport container hosting ``CameraViewportWidget`` and floating screenshot/settings buttons."""

    def __init__(
        self,
        *,
        initial_message: str,
        controls_visible: bool,
        on_screenshot: Callable[[], object],
        on_toggle_controls: Callable[[bool], object],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        video_layout = QGridLayout(self)
        video_layout.setContentsMargins(0, 0, 0, 0)

        self.viewport = CameraViewportWidget(self)
        self.viewport.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.viewport.show_status("waiting", initial_message)
        video_layout.addWidget(self.viewport, 0, 0)

        self.overlay_actions = QWidget(self)
        self.overlay_actions.setObjectName("cameraOverlayActions")
        overlay_layout = QHBoxLayout(self.overlay_actions)
        overlay_layout.setContentsMargins(0, 0, 0, 0)
        overlay_layout.setSpacing(2)

        self.screenshot_btn = make_icon_tool_button(
            "camera-white.svg",
            "Save camera screenshot",
            accessible_name="Save camera screenshot",
            size=28,
            parent=self.overlay_actions,
        )
        self.screenshot_btn.setObjectName("cameraScreenshotButton")
        self.screenshot_btn.clicked.connect(on_screenshot)

        self.settings_button = make_icon_tool_button(
            "settings.svg",
            "Show or hide camera settings",
            accessible_name="Toggle camera settings",
            size=28,
            parent=self.overlay_actions,
        )
        self.settings_button.setObjectName("cameraSettingsGear")
        self.settings_button.setCheckable(True)
        self.settings_button.setChecked(controls_visible)
        self.settings_button.toggled.connect(on_toggle_controls)

        overlay_qss = dark_overlay_toolbutton_qss()
        for button in (self.screenshot_btn, self.settings_button):
            button.setIconSize(QSize(16, 16))
            button.setStyleSheet(overlay_qss)
            overlay_layout.addWidget(button)
        video_layout.addWidget(self.overlay_actions, 0, 0, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)


def make_single_shot_timer(owner: QObject, interval_ms: int, callback: Callable[[], object]) -> QTimer:
    """Create a parented single-shot ``QTimer`` bound to ``callback``."""
    timer = QTimer(owner)
    timer.setSingleShot(True)
    timer.setInterval(interval_ms)
    timer.timeout.connect(callback)
    return timer


class ButtonFeedbackFlasher(QObject):
    """Reusable single-shot green/red feedback flash controller avoiding timer accumulation."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.states: dict[int, tuple[QTimer, weakref.ref[QWidget], str]] = {}

    def flash(self, button: QWidget, success: bool, *, duration_ms: int = 500) -> None:
        if not shiboken6.isValid(button):
            return
        key = id(button)
        state = self.states.get(key)
        if state is None or state[1]() is not button:
            if state is not None and shiboken6.isValid(state[0]):
                state[0].stop()
                state[0].deleteLater()
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._on_timeout)
            self.states[key] = (timer, weakref.ref(button), button.styleSheet())
        else:
            timer, btn_ref, _orig = state
            if not timer.isActive():
                self.states[key] = (timer, btn_ref, button.styleSheet())
        color = "#ccffcc" if success else "#ffcccc"
        button.setStyleSheet(f"background-color: {color}; border: 1px solid {'green' if success else 'red'};")
        timer.start(duration_ms)

    def stop_all(self) -> None:
        for timer, _btn_ref, _style in self.states.values():
            if shiboken6.isValid(timer):
                timer.stop()

    @Slot()
    def _on_timeout(self) -> None:
        sender = self.sender()
        for key, (timer, btn_ref, original_style) in list(self.states.items()):
            if timer is not sender:
                continue
            button = btn_ref()
            if button is not None and shiboken6.isValid(button):
                button.setStyleSheet(original_style)
            else:
                self.states.pop(key, None)
                if shiboken6.isValid(timer):
                    timer.deleteLater()
            break


class CameraFrameDisplayBridge:
    """Thread-safe display coalescing mailbox and latest-frame/compat-pixmap bridge for a viewport."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.presentation_enabled = False
        self.latest_qimage: PinnedFrame | QImage | None = None
        self.notification_pending = False
        self.coalesced_images = 0
        self.max_pending_images = 0
        self.latest_frame: PinnedFrame | None = None
        self.custom_pixmap_override: Any = None
        self.last_frame_size: tuple[int, int] | None = None

    def accept(self, payload: PinnedFrame | QImage, *, closing: bool) -> bool:
        with self._lock:
            if closing or not self.presentation_enabled:
                return False
            if self.latest_qimage is not None:
                self.coalesced_images += 1
            self.latest_qimage = payload
            self.max_pending_images = 1
            if not self.notification_pending:
                self.notification_pending = True
                return True
            return False

    def take_pending(self, *, closing: bool) -> PinnedFrame | QImage | None:
        with self._lock:
            payload, self.latest_qimage = self.latest_qimage, None
            self.notification_pending = False
            active = self.presentation_enabled and not closing
        return payload if active else None

    def set_presentation_enabled(
        self,
        enabled: bool,
        *,
        closing: bool,
        worker: ImageConversionWorker | None,
    ) -> None:
        with self._lock:
            self.presentation_enabled = enabled and not closing
            if not self.presentation_enabled:
                self.latest_qimage = None
                self.notification_pending = False
        if worker is not None:
            worker.set_active(enabled)

    def display(self, viewport: CameraViewportWidget, payload: PinnedFrame | QImage) -> bool:
        frame = (
            payload
            if isinstance(payload, PinnedFrame)
            else PinnedFrame(image=payload, backing_owner=None, pixel_format="QImage")
            if isinstance(payload, QImage)
            else None
        )
        if frame is None or frame.image.isNull():
            self.latest_frame = self.custom_pixmap_override = None
            return False
        self.latest_frame, self.custom_pixmap_override = frame, None
        frame_size = (frame.image.width(), frame.image.height())
        if frame_size != self.last_frame_size or viewport.aspect_ratio is None:
            self.last_frame_size = frame_size
            viewport.set_aspect_ratio(frame_size[0], frame_size[1])
        viewport.set_frame(frame)
        return True

    def delayed_update(self, viewport: CameraViewportWidget) -> None:
        if self.latest_frame is not None and not self.latest_frame.image.isNull():
            viewport.set_frame(self.latest_frame)
        elif isinstance(self.custom_pixmap_override, QPixmap) and not self.custom_pixmap_override.isNull():
            viewport.setPixmap(self.custom_pixmap_override)
        else:
            viewport.show_status("inactive", MSG_CAMERA_WAITING)

    def snapshot_for_save(self) -> PinnedFrame | Any | None:
        if self.custom_pixmap_override is not None:
            return None if self.custom_pixmap_override.isNull() else self.custom_pixmap_override
        return self.latest_frame if self.latest_frame is not None and not self.latest_frame.image.isNull() else None

    @property
    def compat_pixmap(self) -> Any:
        return self.get_compat_pixmap()

    @compat_pixmap.setter
    def compat_pixmap(self, value: Any) -> None:
        self.set_compat_pixmap(value)

    def get_compat_pixmap(self) -> Any:
        if self.custom_pixmap_override is not None:
            return self.custom_pixmap_override
        if self.latest_frame is None or self.latest_frame.image.isNull():
            return None
        image = (
            self.latest_frame.image.flipped(Qt.Orientation.Horizontal)
            if self.latest_frame.flip_horizontal
            else self.latest_frame.image
        )
        return QPixmap.fromImage(image)

    def set_compat_pixmap(self, value: Any) -> None:
        if value is None:
            self.latest_frame = self.custom_pixmap_override = None
        elif isinstance(value, QPixmap):
            self.custom_pixmap_override = None
            self.latest_frame = (
                None
                if value.isNull()
                else PinnedFrame(image=value.toImage(), backing_owner=None, pixel_format="QPixmap")
            )
        else:
            self.latest_frame = None
            self.custom_pixmap_override = value

    def reset(self) -> None:
        self.set_compat_pixmap(None)
        self.latest_qimage = self.last_frame_size = None
        self.notification_pending = False
        self.coalesced_images = self.max_pending_images = 0


@dataclass(frozen=True)
class ScreenshotPromptContext:
    """Immutable context for prompting and saving a camera panel screenshot."""

    panel_title: str
    camera: Any
    initial_dir: Path
    timestamp: str
    file_dialog_cls: Any = QFileDialog
    settings: Any = None
    camera_identifier: str = ""


def configure_camera_panel_frame(
    panel: QFrame,
    *,
    object_name: str,
    title: str,
    is_simulation: bool,
) -> tuple[QVBoxLayout, QLabel | None]:
    """Configure base ``CameraPanel`` frame geometry, main layout, and optional simulation title."""
    panel.setObjectName(object_name)
    panel.setFrameStyle(QFrame.Shape.StyledPanel | QFrame.Shadow.Raised)
    panel.setMinimumSize(320, 240)
    panel.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    main_layout = QVBoxLayout(panel)
    main_layout.setContentsMargins(4, 4, 4, 4)
    main_layout.setSpacing(4)
    title_label: QLabel | None = None
    if is_simulation:
        title_label = QLabel(title, panel)
        title_label.setObjectName("simulatedCameraTitle")
        main_layout.addWidget(title_label)
    return main_layout, title_label


def prompt_and_save_screenshot(
    parent: QWidget,
    snapshot: PinnedFrame | Any,
    context: ScreenshotPromptContext,
    *,
    is_shutting_down: Callable[[], bool],
) -> tuple[bool | None, Path | None]:
    """Prompt for a screenshot path and save atomically; return ``(saved_or_none_if_cancelled, saved_dir)``."""
    default_name = build_default_screenshot_filename(context.panel_title, context.camera, timestamp=context.timestamp)
    file_path, _ = context.file_dialog_cls.getSaveFileName(
        parent,
        "Save Screenshot",
        str(context.initial_dir / default_name),
        "PNG Images (*.png);;JPEG Images (*.jpg);;BMP Images (*.bmp)",
    )
    if not file_path or not shiboken6.isValid(parent) or is_shutting_down():
        return (None, None)
    dest = Path(file_path)
    saved = write_atomic_screenshot(snapshot, dest)
    if saved and context.settings is not None:
        context.settings.set_camera_screenshot_directory(context.camera_identifier, dest.parent)
    return (saved, dest.parent if saved else None)


def capture_panel_screenshot(
    parent: QWidget,
    snapshot: PinnedFrame | Any | None,
    context: ScreenshotPromptContext,
    *,
    is_shutting_down: Callable[[], bool],
    on_feedback: Callable[[bool], object],
) -> Path | None:
    """Validate snapshot, prompt/save atomically, flash feedback, and return saved parent dir if saved."""
    if is_shutting_down():
        return None
    if snapshot is None:
        on_feedback(False)
        return None
    saved, saved_dir = prompt_and_save_screenshot(parent, snapshot, context, is_shutting_down=is_shutting_down)
    if saved is not None and shiboken6.isValid(parent) and not is_shutting_down():
        on_feedback(saved)
    return saved_dir

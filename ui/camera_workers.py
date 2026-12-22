"""Layer 3C camera background workers (QtCore + QtGui.QImage ONLY — zero QtWidgets, zero cv2)."""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

import numpy as np
import shiboken6
from PySide6.QtCore import Q_ARG, QMetaMethod, QMetaObject, QObject, QRunnable, Qt, QThread, Signal, Slot
from PySide6.QtGui import QImage

from logic.camera_presenter import (
    VIEW_MODE_WIDTH,
    normalize_pixel_format,
    resolve_camera_pixel_format,
    should_viewport_flip_horizontal,
)
from logic.io.atomic_io import staged_external_file
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from ui.constants import OP_AUTO_EXPOSURE, OP_AUTO_GAIN

if sys.byteorder != "little":
    raise RuntimeError("Zero-copy QImage Format_RGB32 requires little-endian byte order.")

logger = logging.getLogger("LabApp.camera_widgets")

_MONO_FORMATS = frozenset({"Mono8", "Mono16"})
_COLOR_FORMATS = frozenset({"Bgr8", "Rgb8", "Bgra8", "Rgba8", "Bgr16", "Bgra16"})

# Map 8-bit color formats directly to zero-copy opaque QImage formats (never Format_ARGB32/Format_RGBA8888).
_COLOR_8BIT_QIMAGE_FORMATS: dict[str, tuple[int, QImage.Format]] = {
    "Bgr8": (3, QImage.Format.Format_BGR888),
    "Rgb8": (3, QImage.Format.Format_RGB888),
    "Bgra8": (4, QImage.Format.Format_RGB32),
    "Rgba8": (4, QImage.Format.Format_RGBX8888),
}
_COLOR_16BIT_QIMAGE_FORMATS: dict[str, tuple[int, QImage.Format]] = {
    "Bgr16": (3, QImage.Format.Format_BGR888),
    "Bgra16": (4, QImage.Format.Format_RGB32),
}


@dataclass(frozen=True, slots=True)
class PinnedFrame:
    """Zero-copy QImage paired with its owning NumPy buffer to guarantee pixel-memory lifetime."""

    image: QImage
    backing_owner: np.ndarray | None
    pixel_format: str
    flip_horizontal: bool = False


def save_pinned_frame(frame: PinnedFrame, path: str | Path) -> bool:
    """Save ``frame`` via ``QImage.save()``, applying horizontal flip when viewport-flipped."""
    if frame.image.isNull():
        return False
    target = frame.image.flipped(Qt.Orientation.Horizontal) if frame.flip_horizontal else frame.image
    return bool(target.save(str(path)))


def save_frame_snapshot(snapshot: PinnedFrame | Any, destination: Path) -> bool:
    """Save either a ``PinnedFrame`` or a legacy custom pixmap/image double to ``destination``."""
    if isinstance(snapshot, PinnedFrame):
        return save_pinned_frame(snapshot, destination)
    return bool(snapshot.save(str(destination)))


def write_atomic_screenshot(snapshot: PinnedFrame | Any, destination: Path) -> bool:
    """Save ``snapshot`` atomically to ``destination``, returning True on success."""
    try:
        resolved_suffix = destination.suffix or ".png"
        with staged_external_file(
            destination,
            prefix=".iopanel-shot-",
            suffix=resolved_suffix,
            overwrite_confirmed=True,
        ) as stage:
            if not save_frame_snapshot(snapshot, stage):
                raise OSError(f"Qt reported failure saving screenshot to {destination}")
        return True
    except Exception:
        logger.exception("Exception saving screenshot to %s", destination)
        return False


def _ensure_c_contiguous(frame: np.ndarray) -> np.ndarray:
    return frame if frame.flags["C_CONTIGUOUS"] else np.ascontiguousarray(frame)


def _infer_pixel_format(frame: np.ndarray, *, is_mono: bool) -> str:
    if is_mono:
        if frame.ndim == 2 or (frame.ndim == 3 and frame.shape[2] == 1):
            return "Mono16" if frame.dtype == np.uint16 else "Mono8"
        raise TypeError(f"Mono camera provided unexpected frame shape: {frame.shape}")
    if frame.ndim == 3 and frame.shape[2] == 3:
        return "Bgr16" if frame.dtype == np.uint16 else "Bgr8"
    if frame.ndim == 3 and frame.shape[2] == 4:
        return "Bgra16" if frame.dtype == np.uint16 else "Bgra8"
    raise TypeError(f"Color camera provided unexpected frame shape: {frame.shape}")


def _prepare_mono_buffer(frame: np.ndarray, fmt_name: str) -> tuple[np.ndarray, QImage.Format, str]:
    expected_dtype = np.uint16 if fmt_name == "Mono16" else np.uint8
    if frame.dtype != expected_dtype:
        raise TypeError(f"{fmt_name} frame requires dtype {expected_dtype}, got {frame.dtype}")
    if frame.ndim == 3 and frame.shape[2] == 1:
        frame = frame[:, :, 0]
    elif frame.ndim != 2:
        raise TypeError(f"Mono camera provided unexpected frame shape: {frame.shape}")
    qt_fmt = QImage.Format.Format_Grayscale16 if fmt_name == "Mono16" else QImage.Format.Format_Grayscale8
    return _ensure_c_contiguous(frame), qt_fmt, fmt_name


def _prepare_color_buffer(frame: np.ndarray, fmt_name: str) -> tuple[np.ndarray, QImage.Format, str]:
    spec_8 = _COLOR_8BIT_QIMAGE_FORMATS.get(fmt_name)
    if spec_8 is not None:
        channels, qt_fmt = spec_8
        if frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != channels:
            raise TypeError(f"{fmt_name} frame requires (H, W, {channels}) uint8, got {frame.shape} {frame.dtype}")
        return _ensure_c_contiguous(frame), qt_fmt, fmt_name

    spec_16 = _COLOR_16BIT_QIMAGE_FORMATS.get(fmt_name)
    if spec_16 is not None:
        channels, qt_fmt = spec_16
        if frame.dtype != np.uint16 or frame.ndim != 3 or frame.shape[2] != channels:
            raise TypeError(f"{fmt_name} frame requires (H, W, {channels}) uint16, got {frame.shape} {frame.dtype}")
        downsampled = np.right_shift(frame, 8).astype(np.uint8)
        return _ensure_c_contiguous(downsampled), qt_fmt, fmt_name

    raise TypeError(f"Unsupported pixel format: {fmt_name!r}")


def _resolve_format_and_buffer(
    frame: np.ndarray,
    *,
    is_mono: bool,
    pixel_format: str | None,
) -> tuple[np.ndarray, QImage.Format, str]:
    if frame.ndim < 2 or frame.ndim > 3:
        raise TypeError(f"Camera provided unsupported frame dimensions: {frame.shape}")
    if frame.dtype not in (np.uint8, np.uint16):
        raise TypeError(f"Camera provided unsupported frame dtype: {frame.dtype}")
    fmt_name = pixel_format if pixel_format is not None else _infer_pixel_format(frame, is_mono=is_mono)
    if fmt_name in _MONO_FORMATS:
        return _prepare_mono_buffer(frame, fmt_name)
    return _prepare_color_buffer(frame, fmt_name)


def _wrap_qimage(buffer: np.ndarray, qt_format: QImage.Format) -> QImage:
    height, width = buffer.shape[:2]
    return QImage(buffer.data, width, height, int(buffer.strides[0]), qt_format)


class ViewModeSignals(QObject):
    """Qt signal carrier for background ROI view-mode transitions."""

    finished = Signal(object, str)


class ViewModeWorker(QRunnable):
    """Apply a centered ROI view-mode transaction on the global thread pool."""

    def __init__(self, camera: Any, height: int) -> None:
        super().__init__()
        self.camera = camera
        self.height = height
        self.signals = ViewModeSignals()

    @override
    def run(self) -> None:
        try:
            result = self.camera.apply_view_mode(VIEW_MODE_WIDTH, self.height, maximize_rate=True)
            self.signals.finished.emit(result, "")
        except Exception as exc:  # noqa: BLE001 - surface camera transaction and rollback failures.
            self.signals.finished.emit(None, str(exc))


class ImageConversionWorker(QObject):
    """Persistent background worker wrapping camera NumPy buffers into zero-copy ``PinnedFrame`` objects."""

    frame_ready = Signal(object)
    image_ready = Signal(QImage)
    conversion_error = Signal(str)
    _frame_available = Signal()

    def __init__(
        self,
        is_mono: bool,
        camera_name: str,
        parent: QObject | None = None,
        *,
        pixel_format: str | None = None,
        flip_horizontal: bool = False,
    ) -> None:
        super().__init__(parent)
        self._is_mono = bool(is_mono)
        self._pixel_format = normalize_pixel_format(pixel_format)
        self._flip_horizontal = bool(flip_horizontal)
        self.camera_name = camera_name
        self._is_running = True
        self._frame_lock = threading.Lock()
        self._latest_frame: np.ndarray | None = None
        self._frame_notification_pending = False
        self._active = False
        self.submitted_frames = 0
        self.converted_frames = 0
        self.coalesced_frames = 0
        self.max_pending_frames = 0
        self._image_ready_meta = QMetaMethod.fromSignal(self.image_ready)
        self._frame_available.connect(self._process_latest_frame, Qt.ConnectionType.QueuedConnection)

    @property
    def is_mono(self) -> bool:
        return self._is_mono

    @is_mono.setter
    def is_mono(self, value: bool) -> None:
        mono = bool(value)
        with self._frame_lock:
            self._is_mono = mono
            if self._pixel_format is not None and (
                (mono and self._pixel_format in _COLOR_FORMATS) or (not mono and self._pixel_format in _MONO_FORMATS)
            ):
                self._pixel_format = None

    @property
    def pixel_format(self) -> str | None:
        return self._pixel_format

    @property
    def flip_horizontal(self) -> bool:
        return self._flip_horizontal

    def configure_source(
        self,
        *,
        is_mono: bool,
        pixel_format: str | None = None,
        flip_horizontal: bool = False,
    ) -> None:
        """Thread-safely update camera format metadata and viewport flip flag."""
        with self._frame_lock:
            self._is_mono = bool(is_mono)
            self._pixel_format = normalize_pixel_format(pixel_format)
            self._flip_horizontal = bool(flip_horizontal)

    @Slot()
    def stop(self) -> None:
        """Stop accepting and processing new frames cleanly."""
        with self._frame_lock:
            self._is_running = False
            self._latest_frame = None

    def set_active(self, active: bool) -> None:
        with self._frame_lock:
            self._active = active and self._is_running
            if not self._active:
                self._latest_frame = None

    @Slot(np.ndarray)
    def submit_frame(self, frame: np.ndarray) -> None:
        """Thread-safe latest-frame mailbox; retains the latest NumPy array without blocking the producer."""
        if frame is None or frame.size == 0:
            return
        notify = False
        with self._frame_lock:
            if not self._is_running or not self._active:
                return
            self.submitted_frames += 1
            if self._latest_frame is not None:
                self.coalesced_frames += 1
            self._latest_frame = frame
            self.max_pending_frames = max(self.max_pending_frames, 1)
            if not self._frame_notification_pending:
                self._frame_notification_pending = True
                notify = True
        if notify:
            self._frame_available.emit()

    @Slot()
    def _process_latest_frame(self) -> None:
        with self._frame_lock:
            frame = self._latest_frame
            self._latest_frame = None
            self._frame_notification_pending = False
            running = self._is_running
        if running and frame is not None:
            self.process_frame(frame)

    def process_frame(self, frame: np.ndarray) -> None:
        """Wrap ``frame`` into a zero-copy ``PinnedFrame`` on the worker thread without cv2."""
        with self._frame_lock:
            if not self._is_running or frame is None or frame.size == 0:
                return
            is_mono = self._is_mono
            pixel_format = self._pixel_format
            flip_horizontal = self._flip_horizontal

        try:
            backing, qt_format, resolved_fmt = _resolve_format_and_buffer(
                frame,
                is_mono=is_mono,
                pixel_format=pixel_format,
            )
            q_img = _wrap_qimage(backing, qt_format)
            if q_img.isNull():
                self.conversion_error.emit("Converted QImage was null.")
                return
            if not self._is_running:
                return
            pinned = PinnedFrame(
                image=q_img,
                backing_owner=backing,
                pixel_format=resolved_fmt,
                flip_horizontal=flip_horizontal,
            )
            self.frame_ready.emit(pinned)
            if self.isSignalConnected(self._image_ready_meta):
                self.image_ready.emit(q_img.copy())
            self.converted_frames += 1
        except Exception as exc:
            logger.exception("Panel %s: Unhandled error converting frame", self.camera_name)
            self.conversion_error.emit(str(exc))


class AutoOpWorker(QRunnable):
    """One-shot background auto-exposure / auto-gain runner posting queued results back to the panel."""

    def __init__(self, camera: Any, op_type: str, panel_callback: QObject) -> None:
        super().__init__()
        if op_type not in (OP_AUTO_EXPOSURE, OP_AUTO_GAIN):
            raise ValueError(f"Unknown auto operation type: {op_type}")
        self.camera = camera
        self.op_type = op_type
        self.panel_callback = panel_callback

    def _panel_is_valid(self) -> bool:
        panel = self.panel_callback
        return panel is not None and shiboken6.isValid(panel)

    def _invoke_panel_callback(self, method_name: str, invoke: Callable[[QObject], object]) -> bool:
        panel = self.panel_callback
        if panel is None or not shiboken6.isValid(panel):
            logger.debug("Skipping %s callback (%s): CameraPanel is no longer valid.", self.op_type, method_name)
            return False
        try:
            return bool(invoke(panel))
        except RuntimeError:
            logger.debug(
                "Skipping %s callback (%s): CameraPanel was deleted concurrently.",
                self.op_type,
                method_name,
            )
            return False

    def _execute_auto_op(self) -> float:
        if self.op_type == OP_AUTO_EXPOSURE:
            setter: Any = getattr(self.camera, "set_auto_exposure_once", None)
            getter: Any = getattr(self.camera, "get_exposure", None)
            label = "ExposureAuto"
        elif self.op_type == OP_AUTO_GAIN:
            setter = getattr(self.camera, "set_auto_gain_once", None)
            getter = getattr(self.camera, "get_gain", None)
            label = "GainAuto"
        else:
            raise ValueError(f"Unknown auto operation type: {self.op_type}")

        if setter is None or not callable(setter):
            raise RuntimeError(f"Camera '{self.camera.camera_name}' does not support {label} controls.")
        logger.debug("Worker: Calling %s once for %s", label, self.camera.camera_name)
        if not bool(setter()):
            raise RuntimeError(f"Camera method for {self.op_type} reported failure to set 'Once' mode.")
        if getter is None or not callable(getter):
            raise RuntimeError(f"Camera '{self.camera.camera_name}' does not expose readback for {label}.")
        logger.info("Worker: %s - %s 'Once' mode set. Waiting for adjustment...", self.camera.camera_name, label)
        time.sleep(1)
        result_value: Any = getter()
        logger.info("Worker: %s - %s adjustment finished. New value: %s", self.camera.camera_name, label, result_value)
        if result_value is None:
            raise RuntimeError(f"Camera method for {self.op_type} set 'Once' mode, but failed to retrieve new value.")
        return float(result_value)

    @override
    def run(self) -> None:
        if not self._panel_is_valid():
            logger.debug(
                "Skipping %s for %s: CameraPanel was deleted before worker start.",
                self.op_type,
                self.camera.camera_name,
            )
            return
        try:
            final_value = self._execute_auto_op()
            self._invoke_panel_callback(
                "handle_auto_result",
                lambda panel: QMetaObject.invokeMethod(
                    panel,
                    "handle_auto_result",
                    Qt.ConnectionType.QueuedConnection,
                    Q_ARG(str, self.op_type),
                    Q_ARG(float, final_value),
                ),
            )
        except Exception as exc:
            logger.exception("Error during %s for %s", self.op_type, self.camera.camera_name)
            err_text = str(exc)
            self._invoke_panel_callback(
                "handle_auto_error",
                lambda panel: QMetaObject.invokeMethod(
                    panel,
                    "handle_auto_error",
                    Qt.ConnectionType.QueuedConnection,
                    Q_ARG(str, self.op_type),
                    Q_ARG(str, err_text),
                ),
            )
        finally:
            self._invoke_panel_callback(
                "handle_auto_finished",
                lambda panel: QMetaObject.invokeMethod(
                    panel,
                    "handle_auto_finished",
                    Qt.ConnectionType.QueuedConnection,
                    Q_ARG(str, self.op_type),
                ),
            )


class ConversionPipelineManager:
    """Manage a camera panel's persistent ``QThread`` + ``ImageConversionWorker`` lifecycle."""

    def __init__(self, owner: QObject | None = None) -> None:
        self._owner = owner
        self.worker_thread: QThread | None = None
        self.worker: ImageConversionWorker | None = None
        self.thread_started = False
        self.thread_finished = False
        self.shutdown_complete = False
        self.shutdown_requested = False

    def start(
        self,
        camera: Any,
        *,
        panel_title: str,
        on_frame: Callable[[Any], object],
        on_error: Callable[[str], object],
        on_started: Callable[[], object],
        on_finished: Callable[[], object],
    ) -> bool:
        if camera is None or camera.is_mono is None:
            logger.error("Cannot start conversion worker for %s, camera not ready.", panel_title)
            return False
        self.worker_thread = QThread(self._owner)
        self.worker = ImageConversionWorker(
            is_mono=bool(camera.is_mono),
            camera_name=panel_title,
            pixel_format=resolve_camera_pixel_format(camera),
            flip_horizontal=should_viewport_flip_horizontal(camera),
        )
        self.worker.moveToThread(self.worker_thread)
        self.worker.frame_ready.connect(on_frame, Qt.ConnectionType.DirectConnection)
        self.worker.conversion_error.connect(on_error)
        self.worker_thread.started.connect(on_started)
        retire_worker_on_thread_finish(self.worker_thread, self.worker)
        self.worker_thread.finished.connect(on_finished)
        self.thread_started = True
        self.thread_finished = False
        self.worker_thread.start()
        camera.new_frame.connect(self.worker.submit_frame, Qt.ConnectionType.DirectConnection)
        return True

    def sync_source(self, camera: Any) -> None:
        if self.worker is None or camera is None or camera.is_mono is None:
            return
        self.worker.configure_source(
            is_mono=bool(camera.is_mono),
            pixel_format=resolve_camera_pixel_format(camera),
            flip_horizontal=should_viewport_flip_horizontal(camera),
        )

    def on_thread_started(self) -> None:
        if self.shutdown_requested and self.worker_thread is not None and shiboken6.isValid(self.worker_thread):
            self.worker_thread.quit()

    def teardown(self, camera: Any) -> bool:
        """Request shutdown; return True if conversion can complete synchronously now."""
        if self.shutdown_requested:
            return False
        self.shutdown_requested = True
        if camera is not None and self.worker is not None and shiboken6.isValid(self.worker):
            try:
                camera.new_frame.disconnect(self.worker.submit_frame)
            except (TypeError, RuntimeError):
                pass
        if self.worker_thread is not None and shiboken6.isValid(self.worker_thread):
            if self.worker is not None and shiboken6.isValid(self.worker):
                self.worker.stop()
            if (self.thread_started and not self.thread_finished) or self.worker_thread.isRunning():
                self.worker_thread.quit()
                return False
        return True

    def finish_shutdown(self) -> bool:
        """Mark thread finished and return True on the first transition to shutdown_complete."""
        self.thread_finished = True
        if self.shutdown_complete:
            return False
        self.shutdown_complete = True
        self.worker = None
        return True

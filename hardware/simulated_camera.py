"""Driver-free deterministic camera for exercising the application's frame path."""

from __future__ import annotations

import logging
import math
import threading
from typing import override

import numpy as np
from PySide6.QtCore import QMutexLocker

from hardware.camera import VimbaCam

logger = logging.getLogger("LabApp.SimulatedCamera")

_SUPPORTED_SIMULATED_FORMATS = frozenset({"Mono8", "Mono8_3D", "Mono16", "Bgr8", "Bgr16", "Bgra8"})


class SimulatedCamera(VimbaCam):
    """A deterministic software camera implementing the signals and methods used by the GUI.

    Each frame is a four-quadrant intensity target plus a small sequence offset.
    It makes orientation and frame updates easy to inspect without modeling a
    physical sensor. ``fail_after_frames`` is intended for deterministic tests,
    and ``pixel_format`` supports exercising 8/16-bit mono and color pipelines.
    """

    def __init__(
        self,
        identifier: str,
        camera_name: str | None = None,
        flip_horizontal: bool = False,
        width: int = 64,
        height: int = 48,
        frame_interval: float = 0.05,
        fail_after_frames: int | None = None,
        parent=None,
        *,
        pixel_format: str = "Mono8",
    ):
        if width <= 1 or height <= 1:
            raise ValueError("Simulated frame width and height must be greater than one pixel")
        if isinstance(frame_interval, bool) or not math.isfinite(frame_interval) or frame_interval <= 0:
            raise ValueError("frame_interval must be positive")
        if fail_after_frames is not None and fail_after_frames < 1:
            raise ValueError("fail_after_frames must be positive")
        if pixel_format not in _SUPPORTED_SIMULATED_FORMATS:
            raise ValueError(f"Unsupported simulated pixel format: {pixel_format!r}")
        super().__init__(identifier, camera_name, flip_horizontal, parent)
        self.width = width
        self.height = height
        self.frame_interval = frame_interval
        self.fail_after_frames = fail_after_frames
        self.pixel_format = pixel_format
        self.is_mono = pixel_format in {"Mono8", "Mono8_3D", "Mono16"}
        self._stop_event = threading.Event()
        self._frame_thread: threading.Thread | None = None
        self._frame_count = 0
        self._is_open = False

    @override
    def open(self) -> bool:
        """Start deterministic frame delivery without loading the Vimba SDK."""
        with self._stream_transition_lock:
            with QMutexLocker(self.lock):
                if self.is_streaming:
                    return True
            prior_thread = self._frame_thread
            if prior_thread is not None and prior_thread is not threading.current_thread():
                self._stop_event.set()
                prior_thread.join(timeout=max(1.0, self.frame_interval * 2))
                if prior_thread.is_alive():
                    logger.error("Previous simulated camera frame thread did not stop before reopen")
                    return False
                self._frame_thread = None

            stop_event = threading.Event()
            self._stop_event = stop_event
            self._frame_count = 0
            self.frame_monitor.reset()
            self.frame_buffer.clear()
            with self._frame_callback_condition:
                self._is_closing = False
                self._stream_accepting_frames = True
            with QMutexLocker(self.lock):
                self.is_mono = self.pixel_format in {"Mono8", "Mono8_3D", "Mono16"}
                self.is_streaming = True
                self._is_open = True
            self._frame_thread = threading.Thread(
                target=self._deliver_frames,
                args=(stop_event,),
                name=f"SimulatedCamera-{self.identifier}",
                daemon=True,
            )
            self._frame_thread.start()

        with self._frame_callback_condition:
            if self._is_closing:
                return False
        self.connected.emit()
        return True

    def _make_frame(self, sequence: int) -> np.ndarray:
        middle_y = self.height // 2
        middle_x = self.width // 2
        base = np.empty((self.height, self.width), dtype=np.uint8)
        base[:middle_y, :middle_x] = 24
        base[:middle_y, middle_x:] = 88
        base[middle_y:, :middle_x] = 152
        base[middle_y:, middle_x:] = 216
        base = ((base.astype(np.uint16) + sequence * 4) % 256).astype(np.uint8)

        if self.pixel_format == "Mono8":
            frame: np.ndarray = base
        elif self.pixel_format == "Mono8_3D":
            frame = base[:, :, np.newaxis]
        elif self.pixel_format == "Mono16":
            frame = base.astype(np.uint16) * np.uint16(257)
        elif self.pixel_format == "Bgr8":
            frame = np.stack((base, np.roll(base, 1, axis=1), (255 - base).astype(np.uint8)), axis=-1)
        elif self.pixel_format == "Bgr16":
            bgr8 = np.stack((base, np.roll(base, 1, axis=1), (255 - base).astype(np.uint8)), axis=-1)
            frame = bgr8.astype(np.uint16) * np.uint16(257)
        else:  # Bgra8
            alpha = np.full((self.height, self.width), 255, dtype=np.uint8)
            frame = np.stack((base, np.roll(base, 1, axis=1), (255 - base).astype(np.uint8), alpha), axis=-1)

        if self.flip_horizontal:
            frame = np.fliplr(frame).copy()
        return frame

    def _deliver_frames(self, stop_event: threading.Event | None = None) -> None:
        event = self._stop_event if stop_event is None else stop_event
        while not event.wait(self.frame_interval):
            frame = self._make_frame(self._frame_count)
            if event.is_set():
                return
            self._frame_count += 1
            self.new_frame.emit(frame)
            if event.is_set():
                return
            fps = self.frame_monitor.update()
            if event.is_set():
                return
            if fps is not None:
                self.fps_updated.emit(fps)
            if self.fail_after_frames is not None and self._frame_count >= self.fail_after_frames:
                with QMutexLocker(self.lock):
                    self.is_streaming = False
                if event.is_set():
                    return
                self.error.emit("Simulated camera acquisition failure")
                return

    @override
    def close(self) -> None:
        """Stop frame delivery and release buffered images; safe to call repeatedly."""
        with self._frame_callback_condition:
            self._is_closing = True
            self._stream_accepting_frames = False
            self._stop_event.set()

        was_open = False
        try:
            with self._stream_transition_lock:
                with self._frame_callback_condition:
                    self._is_closing = True
                    self._stream_accepting_frames = False
                self._stop_event.set()
                with QMutexLocker(self.lock):
                    was_open = self._is_open
                    self._is_open = False
                thread = self._frame_thread
                if thread is not None and thread is not threading.current_thread():
                    thread.join(timeout=max(1.0, self.frame_interval * 2))
                    if thread.is_alive():
                        logger.error("Simulated camera frame thread did not stop within its timeout")
                self._frame_thread = None
                with QMutexLocker(self.lock):
                    self.is_streaming = False
                    self.is_mono = None
        finally:
            self.frame_buffer.clear()
            if was_open:
                self.disconnected.emit()

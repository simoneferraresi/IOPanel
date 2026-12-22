"""Driver-free deterministic camera for exercising the application's frame path."""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, TypedDict, Unpack, override

import numpy as np

from hardware.camera import BaseQtCamera
from hardware.camera_frame_utils import SUPPORTED_SIMULATED_PIXEL_FORMATS, generate_simulated_frame

if TYPE_CHECKING:
    from PySide6.QtCore import QObject

logger = logging.getLogger("LabApp.SimulatedCamera")

_MONO_SIMULATED_FORMATS = frozenset({"Mono8", "Mono8_3D", "Mono16"})
_SIMULATED_CONFIG_FIELDS = frozenset(
    {"width", "height", "frame_interval", "fail_after_frames", "parent", "pixel_format"}
)


@dataclass(frozen=True)
class SimulatedCameraConfig:
    """Optional geometry, timing, fault-injection, and format configuration for ``SimulatedCamera``."""

    width: int = 64
    height: int = 48
    frame_interval: float = 0.05
    fail_after_frames: int | None = None
    parent: QObject | None = None
    pixel_format: str = "Mono8"


class _SimulatedCameraKwargs(TypedDict, total=False):
    width: int
    height: int
    frame_interval: float
    fail_after_frames: int | None
    parent: QObject | None
    pixel_format: str


def _resolve_simulated_config(
    config: SimulatedCameraConfig | None,
    kwargs: _SimulatedCameraKwargs,
) -> SimulatedCameraConfig:
    unknown = set(kwargs) - _SIMULATED_CONFIG_FIELDS
    if unknown:
        unexpected = ", ".join(sorted(unknown))
        raise TypeError(f"SimulatedCamera.__init__() got unexpected keyword argument(s): {unexpected}")
    base = config if config is not None else SimulatedCameraConfig()
    resolved = replace(base, **kwargs) if kwargs else base
    if resolved.width <= 1 or resolved.height <= 1:
        raise ValueError("Simulated frame width and height must be greater than one pixel")
    if (
        isinstance(resolved.frame_interval, bool)
        or not math.isfinite(resolved.frame_interval)
        or resolved.frame_interval <= 0
    ):
        raise ValueError("frame_interval must be positive")
    if resolved.fail_after_frames is not None and resolved.fail_after_frames < 1:
        raise ValueError("fail_after_frames must be positive")
    if resolved.pixel_format not in SUPPORTED_SIMULATED_PIXEL_FORMATS:
        raise ValueError(f"Unsupported simulated pixel format: {resolved.pixel_format!r}")
    return resolved


class SimulatedCamera(BaseQtCamera):
    """A deterministic software camera implementing ``BaseQtCamera`` without physical VmbPy controls.

    Each frame is an unflipped four-quadrant intensity target plus a small sequence offset;
    horizontal flip is delegated to the viewport (``flip_handled_by_viewport = True``) in parity
    with ``VimbaCam``.
    """

    def __init__(
        self,
        identifier: str,
        camera_name: str | None = None,
        flip_horizontal: bool = False,
        *,
        config: SimulatedCameraConfig | None = None,
        **kwargs: Unpack[_SimulatedCameraKwargs],
    ) -> None:
        resolved = _resolve_simulated_config(config, kwargs)
        super().__init__(identifier, camera_name, flip_horizontal, resolved.parent)
        self.width: int = resolved.width
        self.height: int = resolved.height
        self.frame_interval: float = resolved.frame_interval
        self.fail_after_frames: int | None = resolved.fail_after_frames
        self._pixel_format = resolved.pixel_format
        self.is_mono = resolved.pixel_format in _MONO_SIMULATED_FORMATS
        self._stop_event = threading.Event()
        self._frame_thread: threading.Thread | None = None
        self._frame_count = 0
        self._is_open = False

    @property
    @override
    def is_simulated(self) -> bool:
        return True

    @property
    def frame_thread(self) -> threading.Thread | None:
        return self._frame_thread

    @property
    def frame_count(self) -> int:
        return self._frame_count

    @override
    def open(self) -> bool:
        """Start deterministic frame delivery without loading the Vimba SDK."""
        with self._stream_transition_lock:
            with self._device_lock:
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
            with self._frame_callback_condition:
                self._is_closing = False
                self._stream_accepting_frames = True
            with self._device_lock:
                self.is_mono = self._pixel_format in _MONO_SIMULATED_FORMATS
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
        return generate_simulated_frame(self.width, self.height, sequence, pixel_format=self._pixel_format)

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
                with self._device_lock:
                    self.is_streaming = False
                if event.is_set():
                    return
                self.error.emit("Simulated camera acquisition failure")
                return

    @override
    def close(self) -> None:
        """Stop frame delivery cleanly; safe to call repeatedly."""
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
                with self._device_lock:
                    was_open = self._is_open
                    self._is_open = False
                thread = self._frame_thread
                if thread is not None and thread is not threading.current_thread():
                    thread.join(timeout=max(1.0, self.frame_interval * 2))
                    if thread.is_alive():
                        logger.error("Simulated camera frame thread did not stop within its timeout")
                self._frame_thread = None
                with self._device_lock:
                    self.is_streaming = False
                    self.is_mono = None
        finally:
            if was_open:
                self.disconnected.emit()

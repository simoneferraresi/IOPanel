"""Pure zero-Qt/VmbPy/cv2 camera frame utilities, pixel-format selection, and simulated frame synthesis."""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Self, overload

import numpy as np

SUPPORTED_MONO_PIXEL_FORMATS: tuple[str, ...] = ("Mono8", "Mono16")
SUPPORTED_COLOR_PIXEL_FORMATS: tuple[str, ...] = ("Bgr8", "Bgra8", "Rgb8", "Rgba8", "Bgr16", "Bgra16")
SUPPORTED_PIXEL_FORMATS: tuple[str, ...] = SUPPORTED_MONO_PIXEL_FORMATS + SUPPORTED_COLOR_PIXEL_FORMATS
SUPPORTED_SIMULATED_PIXEL_FORMATS: frozenset[str] = frozenset({"Mono8", "Mono8_3D", "Mono16", "Bgr8", "Bgr16", "Bgra8"})

_CANONICAL_FORMAT_BY_LOWER: dict[str, str] = {fmt.lower(): fmt for fmt in SUPPORTED_PIXEL_FORMATS}


def is_finite_number(value: Any) -> bool:
    """Return True when *value* is a non-boolean finite numeric scalar."""
    if isinstance(value, (bool, np.bool_)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


@dataclass
class CameraSettings:
    """Holds a cache of the last known camera settings."""

    exposure_us: float = 10000.0
    gamma: float = 1.0
    gain_db: float = 0.0
    pixel_format: Any = None
    is_auto_exposure_on: bool = False
    is_auto_gain_on: bool = False


class CameraSettingAttr[T]:
    """Read-only typed descriptor forwarding a cached field from ``self.settings``."""

    def __init__(self, field_name: str) -> None:
        self._field_name = field_name

    @overload
    def __get__(self, instance: None, _owner: type | None = None) -> Self: ...

    @overload
    def __get__(self, instance: Any, _owner: type | None = None) -> T: ...

    def __get__(self, instance: Any | None, _owner: type | None = None) -> T | Self:
        return getattr(instance.settings, self._field_name) if instance is not None else self

    def __set__(self, instance: Any, _value: T) -> None:
        raise AttributeError(f"property '{self._field_name}' of '{type(instance).__name__}' object has no setter")


class FrameRateMonitor:
    """Calculates frames per second over a sliding window."""

    def __init__(self, window_size: int = 30) -> None:
        self.timestamps: deque[float] = deque(maxlen=window_size)
        self.fps: float = 0.0
        self.last_fps_update_time: float = 0.0
        self.update_interval: float = 0.5  # Update FPS value every 0.5 seconds

    def update(self) -> float | None:
        """Add a timestamp and return an FPS value only when recalculated."""
        now = time.monotonic()
        self.timestamps.append(now)
        if (now - self.last_fps_update_time >= self.update_interval) and len(self.timestamps) >= 2:
            time_diff = self.timestamps[-1] - self.timestamps[0]
            if time_diff > 1e-9:  # Avoid division by zero
                self.fps = (len(self.timestamps) - 1) / time_diff
            else:
                self.fps = 0.0
            self.last_fps_update_time = now
            return self.fps
        return None

    def get_fps(self) -> float:
        """Return the last calculated FPS value."""
        return self.fps

    def reset(self) -> None:
        self.timestamps.clear()
        self.fps = 0.0
        self.last_fps_update_time = 0.0


def format_pixel_format_name(fmt: Any) -> str:
    """Normalize a VmbPy pixel format enum or string token to its canonical PascalCase name."""
    if fmt is None:
        return ""
    raw_name: Any = getattr(fmt, "name", None)
    if not isinstance(raw_name, str) or not raw_name.strip():
        get_name = getattr(fmt, "get_name", None)
        if callable(get_name):
            try:
                raw_name = get_name()
            except Exception:  # noqa: BLE001 - fall back to string representation on vendor wrappers.
                raw_name = str(fmt)
        else:
            raw_name = str(fmt)
    token = str(raw_name).strip().rsplit(".", 1)[-1]
    if not token:
        return ""
    return _CANONICAL_FORMAT_BY_LOWER.get(token.lower(), token)


def select_preferred_pixel_format(device_formats: Iterable[Any]) -> tuple[Any, str, bool]:
    """Select the highest-priority supported pixel format by canonical name without cv2/OPENCV lists.

    Mono priority: ``Mono8`` -> ``Mono16``.
    Color priority: ``Bgr8`` -> ``Bgra8`` -> ``Rgb8`` -> ``Rgba8`` -> ``Bgr16`` -> ``Bgra16``
    (keeping ``Bgra8`` ahead of ``Rgb8`` for zero-copy ``Format_RGB32`` parity).
    """
    by_canonical: dict[str, Any] = {}
    for fmt in device_formats:
        canonical = _CANONICAL_FORMAT_BY_LOWER.get(format_pixel_format_name(fmt).lower())
        if canonical is not None and canonical not in by_canonical:
            by_canonical[canonical] = fmt

    for name in SUPPORTED_MONO_PIXEL_FORMATS:
        if name in by_canonical:
            return by_canonical[name], name, True
    for name in SUPPORTED_COLOR_PIXEL_FORMATS:
        if name in by_canonical:
            return by_canonical[name], name, False
    raise ValueError("No supported mono or color pixel formats found on this camera.")


def extract_detached_frame(raw: np.ndarray | None) -> np.ndarray | None:
    """Validate, squeeze ``(H, W, 1) -> (H, W)``, and return a detached C-contiguous copy."""
    if raw is None or raw.size == 0:
        return None
    view = raw[:, :, 0] if raw.ndim == 3 and raw.shape[2] == 1 else raw
    return np.array(view, copy=True, order="C")


def generate_simulated_frame(
    width: int,
    height: int,
    sequence: int,
    *,
    pixel_format: str = "Mono8",
) -> np.ndarray:
    """Generate a deterministic, unflipped four-quadrant synthetic camera frame."""
    if pixel_format not in SUPPORTED_SIMULATED_PIXEL_FORMATS:
        raise ValueError(f"Unsupported simulated pixel format: {pixel_format!r}")
    middle_y = height // 2
    middle_x = width // 2
    base = np.empty((height, width), dtype=np.uint8)
    base[:middle_y, :middle_x] = 24
    base[:middle_y, middle_x:] = 88
    base[middle_y:, :middle_x] = 152
    base[middle_y:, middle_x:] = 216
    base = ((base.astype(np.uint16) + sequence * 4) % 256).astype(np.uint8)

    if pixel_format == "Mono8":
        return base
    if pixel_format == "Mono8_3D":
        return base[:, :, np.newaxis]
    if pixel_format == "Mono16":
        return base.astype(np.uint16) * np.uint16(257)

    color_channels = (base, np.roll(base, 1, axis=1), (255 - base).astype(np.uint8))
    if pixel_format == "Bgr8":
        return np.stack(color_channels, axis=-1)
    if pixel_format == "Bgr16":
        return np.stack(color_channels, axis=-1).astype(np.uint16) * np.uint16(257)
    alpha = np.full((height, width), 255, dtype=np.uint8)
    return np.stack((*color_channels, alpha), axis=-1)

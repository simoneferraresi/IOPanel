"""Pure zero-Qt presenter models, scaling math, format normalization, and recovery FSM for camera panels."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

VIEW_MODE_WIDTH = 1292
VIEW_MODES: tuple[tuple[int, str, str], ...] = (
    (964, "Full", "1.34:1"),
    (720, "720 crop", "1.79:1"),
    (480, "480 crop", "2.69:1"),
    (240, "240 crop", "5.38:1"),
    (120, "120 crop", "10.77:1"),
)

DEFAULT_EXPOSURE_RANGE_US: tuple[float, float] = (12.0, 8.45e7)
DEFAULT_EXPOSURE_US = 10000.0
DEFAULT_GAIN_RANGE_DB: tuple[float, float] = (0.0, 30.0)
DEFAULT_GAMMA_RANGE: tuple[float, float] = (0.1, 4.0)
DEFAULT_GAMMA = 1.0

_SIMULATED_TAG_RE = re.compile(r"\[simulated\]", re.IGNORECASE)
_PIXEL_FORMAT_ALIASES: dict[str, str] = {
    "mono8": "Mono8",
    "mono8_3d": "Mono8",
    "mono16": "Mono16",
    "bgr8": "Bgr8",
    "rgb8": "Rgb8",
    "bgra8": "Bgra8",
    "rgba8": "Rgba8",
    "bgr16": "Bgr16",
    "bgra16": "Bgra16",
}


def is_finite_number(value: Any) -> bool:
    """Return True when ``value`` is a non-bool finite numeric value."""
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def to_finite_float(value: Any, default: float) -> float:
    """Coerce ``value`` to a finite float, returning ``default`` for booleans, None, or non-finite values."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return default
    return numeric if math.isfinite(numeric) else default


def centered_roi_offset(extent: int, sensor_extent: int, *, minimum: int = 0, increment: int = 1) -> int:
    """Compute a centered ROI offset quantized to ``minimum + k * increment``."""
    min_offset = int(minimum)
    step = max(1, int(increment))
    raw = max(min_offset, (int(sensor_extent) - int(extent)) // 2)
    return min_offset + round((raw - min_offset) / step) * step


def _feature_int(features: Mapping[str, Any], key: str, field: str, default: int) -> int:
    entry = features.get(key)
    if not isinstance(entry, Mapping):
        return default
    value = entry.get(field)
    return int(value) if value else default


def match_view_mode_height(roi: Any, features: Mapping[str, Any] | None = None) -> int | None:
    """Return the matching preset height in ``VIEW_MODES`` for ``roi``, or ``None`` if custom."""
    if roi is None:
        return None
    feat_map = features if isinstance(features, Mapping) else {}
    sensor_width = _feature_int(feat_map, "width_max", "value", int(roi.width))
    sensor_height = _feature_int(feat_map, "height_max", "value", int(roi.height))
    ox_min = _feature_int(feat_map, "offset_x", "minimum", 0)
    ox_inc = _feature_int(feat_map, "offset_x", "increment", 1)
    oy_min = _feature_int(feat_map, "offset_y", "minimum", 0)
    oy_inc = _feature_int(feat_map, "offset_y", "increment", 1)

    expected_ox = centered_roi_offset(VIEW_MODE_WIDTH, sensor_width, minimum=ox_min, increment=ox_inc)
    if roi.width != VIEW_MODE_WIDTH or roi.offset_x != expected_ox:
        return None
    for height, _label, _aspect in VIEW_MODES:
        expected_oy = centered_roi_offset(height, sensor_height, minimum=oy_min, increment=oy_inc)
        if roi.height == height and roi.offset_y == expected_oy:
            return height
    return None


@dataclass(frozen=True)
class ParameterControlSpec:
    """Immutable specification describing a camera parameter slider/input control."""

    name: str
    min_val: float
    max_val: float
    initial_val: float
    scale: Literal["linear", "log"] = "linear"
    decimals: int = 0


class SliderScaleModel:
    """Bidirectional linear/logarithmic value-to-slider mapping with C-locale validation."""

    def __init__(
        self,
        min_val: float,
        max_val: float,
        *,
        scale: Literal["linear", "log"] = "linear",
        decimals: int = 0,
        slider_steps: int = 1000,
    ) -> None:
        if not is_finite_number(min_val) or not is_finite_number(max_val) or float(min_val) > float(max_val):
            raise ValueError(f"Invalid finite range: [{min_val!r}, {max_val!r}]")
        resolved_min = max(1e-9, float(min_val)) if scale == "log" else float(min_val)
        resolved_max = float(max_val)
        if resolved_min > resolved_max:
            raise ValueError(f"Invalid positive log range: [{resolved_min!r}, {resolved_max!r}]")
        self.min_val = resolved_min
        self.max_val = resolved_max
        self.scale: Literal["linear", "log"] = scale
        self.decimals = int(decimals)
        self.slider_steps = max(1, int(slider_steps))

    def set_range(self, min_val: float, max_val: float) -> bool:
        """Update range bounds if finite and non-inverted; return True when applied."""
        if not is_finite_number(min_val) or not is_finite_number(max_val) or float(min_val) > float(max_val):
            return False
        new_min = max(1e-9, float(min_val)) if self.scale == "log" else float(min_val)
        new_max = float(max_val)
        if new_min > new_max:
            return False
        self.min_val = new_min
        self.max_val = new_max
        return True

    def clamp(self, value: float) -> float:
        """Clamp ``value`` into ``[min_val, max_val]``."""
        return max(self.min_val, min(self.max_val, float(value)))

    def format_value(self, value: float) -> str:
        """Format ``value`` using configured decimal precision."""
        return f"{value:.{self.decimals}f}"

    def parse_edit_text(self, raw_text: str) -> float:
        """Parse strict C-locale finite numeric input and clamp to range, raising ValueError if invalid."""
        text = raw_text.strip()
        if "," in text or "_" in text:
            raise ValueError("Non-C-locale numeric input")
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("Non-finite numeric input")
        return self.clamp(value)

    def value_to_slider(self, value: float) -> int:
        """Map a parameter value onto ``[0, slider_steps]``."""
        if value <= self.min_val:
            return 0
        if value >= self.max_val:
            return self.slider_steps
        if self.scale == "log":
            try:
                log_min = math.log10(self.min_val)
                log_max = math.log10(self.max_val)
                if log_max == log_min:
                    return 0
                return int(self.slider_steps * (math.log10(value) - log_min) / (log_max - log_min))
            except (ValueError, ZeroDivisionError):
                return self._value_to_slider_linear(value)
        return self._value_to_slider_linear(value)

    def _value_to_slider_linear(self, value: float) -> int:
        if self.max_val == self.min_val:
            return 0
        return int(self.slider_steps * (value - self.min_val) / (self.max_val - self.min_val))

    def slider_to_value(self, slider_pos: int) -> float:
        """Map a slider position in ``[0, slider_steps]`` back to a parameter value."""
        if slider_pos <= 0:
            return self.min_val
        if slider_pos >= self.slider_steps:
            return self.max_val
        if self.scale == "log":
            try:
                log_min = math.log10(self.min_val)
                log_max = math.log10(self.max_val)
                if log_max == log_min:
                    return self.min_val
                return 10 ** ((slider_pos / float(self.slider_steps)) * (log_max - log_min) + log_min)
            except (ValueError, ZeroDivisionError):
                return self._slider_to_value_linear(slider_pos)
        return self._slider_to_value_linear(slider_pos)

    def _slider_to_value_linear(self, slider_pos: int) -> float:
        if self.max_val == self.min_val:
            return self.min_val
        return self.min_val + (slider_pos / float(self.slider_steps)) * (self.max_val - self.min_val)


@dataclass(frozen=True)
class CameraControlSnapshot:
    """Normalized exposure, gain, and gamma bounds/values extracted from a camera backend."""

    exposure_range: tuple[float, float] = DEFAULT_EXPOSURE_RANGE_US
    exposure_us: float = DEFAULT_EXPOSURE_US
    gain_range: tuple[float, float] | None = None
    gain_display_range: tuple[float, float] = DEFAULT_GAIN_RANGE_DB
    gain_value: float = 0.0
    gain_enabled: bool = False
    gain_unit: str | None = None
    gain_label: str = "Gain"
    gamma_range: tuple[float, float] | None = None
    gamma_display_range: tuple[float, float] = DEFAULT_GAMMA_RANGE
    gamma_value: float = DEFAULT_GAMMA


def _coerce_range(bounds: Any) -> tuple[float, float] | None:
    if isinstance(bounds, (tuple, list)) and len(bounds) == 2:
        low, high = bounds[0], bounds[1]
        if is_finite_number(low) and is_finite_number(high):
            return (float(low), float(high))
    return None


def _read_camera_control_fields(camera: Any) -> dict[str, Any]:
    metadata_getter = getattr(camera, "get_control_metadata", None)
    metadata = metadata_getter() if callable(metadata_getter) else None
    if isinstance(metadata, Mapping):
        return {
            "exposure_range": metadata.get("exposure_range"),
            "exposure_us": metadata.get("exposure_us"),
            "gamma_range": metadata.get("gamma_range"),
            "gamma": metadata.get("gamma"),
            "gain_range": metadata.get("gain_range"),
            "gain_writable": bool(metadata.get("gain_writable", False)),
            "gain_db": metadata.get("gain_db"),
            "gain_unit": metadata.get("gain_unit"),
            "gain_name": metadata.get("gain_name"),
        }

    range_getter = getattr(camera, "get_feature_range", None)
    if not callable(range_getter):
        return {}
    gain_range = range_getter("gain")
    writable_checker = getattr(camera, "is_feature_writable", None)
    gain_writable = bool(writable_checker("gain")) if callable(writable_checker) else True
    cap_getter = getattr(camera, "get_feature_capability", None)
    gain_cap = cap_getter("gain") if callable(cap_getter) else None
    gain_getter = getattr(camera, "get_gain", None)
    return {
        "exposure_range": range_getter("exposure") or range_getter("ExposureTimeAbs"),
        "exposure_us": getattr(camera, "exposure_us", None),
        "gamma_range": range_getter("Gamma"),
        "gamma": getattr(camera, "gamma", None),
        "gain_range": gain_range,
        "gain_writable": gain_writable,
        "gain_db": gain_getter() if gain_range and callable(gain_getter) else None,
        "gain_unit": getattr(gain_cap, "unit", None),
        "gain_name": getattr(gain_cap, "name", None),
    }


def extract_camera_control_snapshot(camera: Any) -> CameraControlSnapshot:
    """Read exposure/gain/gamma bounds and values from ``camera`` (or safe defaults when ``None``)."""
    if camera is None:
        return CameraControlSnapshot()
    fields = _read_camera_control_fields(camera)
    if not fields:
        return CameraControlSnapshot()
    exposure_range = _coerce_range(fields["exposure_range"]) or DEFAULT_EXPOSURE_RANGE_US
    gamma_range = _coerce_range(fields["gamma_range"])
    gain_range = _coerce_range(fields["gain_range"])

    gain_unit = fields["gain_unit"]
    if not gain_unit and fields["gain_name"] == "GainRaw":
        gain_unit = "raw"
    gain_unit_str = str(gain_unit) if gain_unit else None
    gain_label = f"Gain ({gain_unit_str})" if gain_unit_str else "Gain"
    gain_display_range = gain_range or DEFAULT_GAIN_RANGE_DB
    gamma_display_range = gamma_range or DEFAULT_GAMMA_RANGE

    return CameraControlSnapshot(
        exposure_range=exposure_range,
        exposure_us=to_finite_float(fields["exposure_us"], DEFAULT_EXPOSURE_US),
        gain_range=gain_range,
        gain_display_range=gain_display_range,
        gain_value=to_finite_float(fields["gain_db"], gain_display_range[0]),
        gain_enabled=gain_range is not None and bool(fields["gain_writable"]),
        gain_unit=gain_unit_str,
        gain_label=gain_label,
        gamma_range=gamma_range,
        gamma_display_range=gamma_display_range,
        gamma_value=to_finite_float(fields["gamma"], DEFAULT_GAMMA),
    )


@dataclass(frozen=True)
class CameraStatusSnapshot:
    """Public read-only snapshot of camera panel operational and rendering health."""

    has_camera: bool
    is_streaming: bool
    recovery_active: bool
    recovery_failed: bool
    error_active: bool
    auto_op_active: bool
    mode_change_active: bool
    has_rendered_frame: bool


WatchdogAction = Literal["ignore", "request_recovery", "mark_unavailable"]


class CameraRecoveryStateMachine:
    """Pure state machine governing camera watchdog, recovery, and control availability."""

    def __init__(self) -> None:
        self.camera_error_active = False
        self.automatic_recovery_used = False
        self.recovery_active = False
        self.recovery_failed = False
        self.auto_op_active = False
        self.mode_change_active = False
        self.panel_closing = False

    @property
    def controls_available(self) -> bool:
        return not (self.recovery_active or self.recovery_failed or self.auto_op_active or self.mode_change_active)

    @property
    def busy(self) -> bool:
        return not self.controls_available

    def can_arm_watchdog(self, *, has_camera: bool, is_visible: bool) -> bool:
        return not self.panel_closing and has_camera and is_visible and self.controls_available

    def can_accept_user_control(self, *, has_camera: bool) -> bool:
        return not self.panel_closing and has_camera and self.controls_available

    def on_watchdog_timeout(self, *, has_camera: bool, is_visible: bool) -> WatchdogAction:
        if self.panel_closing or not has_camera or not is_visible or self.recovery_active or self.auto_op_active:
            return "ignore"
        if self.automatic_recovery_used:
            self.recovery_failed = True
            self.camera_error_active = True
            return "mark_unavailable"
        self.automatic_recovery_used = True
        return "request_recovery"

    def begin_recovery(self) -> None:
        self.recovery_active = True
        self.recovery_failed = False
        self.camera_error_active = True

    def complete_recovery_success(self) -> bool:
        self.recovery_active = False
        self.recovery_failed = False
        if self.panel_closing:
            return False
        self.camera_error_active = True
        return True

    def complete_recovery_failure(self) -> bool:
        self.recovery_active = False
        self.recovery_failed = True
        if self.panel_closing:
            return False
        self.camera_error_active = True
        return True

    def on_frame_activity(self) -> tuple[bool, bool]:
        """Process incoming frame activity; return ``(arm_watchdog, status_changed)``."""
        if self.auto_op_active or self.recovery_active:
            return (False, False)
        state_changed = self.camera_error_active or self.automatic_recovery_used or self.recovery_failed
        self.camera_error_active = False
        self.automatic_recovery_used = False
        self.recovery_failed = False
        return (True, state_changed)

    def status_snapshot(
        self,
        *,
        has_camera: bool,
        is_streaming: bool,
        has_rendered_frame: bool,
    ) -> CameraStatusSnapshot:
        return CameraStatusSnapshot(
            has_camera=has_camera,
            is_streaming=is_streaming,
            recovery_active=self.recovery_active,
            recovery_failed=self.recovery_failed,
            error_active=self.camera_error_active,
            auto_op_active=self.auto_op_active,
            mode_change_active=self.mode_change_active,
            has_rendered_frame=has_rendered_frame,
        )


def normalize_pixel_format(raw: Any) -> str | None:
    """Normalize a VmbPy enum, string, or simulated format token into a canonical pixel format name."""
    if raw is None:
        return None
    candidate = getattr(raw, "name", raw)
    if candidate is None:
        return None
    token = str(candidate).strip()
    if not token:
        return None
    leaf = token.rsplit(".", 1)[-1].lower()
    return _PIXEL_FORMAT_ALIASES.get(leaf)


def resolve_camera_pixel_format(camera: Any) -> str | None:
    """Resolve the active pixel format from ``camera.pixel_format`` or ``camera.settings.pixel_format``."""
    if camera is None:
        return None
    raw = getattr(camera, "pixel_format", None)
    if not raw:
        settings = getattr(camera, "settings", None)
        raw = getattr(settings, "pixel_format", None) if settings is not None else None
    return normalize_pixel_format(raw)


def should_viewport_flip_horizontal(camera: Any) -> bool:
    """Return True only when the camera requests horizontal flip AND delegates flipping to the viewport."""
    if camera is None:
        return False
    return bool(getattr(camera, "flip_horizontal", False) and getattr(camera, "flip_handled_by_viewport", False))


def build_default_screenshot_filename(panel_title: str, camera: Any, *, timestamp: str) -> str:
    """Construct a sanitized default screenshot filename preserving the ``[SIMULATED]_`` tag."""
    is_simulated = "[SIMULATED]" in panel_title.upper() or (
        camera is not None and bool(getattr(camera, "is_simulated", type(camera).__name__ == "SimulatedCamera"))
    )
    base_title = _SIMULATED_TAG_RE.sub("", panel_title).strip() if is_simulated else panel_title
    safe_name = (
        "".join(c for c in base_title if c.isalnum() or c in (" ", "_", "-")).strip().replace(" ", "_") or "Camera"
    )
    prefix = "[SIMULATED]_" if is_simulated else ""
    return f"{prefix}{safe_name}_{timestamp}.png"


def resolve_camera_roi_and_features(camera: Any, roi: Any = None) -> tuple[Any, dict[str, Any]]:
    """Read current ROI and view-mode geometry metadata from ``camera`` using cached accessors first."""
    if camera is None or not callable(getattr(camera, "get_roi", None)):
        return (None, {})
    resolved_roi: Any = roi
    if resolved_roi is None:
        cached_roi_getter = getattr(camera, "get_cached_roi", None)
        resolved_roi = cached_roi_getter() if callable(cached_roi_getter) else camera.get_roi()
    if resolved_roi is None:
        return (None, {})
    geometry_getter = getattr(camera, "get_view_mode_geometry", None)
    features = geometry_getter() if callable(geometry_getter) else None
    if not isinstance(features, dict):
        caps_getter = getattr(camera, "get_capabilities", None)
        caps_report = caps_getter() if callable(caps_getter) else None
        features = caps_report.get("features", {}) if isinstance(caps_report, dict) else {}
    return (resolved_roi, features if isinstance(features, dict) else {})


def capture_view_mode_baseline(camera: Any) -> dict[str, Any] | None:
    """Capture a camera's pre-change ROI and frame-rate baseline dict, or ``None`` if unavailable."""
    cap_getter: Any = getattr(camera, "get_frame_rate_capability", None)
    roi_getter: Any = getattr(camera, "get_roi", None)
    if camera is None or not callable(cap_getter) or not callable(roi_getter):
        return None
    capability: Any = cap_getter()
    feature = capability.get("feature") if isinstance(capability, dict) else None
    if feature is None or feature.value is None:
        return None
    return {
        "roi": roi_getter(),
        "rate": feature.value,
        "enable": capability.get("enable_feature"),
    }


def _read_camera_revert_field(camera: Any, attr: str, *, callable_attr: str | None = None) -> float | None:
    if callable_attr is not None:
        getter: Any = getattr(camera, callable_attr, None)
        if callable(getter):
            val: Any = getter()
            return float(val) if is_finite_number(val) else None
    raw: Any = getattr(camera, attr, None)
    return float(raw) if is_finite_number(raw) else None


def apply_camera_parameter(camera: Any, name: str, value: float) -> tuple[bool, float | None]:
    """Apply a manual camera parameter write and return ``(success, reverted_value_on_failure)``."""
    dispatch = {
        "gamma": ("set_gamma", "gamma", None),
        "exposure": ("set_exposure", "exposure_us", None),
        "gain": ("set_gain", "gain_db", "get_gain"),
    }
    if name not in dispatch:
        raise KeyError(f"Unhandled parameter change: {name}")
    setter_name, revert_attr, revert_getter = dispatch[name]
    setter = getattr(camera, setter_name, None)
    if not callable(setter):
        return (False, _read_camera_revert_field(camera, revert_attr, callable_attr=revert_getter))
    success = bool(setter(value))
    reverted = None if success else _read_camera_revert_field(camera, revert_attr, callable_attr=revert_getter)
    return (success, reverted)


class RecoveryFlagDescriptor:
    """Typed descriptor forwarding legacy boolean panel flags onto public ``recovery_state``."""

    def __init__(self, field: str) -> None:
        self._field = field

    def __get__(self, obj: Any | None, _owner: type | None = None) -> bool:
        return False if obj is None else bool(getattr(obj.recovery_state, self._field))

    def __set__(self, obj: Any, value: bool) -> None:
        setattr(obj.recovery_state, self._field, bool(value))


class AttrForwardDescriptor:
    """Descriptor forwarding compatibility attributes onto a named public delegate property."""

    def __init__(self, delegate_attr: str, field: str) -> None:
        self._delegate_attr = delegate_attr
        self._field = field

    def __get__(self, obj: Any | None, _owner: type | None = None) -> Any:
        return None if obj is None else getattr(getattr(obj, self._delegate_attr), self._field)

    def __set__(self, obj: Any, value: Any) -> None:
        setattr(getattr(obj, self._delegate_attr), self._field, value)


def read_auto_revert_value(camera: Any, op_type: str, *, auto_exposure_key: str = "auto_exposure") -> float | None:
    """Read current camera exposure/gain value to revert UI after an auto-operation error."""
    if camera is None:
        return None
    if op_type == auto_exposure_key:
        return _read_camera_revert_field(camera, "exposure_us")
    return _read_camera_revert_field(camera, "gain_db", callable_attr="get_gain")


class CameraPanelCompatMixin:
    """Pure descriptor mixin forwarding legacy ``CameraPanel`` attributes to public collaborators."""

    _camera_error_active = RecoveryFlagDescriptor("camera_error_active")
    _automatic_recovery_used = RecoveryFlagDescriptor("automatic_recovery_used")
    _recovery_active = RecoveryFlagDescriptor("recovery_active")
    _recovery_failed = RecoveryFlagDescriptor("recovery_failed")
    _auto_op_active = RecoveryFlagDescriptor("auto_op_active")
    mode_change_active = RecoveryFlagDescriptor("mode_change_active")
    _camera_mode_change_active = RecoveryFlagDescriptor("mode_change_active")
    _panel_closing = RecoveryFlagDescriptor("panel_closing")

    conversion_thread = AttrForwardDescriptor("conversion_pipeline", "worker_thread")
    conversion_worker = AttrForwardDescriptor("conversion_pipeline", "worker")
    _conversion_thread_started = AttrForwardDescriptor("conversion_pipeline", "thread_started")
    _conversion_thread_finished = AttrForwardDescriptor("conversion_pipeline", "thread_finished")
    _conversion_shutdown_complete = AttrForwardDescriptor("conversion_pipeline", "shutdown_complete")
    _conversion_shutdown_requested = AttrForwardDescriptor("conversion_pipeline", "shutdown_requested")

    _latest_qimage = AttrForwardDescriptor("display_bridge", "latest_qimage")
    _display_notification_pending = AttrForwardDescriptor("display_bridge", "notification_pending")
    coalesced_images = AttrForwardDescriptor("display_bridge", "coalesced_images")
    max_pending_images = AttrForwardDescriptor("display_bridge", "max_pending_images")
    _last_pixmap_size = AttrForwardDescriptor("display_bridge", "last_frame_size")
    _latest_pixmap = AttrForwardDescriptor("display_bridge", "compat_pixmap")
    _current_fps = AttrForwardDescriptor("viewport", "current_fps")

    _current_roi = AttrForwardDescriptor("view_mode_state", "current_roi")
    _current_view_mode_height = AttrForwardDescriptor("view_mode_state", "current_height")
    _view_mode_baseline = AttrForwardDescriptor("view_mode_state", "baseline")
    _view_mode_changed = AttrForwardDescriptor("view_mode_state", "changed")

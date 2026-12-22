"""Pure zero-Qt/VmbPy/cv2 GenICam camera control cache, feature writers, and view-mode helpers."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import numpy as np

from hardware.camera_capabilities import (
    FEATURE_ALIASES,
    ROI,
    FeatureCapability,
    apply_roi,
    centered_offset,
    find_feature,
    inspect_camera,
    inspect_feature,
    inspect_view_mode_geometry,
    read_roi,
    report_value,
    resolve_feature_aliases,
    safe_call,
)
from hardware.camera_frame_utils import CameraSettings, is_finite_number

type FeatureRange = tuple[Any, Any] | None

_DEFAULT_LOGGER = logging.getLogger("LabApp.camera")
_VIEW_MODE_GEOMETRY_KEYS: tuple[str, ...] = ("width_max", "height_max", "offset_x", "offset_y")


@dataclass(frozen=True)
class ViewModeSnapshot:
    """Pre-change ROI, frame-rate, and frame-rate-enable snapshot for transactional rollback."""

    roi: ROI
    rate: FeatureCapability
    enable: FeatureCapability


def frame_rate_enable_is_enabled(value: Any) -> bool | None:
    """Interpret a boolean or GenICam enum value for AcquisitionFrameRateEnable."""
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"on", "enabled", "true", "1"}:
        return True
    if normalized in {"off", "disabled", "false", "0"}:
        return False
    return None


def _quantize_rate_floor(cap: FeatureCapability, target: float) -> float:
    value = float(target)
    if cap.minimum is not None:
        value = max(float(cap.minimum), value)
    if cap.maximum is not None:
        value = min(float(cap.maximum), value)
    if cap.increment and cap.minimum is not None:
        minimum, increment = float(cap.minimum), float(cap.increment)
        value = minimum + float(np.floor((value - minimum) / increment + 1e-9)) * increment
    return value


def _lower_rate_before_roi_change(device: Any, target_rate: float) -> None:
    if not is_finite_number(target_rate):
        return
    current = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    if not current.available or not current.writable:
        return
    safe_rate = _quantize_rate_floor(current, float(target_rate))
    if current.value is None or float(current.value) > safe_rate:
        _, rate_feature = find_feature(device, FEATURE_ALIASES["frame_rate"])
        if rate_feature is not None:
            rate_feature.set(safe_rate)


def _write_view_mode_rate(device: Any, value: float) -> float:
    cap = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    if not cap.available or not cap.writable or cap.minimum is None or cap.maximum is None:
        raise RuntimeError("Acquisition frame-rate feature is unavailable or read-only")
    clamped = _quantize_rate_floor(cap, value)
    _, feature = find_feature(device, FEATURE_ALIASES["frame_rate"])
    if feature is None:
        raise RuntimeError("Acquisition frame-rate feature disappeared")
    feature.set(clamped)
    actual = float(feature.get())
    if not np.isclose(actual, clamped, rtol=1e-5, atol=1e-5):
        raise RuntimeError(f"Frame-rate readback {actual:g} does not match requested {clamped:g}")
    return actual


def _set_view_mode_rate_enable(device: Any, enabled: bool) -> None:
    if not isinstance(enabled, bool):
        raise TypeError(f"Frame-rate enable value must be bool, got {enabled!r}")
    cap = inspect_feature(device, FEATURE_ALIASES["frame_rate_enable"])
    if not cap.available or not cap.readable or frame_rate_enable_is_enabled(cap.value) is enabled:
        return
    _, feature = find_feature(device, FEATURE_ALIASES["frame_rate_enable"])
    if feature is None or not cap.writable:
        raise RuntimeError("Frame-rate control is disabled and cannot be enabled")
    values = {str(v).lower(): v for v in cap.values}
    feature.set(values.get("on", True) if enabled else values.get("off", False))


def _read_feature_bounds_and_value(
    device: Any, aliases: tuple[str, ...]
) -> tuple[FeatureRange, float | None, str | None, Any]:
    name, feat = find_feature(device, aliases)
    if feat is None:
        return None, None, None, None
    bounds = safe_call(feat, "get_range")
    feat_range = (bounds[0], bounds[1]) if isinstance(bounds, (tuple, list)) and len(bounds) == 2 else None
    raw_val = safe_call(feat, "get")
    return feat_range, (float(raw_val) if is_finite_number(raw_val) else None), name, feat


def _extract_geometry_from_capabilities(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    features = report.get("features", {})
    return {key: dict(features.get(key, {})) for key in _VIEW_MODE_GEOMETRY_KEYS} if isinstance(features, dict) else {}


class CameraControlCache:
    """Device-scoped cache for camera settings, control metadata, view-mode geometry, capabilities, and ROI."""

    def __init__(self, settings: CameraSettings | None = None) -> None:
        self.settings: CameraSettings = settings if settings is not None else CameraSettings()
        self._capabilities: dict[str, Any] | None = None
        self._capabilities_device: Any = None
        self._view_mode_geometry: dict[str, dict[str, Any]] | None = None
        self._view_mode_geometry_device: Any = None
        self._roi: ROI | None = None
        self._roi_device: Any = None
        self._control_metadata: dict[str, Any] | None = None
        self._control_metadata_device: Any = None

    def invalidate(self, *, roi_only: bool = False) -> None:
        self._roi = self._roi_device = None
        self._capabilities = self._capabilities_device = None
        if not roi_only:
            self._view_mode_geometry = self._view_mode_geometry_device = None
            self._control_metadata = self._control_metadata_device = None

    def record_roi(self, device: Any, roi: ROI) -> None:
        self._roi, self._roi_device = roi, device
        self._capabilities = self._capabilities_device = None

    def inspect_control_metadata(self, device: Any) -> dict[str, Any]:
        """Read exposure, gamma, and gain ranges/writability/unit in minimal SDK calls."""
        exposure_range, exp_val, _, _ = _read_feature_bounds_and_value(device, FEATURE_ALIASES["exposure"])
        if exp_val is not None:
            self.settings.exposure_us = exp_val
        gamma_range, gamma_val, _, _ = _read_feature_bounds_and_value(device, ("Gamma",))
        if gamma_val is not None:
            self.settings.gamma = gamma_val
        gain_range, gain_val, gain_name, gain_feat = _read_feature_bounds_and_value(device, FEATURE_ALIASES["gain"])
        gain_writable = bool(safe_call(gain_feat, "is_writeable", False)) if gain_feat is not None else False
        raw_unit = safe_call(gain_feat, "get_unit") if gain_feat is not None else None
        gain_unit = str(report_value(raw_unit)) if raw_unit is not None else None
        if gain_feat is not None and gain_val is not None:
            self.settings.gain_db = gain_val
        metadata: dict[str, Any] = {
            "exposure_range": exposure_range,
            "gamma_range": gamma_range,
            "gain_range": gain_range,
            "gain_writable": gain_writable,
            "gain_unit": gain_unit,
            "gain_name": gain_name,
        }
        self._control_metadata, self._control_metadata_device = metadata, device
        return metadata

    def refresh_initial(self, device: Any, *, logger: logging.Logger | None = None) -> None:
        log = logger or _DEFAULT_LOGGER
        self.inspect_control_metadata(device)
        try:
            self.settings.is_auto_exposure_on = device.get_feature_by_name("ExposureAuto").get() != "Off"
            self.settings.is_auto_gain_on = device.get_feature_by_name("GainAuto").get() != "Off"
        except Exception as exc:  # noqa: BLE001 - Auto selectors are optional across devices.
            log.debug("Could not read auto selector state: %s", exc)
        try:
            self._view_mode_geometry, self._view_mode_geometry_device = inspect_view_mode_geometry(device), device
        except Exception as exc:  # noqa: BLE001 - View-mode geometry is optional across devices.
            log.debug("Could not pre-cache view-mode geometry: %s", exc)
        try:
            self._roi, self._roi_device = read_roi(device), device
        except Exception as exc:  # noqa: BLE001 - ROI inspection is optional across devices.
            log.debug("Could not pre-cache camera ROI: %s", exc)

    def get_control_metadata(self, device: Any, *, refresh: bool = False) -> dict[str, Any]:
        if not refresh and self._control_metadata is not None and self._control_metadata_device is device:
            meta = dict(self._control_metadata)
        else:
            meta = dict(self.inspect_control_metadata(device))
        meta["exposure_us"] = self.settings.exposure_us
        meta["gamma"] = self.settings.gamma
        meta["gain_db"] = self.settings.gain_db
        return meta

    def get_view_mode_geometry(self, device: Any, *, refresh: bool = False) -> dict[str, dict[str, Any]]:
        if not refresh and self._view_mode_geometry is not None and self._view_mode_geometry_device is device:
            return self._view_mode_geometry
        if not refresh and self._capabilities is not None and self._capabilities_device is device:
            geometry = _extract_geometry_from_capabilities(self._capabilities)
        else:
            geometry = inspect_view_mode_geometry(device)
        self._view_mode_geometry, self._view_mode_geometry_device = geometry, device
        return geometry

    def get_capabilities(self, device: Any, *, refresh: bool = False) -> dict[str, Any]:
        if not refresh and self._capabilities is not None and self._capabilities_device is device:
            return self._capabilities
        report = inspect_camera(device)
        self._capabilities, self._capabilities_device = report, device
        if isinstance(report.get("features"), dict):
            self._view_mode_geometry = _extract_geometry_from_capabilities(report)
            self._view_mode_geometry_device = device
        return report

    def get_roi(self, device: Any, *, use_cache: bool = False) -> ROI:
        if use_cache and self._roi is not None and self._roi_device is device:
            return self._roi
        roi = read_roi(device)
        self._roi, self._roi_device = roi, device
        return roi

    def apply_roi(self, device: Any, roi: ROI) -> None:
        apply_roi(device, roi)
        self.record_roi(device, roi)

    def read_exposure(self, device: Any) -> float:
        return float(
            read_feature_alias_value(device, FEATURE_ALIASES["exposure"], self.settings, "exposure_us", 10000.0)
        )

    def read_gain(self, device: Any) -> float:
        return float(read_feature_alias_value(device, FEATURE_ALIASES["gain"], self.settings, "gain_db", 0.0))

    def read_gamma(self, device: Any) -> float:
        return read_gamma_value(device, self.settings)

    def write_exposure(self, device: Any, value_us: float, *, logger: logging.Logger | None = None) -> float:
        return set_exposure_us(device, self.settings, value_us, logger=logger)

    def write_gain(self, device: Any, value_db: float, *, logger: logging.Logger | None = None) -> float:
        return set_gain_db(device, self.settings, value_db, logger=logger)

    def write_gamma(self, device: Any, value: float) -> float:
        return set_gamma(device, self.settings, value)

    def trigger_auto(self, device: Any, feature_name: str, cache_attr: str) -> None:
        set_auto_feature_once(device, self.settings, feature_name, cache_attr)

    def trigger_auto_exposure(self, device: Any) -> None:
        set_auto_feature_once(device, self.settings, "ExposureAuto", "is_auto_exposure_on")

    def trigger_auto_gain(self, device: Any) -> None:
        set_auto_feature_once(device, self.settings, "GainAuto", "is_auto_gain_on")

    def write_frame_rate(self, device: Any, value_fps: float, *, logger: logging.Logger | None = None) -> float:
        return apply_checked_frame_rate(device, value_fps, logger=logger)

    def feature_range(self, device: Any, name: str) -> FeatureRange:
        return read_feature_range(device, name)

    def feature_capability(self, device: Any, name: str) -> FeatureCapability:
        return inspect_feature(device, resolve_feature_aliases(name))

    def feature_writable(self, device: Any, name: str) -> bool:
        return is_feature_writable(device, name)


def read_feature_range(device: Any, feature_name: str) -> FeatureRange:
    cap = inspect_feature(device, resolve_feature_aliases(feature_name))
    if cap.available and cap.readable and cap.minimum is not None and cap.maximum is not None:
        return cap.minimum, cap.maximum
    return None


def is_feature_writable(device: Any, feature_name: str) -> bool:
    cap = inspect_feature(device, resolve_feature_aliases(feature_name))
    return cap.available and cap.writable


def read_frame_rate_capability(device: Any) -> dict[str, Any]:
    rate = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    enabled = inspect_feature(device, FEATURE_ALIASES["frame_rate_enable"])
    return {
        "feature": rate,
        "enable_feature": enabled,
        "enable_required": (frame_rate_enable_is_enabled(enabled.value) is False if enabled.readable else None),
    }


def read_feature_alias_value(
    device: Any, aliases: tuple[str, ...], settings: CameraSettings, cache_attr: str, default: Any
) -> Any:
    cap = inspect_feature(device, aliases)
    if cap.readable:
        setattr(settings, cache_attr, cap.value)
        return cap.value
    return getattr(settings, cache_attr, default)


def read_gamma_value(device: Any, settings: CameraSettings) -> float:
    val = device.get_feature_by_name("Gamma").get()
    settings.gamma = val
    return float(val)


def _disable_auto_selector(device: Any, alias_key: str, *, logger: logging.Logger) -> None:
    _, auto_feat = find_feature(device, FEATURE_ALIASES[alias_key])
    if auto_feat is not None and bool(safe_call(auto_feat, "is_writeable", True)):
        try:
            auto_feat.set("Off")
        except Exception as exc:  # noqa: BLE001 - auto selector is optional on some cameras.
            logger.debug("Could not disable %s before manual write: %s", alias_key, exc)


def set_exposure_us(
    device: Any, settings: CameraSettings, value_us: float, *, logger: logging.Logger | None = None
) -> float:
    _disable_auto_selector(device, "exposure_auto", logger=logger or _DEFAULT_LOGGER)
    _, feat = find_feature(device, FEATURE_ALIASES["exposure"])
    if feat is None:
        raise RuntimeError("Exposure feature is unavailable")
    min_val, max_val = feat.get_range()
    set_val = max(min_val, min(max_val, float(value_us)))
    feat.set(set_val)
    settings.exposure_us, settings.is_auto_exposure_on = set_val, False
    return float(set_val)


def set_gain_db(
    device: Any, settings: CameraSettings, value_db: float, *, logger: logging.Logger | None = None
) -> float:
    _disable_auto_selector(device, "gain_auto", logger=logger or _DEFAULT_LOGGER)
    _, feat = find_feature(device, FEATURE_ALIASES["gain"])
    if feat is None:
        raise RuntimeError("Gain feature is unavailable")
    min_val, max_val = feat.get_range()
    set_val = max(min_val, min(max_val, float(value_db)))
    increment = safe_call(feat, "get_increment")
    if increment:
        set_val = max(min_val, min(max_val, min_val + round((set_val - min_val) / increment) * increment))
    feat.set(set_val)
    actual = feat.get()
    settings.gain_db, settings.is_auto_gain_on = actual, False
    return float(actual)


def set_gamma(device: Any, settings: CameraSettings, value: float) -> float:
    feat = device.get_feature_by_name("Gamma")
    min_val, max_val = feat.get_range()
    set_val = max(min_val, min(max_val, float(value)))
    feat.set(set_val)
    settings.gamma = set_val
    return float(set_val)


def set_auto_feature_once(device: Any, settings: CameraSettings, feature_name: str, cache_attr: str) -> None:
    device.get_feature_by_name(feature_name).set("Once")
    setattr(settings, cache_attr, True)


def _validate_frame_rate_target(cap: FeatureCapability, value: float) -> None:
    if not cap.available or not cap.writable or cap.minimum is None or cap.maximum is None:
        raise ValueError("Acquisition frame-rate feature is unavailable or read-only")
    if not cap.minimum <= value <= cap.maximum:
        raise ValueError(f"Requested frame rate {value:g} is outside [{cap.minimum}, {cap.maximum}]")
    if (
        cap.increment
        and abs((value - cap.minimum) / cap.increment - round((value - cap.minimum) / cap.increment)) > 1e-5
    ):
        raise ValueError(f"Requested frame rate does not match increment {cap.increment}")


def _rollback_frame_rate_write(
    rate_feature: Any,
    original_rate: Any,
    enable_feature: Any,
    enable_cap: FeatureCapability,
    *,
    logger: logging.Logger,
) -> None:
    if rate_feature is not None and original_rate is not None:
        try:
            rate_feature.set(original_rate)
        except Exception as exc:  # noqa: BLE001 - log a failed rollback explicitly.
            logger.error("Could not restore previous frame rate: %s", exc)
    if enable_feature is not None:
        try:
            enable_feature.set({str(v).lower(): v for v in enable_cap.values}.get("off", False))
        except Exception as exc:  # noqa: BLE001 - retain original failure, log rollback failure.
            logger.error("Could not restore frame-rate enable state: %s", exc)


def apply_checked_frame_rate(device: Any, value_fps: float, *, logger: logging.Logger | None = None) -> float:
    """Range-check, optionally enable frame-rate control, write, verify readback, and rollback on failure."""
    log = logger or _DEFAULT_LOGGER
    cap = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    value = float(value_fps)
    _validate_frame_rate_target(cap, value)

    _, rate_feature = find_feature(device, FEATURE_ALIASES["frame_rate"])
    enable_cap = inspect_feature(device, FEATURE_ALIASES["frame_rate_enable"])
    changed_enable = enable_cap.available and frame_rate_enable_is_enabled(enable_cap.value) is False
    enable_feature, rate_write_attempted = None, False
    try:
        if changed_enable:
            _, enable_feature = find_feature(device, FEATURE_ALIASES["frame_rate_enable"])
            if not enable_cap.writable or enable_feature is None:
                raise ValueError("Explicit frame-rate control is disabled and cannot be enabled")
            enable_feature.set({str(v).lower(): v for v in enable_cap.values}.get("on", True))
            refreshed = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
            if (
                refreshed.minimum is not None
                and refreshed.maximum is not None
                and not refreshed.minimum <= value <= refreshed.maximum
            ):
                raise ValueError(
                    f"Requested frame rate {value:g} is outside refreshed range [{refreshed.minimum}, {refreshed.maximum}]"
                )
        if rate_feature is None:
            raise ValueError("Acquisition frame-rate feature disappeared")
        rate_write_attempted = True
        rate_feature.set(value)
        actual = float(rate_feature.get())
        if not np.isclose(actual, value, rtol=1e-5, atol=1e-5):
            raise ValueError(f"Camera accepted frame rate {actual}, not {value}")
        return actual
    except Exception:
        _rollback_frame_rate_write(
            rate_feature if rate_write_attempted else None,
            cap.value,
            enable_feature if changed_enable else None,
            enable_cap,
            logger=log,
        )
        raise


def configure_device_defaults(device: Any, *, logger: logging.Logger | None = None) -> None:
    """Apply safe default acquisition/trigger/auto/gamma GenICam settings without aborting on optional absences."""
    log = logger or _DEFAULT_LOGGER
    for name, value in (
        ("AcquisitionMode", "Continuous"),
        ("TriggerMode", "Off"),
        ("ExposureAuto", "Off"),
        ("GainAuto", "Off"),
    ):
        try:
            feat = device.get_feature_by_name(name)
            if feat.is_writeable():
                feat.set(value)
                log.debug("Set %s to %s.", name, value)
        except Exception as exc:  # noqa: BLE001 - SDK-specific feature errors are optional here.
            log.warning("Could not set feature '%s': %s", name, exc)
    try:
        feat = device.get_feature_by_name("Gamma")
        if feat.is_writeable():
            min_g, max_g = feat.get_range()
            feat.set(max(min_g, min(max_g, 1.0)))
    except Exception as exc:  # noqa: BLE001 - Gamma is optional and must not prevent startup.
        log.info("Gamma feature not available/writable: %s", exc)


def capture_view_mode_baseline(device: Any) -> ViewModeSnapshot:
    previous_roi = read_roi(device)
    previous_rate = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    previous_enable = inspect_feature(device, FEATURE_ALIASES["frame_rate_enable"])
    if previous_rate.readable is False or previous_rate.value is None:
        raise RuntimeError("Cannot read current acquisition frame rate for transactional view mode change")
    return ViewModeSnapshot(roi=previous_roi, rate=previous_rate, enable=previous_enable)


def _compute_centered_roi(device: Any, previous_roi: ROI, width: int, height: int) -> ROI:
    sensor_width = int(inspect_feature(device, FEATURE_ALIASES["width_max"]).value or previous_roi.width)
    sensor_height = int(inspect_feature(device, FEATURE_ALIASES["height_max"]).value or previous_roi.height)
    return type(previous_roi)(
        width,
        height,
        centered_offset(inspect_feature(device, FEATURE_ALIASES["offset_x"]), sensor_width, width),
        centered_offset(inspect_feature(device, FEATURE_ALIASES["offset_y"]), sensor_height, height),
    )


def _apply_view_mode_target_rate(
    device: Any, baseline: ViewModeSnapshot, *, maximize_rate: bool
) -> tuple[float | None, float]:
    refreshed = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    roi_cap = float(refreshed.maximum) if refreshed.maximum is not None else None
    if maximize_rate and roi_cap is None:
        raise RuntimeError("Could not query frame-rate maximum after applying ROI")
    target_rate = roi_cap if maximize_rate and roi_cap is not None else float(baseline.rate.value)
    return roi_cap, _write_view_mode_rate(device, target_rate)


def apply_centered_view_mode_stopped(
    device: Any,
    baseline: ViewModeSnapshot,
    width: int,
    height: int,
    *,
    maximize_rate: bool = True,
    cache: CameraControlCache | None = None,
) -> dict[str, Any]:
    """Configure a centered ROI and legal acquisition frame rate on an already-stopped device."""
    rate_cap = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    enable_cap = inspect_feature(device, FEATURE_ALIASES["frame_rate_enable"])
    enabled_before = frame_rate_enable_is_enabled(enable_cap.value) if enable_cap.readable else None
    if enable_cap.available and enabled_before is False:
        _set_view_mode_rate_enable(device, True)

    target = _compute_centered_roi(device, baseline.roi, width, height)
    enlarging = width > baseline.roi.width or height > baseline.roi.height
    if enlarging and rate_cap.minimum is not None and float(baseline.rate.value) > float(rate_cap.minimum):
        _write_view_mode_rate(device, float(rate_cap.minimum))

    apply_roi(device, target)
    actual_roi = read_roi(device)
    if actual_roi != target:
        raise RuntimeError(f"ROI readback {actual_roi} does not match requested {target}")
    if cache is not None:
        cache.record_roi(device, actual_roi)

    roi_cap, final_rate = _apply_view_mode_target_rate(device, baseline, maximize_rate=maximize_rate)
    if enabled_before is False:
        _set_view_mode_rate_enable(device, False)
    return {
        "roi": actual_roi,
        "aspect_ratio": actual_roi.width / actual_roi.height,
        "roi_cap_fps": roi_cap,
        "frame_rate_fps": final_rate,
    }


def rollback_view_mode_stopped(
    device: Any, baseline: ViewModeSnapshot, *, cache: CameraControlCache | None = None
) -> None:
    previous_rate_val = float(baseline.rate.value)
    _lower_rate_before_roi_change(device, previous_rate_val)
    apply_roi(device, baseline.roi)
    if cache is not None:
        cache.record_roi(device, baseline.roi)
    _write_view_mode_rate(device, previous_rate_val)
    if baseline.enable.readable:
        desired = frame_rate_enable_is_enabled(baseline.enable.value)
        if desired is not None:
            _set_view_mode_rate_enable(device, desired)


def restore_view_mode_baseline_stopped(
    device: Any, baseline: dict[str, Any], *, cache: CameraControlCache | None = None
) -> None:
    raw_rate = baseline["rate"]
    if not is_finite_number(raw_rate):
        raise ValueError(f"Non-finite baseline frame rate: {raw_rate!r}")
    original_rate = float(raw_rate)
    _lower_rate_before_roi_change(device, original_rate)
    apply_roi(device, baseline["roi"])
    if cache is not None:
        cache.record_roi(device, baseline["roi"])
    refreshed = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    if refreshed.available and refreshed.writable:
        restored_rate = original_rate
        if refreshed.minimum is not None:
            restored_rate = max(float(refreshed.minimum), restored_rate)
        if refreshed.maximum is not None:
            restored_rate = min(float(refreshed.maximum), restored_rate)
        _, rate_feature = find_feature(device, FEATURE_ALIASES["frame_rate"])
        if rate_feature is not None:
            rate_feature.set(restored_rate)
    enable = baseline.get("enable")
    if enable is not None and all((enable.available, enable.readable, enable.writable, enable.value is not None)):
        _, enable_feature = find_feature(device, FEATURE_ALIASES["frame_rate_enable"])
        if enable_feature is not None:
            enable_feature.set(enable.value)

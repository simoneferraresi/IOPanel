"""Pure PM5020 display-unit conversion and configuration request models.

Zero Qt imports. Preserves exact scalar-to-vectorized parity across non-positive
values, negative zero, IEEE-754 positive subnormals, NaN, +/-Inf, and linear
unit scaling overflows without floor clamping (S-MAJOR-1 / PERF-A3 Part 2).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from hardware.pm5020_types import ChannelConfig, PowerChannel


@dataclass(frozen=True)
class ConfigurationRequest:
    generation: int
    request_id: int
    settings_revision: int
    channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...]


DISPLAY_UNITS: tuple[str, ...] = ("W", "mW", "µW", "nW", "dBm")
_UNIT_SCALE: dict[str, float] = {"W": 1.0, "mW": 1e3, "µW": 1e6, "nW": 1e9}

#: Smallest positive normal float64 in watts (~2.225e-308). Positive subnormals
#: are masked identically to <= 0 in dBm conversion so they never leak bogus
#: finite values such as -3203.06 dBm.
MIN_NORMAL_WATTS: float = float(np.finfo(np.float64).tiny)
_MIN_NORMAL_WATTS: float = MIN_NORMAL_WATTS


def convert_power(power_w: float, unit: str) -> float | None:
    """Convert raw watts for presentation; non-normal/non-positive values have no dBm value."""
    if isinstance(power_w, bool):
        return None
    try:
        value = float(power_w)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or unit not in DISPLAY_UNITS:
        return None
    if unit == "dBm":
        if value < _MIN_NORMAL_WATTS:
            return None
        result = 10.0 * math.log10(value) + 30.0
        return result if math.isfinite(result) else None
    result = value * _UNIT_SCALE[unit]
    return result if math.isfinite(result) else None


def format_power(power_w: float, unit: str) -> str:
    """Format a scalar watt reading in the requested display unit."""
    value = convert_power(power_w, unit)
    if value is None:
        return "—"
    if unit == "dBm":
        return f"{value:.3f} dBm"
    magnitude = abs(value)
    precision = 3 if magnitude == 0 or magnitude >= 0.01 else 4
    return f"{value:.{precision}g} {unit}"


def convert_power_array(power_w: np.ndarray | Sequence[float], unit: str) -> np.ndarray:
    """Vectorized watt conversion preserving NaN for invalid, subnormal dBm, or overflowed values."""
    arr = np.asarray(power_w, dtype=np.float64)
    if unit not in DISPLAY_UNITS:
        return np.full(arr.shape, np.nan, dtype=np.float64)
    if unit == "dBm":
        valid = np.isfinite(arr) & (arr >= _MIN_NORMAL_WATTS)
        out = np.full(arr.shape, np.nan, dtype=np.float64)
        np.log10(arr, out=out, where=valid)
        np.multiply(out, 10.0, out=out, where=valid)
        np.add(out, 30.0, out=out, where=valid)
        return out
    scale = _UNIT_SCALE[unit]
    valid = np.isfinite(arr)
    out = np.full(arr.shape, np.nan, dtype=np.float64)
    with np.errstate(over="ignore", invalid="ignore"):
        np.multiply(arr, scale, out=out, where=valid)
    out[~np.isfinite(out)] = np.nan
    return out

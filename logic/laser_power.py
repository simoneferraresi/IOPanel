"""Canonical CT400 laser power, wavelength, disable-parameter, and source validation.

This pure-Python module is the single source of truth for:
- C-locale numeric parsing (rejecting comma decimals, underscores, NaN, and Inf)
- Unit-aware mW <-> dBm conversion and finite optical power bounds enforcement
- Display-safe unit conversion preserving physical optical power within bounds
- Wavelength and ordered scan-range bounds validation & display formatting
- Shared safe-disable parameters for every CT400 CmdLaser(DISABLE) site
- Fail-closed LaserSource enum resolution
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Protocol

from hardware.ct400_types import LaserSource

PowerUnit = Literal["mW", "dBm"]
VALID_POWER_UNITS: tuple[PowerUnit, PowerUnit] = ("mW", "dBm")

DEFAULT_MIN_LASER_POWER_MW: float = 0.1
DEFAULT_MAX_LASER_POWER_MW: float = 50.0
DEFAULT_MIN_WAVELENGTH_NM: float = 1440.0
DEFAULT_MAX_WAVELENGTH_NM: float = 1640.0
DEFAULT_SAFE_PARKING_WAVELENGTH_NM: float = 1550.0
DEFAULT_SAFE_DISABLE_POWER_MW: float = 1.0

POWER_DISPLAY_DECIMALS: int = 3
WAVELENGTH_DISPLAY_DECIMALS: int = 3

VALID_LASER_SOURCE_NAMES: frozenset[str] = frozenset(LaserSource.__members__)

# 10^(3000/10) = 1e300 stays below IEEE 754 float max (~1.8e308) so overflow is
# converted cleanly into ValueError before exponentiation.
_MAX_EXPONENTIABLE_DBM: float = 3000.0
_MAX_BOUND_ADJUST_STEPS: int = 64
_MAX_DECIMAL_STEP_PRECISION: int = 15


class LaserDisableConfigLike(Protocol):
    """Minimal read-only structural interface for ScanDefaults-like configuration objects."""

    @property
    def min_wavelength_nm(self) -> float: ...
    @property
    def max_wavelength_nm(self) -> float: ...
    @property
    def safe_parking_wavelength(self) -> float: ...
    @property
    def laser_power(self) -> float: ...
    @property
    def power_unit(self) -> str: ...


@dataclass(frozen=True)
class SafeDisableParameters:
    """Validated CT400 CmdLaser(DISABLE) parameters in physical units (nm, mW)."""

    wavelength_nm: float
    power_mw: float


def _require_finite_number(value: float, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a finite number (got {value!r}).")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{field_name} must be finite (got {value!r}).")
    return numeric


def _validate_power_bounds(min_mw: float, max_mw: float) -> tuple[float, float]:
    low = _require_finite_number(min_mw, field_name="Minimum laser power")
    high = _require_finite_number(max_mw, field_name="Maximum laser power")
    if low <= 0.0:
        raise ValueError(f"Minimum laser power must be positive (got {low:g} mW).")
    if high < low:
        raise ValueError(f"Maximum laser power ({high:g} mW) must be >= minimum laser power ({low:g} mW).")
    return low, high


def _value_in_mw(value: float, unit: PowerUnit) -> float:
    return value if unit == "mW" else dbm_to_mw(value)


def _step_down(candidate: float, decimals: int) -> float:
    """Decrease a finite float by one display step or one ULP, whichever makes progress."""
    if decimals <= _MAX_DECIMAL_STEP_PRECISION:
        scale = 10**decimals
        scaled = candidate * scale
        if math.isfinite(scaled):
            floored = math.floor(scaled) / scale
            if floored < candidate:
                return floored
        next_val = round(candidate - 10.0 ** (-decimals), decimals)
        if next_val < candidate:
            return next_val
    return math.nextafter(candidate, -math.inf)


def _step_up(candidate: float, decimals: int) -> float:
    """Increase a finite float by one display step or one ULP, whichever makes progress."""
    if decimals <= _MAX_DECIMAL_STEP_PRECISION:
        scale = 10**decimals
        scaled = candidate * scale
        if math.isfinite(scaled):
            ceiled = math.ceil(scaled) / scale
            if ceiled > candidate:
                return ceiled
        next_val = round(candidate + 10.0 ** (-decimals), decimals)
        if next_val > candidate:
            return next_val
    return math.nextafter(candidate, math.inf)


def normalize_power_unit(unit: str) -> PowerUnit:
    """Return a canonical power unit ('mW' or 'dBm') or fail closed with ValueError."""
    if unit == "mW":
        return "mW"
    if unit == "dBm":
        return "dBm"
    raise ValueError(f"Unsupported laser power unit {unit!r}; expected 'mW' or 'dBm'.")


def parse_c_locale_float(text: str, *, field_name: str = "Value") -> float:
    """Parse a finite C-locale floating-point string, rejecting commas and underscores."""
    if not isinstance(text, str):
        raise TypeError(f"{field_name} must be a string.")
    cleaned = text.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty.")
    if "," in cleaned:
        raise ValueError(f"{field_name} must use '.' as the decimal separator (got {text!r}).")
    if "_" in cleaned:
        raise ValueError(f"{field_name} must not contain underscores (got {text!r}).")
    try:
        value = float(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} is not a valid number: {text!r}.") from exc
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be finite (got {text!r}).")
    return value


def mw_to_dbm(power_mw: float) -> float:
    """Convert a strictly positive finite optical power in mW to dBm."""
    mw = _require_finite_number(power_mw, field_name="Laser power (mW)")
    if mw <= 0.0:
        raise ValueError(f"Laser power in mW must be positive (got {mw:g} mW).")
    return 10.0 * math.log10(mw)


def dbm_to_mw(power_dbm: float) -> float:
    """Convert a finite optical power in dBm to mW, rejecting float overflow."""
    dbm = _require_finite_number(power_dbm, field_name="Laser power (dBm)")
    if dbm > _MAX_EXPONENTIABLE_DBM:
        raise ValueError(f"Laser power {dbm:g} dBm exceeds finite conversion range.")
    try:
        mw = 10.0 ** (dbm / 10.0)
    except OverflowError as exc:
        raise ValueError(f"Laser power {dbm:g} dBm exceeds finite conversion range.") from exc
    if not math.isfinite(mw):
        raise ValueError(f"Laser power {dbm:g} dBm exceeds finite conversion range.")
    return mw


def power_bounds_for_unit(
    unit: str,
    *,
    min_mw: float = DEFAULT_MIN_LASER_POWER_MW,
    max_mw: float = DEFAULT_MAX_LASER_POWER_MW,
) -> tuple[float, float]:
    """Return inclusive (min, max) numeric bounds expressed in the requested unit."""
    low_mw, high_mw = _validate_power_bounds(min_mw, max_mw)
    normalized = normalize_power_unit(unit)
    if normalized == "mW":
        return low_mw, high_mw
    return mw_to_dbm(low_mw), mw_to_dbm(high_mw)


def validate_laser_power_mw(
    power_mw: float,
    *,
    min_mw: float = DEFAULT_MIN_LASER_POWER_MW,
    max_mw: float = DEFAULT_MAX_LASER_POWER_MW,
) -> float:
    """Validate that a laser power in mW is finite and within [min_mw, max_mw]."""
    low_mw, high_mw = _validate_power_bounds(min_mw, max_mw)
    mw = _require_finite_number(power_mw, field_name="Laser power (mW)")
    if mw <= 0.0 or mw < low_mw or mw > high_mw:
        low_dbm = mw_to_dbm(low_mw)
        high_dbm = mw_to_dbm(high_mw)
        raise ValueError(
            f"Laser power {mw:g} mW is outside allowed bounds "
            f"[{low_mw:g}, {high_mw:g}] mW ([{low_dbm:.3f}, {high_dbm:.3f}] dBm)."
        )
    return mw


def laser_power_to_mw(
    value: float,
    unit: str,
    *,
    min_mw: float = DEFAULT_MIN_LASER_POWER_MW,
    max_mw: float = DEFAULT_MAX_LASER_POWER_MW,
) -> float:
    """Validate and convert a numeric laser power in 'mW' or 'dBm' to bounded mW."""
    low_mw, high_mw = _validate_power_bounds(min_mw, max_mw)
    normalized = normalize_power_unit(unit)
    numeric = _require_finite_number(value, field_name=f"Laser power ({normalized})")
    if normalized == "dBm":
        low_dbm = mw_to_dbm(low_mw)
        high_dbm = mw_to_dbm(high_mw)
        if numeric > _MAX_EXPONENTIABLE_DBM:
            raise ValueError(
                f"Laser power {numeric:g} dBm is outside allowed bounds "
                f"[{low_dbm:.3f}, {high_dbm:.3f}] dBm ([{low_mw:g}, {high_mw:g}] mW)."
            )
        power_mw = dbm_to_mw(numeric)
        if power_mw < low_mw or power_mw > high_mw:
            raise ValueError(
                f"Laser power {numeric:g} dBm ({power_mw:g} mW) is outside allowed bounds "
                f"[{low_mw:g}, {high_mw:g}] mW ([{low_dbm:.3f}, {high_dbm:.3f}] dBm)."
            )
        return power_mw
    return validate_laser_power_mw(numeric, min_mw=low_mw, max_mw=high_mw)


def parse_laser_power_mw(
    text: str,
    unit: str,
    *,
    min_mw: float = DEFAULT_MIN_LASER_POWER_MW,
    max_mw: float = DEFAULT_MAX_LASER_POWER_MW,
) -> float:
    """Parse a C-locale laser power string with unit and validate physical mW bounds."""
    normalized = normalize_power_unit(unit)
    raw = parse_c_locale_float(text, field_name=f"Laser power ({normalized})")
    return laser_power_to_mw(raw, normalized, min_mw=min_mw, max_mw=max_mw)


def format_c_locale_decimal(value: float, *, decimals: int = POWER_DISPLAY_DECIMALS) -> str:
    """Format a finite float in fixed-point C-locale notation accepted by QDoubleValidator."""
    numeric = _require_finite_number(value, field_name="Formatted value")
    if isinstance(decimals, bool) or not isinstance(decimals, int):
        raise TypeError(f"decimals must be an integer (got {decimals!r}).")
    if decimals < 0:
        raise ValueError(f"decimals must be >= 0 (got {decimals}).")
    rounded = round(numeric, decimals) if decimals <= _MAX_DECIMAL_STEP_PRECISION else numeric
    if rounded == 0.0:
        rounded = 0.0
    formatted = f"{rounded:.{decimals}f}"
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    return "0" if formatted == "-0" else formatted


def format_power_for_unit(
    power_mw: float,
    unit: str,
    *,
    decimals: int = POWER_DISPLAY_DECIMALS,
    min_mw: float = DEFAULT_MIN_LASER_POWER_MW,
    max_mw: float = DEFAULT_MAX_LASER_POWER_MW,
) -> str:
    """Format a valid bounded power (in mW) for display in the target unit without exceeding max_mw.

    The upper safety cap ``<= max_mw`` always takes precedence: even for narrow bounds
    such as ``min_mw == max_mw`` where no decimal at ``decimals`` precision fits inside
    both bounds simultaneously, the returned representation never exceeds ``max_mw``.
    """
    low_mw, high_mw = _validate_power_bounds(min_mw, max_mw)
    mw = validate_laser_power_mw(power_mw, min_mw=low_mw, max_mw=high_mw)
    normalized = normalize_power_unit(unit)
    if isinstance(decimals, bool) or not isinstance(decimals, int):
        raise TypeError(f"decimals must be an integer (got {decimals!r}).")
    if decimals < 0:
        raise ValueError(f"decimals must be >= 0 (got {decimals}).")

    raw = mw if normalized == "mW" else mw_to_dbm(mw)
    candidate = round(raw, decimals) if decimals <= _MAX_DECIMAL_STEP_PRECISION else raw

    # Enforce upper safety cap first (guaranteed bounded termination for any decimals).
    formatted = format_c_locale_decimal(candidate, decimals=decimals)
    for _ in range(_MAX_BOUND_ADJUST_STEPS):
        if _value_in_mw(float(formatted), normalized) <= high_mw:
            break
        next_candidate = _step_down(candidate, decimals)
        if next_candidate >= candidate:
            break
        candidate = next_candidate
        formatted = format_c_locale_decimal(candidate, decimals=decimals)

    # Nudge upward onto >= low_mw ONLY when doing so still respects <= high_mw.
    for _ in range(_MAX_BOUND_ADJUST_STEPS):
        if _value_in_mw(float(formatted), normalized) >= low_mw:
            break
        next_candidate = _step_up(candidate, decimals)
        if next_candidate <= candidate:
            break
        next_formatted = format_c_locale_decimal(next_candidate, decimals=decimals)
        if _value_in_mw(float(next_formatted), normalized) > high_mw:
            break
        candidate = next_candidate
        formatted = next_formatted

    return formatted


def convert_display_power_text(
    text: str,
    from_unit: str,
    to_unit: str,
    *,
    decimals: int = POWER_DISPLAY_DECIMALS,
    min_mw: float = DEFAULT_MIN_LASER_POWER_MW,
    max_mw: float = DEFAULT_MAX_LASER_POWER_MW,
) -> str | None:
    """Convert displayed laser power text between mW and dBm in place.

    Returns:
        - The converted C-locale string when conversion preserves the finite positive power.
          In-range values stay within ``[min_mw, max_mw]``; out-of-range positive values
          round strictly outward so an invalid input is never silently promoted into bounds.
        - ``""`` when the source value is non-positive (e.g., ``"-5"`` mW) so switching
          to dBm can never silently turn an invalid negative mW value into valid dBm.
        - ``None`` when the input text is empty or unparseable (leave unchanged so
          validation still rejects it).
    """
    src = normalize_power_unit(from_unit)
    dst = normalize_power_unit(to_unit)
    if src == dst or not text.strip():
        return None
    low_mw, high_mw = _validate_power_bounds(min_mw, max_mw)
    try:
        raw = parse_c_locale_float(text, field_name="Laser power")
        mw = raw if src == "mW" else dbm_to_mw(raw)
    except ValueError:
        return None
    if not math.isfinite(mw) or mw <= 0.0:
        return ""
    if low_mw <= mw <= high_mw:
        return format_power_for_unit(mw, dst, decimals=decimals, min_mw=low_mw, max_mw=high_mw)

    # Preserve out-of-range unacceptability by rounding strictly outward away from [low_mw, high_mw].
    target = mw if dst == "mW" else mw_to_dbm(mw)
    candidate = round(target, decimals) if decimals <= _MAX_DECIMAL_STEP_PRECISION else target
    formatted = format_c_locale_decimal(candidate, decimals=decimals)
    if mw < low_mw:
        for _ in range(_MAX_BOUND_ADJUST_STEPS):
            parsed = float(formatted)
            if (dst == "mW" and parsed < low_mw) or (dst == "dBm" and dbm_to_mw(parsed) < low_mw):
                break
            next_candidate = _step_down(candidate, decimals)
            if next_candidate >= candidate:
                break
            candidate = next_candidate
            formatted = format_c_locale_decimal(candidate, decimals=decimals)
    else:
        for _ in range(_MAX_BOUND_ADJUST_STEPS):
            parsed = float(formatted)
            if _value_in_mw(parsed, dst) > high_mw:
                break
            next_candidate = _step_up(candidate, decimals)
            if next_candidate <= candidate:
                break
            candidate = next_candidate
            formatted = format_c_locale_decimal(candidate, decimals=decimals)
    return formatted


def validate_wavelength_nm(
    wavelength_nm: float,
    *,
    min_wavelength_nm: float = DEFAULT_MIN_WAVELENGTH_NM,
    max_wavelength_nm: float = DEFAULT_MAX_WAVELENGTH_NM,
    field_name: str = "Wavelength",
) -> float:
    """Validate that a wavelength in nm is finite and inside [min_wavelength_nm, max_wavelength_nm]."""
    low = _require_finite_number(min_wavelength_nm, field_name="Minimum wavelength")
    high = _require_finite_number(max_wavelength_nm, field_name="Maximum wavelength")
    if low <= 0.0 or high <= 0.0 or low >= high:
        raise ValueError(f"Invalid wavelength bounds [{low:g}, {high:g}] nm.")
    wl = _require_finite_number(wavelength_nm, field_name=field_name)
    if wl < low or wl > high:
        raise ValueError(f"{field_name} {wl:g} nm is outside configured laser bounds [{low:g}, {high:g}] nm.")
    return wl


def format_wavelength_nm(
    wavelength_nm: float,
    *,
    min_wavelength_nm: float = DEFAULT_MIN_WAVELENGTH_NM,
    max_wavelength_nm: float = DEFAULT_MAX_WAVELENGTH_NM,
    decimals: int = WAVELENGTH_DISPLAY_DECIMALS,
    field_name: str = "Wavelength",
) -> str:
    """Format a valid wavelength in C-locale decimal form within validator precision and bounds."""
    wl = validate_wavelength_nm(
        wavelength_nm,
        min_wavelength_nm=min_wavelength_nm,
        max_wavelength_nm=max_wavelength_nm,
        field_name=field_name,
    )
    if isinstance(decimals, bool) or not isinstance(decimals, int):
        raise TypeError(f"decimals must be an integer (got {decimals!r}).")
    if decimals < 0:
        raise ValueError(f"decimals must be >= 0 (got {decimals}).")

    candidate = round(wl, decimals) if decimals <= _MAX_DECIMAL_STEP_PRECISION else wl
    formatted = format_c_locale_decimal(candidate, decimals=decimals)

    for _ in range(_MAX_BOUND_ADJUST_STEPS):
        if float(formatted) <= max_wavelength_nm:
            break
        next_candidate = _step_down(candidate, decimals)
        if next_candidate >= candidate:
            break
        candidate = next_candidate
        formatted = format_c_locale_decimal(candidate, decimals=decimals)

    for _ in range(_MAX_BOUND_ADJUST_STEPS):
        if float(formatted) >= min_wavelength_nm:
            break
        next_candidate = _step_up(candidate, decimals)
        if next_candidate <= candidate:
            break
        next_formatted = format_c_locale_decimal(next_candidate, decimals=decimals)
        if float(next_formatted) > max_wavelength_nm:
            break
        candidate = next_candidate
        formatted = next_formatted

    return formatted


def format_scan_wavelength_pair(
    start_wavelength_nm: float,
    end_wavelength_nm: float,
    *,
    min_wavelength_nm: float = DEFAULT_MIN_WAVELENGTH_NM,
    max_wavelength_nm: float = DEFAULT_MAX_WAVELENGTH_NM,
    decimals: int = WAVELENGTH_DISPLAY_DECIMALS,
) -> tuple[str, str]:
    """Format valid ascending scan start/end wavelengths preserving strict ordering within bounds."""
    start, end = validate_scan_wavelength_range(
        start_wavelength_nm,
        end_wavelength_nm,
        min_wavelength_nm=min_wavelength_nm,
        max_wavelength_nm=max_wavelength_nm,
    )
    start_text = format_wavelength_nm(
        start,
        min_wavelength_nm=min_wavelength_nm,
        max_wavelength_nm=max_wavelength_nm,
        decimals=decimals,
        field_name="Start wavelength",
    )
    end_text = format_wavelength_nm(
        end,
        min_wavelength_nm=min_wavelength_nm,
        max_wavelength_nm=max_wavelength_nm,
        decimals=decimals,
        field_name="End wavelength",
    )
    if float(start_text) >= float(end_text):
        next_end = _step_up(float(end_text), decimals)
        next_end_text = format_c_locale_decimal(next_end, decimals=decimals)
        if float(next_end_text) <= max_wavelength_nm and float(next_end_text) > float(start_text):
            end_text = next_end_text
        else:
            prev_start = _step_down(float(start_text), decimals)
            prev_start_text = format_c_locale_decimal(prev_start, decimals=decimals)
            if float(prev_start_text) >= min_wavelength_nm and float(prev_start_text) < float(end_text):
                start_text = prev_start_text
    return start_text, end_text


def parse_wavelength_nm(
    text: str,
    *,
    min_wavelength_nm: float = DEFAULT_MIN_WAVELENGTH_NM,
    max_wavelength_nm: float = DEFAULT_MAX_WAVELENGTH_NM,
    field_name: str = "Wavelength",
) -> float:
    """Parse a C-locale wavelength string and validate it against configured laser bounds."""
    raw = parse_c_locale_float(text, field_name=field_name)
    return validate_wavelength_nm(
        raw,
        min_wavelength_nm=min_wavelength_nm,
        max_wavelength_nm=max_wavelength_nm,
        field_name=field_name,
    )


def validate_scan_wavelength_range(
    start_wavelength_nm: float,
    end_wavelength_nm: float,
    *,
    min_wavelength_nm: float = DEFAULT_MIN_WAVELENGTH_NM,
    max_wavelength_nm: float = DEFAULT_MAX_WAVELENGTH_NM,
) -> tuple[float, float]:
    """Validate finite, in-band, strictly ascending scan start/end wavelengths."""
    start = validate_wavelength_nm(
        start_wavelength_nm,
        min_wavelength_nm=min_wavelength_nm,
        max_wavelength_nm=max_wavelength_nm,
        field_name="Start wavelength",
    )
    end = validate_wavelength_nm(
        end_wavelength_nm,
        min_wavelength_nm=min_wavelength_nm,
        max_wavelength_nm=max_wavelength_nm,
        field_name="End wavelength",
    )
    if start >= end:
        raise ValueError(f"Start wavelength ({start:g} nm) must be strictly less than end wavelength ({end:g} nm).")
    return start, end


def resolve_laser_source(laser_type: str) -> LaserSource:
    """Resolve an exact LaserSource enum member name or fail closed with ValueError."""
    if not isinstance(laser_type, str) or laser_type not in LaserSource.__members__:
        valid = ", ".join(sorted(LaserSource.__members__))
        raise ValueError(f"Unknown tunics_laser_type {laser_type!r}. Valid values: {valid}.")
    return LaserSource[laser_type]


def resolve_safe_disable_parameters(
    scan_defaults: LaserDisableConfigLike | None = None,
    *,
    active_wavelength_nm: float | None = None,
    min_mw: float = DEFAULT_MIN_LASER_POWER_MW,
    max_mw: float = DEFAULT_MAX_LASER_POWER_MW,
) -> SafeDisableParameters:
    """Compute validated (wavelength_nm, power_mw) arguments for CT400 CmdLaser(DISABLE).

    When ``scan_defaults`` is provided, converts its configured ``laser_power`` from
    ``power_unit`` to bounded mW and validates ``safe_parking_wavelength`` against
    the configured laser band ``[min_wavelength_nm, max_wavelength_nm]``.
    """
    if scan_defaults is not None:
        wavelength_nm = validate_wavelength_nm(
            scan_defaults.safe_parking_wavelength,
            min_wavelength_nm=scan_defaults.min_wavelength_nm,
            max_wavelength_nm=scan_defaults.max_wavelength_nm,
            field_name="Safe parking wavelength",
        )
        power_mw = laser_power_to_mw(
            scan_defaults.laser_power,
            scan_defaults.power_unit,
            min_mw=min_mw,
            max_mw=max_mw,
        )
        return SafeDisableParameters(wavelength_nm=wavelength_nm, power_mw=power_mw)

    wavelength_nm = DEFAULT_SAFE_PARKING_WAVELENGTH_NM
    if (
        active_wavelength_nm is not None
        and not isinstance(active_wavelength_nm, bool)
        and isinstance(active_wavelength_nm, (int, float))
        and math.isfinite(active_wavelength_nm)
        and DEFAULT_MIN_WAVELENGTH_NM <= float(active_wavelength_nm) <= DEFAULT_MAX_WAVELENGTH_NM
    ):
        wavelength_nm = float(active_wavelength_nm)
    power_mw = validate_laser_power_mw(DEFAULT_SAFE_DISABLE_POWER_MW, min_mw=min_mw, max_mw=max_mw)
    return SafeDisableParameters(wavelength_nm=wavelength_nm, power_mw=power_mw)

"""Pure Layer 2A argument-validation helpers shared across hardware drivers and types.

Zero Qt, UI, or logic imports. Every numeric and enum validator strictly rejects
both Python ``bool`` and NumPy ``np.bool_`` values.
"""

from __future__ import annotations

import math
from enum import Enum
from numbers import Integral, Real

C_INT32_MIN = -(2**31)
C_INT32_MAX = 2**31 - 1
C_UINT32_MAX = 2**32 - 1


def _is_bool_like(value: object) -> bool:
    return isinstance(value, bool) or getattr(getattr(value, "dtype", None), "kind", None) == "b"


def require_finite_real(
    value: object,
    name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    """Validate and return a finite float, rejecting booleans and non-real values."""
    if _is_bool_like(value) or not isinstance(value, Real):
        raise TypeError(f"{name} must be a finite real number, got {type(value).__name__}.")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}.")
    if min_value is not None and result < min_value:
        raise ValueError(f"{name} must be at least {min_value:g}, got {result}.")
    if max_value is not None and result > max_value:
        raise ValueError(f"{name} must be at most {max_value:g}, got {result}.")
    return result


def require_finite_positive(
    value: object,
    name: str,
    *,
    max_value: float | None = None,
) -> float:
    """Validate and return a strictly positive finite float, rejecting booleans."""
    result = require_finite_real(value, name, max_value=max_value)
    if result <= 0.0:
        raise ValueError(f"{name} must be positive, got {result}.")
    return result


def require_positive_int(
    value: object,
    name: str,
    *,
    max_value: int | None = None,
) -> int:
    """Validate and return a strictly positive Python int, rejecting booleans."""
    if _is_bool_like(value) or not isinstance(value, Integral):
        raise TypeError(f"{name} must be an integer, got {type(value).__name__}.")
    result = int(value)
    if result <= 0:
        raise ValueError(f"{name} must be a positive integer, got {result}.")
    if max_value is not None and result > max_value:
        raise ValueError(f"{name} must be at most {max_value}, got {result}.")
    return result


def require_non_negative_int(
    value: object,
    name: str,
    *,
    max_value: int | None = None,
) -> int:
    """Validate and return a non-negative Python int, rejecting booleans."""
    if _is_bool_like(value) or not isinstance(value, Integral):
        raise TypeError(f"{name} must be an integer, got {type(value).__name__}.")
    result = int(value)
    if result < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {result}.")
    if max_value is not None and result > max_value:
        raise ValueError(f"{name} must be at most {max_value}, got {result}.")
    return result


def require_c_int32(
    value: object,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    """Validate an integer (including NumPy integer scalars) fits within signed 32-bit C bounds."""
    if _is_bool_like(value) or not isinstance(value, Integral):
        raise TypeError(f"{name} must be an integer, got {type(value).__name__}.")
    lower = C_INT32_MIN if min_value is None else min_value
    upper = C_INT32_MAX if max_value is None else max_value
    if lower < C_INT32_MIN or upper > C_INT32_MAX or lower > upper:
        raise ValueError(f"Invalid int32 bounds for {name}: [{lower}, {upper}].")
    result = int(value)
    if result < lower or result > upper:
        raise ValueError(f"{name} must be between {lower} and {upper}, got {result}.")
    return result


def require_c_uint32(
    value: object,
    name: str,
    *,
    min_value: int = 0,
    max_value: int | None = None,
) -> int:
    """Validate an integer (including NumPy integer scalars) fits within unsigned 32-bit C bounds."""
    if _is_bool_like(value) or not isinstance(value, Integral):
        raise TypeError(f"{name} must be an integer, got {type(value).__name__}.")
    upper = C_UINT32_MAX if max_value is None else max_value
    if min_value < 0 or upper > C_UINT32_MAX or min_value > upper:
        raise ValueError(f"Invalid uint32 bounds for {name}: [{min_value}, {upper}].")
    result = int(value)
    if result < min_value or result > upper:
        raise ValueError(f"{name} must be between {min_value} and {upper}, got {result}.")
    return result


def require_enum_choice[E: Enum](
    value: object,
    enum_type: type[E],
    name: str,
    *,
    allow_coerce: bool = False,
) -> E:
    """Validate that ``value`` is a member of ``enum_type`` (strictly rejecting booleans)."""
    if _is_bool_like(value):
        raise TypeError(f"{name} must be a {enum_type.__name__}, not bool.")
    if isinstance(value, enum_type):
        return value
    if allow_coerce:
        coerced_input: object = int(value) if isinstance(value, Integral) else value
        try:
            return enum_type(coerced_input)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a valid {enum_type.__name__}, got {value!r}.") from None
    raise TypeError(f"{name} must be a {enum_type.__name__}, got {type(value).__name__}.")

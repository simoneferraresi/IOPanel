"""Strict finite JSON encoding/decoding and injection-safe CSV header formatting."""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any, Literal

from logic.io.schemas import require_aware_utc

_HEADER_LINE_BREAK_TRANSLATION = str.maketrans(
    {
        "\r": " ",
        "\n": " ",
        "\u2028": " ",
        "\u2029": " ",
    }
)


def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant {token!r} is not allowed")


def _parse_finite_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite JSON float {token!r} is not allowed")
    return value


def loads_strict_json(raw: str | bytes) -> Any:
    """Parse JSON while rejecting NaN, Infinity, -Infinity, and float overflow."""
    return json.loads(
        raw,
        parse_constant=_reject_non_finite_json_constant,
        parse_float=_parse_finite_json_float,
    )


def dumps_strict_json(
    value: Any,
    *,
    indent: int | None = None,
    sort_keys: bool = True,
    compact: bool = False,
    ensure_ascii: bool = True,
) -> str:
    """Serialize JSON strictly rejecting non-finite floats (NaN/Infinity)."""
    separators = (",", ":") if compact else None
    return json.dumps(
        value,
        indent=indent,
        sort_keys=sort_keys,
        allow_nan=False,
        ensure_ascii=ensure_ascii,
        separators=separators,
    )


def sanitize_header_text(text: str) -> str:
    """Replace ASCII and Unicode line separators with spaces for single-line CSV comments."""
    if not isinstance(text, str):
        raise TypeError("Header text must be a string.")
    return text.replace("\r\n", " ").translate(_HEADER_LINE_BREAK_TRANSLATION)


def encode_csv_header_json(
    value: Any,
    *,
    sort_keys: bool = False,
    compact: bool = True,
) -> str:
    """Encode JSON for a CSV comment line, preserving UTF-8 while escaping U+2028/U+2029."""
    separators = (",", ":") if compact else None
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=sort_keys,
        separators=separators,
    )
    return encoded.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def format_utc_iso(
    value: datetime,
    *,
    timespec: Literal["auto", "hours", "minutes", "seconds", "milliseconds", "microseconds"] = "auto",
    use_z_suffix: bool = False,
) -> str:
    """Format a timezone-aware datetime as a canonical UTC ISO-8601 string."""
    iso = require_aware_utc(value).isoformat(timespec=timespec)
    return iso.replace("+00:00", "Z") if use_z_suffix else iso

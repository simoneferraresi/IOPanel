"""Canonical pure I/O schemas, constants, array immutability, and validation invariants."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

import numpy as np

from hardware.ct400_types import Detector

# Round-trip IEEE-754 binary64 values; not a statement of instrument accuracy.
CSV_FLOAT_FORMAT = "%.17g"
DEFAULT_WRITE_CHUNK_ROWS = 8192
FILE_BUFFER_BYTES = 262_144

MAX_CALIBRATION_MANIFEST_BYTES = 10 * 1024 * 1024
MAX_CALIBRATION_JOURNAL_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class AuditLimits:
    """Bounded resource ceilings protecting offline capture audit against oversized inputs."""

    max_metadata_bytes: int = 2 * 1024 * 1024
    max_raw_csv_bytes: int = 128 * 1024 * 1024
    max_sync_bytes: int = 32 * 1024 * 1024
    max_rows: int = 500_000
    max_line_bytes: int = 4096

    def __post_init__(self) -> None:
        for field_name, value in (
            ("max_metadata_bytes", self.max_metadata_bytes),
            ("max_raw_csv_bytes", self.max_raw_csv_bytes),
            ("max_sync_bytes", self.max_sync_bytes),
            ("max_rows", self.max_rows),
            ("max_line_bytes", self.max_line_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{field_name} must be a positive integer")


DEFAULT_AUDIT_LIMITS = AuditLimits()


def _has_immutable_owner(array: np.ndarray) -> bool:
    """Return True only when every backing owner along ``array.base`` is provably read-only."""
    base: object = array.base
    if base is None:
        return not array.flags.writeable
    while base is not None:
        if isinstance(base, np.ndarray):
            if base.flags.writeable:
                return False
            base = base.base
            continue
        if isinstance(base, bytes):
            return True
        if isinstance(base, memoryview):
            if not base.readonly:
                return False
            return isinstance(base.obj, bytes)
        return False
    return True


def freeze_float64_array(
    values: object,
    *,
    copy_if_writeable: bool = True,
    expected_ndim: int | None = None,
    name: str = "array",
) -> np.ndarray:
    """Return a C-contiguous, read-only float64 ndarray isolated from caller mutations."""
    arr = np.asarray(values, dtype=np.float64)
    if expected_ndim is not None and arr.ndim != expected_ndim:
        raise ValueError(f"{name} must be a {expected_ndim}D float64 array, got shape {arr.shape}")

    if arr is not values and type(arr) is np.ndarray and arr.base is None and arr.flags.c_contiguous:
        arr.setflags(write=False)
        return arr

    if (
        type(arr) is np.ndarray
        and arr.dtype == np.float64
        and arr.flags.c_contiguous
        and not arr.flags.writeable
        and _has_immutable_owner(arr)
    ):
        return arr

    if not copy_if_writeable and type(arr) is np.ndarray and arr.flags.c_contiguous:
        view = arr.view()
        view.setflags(write=False)
        return view

    owned = np.array(arr, dtype=np.float64, order="C", copy=True)
    owned.setflags(write=False)
    return owned


def normalize_detectors(
    detectors: Iterable[Detector],
    *,
    forbidden: frozenset[Detector] = frozenset(),
    forbidden_message: str = "detector selection contains a forbidden detector",
) -> tuple[Detector, ...]:
    """Validate and freeze an ordered, duplicate-free tuple of Detector enum members."""
    try:
        ordered = tuple(detectors)
    except TypeError as error:
        raise TypeError("detectors must be an iterable of Detector members") from error
    if any(not isinstance(detector, Detector) for detector in ordered):
        raise TypeError("every detector must be a Detector enum member")
    if forbidden and any(detector in forbidden for detector in ordered):
        raise ValueError(forbidden_message)
    if len(set(ordered)) != len(ordered):
        raise ValueError("detectors must not contain duplicates")
    return ordered


def require_aware_utc(value: datetime, *, field_name: str = "timestamp") -> datetime:
    """Validate that a datetime is timezone-aware and return its UTC equivalent."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def resolve_wall_clock_step(
    started_at_utc: datetime,
    completed_at_utc: datetime,
    *,
    detected: bool = False,
    warning: str | None = None,
    authoritative_fields: str = "monotonic elapsed_s and duration_s remain authoritative.",
) -> tuple[bool, str | None]:
    """Detect backward UTC wall-clock steps and synthesize a consistent warning message."""
    start_utc = require_aware_utc(started_at_utc, field_name="started_at_utc")
    end_utc = require_aware_utc(completed_at_utc, field_name="completed_at_utc")
    wall_clock_delta_s = (end_utc - start_utc).total_seconds()
    step_detected = bool(detected) or wall_clock_delta_s < 0.0
    resolved_warning = warning
    if step_detected and not resolved_warning:
        if wall_clock_delta_s < 0.0:
            resolved_warning = (
                f"System wall clock stepped backward by {abs(wall_clock_delta_s):.6f} s "
                f"during recording; {authoritative_fields}"
            )
        else:
            resolved_warning = f"System wall clock step detected during recording; {authoritative_fields}"
    return step_detected, (resolved_warning if step_detected else None)

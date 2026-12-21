"""Canonical pure I/O schemas, constants, array immutability, and validation invariants."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput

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


SCAN_CSV_COLUMNS = (
    "WL_[nm]",
    "Transfer_function_Det_1_[dB]",
    "Transfer_function_Det_2_[dB]",
    "Transfer_function_Det_3_[dB]",
    "Transfer_function_Det_4_[dB]",
)
SCAN_CSV_COLUMNS_WITH_OUTPUT_POWER = (*SCAN_CSV_COLUMNS, "Laser_output_power_[dBm]")

MAT_TRACE_KEYS = tuple(f"transfer_function_det_{i}_dB" for i in range(1, 5))
MAT_REQUIRED_FIELDS = frozenset(
    {
        "schema_version",
        "wl_nm",
        *MAT_TRACE_KEYS,
        "active_detector_count",
        "active_detector_ids",
        "active_detector_mask",
        "completed_at_utc",
        "res_pm",
        "speed_nms",
        "lp_set",
        "lp_unit",
        "laser_input",
        "backend",
        "simulated",
        "result_kind",
        "raw_result_code",
        "comment",
    }
)
MAT_OPTIONAL_FIELDS = frozenset(
    {
        "pout_dBm",
        "detector_unit",
        "detector_unit_status",
        "laser_output_power_dBm",
        "output_power_unit",
        "output_power_unit_status",
        "inactive_detector_fill",
    }
)
MAT_ALLOWED_FIELDS = MAT_REQUIRED_FIELDS | MAT_OPTIONAL_FIELDS
MAT_FLOAT64_TRACE_FIELDS = frozenset({"wl_nm", *MAT_TRACE_KEYS, "laser_output_power_dBm"})

_REQUIRED_SCAN_METADATA_FIELDS = frozenset(
    {
        "SchemaVersion",
        "CompletedAtUTC",
        "Resolution(pm)",
        "Speed(nm/s)",
        "LaserPower",
        "Input",
        "ActiveDetectorCount",
        "ActiveDetectors",
        "OpticalDetectorMask(DE1-DE4)",
        "Backend",
        "Simulated",
        "ResultKind",
        "RawResultCode",
        "Comment",
    }
)


class ScanImportError(ValueError):
    """Invalid or unsupported IOPanel scan export with a user-readable reason."""


@dataclass(frozen=True, slots=True)
class ScanImportLimits:
    """Bounded resource ceilings protecting schema-v2 CSV and MAT scan import."""

    max_scan_file_bytes: int = 64 * 1024 * 1024
    max_mat_uncompressed_bytes: int = 256 * 1024 * 1024
    max_mat_variables: int = 4096
    max_csv_header_lines: int = 1024
    max_csv_header_line_chars: int = 128 * 1024
    max_csv_header_total_chars: int = 256 * 1024
    max_csv_data_line_chars: int = 4096
    max_csv_data_rows: int = 2_000_000
    max_csv_blank_lines: int = 10_000

    def __post_init__(self) -> None:
        for field_name, value in (
            ("max_scan_file_bytes", self.max_scan_file_bytes),
            ("max_mat_uncompressed_bytes", self.max_mat_uncompressed_bytes),
            ("max_mat_variables", self.max_mat_variables),
            ("max_csv_header_lines", self.max_csv_header_lines),
            ("max_csv_header_line_chars", self.max_csv_header_line_chars),
            ("max_csv_header_total_chars", self.max_csv_header_total_chars),
            ("max_csv_data_line_chars", self.max_csv_data_line_chars),
            ("max_csv_data_rows", self.max_csv_data_rows),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{field_name} must be a positive integer")
        if (
            isinstance(self.max_csv_blank_lines, bool)
            or not isinstance(self.max_csv_blank_lines, int)
            or self.max_csv_blank_lines < 0
        ):
            raise ValueError("max_csv_blank_lines must be a non-negative integer")


DEFAULT_SCAN_IMPORT_LIMITS = ScanImportLimits()


@dataclass(frozen=True)
class ImportedScan:
    """Immutable scan data and only the metadata actually stored by schema v2."""

    wavelengths_nm: np.ndarray
    detector_data: np.ndarray
    detectors: tuple[Detector, ...]
    source_path: Path
    source_format: str
    schema_version: int
    completed_at_utc: datetime
    resolution_pm: int
    speed_nm_s: float
    laser_power: float
    laser_power_unit: str
    laser_input: LaserInput
    comment: str
    backend: str
    simulated: bool
    result_kind: CT400ScanResultKind
    raw_result_code: int
    final_pout: float | None
    laser_output_power_dbm: np.ndarray | None = None
    detector_unit: str = "dB"
    detector_unit_status: str = "provisional_unverified_pending_Q1E"

    def __post_init__(self) -> None:
        wavelengths = freeze_float64_array(self.wavelengths_nm)
        values = freeze_float64_array(self.detector_data)
        if wavelengths.ndim != 1 or values.shape != (len(self.detectors), len(wavelengths)):
            raise ValueError("Imported scan arrays have inconsistent dimensions")
        power_trace = self.laser_output_power_dbm
        if power_trace is not None:
            power_trace = freeze_float64_array(power_trace)
            if power_trace.ndim != 1 or power_trace.shape != wavelengths.shape:
                raise ValueError("Imported output power must have one sample per wavelength")
        object.__setattr__(self, "wavelengths_nm", wavelengths)
        object.__setattr__(self, "detector_data", values)
        object.__setattr__(self, "laser_output_power_dbm", power_trace)


def format_byte_limit(limit: int) -> str:
    """Format a byte ceiling as whole MiB when aligned, otherwise exact bytes."""
    if limit >= 1024 * 1024 and limit % (1024 * 1024) == 0:
        return f"{limit // (1024 * 1024)} MiB"
    return f"{limit} bytes"


def parse_int_text(value: str, name: str) -> int:
    """Parse a strict integer metadata text value."""
    try:
        return int(value.strip())
    except ValueError as error:
        raise ScanImportError(f"{name} must be an integer.") from error


def parse_finite_float_text(value: str, name: str) -> float:
    """Parse a strict finite float metadata text value."""
    try:
        number = float(value.strip())
    except ValueError as error:
        raise ScanImportError(f"{name} must be numeric.") from error
    if not math.isfinite(number):
        raise ScanImportError(f"{name} must be finite.")
    return number


def parse_optional_finite_float_text(value: str, name: str) -> float | None:
    """Parse a numeric metadata text value, mapping non-finite tokens (NaN/inf) to None."""
    try:
        number = float(value.strip())
    except ValueError as error:
        raise ScanImportError(f"{name} must be numeric.") from error
    if not math.isfinite(number):
        return None
    return number


def validate_detector_ids(ids: list[int], count: int, mask: list[int]) -> tuple[Detector, ...]:
    """Validate optical detector IDs, count, and DE1-DE4 mask consistency."""
    if count != len(ids) or not (1 <= count <= 4):
        raise ScanImportError("Active detector count does not match the detector identity list.")
    if len(set(ids)) != len(ids):
        raise ScanImportError("Active detector identities contain duplicates.")
    if any(detector_id not in (1, 2, 3, 4) for detector_id in ids):
        raise ScanImportError("Active detector IDs must be between 1 and 4.")
    if len(mask) != 4 or any(bit not in (0, 1) for bit in mask):
        raise ScanImportError("Optical detector mask must contain four 0/1 values.")
    if set(ids) != {index + 1 for index, active in enumerate(mask) if active}:
        raise ScanImportError("Optical detector mask is inconsistent with active detector identities.")
    return tuple(Detector(detector_id) for detector_id in ids)


def validate_wavelength_vector(wavelengths: np.ndarray, *, own_buffer: bool = False) -> np.ndarray:
    """Validate a non-empty, finite, positive 1D wavelength vector and return it read-only."""
    if wavelengths.ndim != 1 or wavelengths.size == 0:
        raise ScanImportError("Wavelength samples must be a non-empty vector.")
    if not np.all(np.isfinite(wavelengths)) or np.any(wavelengths <= 0):
        raise ScanImportError("Wavelength samples must be finite and positive.")
    if (
        own_buffer
        and type(wavelengths) is np.ndarray
        and wavelengths.dtype == np.float64
        and wavelengths.flags.c_contiguous
        and wavelengths.base is None
    ):
        wavelengths.setflags(write=False)
        return wavelengths
    return freeze_float64_array(wavelengths)


def _parse_completed_at_utc(raw: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(raw)
    except ValueError as error:
        raise ScanImportError("CompletedAtUTC is not a valid ISO-8601 timestamp.") from error
    if timestamp.utcoffset() is None:
        raise ScanImportError("CompletedAtUTC must include a timezone.")
    return timestamp


def _parse_laser_power(raw: str) -> tuple[float, str]:
    power_parts = raw.strip().rsplit(maxsplit=1)
    if len(power_parts) != 2 or power_parts[1] not in {"mW", "dBm"}:
        raise ScanImportError("LaserPower must include a numeric value and mW or dBm unit.")
    return parse_finite_float_text(power_parts[0], "LaserPower"), power_parts[1]


def _parse_active_detectors(meta: dict[str, str]) -> tuple[Detector, ...]:
    raw_names = meta["ActiveDetectors"].split(",", 5)
    if len(raw_names) > 4:
        raise ScanImportError("Active detector count does not match the detector identity list.")
    names = [name.strip() for name in raw_names if name.strip()]
    try:
        ids = [Detector[name].value for name in names]
    except KeyError as error:
        raise ScanImportError(f"Invalid active detector identity '{error.args[0]}'.") from error
    raw_mask_parts = meta["OpticalDetectorMask(DE1-DE4)"].split(",", 5)
    if len(raw_mask_parts) != 4:
        raise ScanImportError("Optical detector mask must contain four 0/1 values.")
    mask = [parse_int_text(part.strip(), "OpticalDetectorMask") for part in raw_mask_parts]
    return validate_detector_ids(ids, parse_int_text(meta["ActiveDetectorCount"], "ActiveDetectorCount"), mask)


def _parse_comment_metadata(raw: str, *, comment_is_json: bool) -> str:
    if not comment_is_json:
        return raw
    raw_comment = raw.strip()
    if not (raw_comment.startswith('"') and raw_comment.endswith('"')):
        raise ScanImportError("Comment metadata must encode a string.")
    try:
        comment_value = json.loads(raw_comment)
    except json.JSONDecodeError as error:
        raise ScanImportError("Comment metadata is not a valid JSON string.") from error
    if not isinstance(comment_value, str):
        raise ScanImportError("Comment metadata must encode a string.")
    return comment_value


def parse_scan_metadata(meta: dict[str, str], *, comment_is_json: bool = True) -> dict[str, Any]:
    """Validate canonical schema-v2 scan metadata fields shared by CSV and MAT readers."""
    missing = sorted(_REQUIRED_SCAN_METADATA_FIELDS - meta.keys())
    if missing:
        raise ScanImportError("Missing required metadata: " + ", ".join(missing))
    if parse_int_text(meta["SchemaVersion"], "SchemaVersion") != 2:
        raise ScanImportError(
            f"Unsupported scan schema version '{meta['SchemaVersion']}'. Only version 2 is supported."
        )
    timestamp = _parse_completed_at_utc(meta["CompletedAtUTC"])
    resolution = parse_int_text(meta["Resolution(pm)"], "Resolution(pm)")
    speed = parse_finite_float_text(meta["Speed(nm/s)"], "Speed(nm/s)")
    power, power_unit = _parse_laser_power(meta["LaserPower"])
    try:
        laser_input = LaserInput[meta["Input"]]
    except KeyError as error:
        raise ScanImportError(f"Invalid laser input '{meta['Input']}'.") from error
    detectors = _parse_active_detectors(meta)
    simulated_text = meta["Simulated"].strip().lower()
    if simulated_text not in {"true", "false"}:
        raise ScanImportError("Simulated must be True or False.")
    try:
        result_kind = CT400ScanResultKind[meta["ResultKind"]]
    except KeyError as error:
        raise ScanImportError(f"Invalid ResultKind '{meta['ResultKind']}'.") from error
    backend = meta["Backend"].strip()
    if not backend:
        raise ScanImportError("Backend metadata cannot be empty.")
    comment_value = _parse_comment_metadata(meta["Comment"], comment_is_json=comment_is_json)
    pout = parse_optional_finite_float_text(meta["Pout(dBm)"], "Pout(dBm)") if "Pout(dBm)" in meta else None
    detector_unit = meta.get("DetectorUnit", "dB").strip() or "dB"
    detector_unit_status = (
        meta.get("DetectorUnitStatus", "provisional_unverified_pending_Q1E").strip()
        or "provisional_unverified_pending_Q1E"
    )
    if resolution <= 0 or speed <= 0:
        raise ScanImportError("Resolution and speed must be positive.")
    return {
        "schema_version": 2,
        "completed_at_utc": timestamp,
        "resolution_pm": resolution,
        "speed_nm_s": speed,
        "laser_power": power,
        "laser_power_unit": power_unit,
        "laser_input": laser_input,
        "detectors": detectors,
        "comment": comment_value,
        "backend": backend,
        "simulated": simulated_text == "true",
        "result_kind": result_kind,
        "raw_result_code": parse_int_text(meta["RawResultCode"], "RawResultCode"),
        "final_pout": pout,
        "detector_unit": detector_unit,
        "detector_unit_status": detector_unit_status,
    }

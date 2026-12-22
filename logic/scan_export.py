"""Pure schema-v2 export transformations for measurements and save-time annotations."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from hardware.ct400_types import Detector
from logic.io.encoding import encode_csv_header_json, format_utc_iso, sanitize_header_text
from logic.io.schemas import CSV_FLOAT_FORMAT
from logic.scan_measurement import ScanMeasurement

SCAN_EXPORT_SCHEMA_VERSION = 2
INACTIVE_DETECTOR_FILL = "NaN"
PROVISIONAL_DETECTOR_UNIT = "dB"
PROVISIONAL_DETECTOR_UNIT_STATUS = "provisional_unverified_pending_Q1E"
PROVISIONAL_OUTPUT_POWER_UNIT = "dBm"
PROVISIONAL_OUTPUT_POWER_UNIT_STATUS = "provisional_unverified_pending_Q1E"
OPTICAL_EXPORT_DETECTORS = (
    Detector.DE_1,
    Detector.DE_2,
    Detector.DE_3,
    Detector.DE_4,
)
CSV_COLUMNS = (
    "WL_[nm]",
    "Transfer_function_Det_1_[dB]",
    "Transfer_function_Det_2_[dB]",
    "Transfer_function_Det_3_[dB]",
    "Transfer_function_Det_4_[dB]",
)
OUTPUT_POWER_COLUMN = "Laser_output_power_[dBm]"
CSV_COLUMNS_WITH_OUTPUT_POWER = (*CSV_COLUMNS, OUTPUT_POWER_COLUMN)
_HEADER_LINE_BREAKS = ("\r", "\n", "\u2028", "\u2029")


@dataclass(frozen=True)
class ScanExportPayload:
    """Schema-v2 outputs from an immutable measurement and save-time annotation."""

    csv_data: np.ndarray | None
    csv_header: str
    mat_data: dict[str, object]


def _sanitize_header_text(value: str, field_name: str, *, allow_empty: bool = False) -> str:
    """Strip ASCII and Unicode line breaks so header metadata can never corrupt CSV structure."""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} metadata must be a string.")
    cleaned = sanitize_header_text(value).strip()
    if not allow_empty and not cleaned:
        raise ValueError(f"{field_name} metadata cannot be empty.")
    return cleaned


def _resolve_export_speed(measurement: ScanMeasurement) -> str:
    """Return the verified Connect-time or validated positive speed string for export."""
    if measurement.configured_speed_nm_s is not None:
        speed_val = float(measurement.configured_speed_nm_s)
        if not math.isfinite(speed_val) or speed_val <= 0:
            raise ValueError(f"Configured scan speed must be finite and positive, got {speed_val!r}.")
        return f"{speed_val:g}"

    raw_speed = measurement.settings.requested_speed_nm_s
    if not isinstance(raw_speed, str) or any(ch in raw_speed for ch in _HEADER_LINE_BREAKS):
        raise ValueError(f"Scan speed metadata must be a finite positive number, got {raw_speed!r}.")
    stripped = raw_speed.strip()
    try:
        parsed = float(stripped)
    except ValueError as error:
        raise ValueError(f"Scan speed metadata must be a finite positive number, got {raw_speed!r}.") from error
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"Scan speed metadata must be finite and positive, got {raw_speed!r}.")
    return f"{parsed:g}"


def _resolve_export_laser_power(measurement: ScanMeasurement) -> tuple[str, str]:
    """Return sanitized, load_scan-compatible laser power value and unit."""
    settings = measurement.settings
    raw_value = settings.entered_laser_power
    raw_unit = settings.entered_laser_power_unit
    if not isinstance(raw_value, str) or any(ch in raw_value for ch in _HEADER_LINE_BREAKS):
        raise ValueError(f"Laser power metadata contains invalid characters: {raw_value!r}.")
    if not isinstance(raw_unit, str) or any(ch in raw_unit for ch in _HEADER_LINE_BREAKS):
        raise ValueError(f"Laser power unit metadata contains invalid characters: {raw_unit!r}.")
    value_text = raw_value.strip()
    unit_text = raw_unit.strip()
    if unit_text in {"mW", "dBm"}:
        try:
            numeric = float(value_text)
        except ValueError as error:
            raise ValueError(f"Laser power metadata must be numeric, got {raw_value!r}.") from error
        if not math.isfinite(numeric):
            raise ValueError(f"Laser power metadata must be finite, got {raw_value!r}.")
        return value_text, unit_text
    if value_text == "N/A" and not unit_text and math.isfinite(settings.laser_power_mw):
        return CSV_FLOAT_FORMAT % float(settings.laser_power_mw), "mW"
    raise ValueError(
        f"Laser power metadata must include a finite value and mW or dBm unit, got {raw_value!r} {raw_unit!r}."
    )


def _map_optical_detectors(measurement: ScanMeasurement) -> dict[Detector, np.ndarray]:
    """Map active detector rows and share one read-only NaN buffer across inactive channels."""
    active_map = {
        detector: np.asarray(measurement.detector_data[row_index], dtype=np.float64)
        for row_index, detector in enumerate(measurement.detectors)
    }
    inactive_nan: np.ndarray | None = None
    optical_data: dict[Detector, np.ndarray] = {}
    for detector in OPTICAL_EXPORT_DETECTORS:
        if detector in active_map:
            optical_data[detector] = active_map[detector]
            continue
        if inactive_nan is None:
            inactive_nan = np.full(measurement.wavelengths_nm.shape, np.nan, dtype=np.float64)
            inactive_nan.setflags(write=False)
        optical_data[detector] = inactive_nan
    return optical_data


@dataclass(frozen=True, slots=True)
class _ScanExportContext:
    measurement: ScanMeasurement
    export_speed: str
    export_power_value: str
    export_power_unit: str
    export_backend: str
    detector_unit: str
    detector_unit_status: str
    finite_pout: float | None
    wavelengths: np.ndarray
    optical_data: dict[Detector, np.ndarray]
    power_trace: np.ndarray | None
    active_names: str
    active_ids: np.ndarray
    active_mask: np.ndarray
    completed_at_utc: str
    normalized_comment: str


def _prepare_scan_export_context(measurement: ScanMeasurement, comment: str) -> _ScanExportContext:
    if Detector.DE_5 in measurement.detectors:
        raise ValueError(
            "External/BNC detector export is not yet supported because its unit and SetBNC configuration "
            "are not preserved in the measurement snapshot."
        )
    if not measurement.detectors:
        raise ValueError("Cannot export a scan with no wavelength-resolved detector data.")
    if measurement.wavelengths_nm.size == 0:
        raise ValueError("Cannot export a scan with no wavelength samples.")

    settings = measurement.settings
    if isinstance(settings.requested_resolution_pm, bool) or int(settings.requested_resolution_pm) <= 0:
        raise ValueError(f"Scan resolution must be positive, got {settings.requested_resolution_pm!r}.")
    export_speed = _resolve_export_speed(measurement)
    export_power_value, export_power_unit = _resolve_export_laser_power(measurement)
    export_backend = _sanitize_header_text(measurement.backend, "Backend")
    detector_unit = (
        _sanitize_header_text(measurement.detector_unit, "DetectorUnit")
        if measurement.detector_unit is not None
        else PROVISIONAL_DETECTOR_UNIT
    )
    detector_unit_status = "declared" if measurement.detector_unit is not None else PROVISIONAL_DETECTOR_UNIT_STATUS

    finite_pout: float | None = None
    if measurement.final_pout is not None:
        pout_val = float(measurement.final_pout)
        if math.isfinite(pout_val):
            finite_pout = pout_val

    # Initialize inactive optical detector columns (DE2-DE4 when unselected) with a single
    # shared read-only NaN buffer so inactive channels are never mistaken for 0.0 dB.
    optical_data = _map_optical_detectors(measurement)

    return _ScanExportContext(
        measurement=measurement,
        export_speed=export_speed,
        export_power_value=export_power_value,
        export_power_unit=export_power_unit,
        export_backend=export_backend,
        detector_unit=detector_unit,
        detector_unit_status=detector_unit_status,
        finite_pout=finite_pout,
        wavelengths=measurement.wavelengths_nm,
        optical_data=optical_data,
        power_trace=measurement.laser_output_power_dbm,
        active_names=",".join(detector.name for detector in measurement.detectors),
        active_ids=np.asarray([int(detector) for detector in measurement.detectors], dtype=np.int64),
        active_mask=np.asarray(
            [int(detector in measurement.detectors) for detector in OPTICAL_EXPORT_DETECTORS], dtype=np.int8
        ),
        completed_at_utc=format_utc_iso(measurement.completed_at_utc, use_z_suffix=True),
        normalized_comment=comment.replace("\r\n", "\n").replace("\r", "\n"),
    )


def _build_scan_csv(ctx: _ScanExportContext) -> tuple[np.ndarray, str]:
    settings = ctx.measurement.settings
    power_trace = ctx.power_trace
    csv_columns = CSV_COLUMNS_WITH_OUTPUT_POWER if power_trace is not None else CSV_COLUMNS
    rows = [ctx.wavelengths, *(ctx.optical_data[detector] for detector in OPTICAL_EXPORT_DETECTORS)]
    if power_trace is not None:
        rows.append(power_trace)
    csv_data = np.column_stack(rows)
    metadata = [
        f"# SchemaVersion: {SCAN_EXPORT_SCHEMA_VERSION}",
        f"# CompletedAtUTC: {ctx.completed_at_utc}",
        f"# Resolution(pm): {settings.requested_resolution_pm}",
        f"# Speed(nm/s): {ctx.export_speed}",
        f"# LaserPower: {ctx.export_power_value} {ctx.export_power_unit}",
        f"# Input: {settings.laser_input.name}",
        f"# ActiveDetectorCount: {len(ctx.measurement.detectors)}",
        f"# ActiveDetectors: {ctx.active_names}",
        f"# OpticalDetectorMask(DE1-DE4): {','.join(map(str, ctx.active_mask.tolist()))}",
        f"# InactiveDetectorFill: {INACTIVE_DETECTOR_FILL}",
        f"# DetectorUnit: {ctx.detector_unit}",
        f"# DetectorUnitStatus: {ctx.detector_unit_status}",
        f"# Backend: {ctx.export_backend}",
        f"# Simulated: {ctx.measurement.simulated}",
        f"# ResultKind: {ctx.measurement.result_kind.name}",
        f"# RawResultCode: {ctx.measurement.raw_result_code}",
    ]
    if power_trace is not None:
        metadata.append(f"# OutputPowerUnit: {PROVISIONAL_OUTPUT_POWER_UNIT}")
        metadata.append(f"# OutputPowerUnitStatus: {PROVISIONAL_OUTPUT_POWER_UNIT_STATUS}")
    if ctx.finite_pout is not None:
        metadata.append(f"# Pout(dBm): {CSV_FLOAT_FORMAT % ctx.finite_pout}")
    metadata.append(f"# Comment: {encode_csv_header_json(ctx.normalized_comment)}")
    return csv_data, "\n".join((*metadata, "# " + ", ".join(csv_columns)))


def _build_scan_mat(ctx: _ScanExportContext) -> dict[str, object]:
    settings = ctx.measurement.settings
    mat_data: dict[str, object] = {
        "schema_version": SCAN_EXPORT_SCHEMA_VERSION,
        "wl_nm": ctx.wavelengths,
        "transfer_function_det_1_dB": ctx.optical_data[Detector.DE_1],
        "transfer_function_det_2_dB": ctx.optical_data[Detector.DE_2],
        "transfer_function_det_3_dB": ctx.optical_data[Detector.DE_3],
        "transfer_function_det_4_dB": ctx.optical_data[Detector.DE_4],
        "active_detector_count": len(ctx.measurement.detectors),
        "active_detector_ids": ctx.active_ids,
        "active_detector_mask": ctx.active_mask,
        "inactive_detector_fill": INACTIVE_DETECTOR_FILL,
        "detector_unit": ctx.detector_unit,
        "detector_unit_status": ctx.detector_unit_status,
        "completed_at_utc": ctx.completed_at_utc,
        "res_pm": settings.requested_resolution_pm,
        "speed_nms": ctx.export_speed,
        "lp_set": ctx.export_power_value,
        "lp_unit": ctx.export_power_unit,
        "laser_input": settings.laser_input.name,
        "backend": ctx.export_backend,
        "simulated": ctx.measurement.simulated,
        "result_kind": ctx.measurement.result_kind.name,
        "raw_result_code": ctx.measurement.raw_result_code,
        "comment": ctx.normalized_comment,
    }
    if ctx.finite_pout is not None:
        mat_data["pout_dBm"] = ctx.finite_pout
    if ctx.power_trace is not None:
        mat_data["laser_output_power_dBm"] = ctx.power_trace
        mat_data["output_power_unit"] = PROVISIONAL_OUTPUT_POWER_UNIT
        mat_data["output_power_unit_status"] = PROVISIONAL_OUTPUT_POWER_UNIT_STATUS
    return mat_data


def build_scan_export_v2(
    measurement: ScanMeasurement,
    *,
    comment: str = "",
    include_csv: bool = True,
    include_mat: bool = True,
) -> ScanExportPayload:
    """Build schema-v2 outputs from a scan snapshot and an explicit save-time comment."""
    ctx = _prepare_scan_export_context(measurement, comment)
    csv_data, csv_header = _build_scan_csv(ctx) if include_csv else (None, "")
    mat_data = _build_scan_mat(ctx) if include_mat else {}
    return ScanExportPayload(csv_data=csv_data, csv_header=csv_header, mat_data=mat_data)

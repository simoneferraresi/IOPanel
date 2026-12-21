"""Hardware-independent planning and durable records for CT400 ETA calibration.

Physical campaign orchestration is intentionally not provided here. A caller must
use the normal CT400 scan panel after the connection-state safety gate is ready.
"""

from __future__ import annotations

import csv
import decimal
import json
import logging
import math
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path
from statistics import median, stdev
from typing import Any, TypeGuard

from logic.io.atomic_io import atomic_write_bytes, read_bounded_bytes
from logic.io.encoding import dumps_strict_json, loads_strict_json
from logic.io.schemas import MAX_CALIBRATION_JOURNAL_BYTES, MAX_CALIBRATION_MANIFEST_BYTES
from logic.scan_eta import estimate_sweep_seconds

logger = logging.getLogger("LabApp.ct400_calibration")


def _to_finite_decimal(value: float | Decimal, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite number, not bool")  # noqa: TRY004
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{field_name} must be finite")
        return value
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite")
        return Decimal(str(value))
    raise ValueError(f"{field_name} must be a finite number")


def predicted_sample_count(
    start_wavelength_nm: float | Decimal,
    end_wavelength_nm: float | Decimal,
    resolution_pm: int,
) -> int:
    """Return inclusive resampled CT400 point count using exact Decimal picometer math.

    Uses ``floor(span_pm / resolution_pm) + 1`` so the generated wavelength grid
    never exceeds ``end_wavelength_nm`` and matches ``DummyCT400.get_data_points()``.
    Physical CT400 rounding on non-divisible spans is tracked under lab Gate Q1-D.
    """
    start_nm = _to_finite_decimal(start_wavelength_nm, "start_wavelength_nm")
    end_nm = _to_finite_decimal(end_wavelength_nm, "end_wavelength_nm")
    if start_nm >= end_nm:
        raise ValueError("start_wavelength_nm must be less than end_wavelength_nm")
    if isinstance(resolution_pm, bool) or not isinstance(resolution_pm, int) or resolution_pm <= 0:
        raise ValueError("resolution_pm must be a positive integer")
    with decimal.localcontext() as ctx:
        ctx.prec = 50
        span_pm = (end_nm - start_nm) * Decimal(1000)
        num_intervals = int(span_pm // Decimal(resolution_pm))
    return num_intervals + 1


def _is_finite_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


@dataclass(frozen=True)
class CalibrationCase:
    """One scan condition in a speed block."""

    case_id: str
    start_wavelength_nm: float
    end_wavelength_nm: float
    speed_nm_s: float
    resolution_pm: int
    detectors: tuple[str, ...] = ("DE_1",)
    repetitions: int = 1

    def __post_init__(self) -> None:
        if not self.case_id.strip():
            raise ValueError("case_id must not be empty")
        if any(isinstance(value, bool) for value in (self.start_wavelength_nm, self.end_wavelength_nm)):
            raise ValueError("wavelengths must be finite")
        if not all(math.isfinite(value) for value in (self.start_wavelength_nm, self.end_wavelength_nm)):
            raise ValueError("wavelengths must be finite")
        if self.start_wavelength_nm >= self.end_wavelength_nm:
            raise ValueError("start wavelength must be below end wavelength")
        if isinstance(self.speed_nm_s, bool) or not math.isfinite(self.speed_nm_s) or self.speed_nm_s <= 0:
            raise ValueError("speed must be finite and positive")
        if (
            isinstance(self.resolution_pm, bool)
            or isinstance(self.repetitions, bool)
            or not isinstance(self.resolution_pm, int)
            or not isinstance(self.repetitions, int)
            or self.resolution_pm <= 0
            or self.repetitions <= 0
        ):
            raise ValueError("resolution and repetitions must be positive")
        detectors = tuple(self.detectors)
        if not detectors or any(detector not in {"DE_1", "DE_2", "DE_3", "DE_4"} for detector in detectors):
            raise ValueError("detectors must select one or more of DE_1 through DE_4")
        if len(set(detectors)) != len(detectors):
            raise ValueError("detector selections must not contain duplicates")
        object.__setattr__(self, "detectors", detectors)


@dataclass(frozen=True)
class CalibrationRun:
    campaign_id: str
    run_id: str
    case_id: str
    repetition: int
    speed_block_nm_s: float
    start_wavelength_nm: float
    end_wavelength_nm: float
    resolution_pm: int
    detectors: tuple[str, ...]
    predicted_sample_count: int
    nominal_sweep_seconds: float


ISSUE_140_CASES = (
    CalibrationCase("A", 1530.0, 1535.0, 10.0, 1, ("DE_1",), 3),
    CalibrationCase("B", 1530.0, 1545.0, 10.0, 1, ("DE_1",), 3),
    CalibrationCase("C", 1530.0, 1565.0, 10.0, 1, ("DE_1",), 3),
    CalibrationCase("E", 1530.0, 1565.0, 10.0, 10, ("DE_1",), 3),
    CalibrationCase("F", 1530.0, 1565.0, 10.0, 1, ("DE_1", "DE_2", "DE_3", "DE_4"), 3),
    CalibrationCase("D", 1530.0, 1565.0, 5.0, 1, ("DE_1",), 3),
)


def build_calibration_matrix(cases: tuple[CalibrationCase, ...] = ISSUE_140_CASES) -> tuple[CalibrationRun, ...]:
    """Expand the Issue #140 rows in declared order, retaining contiguous speed blocks."""
    if not cases:
        raise ValueError("at least one case is required")
    ids = [case.case_id for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("case IDs must be unique")
    seen_speeds: set[float] = set()
    previous_speed: float | None = None
    for case in cases:
        if case.speed_nm_s != previous_speed:
            if case.speed_nm_s in seen_speeds:
                raise ValueError("speed blocks must be contiguous and require a single checkpoint")
            seen_speeds.add(case.speed_nm_s)
            previous_speed = case.speed_nm_s
    campaign_id = str(uuid.uuid4())
    runs = []
    for case in cases:
        sample_count = predicted_sample_count(
            case.start_wavelength_nm,
            case.end_wavelength_nm,
            case.resolution_pm,
        )
        for repetition in range(1, case.repetitions + 1):
            runs.append(
                CalibrationRun(
                    campaign_id=campaign_id,
                    run_id=str(uuid.uuid4()),
                    case_id=case.case_id,
                    repetition=repetition,
                    speed_block_nm_s=case.speed_nm_s,
                    start_wavelength_nm=case.start_wavelength_nm,
                    end_wavelength_nm=case.end_wavelength_nm,
                    resolution_pm=case.resolution_pm,
                    detectors=case.detectors,
                    predicted_sample_count=sample_count,
                    nominal_sweep_seconds=estimate_sweep_seconds(
                        case.start_wavelength_nm, case.end_wavelength_nm, case.speed_nm_s
                    )
                    or 0.0,
                )
            )
    return tuple(runs)


@dataclass
class CalibrationCampaign:
    """Persistable campaign snapshot. Records are committed after every run."""

    campaign_id: str
    created_at_utc: str
    settings: dict[str, Any]
    provenance: dict[str, Any] = field(default_factory=dict)
    records: list[dict[str, Any]] = field(default_factory=list)
    notes: str = ""
    analysis_summary: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def create(cls, settings: dict[str, Any], provenance: dict[str, Any] | None = None) -> CalibrationCampaign:
        return cls(str(uuid.uuid4()), datetime.now(UTC).isoformat(), settings, provenance or {})


def _rollback_journal_write(journal: Path, *, created_journal: bool, prior_size: int | None) -> None:
    if created_journal:
        try:
            journal.unlink(missing_ok=True)
        except OSError:
            pass
    elif prior_size is not None:
        try:
            os.truncate(journal, prior_size)
        except OSError:
            pass


def append_calibration_record(directory: Path, campaign: CalibrationCampaign, record: dict[str, Any]) -> None:
    """Journal a record durably, then atomically refresh CSV and manifest snapshots."""
    directory.mkdir(parents=True, exist_ok=True)
    if not record.get("run_id"):
        raise ValueError("record requires a run_id")
    if any(existing.get("run_id") == record["run_id"] for existing in campaign.records):
        raise ValueError("run_id already recorded")
    journal = directory / f"{campaign.campaign_id}.jsonl"
    encoded_record = (dumps_strict_json(record, sort_keys=True, compact=True, ensure_ascii=True) + "\n").encode("utf-8")
    is_first_record = not campaign.records
    created_journal = False
    prior_size: int | None = None
    try:
        if is_first_record:
            with journal.open("xb") as stream:
                created_journal = True
                stream.write(encoded_record)
                stream.flush()
                os.fsync(stream.fileno())
        else:
            with journal.open("ab") as stream:
                prior_size = os.fstat(stream.fileno()).st_size
                stream.write(encoded_record)
                stream.flush()
                os.fsync(stream.fileno())
    except BaseException:
        _rollback_journal_write(journal, created_journal=created_journal, prior_size=prior_size)
        raise
    campaign.records.append(dict(record))
    campaign.analysis_summary = summarize_calibration(campaign.records)
    _atomic_write(directory / f"{campaign.campaign_id}.json", _json_bytes(asdict(campaign)))
    _atomic_write(directory / f"{campaign.campaign_id}.csv", _csv_bytes(campaign.records))


def load_calibration_campaign(
    manifest_path: Path,
    *,
    max_bytes: int | None = None,
) -> CalibrationCampaign:
    """Load a persisted calibration campaign JSON manifest with bounded strict-JSON parsing."""
    limit = MAX_CALIBRATION_MANIFEST_BYTES if max_bytes is None else max_bytes
    try:
        raw = read_bounded_bytes(Path(manifest_path), max_bytes=limit, label="calibration campaign manifest")
        payload = loads_strict_json(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"Invalid calibration campaign manifest: {exc}") from None
    if not isinstance(payload, dict) or not payload:
        raise ValueError("Invalid calibration campaign manifest: non-empty top-level JSON object required")
    campaign_id = payload.get("campaign_id")
    created_at_utc = payload.get("created_at_utc")
    settings = payload.get("settings")
    provenance = payload.get("provenance", {})
    records = payload.get("records", [])
    notes = payload.get("notes", "")
    analysis_summary = payload.get("analysis_summary", {})
    if (
        not isinstance(campaign_id, str)
        or not campaign_id.strip()
        or not isinstance(created_at_utc, str)
        or not isinstance(settings, dict)
        or not isinstance(provenance, dict)
        or not isinstance(records, list)
        or not all(isinstance(row, dict) for row in records)
        or not isinstance(notes, str)
        or not isinstance(analysis_summary, dict)
    ):
        raise ValueError("Invalid calibration campaign manifest: malformed required fields")
    return CalibrationCampaign(
        campaign_id=campaign_id,
        created_at_utc=created_at_utc,
        settings=settings,
        provenance=provenance,
        records=records,
        notes=notes,
        analysis_summary=analysis_summary,
    )


def restore_campaign_journal(
    directory: Path,
    campaign: CalibrationCampaign,
    *,
    max_bytes: int | None = None,
) -> int:
    """Rebuild snapshots from durable records after interruption; never resume scans."""
    journal = directory / f"{campaign.campaign_id}.jsonl"
    limit = MAX_CALIBRATION_JOURNAL_BYTES if max_bytes is None else max_bytes
    raw = read_bounded_bytes(journal, max_bytes=limit, label="calibration journal")
    records: list[dict[str, Any]] = []
    lines = raw.splitlines(keepends=True)
    for index, line in enumerate(lines):
        try:
            record = loads_strict_json(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if index == len(lines) - 1 and not line.endswith((b"\n", b"\r")):
                break  # A crash may leave only the final journal row incomplete.
            raise ValueError(f"Invalid calibration journal row {index + 1}") from None
        except ValueError as exc:
            raise ValueError(f"Invalid calibration journal row {index + 1}: {exc}") from None
        if not isinstance(record, dict) or not record.get("run_id"):
            raise ValueError(f"Invalid calibration journal row {index + 1}")
        if record.get("campaign_id", campaign.campaign_id) != campaign.campaign_id:
            raise ValueError(f"Journal campaign ID mismatch on row {index + 1}")
        records.append(record)
    if len({record["run_id"] for record in records}) != len(records):
        raise ValueError("Calibration journal contains duplicate run IDs")
    journal_bytes = b"".join(
        (dumps_strict_json(record, sort_keys=True, compact=True, ensure_ascii=True) + "\n").encode("utf-8")
        for record in records
    )
    _atomic_write(journal, journal_bytes)
    campaign.records = records
    campaign.analysis_summary = summarize_calibration(records)
    _atomic_write(directory / f"{campaign.campaign_id}.json", _json_bytes(asdict(campaign)))
    _atomic_write(directory / f"{campaign.campaign_id}.csv", _csv_bytes(records))
    return len(records)


def _json_bytes(value: Any) -> bytes:
    return (dumps_strict_json(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")


def _atomic_write(target: Path, data: bytes) -> None:
    atomic_write_bytes(target, data, overwrite_confirmed=True, os_module=os)


def _csv_bytes(records: list[dict[str, Any]]) -> bytes:
    fields: list[str] = []
    for record in records:
        for key in record:
            if key not in fields:
                fields.append(key)
    if not fields:
        return b""

    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for record in records:
        writer.writerow(
            {
                key: dumps_strict_json(value, sort_keys=True, compact=True, ensure_ascii=True)
                if isinstance(value, (dict, list, tuple))
                else value
                for key, value in record.items()
            }
        )
    return output.getvalue().encode("utf-8-sig")


def _is_basic_timing_candidate(record: dict[str, Any], outcome: str) -> bool:
    if outcome not in ("success", "warning"):
        return False
    if record.get("cleanup_failed") or record.get("stop_failed") or record.get("failed_stages"):
        return False
    if record.get("simulated") is True:
        return False
    return _is_finite_number(record.get("gui_start_to_completion_seconds")) and _is_finite_number(
        record.get("nominal_sweep_seconds")
    )


def _filter_timing_valid_record(
    record: dict[str, Any],
    outcome: str,
    sample_count_mismatches: list[dict[str, Any]],
) -> float | None:
    if not _is_basic_timing_candidate(record, outcome):
        return None
    predicted_count = record.get("predicted_sample_count")
    returned_count = record.get("returned_sample_count")
    simulation_only = record.get("simulation_only") is True
    if isinstance(predicted_count, bool):
        return None
    valid_returned_count = None if isinstance(returned_count, bool) else returned_count
    # The standalone, hardware-inaccessible simulation may omit returned
    # sample counts on legacy synthetic fixtures; require matching counts
    # whenever returned_sample_count is present and always for physical runs.
    if predicted_count is not None and (
        (not simulation_only and valid_returned_count != predicted_count)
        or (simulation_only and returned_count is not None and valid_returned_count != predicted_count)
    ):
        mismatch = {
            "run_id": record.get("run_id"),
            "case_id": record.get("case_id"),
            "predicted_sample_count": predicted_count,
            "returned_sample_count": returned_count,
        }
        sample_count_mismatches.append(mismatch)
        logger.warning(
            "Excluding calibration run %s (case %s) due to sample-count mismatch: predicted=%s, returned=%s",
            mismatch["run_id"],
            mismatch["case_id"],
            predicted_count,
            returned_count,
        )
        return None
    # Only include observed nonfatal warnings with complete sample counts.
    # Warning 101 (slow scan) affects hardware validation but still provides
    # a measured completion time; warning 117 is the known low-input-power case.
    if outcome == "warning" and (
        record.get("raw_result_code") not in (101, 117) or predicted_count is None or valid_returned_count is None
    ):
        return None
    return float(record["gui_start_to_completion_seconds"]) - float(record["nominal_sweep_seconds"])


def _summarize_by_speed(groups: dict[str, list[float]]) -> dict[str, dict[str, Any]]:
    return {
        speed: {
            "count": len(errors),
            "median_error_seconds": median(errors),
            "min_error_seconds": min(errors),
            "max_error_seconds": max(errors),
            "run_to_run_sd_seconds": stdev(errors) if len(errors) >= 2 else None,
        }
        for speed, errors in groups.items()
    }


def _collect_case_stage_values(case_records: list[dict[str, Any]]) -> dict[str, list[float]]:
    stage_values: dict[str, list[float]] = {}
    for record in case_records:
        stages = record.get("stage_seconds")
        if not isinstance(stages, dict):
            continue
        for stage, value in stages.items():
            if _is_finite_number(value):
                stage_values.setdefault(str(stage), []).append(float(value))
    return stage_values


def _summarize_by_case(case_groups: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    by_case: dict[str, dict[str, Any]] = {}
    for case_id, case_records in case_groups.items():
        errors = [
            float(record["gui_start_to_completion_seconds"]) - float(record["nominal_sweep_seconds"])
            for record in case_records
        ]
        stage_values = _collect_case_stage_values(case_records)
        by_case[case_id] = {
            "count": len(case_records),
            "median_error_seconds": median(errors),
            "min_error_seconds": min(errors),
            "max_error_seconds": max(errors),
            "median_stage_seconds": {stage: median(values) for stage, values in sorted(stage_values.items())},
        }
    return by_case


def summarize_calibration(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare predictions by speed and case, including observed stage contributions."""
    groups: dict[str, list[float]] = {}
    case_groups: dict[str, list[dict[str, Any]]] = {}
    outcome_counts: dict[str, int] = {}
    sample_count_mismatches: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for record in records:
        outcome = str(record.get("outcome", "unknown"))
        outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1
        error = _filter_timing_valid_record(record, outcome, sample_count_mismatches)
        if error is None:
            continue
        key = str(record.get("speed_block_nm_s", "unknown"))
        groups.setdefault(key, []).append(error)
        case_groups.setdefault(str(record.get("case_id", "unknown")), []).append(record)
        rows.append({"run_id": record.get("run_id"), "error_seconds": error})
    included_successes = sum(record.get("outcome") == "success" for case in case_groups.values() for record in case)
    return {
        "total_measurements": len(records),
        "successful_measurements": included_successes,
        "timing_valid_measurements": len(rows),
        "timing_valid_warnings": len(rows) - included_successes,
        "outcome_counts": outcome_counts,
        "sample_count_mismatch_count": len(sample_count_mismatches),
        "sample_count_mismatches": sample_count_mismatches,
        "by_speed_nm_s": _summarize_by_speed(groups),
        "by_case": _summarize_by_case(case_groups),
        "runs": rows,
    }

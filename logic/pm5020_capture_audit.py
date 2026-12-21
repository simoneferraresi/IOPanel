"""Offline audit for one archived CT400/PM5020 synchronized burst run.

Reads ONLY archived files produced by the M4 notebook. Does not import a
vendor driver, launch Qt, connect, arm, scan, or control optical emission.
A candidate index mapping is not a physical synchronization calibration.
"""

from __future__ import annotations

import csv
import math
import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from logic.io.atomic_io import is_valid_sha256_hex, read_bounded_bytes, verify_file_sha256
from logic.io.encoding import loads_strict_json
from logic.io.schemas import DEFAULT_AUDIT_LIMITS, FILE_BUFFER_BYTES, AuditLimits
from logic.trigger_sync_alignment import (
    DEFAULT_TICK_STEP_RELATIVE_TOLERANCE,
    TriggerSyncError,
    align_ct400_burst_columns,
    parse_ct400_sync_text,
    validate_tick_step_tolerance,
)

_RAW_HEADER = (
    "pm5020_buffer_index_0_based",
    "timestamp_raw_uint32_ticks",
    "ch1_power_W",
    "ch2_power_W",
)
_RAW_HEADER_BYTES = ",".join(_RAW_HEADER).encode("ascii")

# Strict atomic ASCII row patterns eliminate regex backtracking (O(1) stack) and
# bound per-line length (<= 88 B for CSV, <= 59 B for sync) so max_line_bytes holds.
_CSV_FAST_MIN_LINE_LIMIT = 96
_SYNC_FAST_MIN_LINE_LIMIT = 64
_CSV_ROWS_RE = re.compile(rb"^(?>[0-9]{1,9},[0-9]{1,10},[0-9.eE+-]{1,32},[0-9.eE+-]{1,32}\r?\n)++$")
_SYNC_ROWS_RE = re.compile(rb"^(?>[0-9]{1,9}[ \t]{1,16}[0-9.eE+-]{1,32}\r?\n)++$")
_UINT32_MAX_FLOAT = float(0xFFFFFFFF)


class CaptureAuditError(ValueError):
    """A burst archive is missing, incomplete, or internally inconsistent."""


@dataclass(frozen=True, slots=True)
class IndexBaseCandidate:
    index_base: int
    structurally_valid: bool
    reason: str
    sample_count: int | None = None
    unmatched_prefix_samples: int | None = None
    unmatched_suffix_samples: int | None = None
    min_tick_step: int | None = None
    max_tick_step: int | None = None
    median_tick_step: float | None = None
    max_tick_step_relative_deviation: float | None = None
    timing_qualified: bool = False


@dataclass(frozen=True, slots=True)
class BurstRunAudit:
    run_id: str
    pm5020_samples: int
    ct400_pulses: int
    ct400_first_pulse_index: int
    ct400_last_pulse_index: int
    wavelength_start_nm: float
    wavelength_end_nm: float
    candidates: tuple[IndexBaseCandidate, IndexBaseCandidate]
    shg_provenance: dict[str, object] | None = None
    timing_qualified: bool = False

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _extract_shg_provenance(metadata: dict[str, object]) -> dict[str, object] | None:
    """Collect optional SHG/CT400/PM5020 provenance blocks without failing legacy v1 fixtures."""
    keys = ("ct400_settings", "pm5020_burst_config", "pm5020_channel_calibration", "trigger_sync_provenance")
    extracted = {key: metadata[key] for key in keys if isinstance(metadata.get(key), dict)}
    return extracted or None


def _load_metadata(directory: Path, limits: AuditLimits) -> tuple[dict[str, object], str]:
    metadata_path = directory / "acquisition_metadata.json"
    try:
        raw = read_bounded_bytes(
            metadata_path,
            max_bytes=limits.max_metadata_bytes,
            label="acquisition_metadata.json",
        )
        metadata = loads_strict_json(raw)
    except (OSError, ValueError) as exc:
        raise CaptureAuditError(f"Cannot read acquisition_metadata.json: {exc}") from exc
    if not isinstance(metadata, dict) or metadata.get("schema_version") != 1:
        raise CaptureAuditError("Unsupported or missing M4 acquisition metadata schema")
    run_id = metadata.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise CaptureAuditError("Missing acquisition run_id")
    return metadata, run_id


def _verified_path(
    directory: Path,
    name: str,
    metadata: dict[str, object],
    *,
    max_bytes: int,
) -> Path:
    files = metadata.get("files")
    if not isinstance(files, dict) or not isinstance(files.get(name), dict):
        raise CaptureAuditError(f"Metadata lacks file integrity record: {name}")
    record = files[name]
    expected_file = "pm5020_raw_burst.csv" if name == "pm5020_raw_burst" else "sync_wavelength.txt"
    if record.get("file") != expected_file:
        raise CaptureAuditError(f"Unexpected archived filename for {name}")
    expected_sha = record.get("sha256")
    if not is_valid_sha256_hex(expected_sha):
        raise CaptureAuditError(f"Invalid metadata SHA-256 for {name}")
    assert isinstance(expected_sha, str)
    path = directory / expected_file
    if not path.is_file():
        raise CaptureAuditError(f"Missing archived file: {expected_file}")
    try:
        verify_file_sha256(path, expected_sha, max_bytes=max_bytes, label=expected_file)
    except (OSError, ValueError) as exc:
        raise CaptureAuditError(str(exc)) from exc
    return path


def _iter_bounded_text_lines(path: Path, *, max_line_bytes: int, label: str) -> Iterator[str]:
    with path.open("rb", buffering=FILE_BUFFER_BYTES) as raw:
        line_no = 0
        while True:
            raw_line = raw.readline(max_line_bytes + 1)
            if not raw_line:
                break
            line_no += 1
            if len(raw_line) > max_line_bytes:
                raise CaptureAuditError(f"{label} line {line_no} exceeds maximum length of {max_line_bytes} bytes")
            if line_no == 1 and raw_line.startswith(b"\xef\xbb\xbf"):
                raw_line = raw_line[3:]
            yield raw_line.decode("utf-8")


def _parse_pm5020_fast_chunk(block: bytes, row_offset: int, limits: AuditLimits) -> np.ndarray | None:
    if not _CSV_ROWS_RE.match(block):
        return None
    nrows = block.count(b"\n")
    if row_offset + nrows > limits.max_rows:
        raise CaptureAuditError(f"PM5020 raw CSV exceeds maximum allowed row count ({limits.max_rows})")
    try:
        flat = np.fromstring((block.replace(b"\n", b",") + b"0").decode("ascii"), dtype=np.float64, sep=",")
    except ValueError:
        return None
    if flat.size != 4 * nrows + 1:
        return None
    cols = flat[:-1].reshape(nrows, 4)
    expected_idx = np.arange(row_offset, row_offset + nrows, dtype=np.float64)
    if not bool(np.array_equal(cols[:, 0], expected_idx)):
        return None
    ticks_col = cols[:, 1]
    if bool(np.any((ticks_col < 0.0) | (ticks_col > _UINT32_MAX_FLOAT))):
        return None
    if not bool(np.all(np.isfinite(cols[:, 2:4]))):
        return None
    return ticks_col.astype(np.uint32)


def _read_bounded_chunk(handle, *, total_bytes: int, max_bytes: int, label: str) -> tuple[bytes, int]:
    chunk = handle.read(FILE_BUFFER_BYTES)
    new_total = total_bytes + len(chunk)
    if new_total > max_bytes:
        raise CaptureAuditError(f"{label} size exceeds maximum allowed {max_bytes} bytes")
    return chunk, new_total


def _iter_binary_line_blocks(
    path: Path,
    *,
    max_bytes: int,
    max_line_bytes: int,
    label: str,
    header_bytes: bytes | None = None,
) -> Iterator[bytes | None]:
    """Yield newline-aligned ~256 KiB binary blocks; yield None if header fails fast match."""
    with path.open("rb", buffering=FILE_BUFFER_BYTES) as handle:
        first, total_bytes = _read_bounded_chunk(handle, total_bytes=0, max_bytes=max_bytes, label=label)
        if header_bytes is not None:
            remainder = _read_pm5020_fast_header(first, max_line_bytes=max_line_bytes, header_bytes=header_bytes)
            if remainder is None:
                yield None
                return
            line_no_offset = 2
        else:
            remainder = first[3:] if first.startswith(b"\xef\xbb\xbf") else first
            line_no_offset = 1
        eof = not first
        yielded_rows = 0
        while True:
            if not eof and len(remainder) < FILE_BUFFER_BYTES:
                more, total_bytes = _read_bounded_chunk(
                    handle, total_bytes=total_bytes, max_bytes=max_bytes, label=label
                )
                eof = not more
                remainder += more
            if not remainder:
                break
            block, remainder = _split_next_csv_block(
                remainder,
                eof=eof,
                line_number=yielded_rows + line_no_offset,
                max_line_bytes=max_line_bytes,
                label=label,
            )
            if block:
                yielded_rows += block.count(b"\n")
                yield block


def _read_pm5020_fast_header(data: bytes, *, max_line_bytes: int, header_bytes: bytes) -> bytes | None:
    nl = data.find(b"\n")
    if nl == -1:
        return None
    header_line = data[:nl]
    if len(header_line) + 1 > max_line_bytes:
        raise CaptureAuditError(f"PM5020 raw CSV line 1 exceeds maximum length of {max_line_bytes} bytes")
    if header_line.startswith(b"\xef\xbb\xbf"):
        header_line = header_line[3:]
    if header_line.endswith(b"\r"):
        header_line = header_line[:-1]
    if header_line != header_bytes:
        return None
    return data[nl + 1 :]


def _split_next_csv_block(
    remainder: bytes,
    *,
    eof: bool,
    line_number: int,
    max_line_bytes: int,
    label: str,
) -> tuple[bytes, bytes]:
    last_nl = remainder.rfind(b"\n")
    if last_nl != -1:
        return remainder[: last_nl + 1], remainder[last_nl + 1 :]
    if eof:
        return remainder + b"\n", b""
    if len(remainder) > max_line_bytes:
        raise CaptureAuditError(f"{label} line {line_number} exceeds maximum length of {max_line_bytes} bytes")
    return b"", remainder


def _try_read_pm5020_ticks_fast(path: Path, limits: AuditLimits) -> np.ndarray | None:
    if limits.max_line_bytes < _CSV_FAST_MIN_LINE_LIMIT:
        return None
    tick_chunks: list[np.ndarray] = []
    row_offset = 0
    for block in _iter_binary_line_blocks(
        path,
        max_bytes=limits.max_raw_csv_bytes,
        max_line_bytes=limits.max_line_bytes,
        label="PM5020 raw CSV",
        header_bytes=_RAW_HEADER_BYTES,
    ):
        if block is None:
            return None
        parsed = _parse_pm5020_fast_chunk(block, row_offset, limits)
        if parsed is None:
            return None
        tick_chunks.append(parsed)
        row_offset += int(parsed.size)
    if not tick_chunks:
        return None
    return tick_chunks[0] if len(tick_chunks) == 1 else np.concatenate(tick_chunks)


def _parse_strict_pm5020_row(row: list[str], row_number: int) -> int:
    if len(row) != 4:
        raise CaptureAuditError(f"Invalid PM5020 CSV row {row_number}: expected four columns")
    index_text, tick_text, p1_text, p2_text = row
    if not index_text.isdecimal() or int(index_text) != row_number - 2:
        raise CaptureAuditError(f"Nonconsecutive or invalid PM5020 buffer index at row {row_number}")
    if not tick_text.isdecimal():
        raise CaptureAuditError(f"Invalid native uint32 timestamp at row {row_number}")
    tick_val = int(tick_text)
    if tick_val < 0 or tick_val > 0xFFFFFFFF:
        raise ValueError("timestamps must fit unsigned 32-bit values")
    if not (math.isfinite(float(p1_text)) and math.isfinite(float(p2_text))):
        raise ValueError("burst powers must be finite values in watts")
    return tick_val


def _read_pm5020_ticks_strict_fallback(path: Path, limits: AuditLimits) -> np.ndarray:
    ticks: list[int] = []
    try:
        reader = csv.reader(
            _iter_bounded_text_lines(path, max_line_bytes=limits.max_line_bytes, label="PM5020 raw CSV")
        )
        header = next(reader, None)
        if header is None or tuple(header) != _RAW_HEADER:
            raise CaptureAuditError("Unexpected raw PM5020 CSV header")
        for row_number, row in enumerate(reader, start=2):
            if len(ticks) >= limits.max_rows:
                raise CaptureAuditError(f"PM5020 raw CSV exceeds maximum allowed row count ({limits.max_rows})")
            ticks.append(_parse_strict_pm5020_row(row, row_number))
        if not ticks:
            raise ValueError("burst data must contain at least one sample")
        return np.asarray(ticks, dtype=np.uint32)
    except (ValueError, OverflowError) as exc:
        if isinstance(exc, CaptureAuditError):
            raise
        raise CaptureAuditError(f"Malformed PM5020 raw CSV: {exc}") from exc


def _read_pm5020_ticks(path: Path, limits: AuditLimits) -> np.ndarray:
    fast = _try_read_pm5020_ticks_fast(path, limits)
    if fast is not None:
        return fast
    return _read_pm5020_ticks_strict_fallback(path, limits)


def _parse_ct400_sync_fast_chunk(
    block: bytes,
    row_offset: int,
    limits: AuditLimits,
) -> tuple[np.ndarray, np.ndarray] | None:
    if not _SYNC_ROWS_RE.match(block):
        return None
    nrows = block.count(b"\n")
    if row_offset + nrows > limits.max_rows:
        raise CaptureAuditError(f"CT400 sync archive exceeds maximum allowed row count ({limits.max_rows})")
    try:
        flat = np.fromstring((block + b" 0").decode("ascii"), dtype=np.float64, sep=" ")
    except ValueError:
        return None
    if flat.size != 2 * nrows + 1:
        return None
    cols = flat[:-1].reshape(nrows, 2)
    return cols[:, 0].astype(np.int64), np.ascontiguousarray(cols[:, 1], dtype=np.float64)


def _validate_sync_columns(pulse_indices: np.ndarray, wavelengths: np.ndarray) -> bool:
    if pulse_indices.size < 2 or bool(np.any(pulse_indices < 0)) or bool(np.any(np.diff(pulse_indices) <= 0)):
        return False
    if not bool(np.all(np.isfinite(wavelengths))) or bool(np.any(wavelengths <= 0.0)):
        return False
    wl_diffs = np.diff(wavelengths)
    return bool(np.all(wl_diffs > 0.0)) or bool(np.all(wl_diffs < 0.0))


def _try_read_ct400_sync_fast(path: Path, limits: AuditLimits) -> tuple[np.ndarray, np.ndarray] | None:
    if limits.max_line_bytes < _SYNC_FAST_MIN_LINE_LIMIT:
        return None
    idx_chunks: list[np.ndarray] = []
    wl_chunks: list[np.ndarray] = []
    row_offset = 0
    for block in _iter_binary_line_blocks(
        path,
        max_bytes=limits.max_sync_bytes,
        max_line_bytes=limits.max_line_bytes,
        label="CT400 sync archive",
    ):
        if block is None:
            return None
        parsed = _parse_ct400_sync_fast_chunk(block, row_offset, limits)
        if parsed is None:
            return None
        idx_chunks.append(parsed[0])
        wl_chunks.append(parsed[1])
        row_offset += int(parsed[0].size)
    if not idx_chunks:
        return None
    pulse_indices = idx_chunks[0] if len(idx_chunks) == 1 else np.concatenate(idx_chunks)
    wavelengths = wl_chunks[0] if len(wl_chunks) == 1 else np.concatenate(wl_chunks)
    if not _validate_sync_columns(pulse_indices, wavelengths):
        return None
    return pulse_indices, wavelengths


def _read_ct400_sync_columns(path: Path, limits: AuditLimits) -> tuple[np.ndarray, np.ndarray]:
    try:
        fast = _try_read_ct400_sync_fast(path, limits)
        if fast is not None:
            return fast
        lines: list[str] = []
        data_rows = 0
        for line in _iter_bounded_text_lines(path, max_line_bytes=limits.max_line_bytes, label="CT400 sync archive"):
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                data_rows += 1
                if data_rows > limits.max_rows:
                    raise CaptureAuditError(f"CT400 sync archive exceeds maximum allowed row count ({limits.max_rows})")
            lines.append(line)
        pulses = parse_ct400_sync_text("".join(lines))
    except CaptureAuditError:
        raise
    except (OSError, UnicodeError, ValueError, TriggerSyncError) as exc:
        raise CaptureAuditError(f"Invalid CT400 sync archive: {exc}") from exc
    pulse_indices = np.fromiter((row.pulse_index for row in pulses), dtype=np.int64, count=len(pulses))
    wavelengths = np.fromiter((row.wavelength_nm for row in pulses), dtype=np.float64, count=len(pulses))
    return pulse_indices, wavelengths


def _evaluate_candidate(
    pulse_indices: np.ndarray,
    pulse_wavelengths_nm: np.ndarray,
    raw_ticks: np.ndarray,
    *,
    index_base: int,
    tolerance: float | None,
) -> IndexBaseCandidate:
    base_literal = 0 if index_base == 0 else 1
    try:
        summary = align_ct400_burst_columns(
            pulse_indices,
            pulse_wavelengths_nm,
            raw_ticks,
            index_base=base_literal,
            max_tick_step_relative_deviation=tolerance,
        )
    except TriggerSyncError as exc:
        return IndexBaseCandidate(index_base, False, str(exc))
    return IndexBaseCandidate(
        index_base,
        True,
        "Provisional index correspondence only; no hardware timing certification",
        sample_count=summary.sample_count,
        unmatched_prefix_samples=summary.unmatched_prefix_samples,
        unmatched_suffix_samples=summary.unmatched_suffix_samples,
        min_tick_step=summary.min_tick_step,
        max_tick_step=summary.max_tick_step,
        median_tick_step=summary.median_tick_step,
        max_tick_step_relative_deviation=summary.max_tick_step_relative_deviation,
    )


def audit_pm5020_burst_run(
    run_directory: str | Path,
    *,
    max_tick_step_relative_deviation: float | None = DEFAULT_TICK_STEP_RELATIVE_TOLERANCE,
    limits: AuditLimits = DEFAULT_AUDIT_LIMITS,
) -> BurstRunAudit:
    """Audit raw archive and report both mapping hypotheses, without choosing one."""
    try:
        validated_tolerance = validate_tick_step_tolerance(max_tick_step_relative_deviation)
    except TriggerSyncError as exc:
        raise CaptureAuditError(str(exc)) from exc
    directory = Path(run_directory)
    if not directory.is_dir():
        raise CaptureAuditError(f"Run directory does not exist: {directory}")

    metadata, run_id = _load_metadata(directory, limits)
    # Verify SHA-256 digests BEFORE parsing file bodies so tampered files always fail
    # with SHA-256 mismatch and oversized files are rejected prior to allocation.
    raw_csv_path = _verified_path(directory, "pm5020_raw_burst", metadata, max_bytes=limits.max_raw_csv_bytes)
    sync_path = _verified_path(directory, "ct400_sync", metadata, max_bytes=limits.max_sync_bytes)

    raw_ticks = _read_pm5020_ticks(raw_csv_path, limits)
    pulse_indices, pulse_wavelengths_nm = _read_ct400_sync_columns(sync_path, limits)

    sample_count = int(raw_ticks.size)
    reported_count = metadata.get("pm5020_reported_burst_samples")
    if type(reported_count) is not int or reported_count != sample_count:
        raise CaptureAuditError(
            f"Metadata PM5020 reported sample count {reported_count!r} does not match "
            f"archived sample count {sample_count}"
        )

    cand0 = _evaluate_candidate(
        pulse_indices, pulse_wavelengths_nm, raw_ticks, index_base=0, tolerance=validated_tolerance
    )
    cand1 = _evaluate_candidate(
        pulse_indices, pulse_wavelengths_nm, raw_ticks, index_base=1, tolerance=validated_tolerance
    )
    return BurstRunAudit(
        run_id=run_id,
        pm5020_samples=sample_count,
        ct400_pulses=int(pulse_indices.size),
        ct400_first_pulse_index=int(pulse_indices[0]),
        ct400_last_pulse_index=int(pulse_indices[-1]),
        wavelength_start_nm=float(pulse_wavelengths_nm[0]),
        wavelength_end_nm=float(pulse_wavelengths_nm[-1]),
        candidates=(cand0, cand1),
        shg_provenance=_extract_shg_provenance(metadata),
    )

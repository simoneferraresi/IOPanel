"""Strict, hardware-independent reader for IOPanel schema-v2 scan exports."""

from __future__ import annotations

import csv
import json
import math
import struct
import sys
import warnings
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, TextIO

import numpy as np

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput

MAX_SCAN_FILE_BYTES = 64 * 1024 * 1024
MAX_MAT_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_MAT_VARIABLES = 4096
MAX_CSV_HEADER_LINES = 1024
MAX_CSV_HEADER_LINE_CHARS = 128 * 1024
MAX_CSV_HEADER_TOTAL_CHARS = 256 * 1024
MAX_CSV_DATA_LINE_CHARS = 4096
MAX_CSV_DATA_ROWS = 2_000_000
MAX_CSV_BLANK_LINES = 10_000
_MAT_MIN_HEADER_BYTES = 20
_MAT_V5_HEADER_BYTES = 128
_MAT_V5_HEADER_PREFIX_BYTES = 4096
_MAT_MI_MATRIX = 14
_MAT_MI_COMPRESSED = 15
_MAT_STREAM_CHUNK_BYTES = 64 * 1024
_MAT_V5_ALLOWED_MCLASS_ITEMSIZE: dict[int, int] = {
    4: 4,  # mxCHAR_CLASS (NumPy U1 = 4 bytes/char)
    6: 8,  # mxDOUBLE_CLASS
    7: 4,  # mxSINGLE_CLASS
    8: 1,  # mxINT8_CLASS
    9: 1,  # mxUINT8_CLASS (also covers MATLAB logicals with is_logical flag)
    10: 2,  # mxINT16_CLASS
    11: 2,  # mxUINT16_CLASS
    12: 4,  # mxINT32_CLASS
    13: 4,  # mxUINT32_CLASS
    14: 8,  # mxINT64_CLASS
    15: 8,  # mxUINT64_CLASS
}
_MAT_V5_MCLASS_NAMES: dict[int, str] = {
    1: "cell",
    2: "struct",
    3: "object",
    5: "sparse",
    16: "function",
    17: "opaque",
}
_MAT_V5_VALID_DATA_MDTYPES = frozenset({1, 2, 3, 4, 5, 6, 7, 9, 12, 13, 16, 17, 18})
_MAT_V5_VALID_CHAR_MDTYPES = frozenset({1, 2, 4, 16, 17, 18})
_MAT_V4_P_ITEMSIZE: dict[int, int] = {
    0: 8,  # miDOUBLE
    1: 4,  # miSINGLE
    2: 4,  # miINT32
    3: 2,  # miINT16
    4: 2,  # miUINT16
    5: 1,  # miUINT8
}
_MAT_OPTIONAL_FIELDS = frozenset(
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
_MAT_CLASS_ITEMSIZE: dict[str, int] = {
    "double": 8,
    "single": 4,
    "int8": 1,
    "uint8": 1,
    "logical": 1,
    "int16": 2,
    "uint16": 2,
    "char": 4,
    "int32": 4,
    "uint32": 4,
    "int64": 8,
    "uint64": 8,
}
_CSV_COLUMNS = (
    "WL_[nm]",
    "Transfer_function_Det_1_[dB]",
    "Transfer_function_Det_2_[dB]",
    "Transfer_function_Det_3_[dB]",
    "Transfer_function_Det_4_[dB]",
)
_CSV_COLUMNS_WITH_OUTPUT_POWER = (*_CSV_COLUMNS, "Laser_output_power_[dBm]")
_MAT_TRACE_KEYS = tuple(f"transfer_function_det_{i}_dB" for i in range(1, 5))
_MAT_FLOAT64_TRACE_FIELDS = frozenset({"wl_nm", *_MAT_TRACE_KEYS, "laser_output_power_dBm"})


class ScanImportError(ValueError):
    """Invalid or unsupported IOPanel scan export with a user-readable reason."""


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
        wavelengths = _freeze_float_array(self.wavelengths_nm)
        values = _freeze_float_array(self.detector_data)
        if wavelengths.ndim != 1 or values.shape != (len(self.detectors), len(wavelengths)):
            raise ValueError("Imported scan arrays have inconsistent dimensions")
        power_trace = self.laser_output_power_dbm
        if power_trace is not None:
            power_trace = _freeze_float_array(power_trace)
            if power_trace.ndim != 1 or power_trace.shape != wavelengths.shape:
                raise ValueError("Imported output power must have one sample per wavelength")
        object.__setattr__(self, "wavelengths_nm", wavelengths)
        object.__setattr__(self, "detector_data", values)
        object.__setattr__(self, "laser_output_power_dbm", power_trace)


def _freeze_float_array(raw: Any) -> np.ndarray:
    """Return a read-only float64 array without copying already-immutable float64 inputs."""
    if isinstance(raw, np.ndarray) and raw.dtype == np.float64 and not raw.flags.writeable:
        return raw
    copied = np.array(raw, dtype=float, copy=True)
    copied.setflags(write=False)
    return copied


def load_scan(path: Path | str) -> ImportedScan:
    """Load an IOPanel schema-v2 CSV or MAT export without touching hardware."""
    source = Path(path)
    extension = source.suffix.lower()
    if extension not in {".csv", ".mat"}:
        raise ScanImportError(f"Unsupported scan file type '{source.suffix or '(none)'}'. Choose a .csv or .mat file.")
    try:
        size = source.stat().st_size
        if size == 0:
            raise ScanImportError("The selected scan file is empty.")
        if size > MAX_SCAN_FILE_BYTES:
            limit_label = (
                f"{MAX_SCAN_FILE_BYTES // (1024 * 1024)} MiB"
                if MAX_SCAN_FILE_BYTES % (1024 * 1024) == 0
                else f"{MAX_SCAN_FILE_BYTES} bytes"
            )
            raise ScanImportError(f"The selected scan file exceeds the {limit_label} import limit.")
        if extension == ".csv":
            parsed = _load_csv(source)
        else:
            parsed = _load_mat(source)
    except ScanImportError:
        raise
    except Exception as error:  # Normalize SciPy's format-specific parse failures for the GUI.
        raise ScanImportError(f"Could not read '{source.name}': {error}") from error
    return ImportedScan(source_path=source.resolve(), source_format=extension[1:].upper(), **parsed)


def _validate_ids(ids: list[int], count: int, mask: list[int]) -> tuple[Detector, ...]:
    if count != len(ids) or count < 1 or count > 4:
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


def _metadata(meta: dict[str, str], *, comment_is_json: bool = True) -> dict[str, Any]:
    required = {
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
    missing = sorted(required - meta.keys())
    if missing:
        raise ScanImportError("Missing required metadata: " + ", ".join(missing))
    if _integer(meta["SchemaVersion"], "SchemaVersion") != 2:
        raise ScanImportError(
            f"Unsupported scan schema version '{meta['SchemaVersion']}'. Only version 2 is supported."
        )
    try:
        timestamp = datetime.fromisoformat(meta["CompletedAtUTC"])
    except ValueError as error:
        raise ScanImportError("CompletedAtUTC is not a valid ISO-8601 timestamp.") from error
    if timestamp.utcoffset() is None:
        raise ScanImportError("CompletedAtUTC must include a timezone.")
    resolution = _integer(meta["Resolution(pm)"], "Resolution(pm)")
    speed = _number(meta["Speed(nm/s)"], "Speed(nm/s)")
    power_parts = meta["LaserPower"].strip().rsplit(maxsplit=1)
    if len(power_parts) != 2 or power_parts[1] not in {"mW", "dBm"}:
        raise ScanImportError("LaserPower must include a numeric value and mW or dBm unit.")
    power = _number(power_parts[0], "LaserPower")
    try:
        laser_input = LaserInput[meta["Input"]]
    except KeyError as error:
        raise ScanImportError(f"Invalid laser input '{meta['Input']}'.") from error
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
    mask = [_integer(part.strip(), "OpticalDetectorMask") for part in raw_mask_parts]
    detectors = _validate_ids(ids, _integer(meta["ActiveDetectorCount"], "ActiveDetectorCount"), mask)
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
    if comment_is_json:
        raw_comment = meta["Comment"].strip()
        if not (raw_comment.startswith('"') and raw_comment.endswith('"')):
            raise ScanImportError("Comment metadata must encode a string.")
        try:
            comment_value = json.loads(raw_comment)
        except json.JSONDecodeError as error:
            raise ScanImportError("Comment metadata is not a valid JSON string.") from error
        if not isinstance(comment_value, str):
            raise ScanImportError("Comment metadata must encode a string.")
    else:
        comment_value = meta["Comment"]
    pout = _optional_finite_number(meta["Pout(dBm)"], "Pout(dBm)") if "Pout(dBm)" in meta else None
    detector_unit = meta.get("DetectorUnit", "dB").strip() or "dB"
    detector_unit_status = meta.get("DetectorUnitStatus", "provisional_unverified_pending_Q1E").strip() or (
        "provisional_unverified_pending_Q1E"
    )
    if resolution <= 0 or speed <= 0:
        raise ScanImportError("Resolution and speed must be positive.")
    return {
        "schema_version": 2,
        "completed_at_utc": timestamp,
        "resolution_pm": resolution,
        "speed_nm_s": speed,
        "laser_power": power,
        "laser_power_unit": power_parts[1],
        "laser_input": laser_input,
        "detectors": detectors,
        "comment": comment_value,
        "backend": backend,
        "simulated": simulated_text == "true",
        "result_kind": result_kind,
        "raw_result_code": _integer(meta["RawResultCode"], "RawResultCode"),
        "final_pout": pout,
        "detector_unit": detector_unit,
        "detector_unit_status": detector_unit_status,
    }


def _load_csv(path: Path) -> dict[str, Any]:
    meta: dict[str, str] = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        # readline() rather than iteration keeps tell()/seek() available so an
        # unusual CSV data section can fall back to the original strict parser.
        header_line_count = 0
        header_total_chars = 0
        while True:
            line = stream.readline(MAX_CSV_HEADER_LINE_CHARS + 2)
            if not line:
                raise ScanImportError("Missing required wavelength data column header.")
            header_line_count += 1
            if header_line_count > MAX_CSV_HEADER_LINES:
                raise ScanImportError(f"CSV header exceeds the {MAX_CSV_HEADER_LINES} line limit.")
            stripped_line = line.rstrip("\r\n")
            if len(stripped_line) > MAX_CSV_HEADER_LINE_CHARS or (
                len(line) == MAX_CSV_HEADER_LINE_CHARS + 2 and not line.endswith(("\n", "\r"))
            ):
                raise ScanImportError(f"CSV header line exceeds the {MAX_CSV_HEADER_LINE_CHARS} character limit.")
            header_total_chars += len(stripped_line)
            if header_total_chars > MAX_CSV_HEADER_TOTAL_CHARS:
                raise ScanImportError(f"CSV header exceeds the {MAX_CSV_HEADER_TOTAL_CHARS} character limit.")
            if not stripped_line.startswith("#"):
                if stripped_line.strip():
                    raise ScanImportError("CSV data begins before the required metadata and column header.")
                continue
            content = stripped_line[1:].strip()
            if content.startswith("WL_[nm]"):
                if len(content) > MAX_CSV_DATA_LINE_CHARS:
                    raise ScanImportError("CSV column header does not match the IOPanel schema-v2 columns.")
                columns = tuple(value.strip() for value in content.split(",", len(_CSV_COLUMNS_WITH_OUTPUT_POWER)))
                if columns not in (_CSV_COLUMNS, _CSV_COLUMNS_WITH_OUTPUT_POWER):
                    raise ScanImportError("CSV column header does not match the IOPanel schema-v2 columns.")
                break
            if ":" in content:
                key, value = content.split(":", 1)
                key = key.strip()
                if key in meta:
                    raise ScanImportError(f"Duplicate metadata field '{key}'.")
                meta[key] = value.strip()

        metadata = _metadata(meta)
        data = _read_csv_numeric_data(stream, column_count=len(columns))
    wavelengths = data[:, 0]
    if wavelengths.ndim != 1 or wavelengths.size == 0:
        del wavelengths
        del data
        raise ScanImportError("Wavelength samples must be a non-empty vector.")
    if not np.all(np.isfinite(wavelengths)) or np.any(wavelengths <= 0):
        del wavelengths
        del data
        raise ScanImportError("Wavelength samples must be finite and positive.")
    frozen_wavelengths = np.ascontiguousarray(wavelengths, dtype=float)
    del wavelengths
    frozen_wavelengths.setflags(write=False)

    # Extract only active detector columns and release `data` immediately so it is
    # not held alive alongside the returned immutable trace arrays.
    active_detectors: tuple[Detector, ...] = metadata["detectors"]
    frozen_detectors = np.empty((len(active_detectors), frozen_wavelengths.size), dtype=float)
    for slot, detector in enumerate(active_detectors):
        frozen_detectors[slot, :] = data[:, detector.value]
    frozen_detectors.setflags(write=False)

    frozen_power: np.ndarray | None = None
    if len(columns) == len(_CSV_COLUMNS_WITH_OUTPUT_POWER):
        frozen_power = np.ascontiguousarray(data[:, 5], dtype=float)
        frozen_power.setflags(write=False)
    del data
    return {
        **metadata,
        "wavelengths_nm": frozen_wavelengths,
        "detector_data": frozen_detectors,
        "laser_output_power_dbm": frozen_power,
    }


class _FallbackToCsvReader(Exception):
    """Internal signal to hand quoted CSV data rows to csv.reader."""


_SUSPICIOUS_WL_LEAD_CHARS = frozenset(("0", ".", "-", "+", "n", "N", "i", "I", " ", "\t"))
_CSV_START_FIELD = 0
_CSV_IN_FIELD = 1
_CSV_IN_QUOTED_FIELD = 2
_CSV_AFTER_QUOTE = 3


def _fast_csv_data_lines(stream: TextIO, *, column_count: int) -> Iterator[str]:
    """Yield validated unquoted CSV data lines to np.loadtxt, failing fast on floods/bombs."""
    expected_commas = column_count - 1
    max_line_chars = MAX_CSV_DATA_LINE_CHARS
    max_blank_lines = MAX_CSV_BLANK_LINES
    max_data_rows = MAX_CSV_DATA_ROWS
    blank_lines = 0
    data_rows = 0
    while True:
        line = stream.readline(max_line_chars + 2)
        if not line:
            break
        stripped = line.rstrip("\r\n")
        if len(stripped) > max_line_chars or (len(line) == max_line_chars + 2 and not line.endswith(("\n", "\r"))):
            raise ScanImportError("CSV contains a row exceeding the maximum allowed line length.")
        if not stripped or (stripped[0].isspace() and not stripped.strip()):
            blank_lines += 1
            if blank_lines > max_blank_lines:
                raise ScanImportError(f"CSV exceeds the {max_blank_lines} blank line limit.")
            continue
        if '"' in stripped:
            if data_rows >= max_data_rows:
                raise ScanImportError(f"CSV exceeds the {max_data_rows} sample import limit.")
            raise _FallbackToCsvReader
        comma_count = stripped.count(",")
        if stripped[0] == "," or (stripped[0].isspace() and stripped.lstrip().startswith(",")):
            if comma_count > column_count:
                raise ScanImportError("CSV contains a truncated row or a row with an unexpected number of columns.")
            if not any(cell.strip() for cell in stripped.split(",")):
                blank_lines += 1
                if blank_lines > max_blank_lines:
                    raise ScanImportError(f"CSV exceeds the {max_blank_lines} blank line limit.")
                continue
        if comma_count != expected_commas:
            raise ScanImportError("CSV contains a truncated row or a row with an unexpected number of columns.")
        data_rows += 1
        if data_rows > max_data_rows:
            raise ScanImportError(f"CSV exceeds the {max_data_rows} sample import limit.")
        if data_rows == 1 or stripped[0] in _SUSPICIOUS_WL_LEAD_CHARS:
            first_token = stripped.split(",", 1)[0].strip()
            try:
                wl_val = float(first_token)
            except ValueError:
                pass
            else:
                if not math.isfinite(wl_val) or wl_val <= 0.0:
                    raise ScanImportError("Wavelength samples must be finite and positive.")
        yield stripped


def _read_csv_numeric_data(stream: TextIO, *, column_count: int) -> np.ndarray:
    """Use NumPy's fast numeric parser for unquoted rows and bounded csv.reader for quoted rows."""
    numeric_start = stream.tell()
    try:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="loadtxt: input contained no data", category=UserWarning)
            data = np.loadtxt(
                _fast_csv_data_lines(stream, column_count=column_count),
                delimiter=",",
                comments=None,
                quotechar=None,
                dtype=float,
                ndmin=2,
            )
    except ScanImportError:
        raise
    except _FallbackToCsvReader:
        pass
    except ValueError as error:
        raise ScanImportError("CSV contains invalid numeric scan data.") from error
    else:
        if data.size == 0 or data.shape[0] == 0:
            del data
            raise ScanImportError("CSV contains no wavelength samples.")
        if data.ndim != 2 or data.shape[1] != column_count:
            del data
            raise ScanImportError("CSV contains a truncated row or a row with an unexpected number of columns.")
        return data

    stream.seek(numeric_start)
    max_line_chars = MAX_CSV_DATA_LINE_CHARS
    max_blank_lines = MAX_CSV_BLANK_LINES
    max_data_rows = MAX_CSV_DATA_ROWS
    blank_lines = 0
    sample_count = 0

    def bounded_quoted_lines() -> Iterator[str]:
        nonlocal blank_lines
        state = _CSV_START_FIELD
        record_commas = 0
        record_chars = 0
        while True:
            line = stream.readline(max_line_chars + 2)
            if not line:
                if state == _CSV_IN_QUOTED_FIELD:
                    raise ScanImportError("CSV contains an unterminated or oversized quoted field.")
                break
            stripped = line.rstrip("\r\n")
            if len(stripped) > max_line_chars or (len(line) == max_line_chars + 2 and not line.endswith(("\n", "\r"))):
                raise ScanImportError("CSV contains a row exceeding the maximum allowed line length.")
            if state == _CSV_START_FIELD and '"' not in stripped and "\r" not in stripped:
                if not stripped or (stripped[0].isspace() and not stripped.strip()):
                    blank_lines += 1
                    if blank_lines > max_blank_lines:
                        raise ScanImportError(f"CSV exceeds the {max_blank_lines} blank line limit.")
                    continue
                if stripped.count(",") > column_count:
                    raise ScanImportError("CSV contains a truncated row or a row with an unexpected number of columns.")
                yield line
                continue
            record_chars += len(line)
            if record_chars > max_line_chars:
                raise ScanImportError("CSV contains an unterminated or oversized quoted field.")
            for ch in stripped:
                if ch == "\r" and state != _CSV_IN_QUOTED_FIELD:
                    state = _CSV_START_FIELD
                    record_commas = 0
                    record_chars = 0
                    continue
                if state == _CSV_START_FIELD:
                    if ch == '"':
                        state = _CSV_IN_QUOTED_FIELD
                    elif ch == ",":
                        record_commas += 1
                        if record_commas > column_count:
                            raise ScanImportError(
                                "CSV contains a truncated row or a row with an unexpected number of columns."
                            )
                    else:
                        state = _CSV_IN_FIELD
                elif state == _CSV_IN_FIELD:
                    if ch == ",":
                        record_commas += 1
                        if record_commas > column_count:
                            raise ScanImportError(
                                "CSV contains a truncated row or a row with an unexpected number of columns."
                            )
                        state = _CSV_START_FIELD
                    elif ch == '"':
                        raise ScanImportError("CSV contains invalid numeric scan data.")
                elif state == _CSV_IN_QUOTED_FIELD:
                    if ch == '"':
                        state = _CSV_AFTER_QUOTE
                else:  # _CSV_AFTER_QUOTE
                    if ch == '"':
                        state = _CSV_IN_QUOTED_FIELD
                    elif ch == ",":
                        record_commas += 1
                        if record_commas > column_count:
                            raise ScanImportError(
                                "CSV contains a truncated row or a row with an unexpected number of columns."
                            )
                        state = _CSV_START_FIELD
                    else:
                        raise ScanImportError("CSV contains invalid numeric scan data.")
            if state != _CSV_IN_QUOTED_FIELD:
                state = _CSV_START_FIELD
                record_commas = 0
                record_chars = 0
            yield line

    def numeric_values() -> Iterator[float]:
        nonlocal blank_lines, sample_count
        try:
            for row in csv.reader(bounded_quoted_lines()):
                if not row or not any(cell.strip() for cell in row):
                    if len(row) > column_count + 1:
                        raise ScanImportError(
                            "CSV contains a truncated row or a row with an unexpected number of columns."
                        )
                    blank_lines += 1
                    if blank_lines > max_blank_lines:
                        raise ScanImportError(f"CSV exceeds the {max_blank_lines} blank line limit.")
                    continue
                if len(row) != column_count:
                    raise ScanImportError("CSV contains a truncated row or a row with an unexpected number of columns.")
                sample_count += 1
                if sample_count > max_data_rows:
                    raise ScanImportError(f"CSV exceeds the {max_data_rows} sample import limit.")
                try:
                    values = tuple(float(cell.strip()) for cell in row)
                except ValueError as error:
                    raise ScanImportError("CSV contains invalid numeric scan data.") from error
                if not math.isfinite(values[0]) or values[0] <= 0.0:
                    raise ScanImportError("Wavelength samples must be finite and positive.")
                yield from values
        except csv.Error as error:
            raise ScanImportError("CSV contains invalid numeric scan data.") from error

    flat = np.fromiter(numeric_values(), dtype=float)
    if sample_count == 0:
        raise ScanImportError("CSV contains no wavelength samples.")
    return flat.reshape(sample_count, column_count)


def _mat_string(value: Any, name: str, *, strip: bool = True) -> str:
    array = np.asarray(value)
    if array.size == 0 and array.dtype.kind in {"U", "S"}:
        return ""
    if array.size == 1:
        scalar = array.reshape(-1)[0]
        if isinstance(scalar, (bytes, np.bytes_)):
            text = bytes(scalar).decode("utf-8")
            return text.strip() if strip else text
        if isinstance(scalar, (str, np.str_)):
            text = str(scalar)
            return text.strip() if strip else text
    raise ScanImportError(f"MAT field '{name}' must be a scalar string.")


def _format_byte_limit(limit: int) -> str:
    if limit >= 1024 * 1024 and limit % (1024 * 1024) == 0:
        return f"{limit // (1024 * 1024)} MiB"
    return f"{limit} bytes"


def _check_mat_detector_cardinality(name_str: str, element_count: int) -> None:
    """Reject oversized detector ID/mask vectors before array materialization or stringification."""
    if name_str == "active_detector_ids" and element_count > 4:
        raise ScanImportError("Active detector count does not match the detector identity list.")
    if name_str == "active_detector_mask" and element_count != 4:
        raise ScanImportError("Optical detector mask must contain four 0/1 values.")


def _check_mat_char_shape(name_str: str, shape: tuple[int, ...]) -> None:
    """Reject multi-row mxCHAR_CLASS arrays so chars_as_strings=True cannot allocate N string rows."""
    if len(shape) >= 2 and math.prod(int(dim) for dim in shape[:-1]) > 1:
        raise ScanImportError(f"MAT field '{name_str}' must be a scalar string.")


def _check_mat_v5_subelement_bounds(offset: int, sub_nbytes: int, is_small: bool, matrix_total_bytes: int) -> None:
    """Verify a MAT-v5 subelement's declared byte span fits within its enclosing miMATRIX."""
    end_pos = offset + 8 if is_small else offset + 8 + sub_nbytes
    if end_pos > matrix_total_bytes:
        raise ScanImportError("MAT file is truncated inside a variable element.")


def _read_mat_v5_subelement_tag(buf: bytes | bytearray, offset: int, endian: str) -> tuple[int, int, bool]:
    """Read a MAT-v5 subelement tag (regular or Small Data Element) -> (mdtype, nbytes, is_small)."""
    if offset + 8 > len(buf):
        raise ScanImportError("MAT file is truncated inside a variable header.")
    tag_word, second_word = struct.unpack_from(f"{endian}II", buf, offset)
    if (tag_word >> 16) != 0:
        sub_nbytes = (tag_word >> 16) & 0xFFFF
        sub_mdtype = tag_word & 0xFFFF
        if sub_nbytes > 4:
            raise ScanImportError("MAT file contains an invalid small data element.")
        return sub_mdtype, sub_nbytes, True
    return tag_word, second_word, False


def _read_mat_v5_subelement(buf: bytes | bytearray, offset: int, endian: str) -> tuple[int, int, bytes, int]:
    """Read one MAT-v5 subelement (regular or Small Data Element) from ``buf`` at ``offset``."""
    sub_mdtype, sub_nbytes, is_small = _read_mat_v5_subelement_tag(buf, offset, endian)
    if is_small:
        payload = bytes(buf[offset + 4 : offset + 4 + sub_nbytes])
        return sub_mdtype, sub_nbytes, payload, offset + 8
    padded = ((sub_nbytes + 7) // 8) * 8
    payload_start = offset + 8
    payload_end = payload_start + sub_nbytes
    if payload_end > len(buf):
        raise ScanImportError("MAT file is truncated inside a variable header.")
    payload = bytes(buf[payload_start:payload_end])
    return sub_mdtype, sub_nbytes, payload, payload_start + padded


def _inspect_mat_v5_matrix_prefix(
    prefix: bytes | bytearray,
    endian: str,
    allowed_fields: set[str] | frozenset[str],
    budget: int,
    limit_message: str,
    allowed_array_bytes: int,
    *,
    expect_inner_tag: bool,
    element_total_bytes: int,
) -> int:
    """Validate MAT-v5 miMATRIX header and 4th data-subelement tag for allowed variables."""
    if expect_inner_tag:
        if len(prefix) < 8 or element_total_bytes < 8:
            raise ScanImportError("MAT file is truncated inside a compressed variable.")
        inner_type, inner_num_bytes = struct.unpack_from(f"{endian}II", prefix, 0)
        if (inner_type >> 16) != 0 or inner_type != _MAT_MI_MATRIX or inner_num_bytes == 0:
            raise ScanImportError("Compressed MAT entry does not contain a valid miMATRIX element.")
        matrix_total_bytes = min(element_total_bytes - 8, inner_num_bytes)
        view = prefix[8 : 8 + min(len(prefix) - 8, matrix_total_bytes)]
    else:
        matrix_total_bytes = element_total_bytes
        view = prefix[: min(len(prefix), matrix_total_bytes)]

    offset = 0
    # Sub-element 1: array_flags (must be miUINT32, 8 bytes -> flags_class, nzmax).
    flags_mdtype, flags_nbytes, flags_is_small = _read_mat_v5_subelement_tag(view, offset, endian)
    _check_mat_v5_subelement_bounds(offset, flags_nbytes, flags_is_small, matrix_total_bytes)
    if flags_mdtype != 6 or flags_nbytes != 8:
        raise ScanImportError("MAT variable contains an invalid array_flags subelement.")
    _, _, flags_payload, offset = _read_mat_v5_subelement(view, offset, endian)
    flags_class, _nzmax = struct.unpack(f"{endian}2I", flags_payload)
    mclass = flags_class & 0xFF
    is_complex = bool(flags_class & 0x0800)

    # Sub-element 2: dims (must be miINT32 with byte count divisible by 4).
    dims_mdtype, dims_nbytes, dims_is_small = _read_mat_v5_subelement_tag(view, offset, endian)
    _check_mat_v5_subelement_bounds(offset, dims_nbytes, dims_is_small, matrix_total_bytes)
    if dims_mdtype != 5 or dims_nbytes % 4 != 0:
        raise ScanImportError("MAT variable contains an invalid dimensions subelement.")
    if dims_nbytes > 1024:
        raise ScanImportError("MAT variable declares too many dimensions.")
    _, _, dims_payload, offset = _read_mat_v5_subelement(view, offset, endian)
    dim_count = dims_nbytes // 4
    dims = struct.unpack(f"{endian}{dim_count}i", dims_payload) if dim_count else ()

    # Sub-element 3: name (SciPy accepts miINT8=1 or miUTF8=16, decoded as latin1).
    # Check enclosing bounds STRICTLY BEFORE early return on name_nbytes > 256 (W2-01-R5a).
    name_mdtype, name_nbytes, name_is_small = _read_mat_v5_subelement_tag(view, offset, endian)
    _check_mat_v5_subelement_bounds(offset, name_nbytes, name_is_small, matrix_total_bytes)
    if name_mdtype not in (1, 16):
        raise ScanImportError("MAT variable contains an invalid name subelement.")
    if name_nbytes > 256:
        # Cannot match any allowed field (max allowed field name is 26 chars).
        return allowed_array_bytes
    _, _, name_payload, offset = _read_mat_v5_subelement(view, offset, endian)
    name_str = name_payload.decode("latin1")

    if name_str not in allowed_fields:
        return allowed_array_bytes

    # True mclass whitelist (never let is_logical override mclass).
    itemsize = _MAT_V5_ALLOWED_MCLASS_ITEMSIZE.get(mclass)
    if itemsize is None:
        class_label = _MAT_V5_MCLASS_NAMES.get(mclass, f"code {mclass}")
        raise ScanImportError(f"MAT field '{name_str}' has unsupported MATLAB class '{class_label}'.")
    if is_complex:
        raise ScanImportError(f"MAT field '{name_str}' must contain real numeric values.")
    if not dims:
        raise ScanImportError(f"MAT field '{name_str}' declares empty dimensions.")
    if any(dim < 0 for dim in dims):
        raise ScanImportError(f"MAT field '{name_str}' declares negative dimensions.")

    element_count = math.prod(dims)
    _check_mat_detector_cardinality(name_str, element_count)

    # Sub-element 4: validate data-subelement bounds and mdtype before SciPy Cython touches it
    # (without requiring trailing 8-byte padding so 57-byte unpadded miMATRIX stays valid).
    data_mdtype, data_nbytes, data_is_small = _read_mat_v5_subelement_tag(view, offset, endian)
    _check_mat_v5_subelement_bounds(offset, data_nbytes, data_is_small, matrix_total_bytes)
    decoded_itemsize = max(itemsize, 8) if name_str in _MAT_FLOAT64_TRACE_FIELDS else itemsize
    if mclass == 4:
        _check_mat_char_shape(name_str, dims)
        if data_mdtype not in _MAT_V5_VALID_CHAR_MDTYPES:
            raise ScanImportError(f"MAT field '{name_str}' has unsupported element data type {data_mdtype}.")
        if data_mdtype in (1, 2, 16):
            data_decoded_char_bytes = data_nbytes * 4
        elif data_mdtype in (4, 17):
            data_decoded_char_bytes = ((data_nbytes + 1) // 2) * 4
        else:
            data_decoded_char_bytes = data_nbytes
        field_bytes = max(element_count * decoded_itemsize, data_decoded_char_bytes)
    else:
        if data_mdtype not in _MAT_V5_VALID_DATA_MDTYPES:
            raise ScanImportError(f"MAT field '{name_str}' has unsupported element data type {data_mdtype}.")
        field_bytes = element_count * decoded_itemsize

    allowed_array_bytes += field_bytes
    if allowed_array_bytes > budget:
        raise ScanImportError(limit_message)
    return allowed_array_bytes


def _check_mat_v4_stream_budget(
    stream: BinaryIO,
    file_size: int,
    allowed_fields: set[str] | frozenset[str],
    budget: int,
    limit_message: str,
) -> None:
    """Validate every MAT-v4 variable header in Python int arithmetic before SciPy whosmat()."""
    # Match SciPy MatFile4Reader.guess_byte_order() line-for-line at offset 0.
    stream.seek(0)
    mopt_native = struct.unpack("=i", stream.read(4))[0]
    if mopt_native == 0:
        endian = "<"
    elif mopt_native < 0 or mopt_native > 5000:
        endian = ">" if sys.byteorder == "little" else "<"
    else:
        endian = "<" if sys.byteorder == "little" else ">"

    var_start = 0
    variable_count = 0
    total_bytes = 0
    allowed_decoded_bytes = 0
    while var_start < file_size:
        variable_count += 1
        if variable_count > MAX_MAT_VARIABLES:
            raise ScanImportError(f"The selected MAT file exceeds the {MAX_MAT_VARIABLES} variable import limit.")
        if file_size - var_start < _MAT_MIN_HEADER_BYTES:
            raise ScanImportError("MAT file is truncated.")
        stream.seek(var_start)
        hdr20 = stream.read(_MAT_MIN_HEADER_BYTES)
        if len(hdr20) < _MAT_MIN_HEADER_BYTES:
            raise ScanImportError("MAT file is truncated.")
        mopt, mrows, ncols, imagf, namlen = struct.unpack(f"{endian}5i", hdr20)
        # Only IEEE LE (M=0) and BE (M=1) order codes are valid; reject M>=2 (VAX/Cray/KeyError M=5).
        if mopt < 0 or mopt >= 2000:
            raise ScanImportError(f"Unsupported MAT-v4 mopt header value {mopt}.")
        o_digit = (mopt // 100) % 10
        if o_digit != 0:
            raise ScanImportError(f"Invalid MAT-v4 mopt header value {mopt}.")
        p_digit = (mopt // 10) % 10
        if p_digit not in _MAT_V4_P_ITEMSIZE:
            raise ScanImportError(f"Unsupported MAT-v4 data type code {p_digit}.")
        t_digit = mopt % 10
        if t_digit not in (0, 1, 2):
            raise ScanImportError(f"Unsupported MAT-v4 matrix class code {t_digit}.")
        if imagf not in (0, 1):
            raise ScanImportError(f"Invalid MAT-v4 imagf flag {imagf}.")
        if mrows < 0 or ncols < 0:
            raise ScanImportError("MAT-v4 variable declares negative dimensions.")
        if namlen < 0:
            raise ScanImportError("MAT-v4 variable declares negative name length.")

        itemsize = _MAT_V4_P_ITEMSIZE[p_digit]
        complex_factor = 2 if imagf == 1 and t_digit != 2 else 1
        element_count = int(mrows) * int(ncols)
        data_bytes = element_count * itemsize * complex_factor
        next_pos = var_start + _MAT_MIN_HEADER_BYTES + int(namlen) + data_bytes
        if next_pos > file_size:
            raise ScanImportError("MAT file is truncated.")

        name_bytes = stream.read(int(namlen))
        if len(name_bytes) < int(namlen):
            raise ScanImportError("MAT file is truncated.")
        # Match SciPy VarReader4.read_header() name stripping and decoding.
        name_str = name_bytes.strip(b"\x00").decode("latin1")
        if name_str in allowed_fields:
            if t_digit == 2:
                raise ScanImportError(f"MAT field '{name_str}' has unsupported data class 'sparse'.")
            if imagf == 1:
                raise ScanImportError(f"MAT field '{name_str}' must contain real numeric values.")
            if t_digit == 1:
                _check_mat_char_shape(name_str, (int(mrows), int(ncols)))
            _check_mat_detector_cardinality(name_str, element_count)
            base_itemsize = 4 if t_digit == 1 else itemsize
            decoded_itemsize = max(base_itemsize, 8) if name_str in _MAT_FLOAT64_TRACE_FIELDS else base_itemsize
            allowed_decoded_bytes += element_count * decoded_itemsize
            if allowed_decoded_bytes > budget:
                raise ScanImportError(limit_message)

        total_bytes += _MAT_MIN_HEADER_BYTES + int(namlen) + data_bytes
        if total_bytes > budget:
            raise ScanImportError(limit_message)
        var_start = next_pos


def _check_mat_v5_stream_budget(path: Path, allowed_fields: set[str] | frozenset[str]) -> None:
    """Bounded streaming scan of MAT-v4/v5 tags and subelements with exact SciPy parity."""
    budget = MAX_MAT_UNCOMPRESSED_BYTES
    limit_message = f"The selected MAT file exceeds the {_format_byte_limit(budget)} uncompressed memory limit."
    file_size = path.stat().st_size
    if file_size < _MAT_MIN_HEADER_BYTES:
        raise ScanImportError("MAT file is truncated.")
    with path.open("rb") as stream:
        header = stream.read(_MAT_V5_HEADER_BYTES)
        if len(header) < _MAT_MIN_HEADER_BYTES:
            raise ScanImportError("MAT file is truncated.")
        # Match SciPy _get_matfile_version(): reject all-zero headers before checking
        # for MAT-v4 so all-zero files are never silently skipped.
        if header[:_MAT_MIN_HEADER_BYTES].count(0) == _MAT_MIN_HEADER_BYTES:
            raise ScanImportError("MAT file header is corrupt (all zero bytes).")
        # Match SciPy _get_matfile_version(): MAT-v4 has a zero in bytes 0..3.
        # Validate every MAT-v4 variable header in arbitrary-precision Python int
        # before whosmat() so negative or int64-overflowing dims can never loop.
        if 0 in header[:4]:
            _check_mat_v4_stream_budget(stream, file_size, allowed_fields, budget, limit_message)
            return

        # Non-v4 files fail closed: require a full 128-byte header, a valid MAT-v5
        # endian indicator, and major version 1 (0x0100..0x01FF).
        if len(header) < _MAT_V5_HEADER_BYTES:
            raise ScanImportError("MAT file is truncated.")
        endian_indicator = header[126:128]
        if endian_indicator == b"IM":
            endian = "<"
        elif endian_indicator == b"MI":
            endian = ">"
        else:
            raise ScanImportError(f"Unsupported MAT file endian indicator {endian_indicator!r}.")
        version = struct.unpack(f"{endian}H", header[124:126])[0]
        if (version >> 8) != 1:
            raise ScanImportError(f"Unsupported MAT file version 0x{version:04x}.")

        variable_count = 0
        total_bytes = 0
        allowed_array_bytes = 0
        while True:
            tag = stream.read(8)
            if not tag:
                break
            variable_count += 1
            if variable_count > MAX_MAT_VARIABLES:
                raise ScanImportError(f"The selected MAT file exceeds the {MAX_MAT_VARIABLES} variable import limit.")
            if len(tag) < 8:
                raise ScanImportError("MAT file is truncated.")
            tag_type, num_bytes = struct.unpack(f"{endian}II", tag)
            # Match SciPy MatFile5Reader.read_var_header(): top-level entries must be
            # standard (non-small) non-empty miMATRIX (14) or miCOMPRESSED (15) tags.
            if (tag_type >> 16) != 0:
                raise ScanImportError("MAT file contains an unsupported top-level small data element.")
            if num_bytes == 0:
                raise ScanImportError("MAT file contains an empty top-level variable element.")
            if tag_type not in (_MAT_MI_MATRIX, _MAT_MI_COMPRESSED):
                raise ScanImportError(f"MAT file contains unsupported top-level element type {tag_type}.")

            payload_start = stream.tell()
            next_pos = payload_start + num_bytes
            if next_pos > file_size:
                raise ScanImportError("MAT file is truncated.")

            if tag_type == _MAT_MI_COMPRESSED:
                decompressor = zlib.decompressobj()
                bytes_left = num_bytes
                elem_decompressed_bytes = 0
                prefix = bytearray()
                try:
                    while bytes_left > 0 and not decompressor.eof:
                        chunk = stream.read(min(_MAT_STREAM_CHUNK_BYTES, bytes_left))
                        if not chunk:
                            raise ScanImportError("MAT file is truncated inside a compressed variable.")
                        bytes_left -= len(chunk)
                        pending = chunk
                        while pending and not decompressor.eof:
                            remaining_budget = budget - total_bytes
                            out = decompressor.decompress(pending, min(_MAT_STREAM_CHUNK_BYTES, remaining_budget + 1))
                            out_len = len(out)
                            total_bytes += out_len
                            elem_decompressed_bytes += out_len
                            if total_bytes > budget:
                                raise ScanImportError(limit_message)
                            if len(prefix) < _MAT_V5_HEADER_PREFIX_BYTES and out:
                                prefix.extend(out[: _MAT_V5_HEADER_PREFIX_BYTES - len(prefix)])
                            pending = decompressor.unconsumed_tail
                        if decompressor.eof:
                            break
                    flushed = decompressor.flush()
                except zlib.error as error:
                    raise ScanImportError(f"Corrupted compressed MAT stream: {error}") from error
                stream.seek(next_pos)
                flushed_len = len(flushed)
                total_bytes += flushed_len
                elem_decompressed_bytes += flushed_len
                if total_bytes > budget:
                    raise ScanImportError(limit_message)
                if len(prefix) < _MAT_V5_HEADER_PREFIX_BYTES and flushed:
                    prefix.extend(flushed[: _MAT_V5_HEADER_PREFIX_BYTES - len(prefix)])
                allowed_array_bytes = _inspect_mat_v5_matrix_prefix(
                    prefix,
                    endian,
                    allowed_fields,
                    budget,
                    limit_message,
                    allowed_array_bytes,
                    expect_inner_tag=True,
                    element_total_bytes=elem_decompressed_bytes,
                )
            else:
                # _MAT_MI_MATRIX (14): inspect the header/data-tag prefix, then advance by
                # exact num_bytes (no 8-byte padding) matching MatFile5Reader.read_var_header().
                total_bytes += num_bytes
                if total_bytes > budget:
                    raise ScanImportError(limit_message)
                prefix_bytes = stream.read(min(num_bytes, _MAT_V5_HEADER_PREFIX_BYTES))
                allowed_array_bytes = _inspect_mat_v5_matrix_prefix(
                    prefix_bytes,
                    endian,
                    allowed_fields,
                    budget,
                    limit_message,
                    allowed_array_bytes,
                    expect_inner_tag=False,
                    element_total_bytes=num_bytes,
                )
                stream.seek(next_pos)


def _check_mat_whosmat_budget(
    path: Path,
    required_fields: set[str],
    allowed_fields: set[str] | frozenset[str],
) -> list[str]:
    """Inspect MAT stream and allowed variable metadata before loadmat() to reject bombs."""
    _check_mat_v5_stream_budget(path, allowed_fields)
    from scipy.io import whosmat

    entries = whosmat(path, chars_as_strings=False)
    budget = MAX_MAT_UNCOMPRESSED_BYTES
    limit_message = f"The selected MAT file exceeds the {_format_byte_limit(budget)} uncompressed memory limit."
    total_bytes = 0
    found_allowed: set[str] = set()
    for name, shape, data_class in entries:
        name_str = str(name)
        if name_str not in allowed_fields:
            continue
        class_str = str(data_class)
        if class_str not in _MAT_CLASS_ITEMSIZE:
            raise ScanImportError(f"MAT field '{name_str}' has unsupported MATLAB class '{class_str}'.")
        if not shape:
            raise ScanImportError(f"MAT field '{name_str}' declares empty dimensions.")
        if any(int(dim) < 0 for dim in shape):
            raise ScanImportError(f"MAT field '{name_str}' declares negative dimensions.")
        if class_str == "char":
            _check_mat_char_shape(name_str, tuple(int(dim) for dim in shape))
        found_allowed.add(name_str)
        element_count = math.prod(int(dim) for dim in shape)
        _check_mat_detector_cardinality(name_str, element_count)
        itemsize = _MAT_CLASS_ITEMSIZE[class_str]
        decoded_itemsize = max(itemsize, 8) if name_str in _MAT_FLOAT64_TRACE_FIELDS else itemsize
        total_bytes += element_count * decoded_itemsize
        if total_bytes > budget:
            raise ScanImportError(limit_message)
    missing = sorted(required_fields - found_allowed)
    if missing:
        raise ScanImportError("Missing required MAT fields: " + ", ".join(missing))
    return sorted(found_allowed)


def _load_mat(path: Path) -> dict[str, Any]:
    # MAT files are optional: avoid importing SciPy on every application launch.
    from scipy.io import loadmat

    required = {
        "schema_version",
        "wl_nm",
        *_MAT_TRACE_KEYS,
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
    allowed_fields = required | _MAT_OPTIONAL_FIELDS
    load_names = _check_mat_whosmat_budget(path, required, allowed_fields)
    raw: dict[str, Any] = loadmat(path, variable_names=load_names, squeeze_me=False, chars_as_strings=True)
    missing = sorted(required - raw.keys())
    if missing:
        raise ScanImportError("Missing required MAT fields: " + ", ".join(missing))
    raw_ids = raw.pop("active_detector_ids")
    _check_mat_detector_cardinality("active_detector_ids", int(np.asarray(raw_ids).size))
    raw_mask = raw.pop("active_detector_mask")
    _check_mat_detector_cardinality("active_detector_mask", int(np.asarray(raw_mask).size))
    meta = {
        "SchemaVersion": str(_scalar_int(raw.pop("schema_version"), "schema_version")),
        "CompletedAtUTC": _mat_string(raw.pop("completed_at_utc"), "completed_at_utc"),
        "Resolution(pm)": str(_scalar_int(raw.pop("res_pm"), "res_pm")),
        "Speed(nm/s)": _mat_string_or_number(raw.pop("speed_nms"), "speed_nms"),
        "LaserPower": (
            f"{_mat_string_or_number(raw.pop('lp_set'), 'lp_set')} {_mat_string(raw.pop('lp_unit'), 'lp_unit')}"
        ),
        "Input": _mat_string(raw.pop("laser_input"), "laser_input"),
        "ActiveDetectorCount": str(_scalar_int(raw.pop("active_detector_count"), "active_detector_count")),
        "ActiveDetectors": ",".join(f"DE_{int(x)}" for x in _vector(raw_ids, "active_detector_ids", integer=True)),
        "OpticalDetectorMask(DE1-DE4)": ",".join(
            str(x) for x in _vector(raw_mask, "active_detector_mask", integer=True)
        ),
        "Backend": _mat_string(raw.pop("backend"), "backend"),
        "Simulated": str(bool(_scalar_int(raw.pop("simulated"), "simulated"))),
        "ResultKind": _mat_string(raw.pop("result_kind"), "result_kind"),
        "RawResultCode": str(_scalar_int(raw.pop("raw_result_code"), "raw_result_code")),
        "Comment": _mat_string(raw.pop("comment"), "comment", strip=False),
    }
    if "pout_dBm" in raw:
        pout_raw = _mat_optional_number_text(raw.pop("pout_dBm"), "pout_dBm")
        if pout_raw is not None:
            meta["Pout(dBm)"] = pout_raw
    if "detector_unit" in raw:
        meta["DetectorUnit"] = _mat_string(raw.pop("detector_unit"), "detector_unit")
    if "detector_unit_status" in raw:
        meta["DetectorUnitStatus"] = _mat_string(raw.pop("detector_unit_status"), "detector_unit_status")
    metadata = _metadata(meta, comment_is_json=False)

    wavelengths = _vector(raw.pop("wl_nm"), "wl_nm")
    if wavelengths.ndim != 1 or wavelengths.size == 0:
        raise ScanImportError("Wavelength samples must be a non-empty vector.")
    if not np.all(np.isfinite(wavelengths)) or np.any(wavelengths <= 0):
        raise ScanImportError("Wavelength samples must be finite and positive.")
    frozen_wavelengths = np.ascontiguousarray(wavelengths, dtype=float)
    del wavelengths
    frozen_wavelengths.setflags(write=False)

    active_detectors: tuple[Detector, ...] = metadata["detectors"]
    detector_to_slot = {detector: slot for slot, detector in enumerate(active_detectors)}
    frozen_detectors = np.empty((len(active_detectors), frozen_wavelengths.size), dtype=float)
    for det_id, key in enumerate(_MAT_TRACE_KEYS, start=1):
        vec = _vector(raw.pop(key), key)
        if vec.size != frozen_wavelengths.size:
            raise ScanImportError("Detector arrays must each contain exactly one sample per wavelength.")
        slot = detector_to_slot.get(Detector(det_id))
        if slot is not None:
            frozen_detectors[slot, :] = vec
        del vec
    frozen_detectors.setflags(write=False)

    frozen_power: np.ndarray | None = None
    if "laser_output_power_dBm" in raw:
        power_vec = _vector(raw.pop("laser_output_power_dBm"), "laser_output_power_dBm")
        if power_vec.size != frozen_wavelengths.size:
            raise ScanImportError("Output power must contain exactly one sample per wavelength.")
        frozen_power = np.ascontiguousarray(power_vec, dtype=float)
        del power_vec
        frozen_power.setflags(write=False)
    raw.clear()
    return {
        **metadata,
        "wavelengths_nm": frozen_wavelengths,
        "detector_data": frozen_detectors,
        "laser_output_power_dbm": frozen_power,
    }


def _vector(value: Any, name: str, *, integer: bool = False) -> np.ndarray:
    array = np.asarray(value)
    if np.iscomplexobj(array):
        raise ScanImportError(f"MAT field '{name}' must contain real numeric values.")
    if array.ndim not in (1, 2) or (array.ndim == 2 and min(array.shape) != 1):
        raise ScanImportError(f"MAT field '{name}' must be a vector, got shape {array.shape}.")
    try:
        values = np.asarray(array.reshape(-1), dtype=float)
    except (TypeError, ValueError) as error:
        raise ScanImportError(f"MAT field '{name}' must contain numeric values.") from error
    if integer and (not np.all(np.isfinite(values)) or not np.all(values == np.floor(values))):
        raise ScanImportError(f"MAT field '{name}' must contain finite integers.")
    return values.astype(int) if integer else values


def _scalar_int(value: Any, name: str) -> int:
    arr = np.asarray(value)
    if np.iscomplexobj(arr):
        raise ScanImportError(f"MAT field '{name}' must be a real finite integer.")
    if arr.size != 1:
        raise ScanImportError(f"MAT field '{name}' must be scalar.")
    number = float(arr.reshape(-1)[0])
    if not math.isfinite(number) or number != math.floor(number):
        raise ScanImportError(f"MAT field '{name}' must be a finite integer.")
    return int(number)


def _mat_string_or_number(value: Any, name: str) -> str:
    try:
        return _mat_string(value, name)
    except ScanImportError:
        return str(_scalar_number(value, name))


def _scalar_number(value: Any, name: str) -> float:
    arr = np.asarray(value)
    if np.iscomplexobj(arr):
        raise ScanImportError(f"MAT field '{name}' must be a real number.")
    if arr.size != 1:
        raise ScanImportError(f"MAT field '{name}' must be scalar.")
    return _number(str(arr.reshape(-1)[0]), name)


def _integer(value: str, name: str) -> int:
    try:
        return int(value.strip())
    except ValueError as error:
        raise ScanImportError(f"{name} must be an integer.") from error


def _mat_optional_number_text(value: Any, name: str) -> str | None:
    try:
        text = _mat_string(value, name)
    except ScanImportError:
        arr = np.asarray(value)
        if arr.size != 1:
            raise ScanImportError(f"MAT field '{name}' must be scalar.")
        text = str(arr.reshape(-1)[0])
    parsed = _optional_finite_number(text, name)
    return None if parsed is None else repr(parsed)


def _optional_finite_number(value: str, name: str) -> float | None:
    try:
        number = float(value.strip())
    except ValueError as error:
        raise ScanImportError(f"{name} must be numeric.") from error
    if not math.isfinite(number):
        return None
    return number


def _number(value: str, name: str) -> float:
    try:
        number = float(value.strip())
    except ValueError as error:
        raise ScanImportError(f"{name} must be numeric.") from error
    if not math.isfinite(number):
        raise ScanImportError(f"{name} must be finite.")
    return number

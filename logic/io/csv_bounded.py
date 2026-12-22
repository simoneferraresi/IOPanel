"""Bounded single-stream schema-v2 CSV scan reader with fast chunked parsing and RFC-4180 fallback."""

from __future__ import annotations

import csv
import math
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import numpy as np

from hardware.ct400_types import Detector
from logic.io.schemas import (
    FILE_BUFFER_BYTES,
    SCAN_CSV_COLUMNS,
    SCAN_CSV_COLUMNS_WITH_OUTPUT_POWER,
    ScanImportError,
    ScanImportLimits,
    parse_scan_metadata,
    validate_wavelength_vector,
)

_CSV_CHUNK_CHARS = 256 * 1024
_READLINE_BATCH_ROWS = 4096
_MIN_FAST_LINE_CHARS = 512
_SUSPICIOUS_WL_LEAD_CHARS = frozenset(("0", ".", "-", "+", "n", "N", "i", "I", " ", "\t"))

_CSV_START_FIELD = 0
_CSV_IN_FIELD = 1
_CSV_IN_QUOTED_FIELD = 2
_CSV_AFTER_QUOTE = 3

# Possessive atomic numeric tokens bounded to <= 64 chars each so a 6-column row can
# never exceed 389 chars (< _MIN_FAST_LINE_CHARS = 512). Column 0 requires a [1-9]
# leading digit so 0/negative/nan/inf wavelengths bypass the fast path immediately.
_FAST_WL_TOK = r"[ \t]{0,4}+[1-9]\d{0,23}+(?:\.\d{0,24}+)?+(?:[eE][+-]?\d{1,4}+)?+[ \t]{0,4}+"
_FAST_VAL_TOK = (
    r"[ \t]{0,4}+"
    r"(?>[+-]?(?:\d{1,24}+(?:\.\d{0,24}+)?+|\.\d{1,24}+)(?:[eE][+-]?\d{1,4}+)?+"
    r"|[+-]?(?:[nN][aA][nN]|[iI][nN][fF](?:[iI][nN][iI][tT][yY])?+))"
    r"[ \t]{0,4}+"
)
_FAST_CSV_CHUNK_RE: dict[int, re.Pattern[str]] = {
    5: re.compile(rf"^(?>{_FAST_WL_TOK}(?:,{_FAST_VAL_TOK}){{4}}\r?\n)++$"),
    6: re.compile(rf"^(?>{_FAST_WL_TOK}(?:,{_FAST_VAL_TOK}){{5}}\r?\n)++$"),
}

_ERR_LINE_TOO_LONG = "CSV contains a row exceeding the maximum allowed line length."
_ERR_BAD_COLUMNS = "CSV contains a truncated row or a row with an unexpected number of columns."
_ERR_INVALID_NUMERIC = "CSV contains invalid numeric scan data."
_ERR_BAD_WAVELENGTH = "Wavelength samples must be finite and positive."
_ERR_QUOTED_UNTERMINATED = "CSV contains an unterminated or oversized quoted field."


class _FallbackToCsvReader(Exception):
    """Internal signal to hand quoted CSV data rows to csv.reader."""


class _RewindToReadline(Exception):
    """Internal signal to rewind and parse bare-CR unquoted CSV via readline()."""


@dataclass(slots=True)
class _UnquotedScanState:
    """Mutable counters shared across unquoted chunked CSV parsing."""

    column_count: int
    limits: ScanImportLimits
    blank_lines: int = 0
    data_rows: int = 0


class _CsvTraceAccumulator:
    """Growable per-column float64 trace buffers avoiding a full (N, C) intermediate array."""

    __slots__ = (
        "_active_col_indices",
        "_capacity",
        "_detector_cols",
        "_has_power",
        "_max_rows",
        "_power",
        "_size",
        "_wavelengths",
    )

    def __init__(self, *, active_detectors: tuple[Detector, ...], has_power: bool, max_rows: int) -> None:
        self._active_col_indices = tuple(detector.value for detector in active_detectors)
        self._has_power = has_power
        self._max_rows = max_rows
        self._capacity = 0
        self._size = 0
        self._wavelengths = np.empty(0, dtype=np.float64)
        self._detector_cols = [np.empty(0, dtype=np.float64) for _ in active_detectors]
        self._power = np.empty(0, dtype=np.float64)

    def _ensure_capacity(self, needed: int) -> None:
        if needed <= self._capacity:
            return
        if self._capacity == 0:
            new_cap = min(self._max_rows, max(needed, 8192))
        else:
            new_cap = min(self._max_rows, max(needed, self._capacity + (self._capacity >> 1)))
        self._wavelengths = _reallocate_float64(self._wavelengths, self._size, new_cap)
        for slot in range(len(self._detector_cols)):
            self._detector_cols[slot] = _reallocate_float64(self._detector_cols[slot], self._size, new_cap)
        if self._has_power:
            self._power = _reallocate_float64(self._power, self._size, new_cap)
        self._capacity = new_cap

    def append_2d(self, block: np.ndarray) -> None:
        nrows = block.shape[0]
        if nrows == 0:
            return
        start, end = self._size, self._size + nrows
        self._ensure_capacity(end)
        self._wavelengths[start:end] = block[:, 0]
        for slot, col_idx in enumerate(self._active_col_indices):
            self._detector_cols[slot][start:end] = block[:, col_idx]
        if self._has_power:
            self._power[start:end] = block[:, 5]
        self._size = end

    def append_row(self, values: tuple[float, ...]) -> None:
        idx = self._size
        self._ensure_capacity(idx + 1)
        self._wavelengths[idx] = values[0]
        for slot, col_idx in enumerate(self._active_col_indices):
            self._detector_cols[slot][idx] = values[col_idx]
        if self._has_power:
            self._power[idx] = values[5]
        self._size = idx + 1

    def finalize(self) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
        n = self._size
        if n == 0:
            raise ScanImportError("CSV contains no wavelength samples.")
        wl = self._wavelengths
        self._wavelengths = np.empty(0, dtype=np.float64)
        if wl.shape[0] != n:
            wl = np.array(wl[:n], dtype=np.float64, copy=True)
        frozen_wl = validate_wavelength_vector(wl, own_buffer=True)

        frozen_power: np.ndarray | None = None
        if self._has_power:
            power = self._power
            self._power = np.empty(0, dtype=np.float64)
            if power.shape[0] != n:
                power = np.array(power[:n], dtype=np.float64, copy=True)
            power.setflags(write=False)
            frozen_power = power

        detectors = np.empty((len(self._detector_cols), n), dtype=np.float64)
        for slot in range(len(self._detector_cols)):
            buf = self._detector_cols[slot]
            self._detector_cols[slot] = np.empty(0, dtype=np.float64)
            detectors[slot, :] = buf[:n]
            del buf
        detectors.setflags(write=False)
        return frozen_wl, detectors, frozen_power


def _reallocate_float64(buf: np.ndarray, size: int, new_cap: int) -> np.ndarray:
    """Grow a 1-D float64 buffer without deprecated NumPy 2.5 in-place ndarray.resize."""
    resized = np.empty(new_cap, dtype=np.float64)
    if size:
        resized[:size] = buf[:size]
    return resized


class _CsvQuoteFrameTracker:
    """Bounded RFC-4180 line-framing state machine guarding csv.reader against quote bombs."""

    __slots__ = (
        "_record_chars",
        "_record_commas",
        "_state",
        "blank_lines",
        "column_count",
        "max_blank_lines",
        "max_line_chars",
    )

    def __init__(self, *, column_count: int, limits: ScanImportLimits) -> None:
        self.column_count = column_count
        self.max_line_chars = limits.max_csv_data_line_chars
        self.max_blank_lines = limits.max_csv_blank_lines
        self.blank_lines = 0
        self._state = _CSV_START_FIELD
        self._record_commas = 0
        self._record_chars = 0

    def _increment_commas(self) -> None:
        self._record_commas += 1
        if self._record_commas > self.column_count:
            raise ScanImportError(_ERR_BAD_COLUMNS)

    def _reset_record(self) -> None:
        self._state = _CSV_START_FIELD
        self._record_commas = 0
        self._record_chars = 0

    def _advance_char(self, ch: str) -> None:
        if ch == "\r" and self._state != _CSV_IN_QUOTED_FIELD:
            self._reset_record()
            return
        if self._state == _CSV_START_FIELD:
            if ch == '"':
                self._state = _CSV_IN_QUOTED_FIELD
            elif ch == ",":
                self._increment_commas()
            else:
                self._state = _CSV_IN_FIELD
        elif self._state == _CSV_IN_FIELD:
            if ch == ",":
                self._increment_commas()
                self._state = _CSV_START_FIELD
            elif ch == '"':
                raise ScanImportError(_ERR_INVALID_NUMERIC)
        elif self._state == _CSV_IN_QUOTED_FIELD:
            if ch == '"':
                self._state = _CSV_AFTER_QUOTE
        elif ch == '"':
            self._state = _CSV_IN_QUOTED_FIELD
        elif ch == ",":
            self._increment_commas()
            self._state = _CSV_START_FIELD
        else:
            raise ScanImportError(_ERR_INVALID_NUMERIC)

    def feed_line(self, line: str) -> str | None:
        stripped = line.rstrip("\r\n")
        if len(stripped) > self.max_line_chars or (
            len(line) == self.max_line_chars + 2 and not line.endswith(("\n", "\r"))
        ):
            raise ScanImportError(_ERR_LINE_TOO_LONG)
        if self._state == _CSV_START_FIELD and '"' not in stripped and "\r" not in stripped:
            if not stripped or (stripped[0].isspace() and not stripped.strip()):
                self.blank_lines += 1
                if self.blank_lines > self.max_blank_lines:
                    raise ScanImportError(f"CSV exceeds the {self.max_blank_lines} blank line limit.")
                return None
            if stripped.count(",") > self.column_count:
                raise ScanImportError(_ERR_BAD_COLUMNS)
            return line
        self._record_chars += len(line)
        if self._record_chars > self.max_line_chars:
            raise ScanImportError(_ERR_QUOTED_UNTERMINATED)
        for ch in stripped:
            self._advance_char(ch)
        if self._state != _CSV_IN_QUOTED_FIELD:
            self._reset_record()
        return line

    def finish(self) -> None:
        if self._state == _CSV_IN_QUOTED_FIELD:
            raise ScanImportError(_ERR_QUOTED_UNTERMINATED)


def _read_csv_header_line(stream: TextIO, limits: ScanImportLimits) -> str:
    line = stream.readline(limits.max_csv_header_line_chars + 2)
    if not line:
        raise ScanImportError("Missing required wavelength data column header.")
    stripped = line.rstrip("\r\n")
    if len(stripped) > limits.max_csv_header_line_chars or (
        len(line) == limits.max_csv_header_line_chars + 2 and not line.endswith(("\n", "\r"))
    ):
        raise ScanImportError(f"CSV header line exceeds the {limits.max_csv_header_line_chars} character limit.")
    return stripped


def _parse_csv_columns_header(content: str, limits: ScanImportLimits) -> int:
    if len(content) > limits.max_csv_data_line_chars:
        raise ScanImportError("CSV column header does not match the IOPanel schema-v2 columns.")
    columns = tuple(value.strip() for value in content.split(",", len(SCAN_CSV_COLUMNS_WITH_OUTPUT_POWER)))
    if columns not in (SCAN_CSV_COLUMNS, SCAN_CSV_COLUMNS_WITH_OUTPUT_POWER):
        raise ScanImportError("CSV column header does not match the IOPanel schema-v2 columns.")
    return len(columns)


def _parse_csv_header(stream: TextIO, limits: ScanImportLimits) -> tuple[dict[str, str], int]:
    meta: dict[str, str] = {}
    header_line_count = 0
    header_total_chars = 0
    while True:
        stripped = _read_csv_header_line(stream, limits)
        header_line_count += 1
        if header_line_count > limits.max_csv_header_lines:
            raise ScanImportError(f"CSV header exceeds the {limits.max_csv_header_lines} line limit.")
        header_total_chars += len(stripped)
        if header_total_chars > limits.max_csv_header_total_chars:
            raise ScanImportError(f"CSV header exceeds the {limits.max_csv_header_total_chars} character limit.")
        if not stripped.startswith("#"):
            if stripped.strip():
                raise ScanImportError("CSV data begins before the required metadata and column header.")
            continue
        content = stripped[1:].strip()
        if content.startswith("WL_[nm]"):
            return meta, _parse_csv_columns_header(content, limits)
        if ":" in content:
            key, value = content.split(":", 1)
            key = key.strip()
            if key in meta:
                raise ScanImportError(f"Duplicate metadata field '{key}'.")
            meta[key] = value.strip()


def _parse_float_block(csv_text: str, *, expected_rows: int, column_count: int) -> np.ndarray:
    try:
        flat = np.fromstring(csv_text, dtype=np.float64, sep=",")
    except ValueError as error:
        raise ScanImportError(_ERR_INVALID_NUMERIC) from error
    if flat.size != expected_rows * column_count:
        raise ScanImportError(_ERR_INVALID_NUMERIC)
    block = flat.reshape(expected_rows, column_count)
    wl_col = block[:, 0]
    if not np.all(np.isfinite(wl_col)) or np.any(wl_col <= 0.0):
        raise ScanImportError(_ERR_BAD_WAVELENGTH)
    return block


def _check_suspicious_wavelength_token(stripped: str, *, is_first_row: bool) -> None:
    if not is_first_row and stripped[0] not in _SUSPICIOUS_WL_LEAD_CHARS:
        return
    try:
        wl_val = float(stripped.split(",", 1)[0].strip())
    except ValueError:
        return
    if not math.isfinite(wl_val) or wl_val <= 0.0:
        raise ScanImportError(_ERR_BAD_WAVELENGTH)


def _record_blank_line(state: _UnquotedScanState) -> None:
    state.blank_lines += 1
    if state.blank_lines > state.limits.max_csv_blank_lines:
        raise ScanImportError(f"CSV exceeds the {state.limits.max_csv_blank_lines} blank line limit.")


def _is_comma_blank_line(stripped: str, comma_count: int, state: _UnquotedScanState) -> bool:
    if stripped[0] != "," and not (stripped[0].isspace() and stripped.lstrip().startswith(",")):
        return False
    if comma_count > state.column_count:
        raise ScanImportError(_ERR_BAD_COLUMNS)
    if any(cell.strip() for cell in stripped.split(",")):
        return False
    _record_blank_line(state)
    return True


def _validate_unquoted_line(stripped: str, state: _UnquotedScanState) -> str | None:
    limits = state.limits
    if len(stripped) > limits.max_csv_data_line_chars:
        raise ScanImportError(_ERR_LINE_TOO_LONG)
    if not stripped or (stripped[0].isspace() and not stripped.strip()):
        _record_blank_line(state)
        return None
    if '"' in stripped:
        if state.data_rows >= limits.max_csv_data_rows:
            raise ScanImportError(f"CSV exceeds the {limits.max_csv_data_rows} sample import limit.")
        raise _FallbackToCsvReader
    comma_count = stripped.count(",")
    if _is_comma_blank_line(stripped, comma_count, state):
        return None
    if comma_count != state.column_count - 1:
        raise ScanImportError(_ERR_BAD_COLUMNS)
    state.data_rows += 1
    if state.data_rows > limits.max_csv_data_rows:
        raise ScanImportError(f"CSV exceeds the {limits.max_csv_data_rows} sample import limit.")
    _check_suspicious_wavelength_token(stripped, is_first_row=(state.data_rows == 1))
    if "(" in stripped:
        raise ScanImportError(_ERR_INVALID_NUMERIC)
    return stripped


def _validate_unquoted_lines_block(block: str, state: _UnquotedScanState) -> np.ndarray | None:
    valid_lines: list[str] = []
    for raw_line in block.removesuffix("\n").split("\n"):
        stripped = raw_line.removesuffix("\r")
        if "\r" in stripped:
            raise _RewindToReadline
        checked = _validate_unquoted_line(stripped, state)
        if checked is not None:
            valid_lines.append(checked)
    if not valid_lines:
        return None
    return _parse_float_block(",".join(valid_lines), expected_rows=len(valid_lines), column_count=state.column_count)


def _parse_unquoted_block(
    block: str, state: _UnquotedScanState, fast_pattern: re.Pattern[str] | None
) -> np.ndarray | None:
    if not block:
        return None
    if fast_pattern is not None:
        normalized = block if block.endswith("\n") else f"{block}\n"
        if fast_pattern.match(normalized) is not None:
            nrows = normalized.count("\n")
            if state.data_rows + nrows <= state.limits.max_csv_data_rows:
                state.data_rows += nrows
                return _parse_float_block(
                    normalized.replace("\n", ","),
                    expected_rows=nrows,
                    column_count=state.column_count,
                )
    return _validate_unquoted_lines_block(block, state)


def _make_accumulator(
    column_count: int, active_detectors: tuple[Detector, ...], limits: ScanImportLimits
) -> _CsvTraceAccumulator:
    return _CsvTraceAccumulator(
        active_detectors=active_detectors,
        has_power=(column_count == len(SCAN_CSV_COLUMNS_WITH_OUTPUT_POWER)),
        max_rows=limits.max_csv_data_rows,
    )


def _read_unquoted_chunked(
    stream: TextIO, *, column_count: int, active_detectors: tuple[Detector, ...], limits: ScanImportLimits
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    accumulator = _make_accumulator(column_count, active_detectors, limits)
    state = _UnquotedScanState(column_count=column_count, limits=limits)
    fast_pattern = (
        _FAST_CSV_CHUNK_RE.get(column_count) if limits.max_csv_data_line_chars >= _MIN_FAST_LINE_CHARS else None
    )
    remainder = ""
    while True:
        piece = stream.read(_CSV_CHUNK_CHARS)
        if not piece:
            break
        buf = f"{remainder}{piece}" if remainder else piece
        piece = ""
        last_nl = buf.rfind("\n")
        if last_nl == -1:
            if "\r" in buf:
                raise _RewindToReadline
            if len(buf) > limits.max_csv_data_line_chars:
                raise ScanImportError(_ERR_LINE_TOO_LONG)
            remainder = buf
            buf = ""
            continue
        chunk_block = buf[: last_nl + 1]
        remainder = buf[last_nl + 1 :]
        buf = ""
        parsed = _parse_unquoted_block(chunk_block, state, fast_pattern)
        chunk_block = ""
        if parsed is not None:
            accumulator.append_2d(parsed)
            parsed = None
    if remainder:
        if "\r" in remainder:
            raise _RewindToReadline
        parsed = _parse_unquoted_block(remainder, state, fast_pattern)
        remainder = ""
        if parsed is not None:
            accumulator.append_2d(parsed)
    return accumulator.finalize()


def _read_unquoted_via_readline(
    stream: TextIO, *, column_count: int, active_detectors: tuple[Detector, ...], limits: ScanImportLimits
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    accumulator = _make_accumulator(column_count, active_detectors, limits)
    state = _UnquotedScanState(column_count=column_count, limits=limits)
    max_chars = limits.max_csv_data_line_chars
    batch: list[str] = []
    while True:
        line = stream.readline(max_chars + 2)
        if not line:
            break
        stripped = line.rstrip("\r\n")
        if len(stripped) > max_chars or (len(line) == max_chars + 2 and not line.endswith(("\n", "\r"))):
            raise ScanImportError(_ERR_LINE_TOO_LONG)
        checked = _validate_unquoted_line(stripped, state)
        if checked is not None:
            batch.append(checked)
            if len(batch) >= _READLINE_BATCH_ROWS:
                parsed = _parse_float_block(",".join(batch), expected_rows=len(batch), column_count=column_count)
                batch.clear()
                accumulator.append_2d(parsed)
                parsed = None
    if batch:
        parsed = _parse_float_block(",".join(batch), expected_rows=len(batch), column_count=column_count)
        batch.clear()
        accumulator.append_2d(parsed)
    return accumulator.finalize()


def _iter_bounded_quoted_lines(stream: TextIO, tracker: _CsvQuoteFrameTracker) -> Iterator[str]:
    read_limit = tracker.max_line_chars + 2
    while True:
        line = stream.readline(read_limit)
        if not line:
            tracker.finish()
            break
        checked = tracker.feed_line(line)
        if checked is not None:
            yield checked


def _parse_quoted_csv_row(row: list[str], *, column_count: int) -> tuple[float, ...]:
    if len(row) != column_count:
        raise ScanImportError(_ERR_BAD_COLUMNS)
    try:
        values = tuple(float(cell.strip()) for cell in row)
    except ValueError as error:
        raise ScanImportError(_ERR_INVALID_NUMERIC) from error
    if not math.isfinite(values[0]) or values[0] <= 0.0:
        raise ScanImportError(_ERR_BAD_WAVELENGTH)
    return values


def _read_csv_quoted_fallback(
    stream: TextIO, *, column_count: int, active_detectors: tuple[Detector, ...], limits: ScanImportLimits
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    accumulator = _make_accumulator(column_count, active_detectors, limits)
    tracker = _CsvQuoteFrameTracker(column_count=column_count, limits=limits)
    sample_count = 0
    try:
        for row in csv.reader(_iter_bounded_quoted_lines(stream, tracker)):
            if not row or not any(cell.strip() for cell in row):
                if len(row) > column_count + 1:
                    raise ScanImportError(_ERR_BAD_COLUMNS)
                tracker.blank_lines += 1
                if tracker.blank_lines > limits.max_csv_blank_lines:
                    raise ScanImportError(f"CSV exceeds the {limits.max_csv_blank_lines} blank line limit.")
                continue
            sample_count += 1
            if sample_count > limits.max_csv_data_rows:
                raise ScanImportError(f"CSV exceeds the {limits.max_csv_data_rows} sample import limit.")
            accumulator.append_row(_parse_quoted_csv_row(row, column_count=column_count))
    except csv.Error as error:
        raise ScanImportError(_ERR_INVALID_NUMERIC) from error
    return accumulator.finalize()


def _read_csv_numeric_traces(
    stream: TextIO, *, column_count: int, active_detectors: tuple[Detector, ...], limits: ScanImportLimits
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    numeric_start = stream.tell()
    try:
        try:
            return _read_unquoted_chunked(
                stream, column_count=column_count, active_detectors=active_detectors, limits=limits
            )
        except _RewindToReadline:
            stream.seek(numeric_start)
            return _read_unquoted_via_readline(
                stream, column_count=column_count, active_detectors=active_detectors, limits=limits
            )
    except _FallbackToCsvReader:
        stream.seek(numeric_start)
        return _read_csv_quoted_fallback(
            stream, column_count=column_count, active_detectors=active_detectors, limits=limits
        )


def load_csv_scan(
    path: Path,
    *,
    limits: ScanImportLimits,
    metadata_parser: Callable[..., dict[str, Any]] = parse_scan_metadata,
) -> dict[str, Any]:
    """Read and validate an IOPanel schema-v2 CSV scan using bounded single-stream parsing."""
    with path.open(encoding="utf-8-sig", newline="", buffering=FILE_BUFFER_BYTES) as stream:
        meta, column_count = _parse_csv_header(stream, limits)
        metadata = metadata_parser(meta)
        wavelengths, detectors, power = _read_csv_numeric_traces(
            stream, column_count=column_count, active_detectors=metadata["detectors"], limits=limits
        )
    return {
        **metadata,
        "wavelengths_nm": wavelengths,
        "detector_data": detectors,
        "laser_output_power_dbm": power,
    }

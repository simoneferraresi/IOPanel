"""Strict, hardware-independent facade for IOPanel schema-v2 CSV and MAT scan exports."""

from __future__ import annotations

import csv  # noqa: F401  # Retained for legacy monkeypatch compatibility.
import json  # noqa: F401  # Retained for legacy monkeypatch compatibility.
from pathlib import Path
from typing import Any

import numpy as np  # Retained for legacy monkeypatch compatibility.

from logic.io.schemas import (
    DEFAULT_SCAN_IMPORT_LIMITS,
    ImportedScan,
    ScanImportError,
    ScanImportLimits,
    format_byte_limit,
    parse_scan_metadata,
)

MAX_SCAN_FILE_BYTES = DEFAULT_SCAN_IMPORT_LIMITS.max_scan_file_bytes
MAX_MAT_UNCOMPRESSED_BYTES = DEFAULT_SCAN_IMPORT_LIMITS.max_mat_uncompressed_bytes
MAX_MAT_VARIABLES = DEFAULT_SCAN_IMPORT_LIMITS.max_mat_variables
MAX_CSV_HEADER_LINES = DEFAULT_SCAN_IMPORT_LIMITS.max_csv_header_lines
MAX_CSV_HEADER_LINE_CHARS = DEFAULT_SCAN_IMPORT_LIMITS.max_csv_header_line_chars
MAX_CSV_HEADER_TOTAL_CHARS = DEFAULT_SCAN_IMPORT_LIMITS.max_csv_header_total_chars
MAX_CSV_DATA_LINE_CHARS = DEFAULT_SCAN_IMPORT_LIMITS.max_csv_data_line_chars
MAX_CSV_DATA_ROWS = DEFAULT_SCAN_IMPORT_LIMITS.max_csv_data_rows
MAX_CSV_BLANK_LINES = DEFAULT_SCAN_IMPORT_LIMITS.max_csv_blank_lines


def _mat_string(value: Any, name: str, *, strip: bool = True) -> str:
    from logic.io.mat_scan_reader import decode_mat_string

    return decode_mat_string(value, name, strip=strip)


def _vector(value: Any, name: str, *, integer: bool = False) -> np.ndarray:
    from logic.io.mat_scan_reader import decode_mat_vector

    return decode_mat_vector(value, name, integer=integer)


_metadata = parse_scan_metadata


def _current_limits() -> ScanImportLimits:
    """Snapshot mutable module-level limit globals into an immutable limits config."""
    return ScanImportLimits(
        max_scan_file_bytes=MAX_SCAN_FILE_BYTES,
        max_mat_uncompressed_bytes=MAX_MAT_UNCOMPRESSED_BYTES,
        max_mat_variables=MAX_MAT_VARIABLES,
        max_csv_header_lines=MAX_CSV_HEADER_LINES,
        max_csv_header_line_chars=MAX_CSV_HEADER_LINE_CHARS,
        max_csv_header_total_chars=MAX_CSV_HEADER_TOTAL_CHARS,
        max_csv_data_line_chars=MAX_CSV_DATA_LINE_CHARS,
        max_csv_data_rows=MAX_CSV_DATA_ROWS,
        max_csv_blank_lines=MAX_CSV_BLANK_LINES,
    )


def load_scan(path: Path | str) -> ImportedScan:
    """Load an IOPanel schema-v2 CSV or MAT export without touching hardware."""
    source = Path(path)
    extension = source.suffix.lower()
    if extension not in {".csv", ".mat"}:
        raise ScanImportError(f"Unsupported scan file type '{source.suffix or '(none)'}'. Choose a .csv or .mat file.")
    limits = _current_limits()
    try:
        size = source.stat().st_size
        if size == 0:
            raise ScanImportError("The selected scan file is empty.")
        if size > limits.max_scan_file_bytes:
            limit_label = format_byte_limit(limits.max_scan_file_bytes)
            raise ScanImportError(f"The selected scan file exceeds the {limit_label} import limit.")
        if extension == ".csv":
            from logic.io.csv_bounded import load_csv_scan

            parsed = load_csv_scan(source, limits=limits, metadata_parser=_metadata)
        else:
            from logic.io.mat_scan_reader import MatDecodeHooks, load_mat_scan

            hooks = MatDecodeHooks(
                vector_decoder=_vector,
                string_decoder=_mat_string,
                metadata_parser=_metadata,
            )
            parsed = load_mat_scan(source, limits=limits, hooks=hooks)
    except ScanImportError:
        raise
    except Exception as error:  # Normalize SciPy's format-specific parse failures for the GUI.
        raise ScanImportError(f"Could not read '{source.name}': {error}") from error
    return ImportedScan(source_path=source.resolve(), source_format=extension[1:].upper(), **parsed)


__all__ = [
    "MAX_CSV_BLANK_LINES",
    "MAX_CSV_DATA_LINE_CHARS",
    "MAX_CSV_DATA_ROWS",
    "MAX_CSV_HEADER_LINES",
    "MAX_CSV_HEADER_LINE_CHARS",
    "MAX_CSV_HEADER_TOTAL_CHARS",
    "MAX_MAT_UNCOMPRESSED_BYTES",
    "MAX_MAT_VARIABLES",
    "MAX_SCAN_FILE_BYTES",
    "ImportedScan",
    "ScanImportError",
    "ScanImportLimits",
    "load_scan",
]

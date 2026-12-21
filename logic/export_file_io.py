"""Shared hardware-independent CSV/MAT export and atomic file publication.

The two CT400 export domains retain separate schemas, GUI workers and outcomes.
Both CSV outputs preserve float64 values using a common archival formatting
policy, independent of the physical instrument's measurement accuracy.
"""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import BinaryIO, Protocol

import numpy as np

from logic.io.atomic_io import StreamingSha256Writer, publish_staged_file
from logic.io.schemas import CSV_FLOAT_FORMAT, DEFAULT_WRITE_CHUNK_ROWS, FILE_BUFFER_BYTES

__all__ = [
    "CSV_FLOAT_FORMAT",
    "CsvMatPayload",
    "derive_export_targets",
    "export_selected_formats",
    "write_csv_chunks",
    "write_staged_csv_mat",
]


def derive_export_targets(
    selected_path: str | Path,
    *,
    formats: dict[str, bool],
    recognized_suffixes: frozenset[str],
) -> dict[str, Path]:
    """Return selected output paths, preserving each export domain's suffix rules."""
    path = Path(selected_path)
    stem = path.with_suffix("") if path.suffix.lower() in recognized_suffixes else path
    return {name: stem.with_name(stem.name + f".{name.lower()}") for name, enabled in formats.items() if enabled}


class CsvMatPayload(Protocol):
    """The common read-only fields provided by both export payloads."""

    @property
    def csv_data(self) -> np.ndarray | None: ...

    @property
    def csv_header(self) -> str: ...

    @property
    def mat_data(self) -> dict[str, object]: ...


def _publish_staged_file(stage: Path, destination: Path, *, overwrite_confirmed: bool) -> None:
    """Publish a fully written stage without silently overwriting a raced-in file."""
    publish_staged_file(stage, destination, overwrite_confirmed=overwrite_confirmed, os_module=os)


def _format_csv_chunk(chunk: np.ndarray, chunk_fmt: str) -> bytes:
    """Format a C-contiguous float64 chunk into UTF-8 CSV bytes."""
    return (chunk_fmt % tuple(chunk.ravel().tolist())).encode("utf-8")


def write_csv_chunks(
    writer: StreamingSha256Writer,
    data: np.ndarray,
    *,
    header: str = "",
    chunk_rows: int = DEFAULT_WRITE_CHUNK_ROWS,
    fmt: str = CSV_FLOAT_FORMAT,
) -> None:
    """Stream a 1D or 2D array to CSV with byte-exact ``np.savetxt`` formatting parity."""
    if isinstance(chunk_rows, bool) or not isinstance(chunk_rows, int) or chunk_rows <= 0:
        raise ValueError("chunk_rows must be a positive integer.")
    arr = np.asarray(data)
    if arr.ndim == 0 or arr.ndim > 2:
        raise ValueError(f"Expected 1D or 2D array, got {arr.ndim}D array instead")
    if arr.ndim == 1:
        arr = arr.reshape((-1, 1))
    if header:
        writer.write_text(header + "\n")
    nrows, ncols = arr.shape
    if nrows == 0:
        return
    if ncols == 0:
        for start in range(0, nrows, chunk_rows):
            end = min(start + chunk_rows, nrows)
            writer.write_text("\n" * (end - start))
        return
    row_fmt = ",".join([fmt] * ncols)
    full_rows = min(chunk_rows, nrows)
    full_fmt = "\n".join([row_fmt] * full_rows) + "\n"
    for start in range(0, nrows, chunk_rows):
        end = min(start + chunk_rows, nrows)
        chunk = np.ascontiguousarray(arr[start:end], dtype=np.float64)
        chunk_len = end - start
        chunk_fmt = full_fmt if chunk_len == full_rows else ("\n".join([row_fmt] * chunk_len) + "\n")
        writer.write_bytes(_format_csv_chunk(chunk, chunk_fmt))


def _write_staged_csv(raw: BinaryIO, payload: CsvMatPayload, error_context: str) -> str:
    if payload.csv_data is None:
        raise ValueError(f"CSV data was not built for {error_context} export.")
    writer = StreamingSha256Writer(raw)
    write_csv_chunks(writer, payload.csv_data, header=payload.csv_header)
    return writer.flush_and_fsync(os_module=os)


def _write_staged_mat(raw: BinaryIO, payload: CsvMatPayload) -> None:
    # CSV-only exports never need to import SciPy.
    from scipy.io import savemat

    savemat(raw, payload.mat_data, do_compression=True)
    raw.flush()
    os.fsync(raw.fileno())


def _open_staged_binary(fd: int) -> BinaryIO:
    try:
        return os.fdopen(fd, "wb", buffering=FILE_BUFFER_BYTES)
    except BaseException:
        close_fd = getattr(os, "close", None)
        if close_fd is not None:
            close_fd(fd)
        raise


def write_staged_csv_mat(
    name: str,
    destination: Path,
    payload: CsvMatPayload,
    *,
    overwrite_confirmed: bool,
    temp_prefix: str,
    error_context: str,
) -> str | None:
    """Publish a complete file on the destination filesystem and return inline CSV SHA-256.

    Confirmed replacements use os.replace. For previously absent paths,
    publication is no-clobber: os.rename on Windows and os.link on POSIX.
    Windows rename supports virtual filesystems that cannot create hard links.
    """
    fd, staged_name = tempfile.mkstemp(prefix=temp_prefix, suffix=".tmp", dir=destination.parent)
    stage = Path(staged_name)
    csv_sha256: str | None = None
    try:
        with _open_staged_binary(fd) as raw:
            if name == "CSV":
                csv_sha256 = _write_staged_csv(raw, payload, error_context)
            elif name == "MAT":
                _write_staged_mat(raw, payload)
            else:
                raise ValueError(f"Unsupported {error_context} export format: {name}")

        _publish_staged_file(stage, destination, overwrite_confirmed=overwrite_confirmed)
        return csv_sha256
    finally:
        stage.unlink(missing_ok=True)


def export_selected_formats(
    targets: Mapping[str, Path],
    confirmed_overwrites: frozenset[Path],
    write_format: Callable[[str, Path, bool], object],
    *,
    logger: logging.Logger,
    error_log_template: str,
) -> tuple[tuple[Path, ...], tuple[str, ...]]:
    """Save independent formats and return their ordered successes/errors.

    A failure in one format must not suppress an independent requested format.
    The caller still owns the Qt outcome/finished signals and thread lifetime.
    """
    saved: list[Path] = []
    errors: list[str] = []
    for name, destination in targets.items():
        try:
            write_format(name, destination, destination in confirmed_overwrites)
            saved.append(destination)
        except Exception as exc:
            logger.exception(error_log_template, name, destination)
            errors.append(f"{name}: {exc}")
    return tuple(saved), tuple(errors)

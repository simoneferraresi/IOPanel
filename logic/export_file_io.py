"""Shared hardware-independent CSV/MAT export and atomic file publication.

The two CT400 export domains retain separate schemas, GUI workers and outcomes.
Both CSV outputs preserve float64 values using a common archival formatting
policy, independent of the physical instrument's measurement accuracy.
"""

from __future__ import annotations

import io
import logging
import os
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Protocol

import numpy as np

# Round-trip IEEE-754 binary64 values; not a statement of instrument accuracy.
CSV_FLOAT_FORMAT = "%.17g"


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
    """Publish a fully written stage without silently overwriting a raced-in file.

    Windows rename refuses an existing destination and works on virtual drives
    that do not implement hard links (e.g. Google Drive for desktop). POSIX
    rename would overwrite, so retain exclusive hard-link publication there.
    Confirmed overwrites continue to use replace on either platform.
    """
    if overwrite_confirmed:
        os.replace(stage, destination)
    elif os.name == "nt":
        os.rename(stage, destination)
    else:
        os.link(stage, destination)


def write_staged_csv_mat(
    name: str,
    destination: Path,
    payload: CsvMatPayload,
    *,
    overwrite_confirmed: bool,
    temp_prefix: str,
    error_context: str,
) -> None:
    """Publish a complete file on the destination filesystem.

    Confirmed replacements use os.replace. For previously absent paths,
    publication is no-clobber: os.rename on Windows and os.link on POSIX.
    Windows rename supports virtual filesystems that cannot create hard links.
    """
    fd, staged_name = tempfile.mkstemp(prefix=temp_prefix, suffix=".tmp", dir=destination.parent)
    stage = Path(staged_name)
    try:
        with os.fdopen(fd, "wb") as raw:
            if name == "CSV":
                if payload.csv_data is None:
                    raise ValueError(f"CSV data was not built for {error_context} export.")
                # NumPy emits one write per row. Text buffering coalesces those
                # writes while flush + fsync below retain durable publication.
                with io.TextIOWrapper(raw, encoding="utf-8", newline="") as stream:
                    np.savetxt(
                        stream,
                        payload.csv_data,
                        delimiter=",",
                        header=payload.csv_header,
                        comments="",
                        fmt=CSV_FLOAT_FORMAT,
                    )
                    stream.flush()
                    os.fsync(stream.buffer.fileno())
            elif name == "MAT":
                # CSV-only exports never need to import SciPy.
                from scipy.io import savemat

                savemat(raw, payload.mat_data, do_compression=True)
                raw.flush()
                os.fsync(raw.fileno())
            else:
                raise ValueError(f"Unsupported {error_context} export format: {name}")

        _publish_staged_file(stage, destination, overwrite_confirmed=overwrite_confirmed)
    finally:
        stage.unlink(missing_ok=True)


def export_selected_formats(
    targets: Mapping[str, Path],
    confirmed_overwrites: frozenset[Path],
    write_format: Callable[[str, Path, bool], None],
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

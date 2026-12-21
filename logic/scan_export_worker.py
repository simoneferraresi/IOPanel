"""One-shot, hardware-independent schema-v2 scan CSV/MAT export worker.

The scan-specific schema and outcome use common atomic file publication.
CSV numeric values are archived at binary64 round-trip precision.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from logic.csv_mat_export_worker import (
    CsvMatExportJob,
    CsvMatExportOutcome,
    CsvMatExportPolicy,
    CsvMatExportWorker,
)
from logic.export_file_io import write_staged_csv_mat
from logic.scan_export import ScanExportPayload

logger = logging.getLogger("LabApp.scan_export_worker")

__all__ = ["ScanExportOutcome", "ScanExportWorker"]


@dataclass(frozen=True, slots=True)
class ScanExportOutcome(CsvMatExportOutcome):
    """Schema-v2 scan export outcome preserving the nominal scan outcome type."""


def _write_staged_format(
    name: str, destination: Path, payload: ScanExportPayload, *, overwrite_confirmed: bool
) -> None:
    """Keep the scan worker entry point while using shared archival CSV precision."""
    write_staged_csv_mat(
        name,
        destination,
        payload,
        overwrite_confirmed=overwrite_confirmed,
        temp_prefix=".iopanel-scan-",
        error_context="scan",
    )


def _dispatch_scan_format(
    name: str, destination: Path, payload: ScanExportPayload, *, overwrite_confirmed: bool
) -> None:
    """Resolve ``_write_staged_format`` dynamically so monkeypatches remain effective."""
    _write_staged_format(name, destination, payload, overwrite_confirmed=overwrite_confirmed)


_SCAN_EXPORT_POLICY = CsvMatExportPolicy[ScanExportPayload, ScanExportOutcome](
    write_format=_dispatch_scan_format,
    outcome_factory=ScanExportOutcome,
    logger=logger,
    error_log_template="%s scan export failed: %s",
    build_error_label="Scan export",
)


class ScanExportWorker(CsvMatExportWorker[ScanExportPayload, ScanExportOutcome]):
    """Build (when deferred) and write the immutable scan export payload off the GUI thread."""

    def __init__(
        self,
        payload: ScanExportPayload | None,
        targets: dict[str, Path],
        confirmed_overwrites: frozenset[Path],
        *,
        payload_builder: Callable[[], ScanExportPayload] | None = None,
    ) -> None:
        if payload is None and payload_builder is None:
            raise ValueError("ScanExportWorker requires either payload or payload_builder.")
        super().__init__(
            CsvMatExportJob(
                targets=targets,
                confirmed_overwrites=confirmed_overwrites,
                payload=payload,
                payload_builder=payload_builder,
            ),
            _SCAN_EXPORT_POLICY,
        )

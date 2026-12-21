"""Hardware-free staged CSV/MAT serialization for completed Power Monitor recordings.

The GUI confirms conflicts and snapshots metadata before creating this worker.
The existing binary64 round-trip CSV policy is now shared with scan exports.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from logic.csv_mat_export_worker import (
    CsvMatExportJob,
    CsvMatExportOutcome,
    CsvMatExportPolicy,
    CsvMatExportWorker,
)
from logic.export_file_io import CsvMatPayload, write_staged_csv_mat

logger = logging.getLogger("LabApp.power_monitor_export_worker")

__all__ = ["PowerMonitorExportOutcome", "PowerMonitorExportWorker"]


@dataclass(frozen=True, slots=True)
class PowerMonitorExportOutcome(CsvMatExportOutcome):
    """Power Monitor export outcome preserving the nominal monitor outcome type."""


def _write_staged_power_monitor_format(
    name: str, destination: Path, payload: CsvMatPayload, *, overwrite_confirmed: bool
) -> None:
    """Keep the monitor worker entry point and its existing file-format policy."""
    write_staged_csv_mat(
        name,
        destination,
        payload,
        overwrite_confirmed=overwrite_confirmed,
        temp_prefix=".iopanel-monitor-",
        error_context="Power Monitor",
    )


def _dispatch_power_monitor_format(
    name: str, destination: Path, payload: CsvMatPayload, *, overwrite_confirmed: bool
) -> None:
    """Resolve ``_write_staged_power_monitor_format`` dynamically so monkeypatches remain effective."""
    _write_staged_power_monitor_format(name, destination, payload, overwrite_confirmed=overwrite_confirmed)


_POWER_MONITOR_EXPORT_POLICY = CsvMatExportPolicy[CsvMatPayload, PowerMonitorExportOutcome](
    write_format=_dispatch_power_monitor_format,
    outcome_factory=PowerMonitorExportOutcome,
    logger=logger,
    error_log_template="Power Monitor %s export failed: %s",
    build_error_label="Power Monitor export",
)


class PowerMonitorExportWorker(CsvMatExportWorker[CsvMatPayload, PowerMonitorExportOutcome]):
    """One shot: write the approved formats from a frozen GUI-created payload."""

    def __init__(
        self,
        payload: CsvMatPayload,
        targets: dict[str, Path],
        confirmed_overwrites: frozenset[Path],
    ) -> None:
        super().__init__(
            CsvMatExportJob(
                targets=targets,
                confirmed_overwrites=confirmed_overwrites,
                payload=payload,
            ),
            _POWER_MONITOR_EXPORT_POLICY,
        )

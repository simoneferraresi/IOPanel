"""One-shot, hardware-independent schema-v2 scan CSV/MAT export worker.

The scan-specific schema and outcome use common atomic file publication.
CSV numeric values are archived at binary64 round-trip precision.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import override

from PySide6.QtCore import Signal, Slot

from logic.export_file_io import export_selected_formats, write_staged_csv_mat
from logic.scan_export import ScanExportPayload
from logic.task_runner import BaseWorker

logger = logging.getLogger("LabApp.scan_export_worker")


@dataclass(frozen=True)
class ScanExportOutcome:
    saved: tuple[Path, ...]
    errors: tuple[str, ...]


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


class ScanExportWorker(BaseWorker):
    """Build (when deferred) and write the immutable scan export payload off the GUI thread."""

    outcome = Signal(object)

    def __init__(
        self,
        payload: ScanExportPayload | None,
        targets: dict[str, Path],
        confirmed_overwrites: frozenset[Path],
        *,
        payload_builder: Callable[[], ScanExportPayload] | None = None,
    ) -> None:
        super().__init__()
        if payload is None and payload_builder is None:
            raise ValueError("ScanExportWorker requires either payload or payload_builder.")
        self._payload = payload
        self._payload_builder = payload_builder
        self._targets = dict(targets)
        self._confirmed_overwrites = confirmed_overwrites

    @override
    @Slot()
    def run(self) -> None:
        try:
            payload = self._payload
            if payload is None:
                assert self._payload_builder is not None
                try:
                    payload = self._payload_builder()
                except Exception as exc:  # noqa: BLE001  # Report payload validation/build errors cleanly to the GUI.
                    logger.warning("Scan export payload build failed: %s", exc)
                    self.outcome.emit(ScanExportOutcome((), (str(exc),)))
                    return

            def write_format(name: str, path: Path, overwrite_confirmed: bool) -> None:
                _write_staged_format(name, path, payload, overwrite_confirmed=overwrite_confirmed)

            saved, errors = export_selected_formats(
                self._targets,
                self._confirmed_overwrites,
                write_format,
                logger=logger,
                error_log_template="%s scan export failed: %s",
            )
            self.outcome.emit(ScanExportOutcome(saved, errors))
        finally:
            self.finished.emit()

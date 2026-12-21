"""Generic QtCore-only one-shot CSV/MAT export worker shared across export domains."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, override

from PySide6.QtCore import Signal, Slot

from logic.export_file_io import CsvMatPayload, export_selected_formats
from logic.task_runner import BaseWorker

__all__ = [
    "CsvMatExportJob",
    "CsvMatExportOutcome",
    "CsvMatExportPolicy",
    "CsvMatExportWorker",
    "StagedCsvMatWriter",
]


@dataclass(frozen=True, slots=True)
class CsvMatExportOutcome:
    """Immutable export result reporting saved output paths and per-format errors."""

    saved: tuple[Path, ...]
    errors: tuple[str, ...]


class StagedCsvMatWriter[PayloadT: CsvMatPayload](Protocol):
    """Callable contract for writing one staged export format."""

    def __call__(
        self,
        name: str,
        destination: Path,
        payload: PayloadT,
        *,
        overwrite_confirmed: bool,
    ) -> object: ...


@dataclass(frozen=True, slots=True)
class CsvMatExportPolicy[PayloadT: CsvMatPayload, OutcomeT]:
    """Domain-specific writer, outcome constructor, and logging templates."""

    write_format: StagedCsvMatWriter[PayloadT]
    outcome_factory: Callable[[tuple[Path, ...], tuple[str, ...]], OutcomeT]
    logger: logging.Logger
    error_log_template: str = "%s export failed: %s"
    build_error_label: str = "Export"


@dataclass(frozen=True, slots=True)
class CsvMatExportJob[PayloadT: CsvMatPayload]:
    """Immutable per-run export inputs for ``CsvMatExportWorker``."""

    targets: Mapping[str, Path]
    confirmed_overwrites: frozenset[Path]
    payload: PayloadT | None = None
    payload_builder: Callable[[], PayloadT] | None = None

    def __post_init__(self) -> None:
        if self.payload is None and self.payload_builder is None:
            raise ValueError("CsvMatExportJob requires either payload or payload_builder.")


class CsvMatExportWorker[PayloadT: CsvMatPayload, OutcomeT](BaseWorker):
    """Build (when deferred) and write immutable CSV/MAT export payloads off the GUI thread."""

    outcome = Signal(object)

    def __init__(
        self,
        job: CsvMatExportJob[PayloadT],
        policy: CsvMatExportPolicy[PayloadT, OutcomeT],
    ) -> None:
        super().__init__()
        self._payload = job.payload
        self._payload_builder = job.payload_builder
        self._targets = dict(job.targets)
        self._confirmed_overwrites = job.confirmed_overwrites
        self._policy = policy

    def _resolve_payload(self) -> PayloadT | None:
        if self._payload is not None:
            return self._payload
        builder = self._payload_builder
        if builder is None:
            raise ValueError("CsvMatExportJob requires either payload or payload_builder.")
        try:
            return builder()
        except Exception as exc:  # noqa: BLE001  # Report payload validation/build errors cleanly to the GUI.
            self._policy.logger.warning("%s payload build failed: %s", self._policy.build_error_label, exc)
            self.outcome.emit(self._policy.outcome_factory((), (str(exc),)))
            return None

    @override
    @Slot()
    def run(self) -> None:
        try:
            payload = self._resolve_payload()
            if payload is None:
                return

            def write_format(name: str, destination: Path, overwrite_confirmed: bool) -> object:
                return self._policy.write_format(
                    name,
                    destination,
                    payload,
                    overwrite_confirmed=overwrite_confirmed,
                )

            saved, errors = export_selected_formats(
                self._targets,
                self._confirmed_overwrites,
                write_format,
                logger=self._policy.logger,
                error_log_template=self._policy.error_log_template,
            )
            self.outcome.emit(self._policy.outcome_factory(saved, errors))
        finally:
            self.finished.emit()

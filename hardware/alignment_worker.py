"""Thin QtCore QObject adapter bridging ``logic.alignment_engine.AlignmentEngine`` to Qt signals/slots."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QThread, Signal, Slot

from hardware.interfaces import AbstractCT400, AbstractPiezo, CT400SafetyIssue
from logic.alignment_engine import AlignmentEngine, AlignmentExecutionHooks
from logic.alignment_models import (
    DEFAULT_BUTT_Z_MAX_DELTA_UM,
    DEFAULT_MAX_CLIMB_STEPS,
    MAX_MAPPING_POINTS,
    MAX_SPIRAL_POINTS,
    AlignmentCancelledError,
    AlignmentSettings,
    MappingResult,
    MappingSettings,
    SpiralSearchSettings,
    estimate_mapping_point_count,
    estimate_spiral_point_count,
    validate_mapping_settings,
)
from logic.laser_power import laser_power_to_mw

if TYPE_CHECKING:
    from config_model import AppConfig

__all__ = [
    "DEFAULT_BUTT_Z_MAX_DELTA_UM",
    "DEFAULT_MAX_CLIMB_STEPS",
    "MAX_MAPPING_POINTS",
    "MAX_SPIRAL_POINTS",
    "AlignmentCancelledError",
    "AlignmentSettings",
    "AlignmentWorker",
    "MappingResult",
    "MappingSettings",
    "SpiralSearchSettings",
    "estimate_mapping_point_count",
    "estimate_spiral_point_count",
    "validate_mapping_settings",
]

logger = logging.getLogger("LabApp.AlignmentWorker")


class _WorkerProgressSink:
    """Forwards ``AlignmentEngine`` progress and completion callbacks onto Qt signals."""

    def __init__(self, worker: AlignmentWorker) -> None:
        self._worker = worker

    def on_progress(self, message: str, power: float, is_final_for_axis: bool) -> None:
        self._worker.progress_updated.emit(message, power, is_final_for_axis)

    def on_alignment_finished(
        self,
        status: str,
        initial_power: float,
        final_power: float,
        initial_positions: dict[str, float] | None,
        final_positions: dict[str, float] | None,
    ) -> None:
        self._worker.alignment_finished.emit(status, initial_power, final_power, initial_positions, final_positions)

    def on_error(self, message: str) -> None:
        self._worker.error_occurred.emit(message)

    def on_mapping_progress(self, percent: int, total_points: int) -> None:
        self._worker.mapping_progress.emit(percent, total_points)

    def on_mapping_result(self, result: MappingResult) -> None:
        self._worker.mapping_result_ready.emit(result)
        self._worker.mapping_finished.emit(result.x_coords_um, result.y_coords_um, result.power_grid_mw)

    def on_safety_uncertain(self, issue: CT400SafetyIssue) -> None:
        self._worker.safety_uncertain.emit(issue)

    def on_operation_finished(self) -> None:
        self._worker.operation_finished.emit()


class AlignmentWorker(QObject):
    """Qt worker executing optical alignment, spiral search, and 2D power mapping off the GUI thread."""

    progress_updated = Signal(str, float, bool)
    alignment_finished = Signal(str, float, float, object, object)
    error_occurred = Signal(str)
    mapping_progress = Signal(int, int)  # percentage, total_points
    mapping_finished = Signal(object, object, object)  # x_coords, y_coords, z_power_grid
    mapping_result_ready = Signal(object)  # MappingResult
    safety_uncertain = Signal(object)
    operation_finished = Signal()

    def __init__(
        self,
        ct400: AbstractCT400,
        piezo_left: AbstractPiezo,
        piezo_right: AbstractPiezo,
        config: AppConfig | None = None,
    ) -> None:
        super().__init__()
        self._running_event = threading.Event()
        self._engine = AlignmentEngine(
            ct400,
            piezo_left,
            piezo_right,
            config=config,
            sink=_WorkerProgressSink(self),
            hooks=AlignmentExecutionHooks(
                sleep_ms=lambda ms: QThread.msleep(ms),
                running_event=self._running_event,
                prepare_laser=lambda settings: self._prepare_laser(settings),
                read_power=lambda num_samples: self._read_power(num_samples),
                shutdown_laser=lambda settings: self._shutdown_laser(settings),
                finish_operation=lambda settings: self._finish_operation(settings),
            ),
        )

    @property
    def ct400(self) -> AbstractCT400:
        return self._engine.ct400

    @ct400.setter
    def ct400(self, value: AbstractCT400) -> None:
        self._engine.ct400 = value

    @property
    def piezo_left(self) -> AbstractPiezo:
        return self._engine.piezo_left

    @piezo_left.setter
    def piezo_left(self, value: AbstractPiezo) -> None:
        self._engine.piezo_left = value

    @property
    def piezo_right(self) -> AbstractPiezo:
        return self._engine.piezo_right

    @piezo_right.setter
    def piezo_right(self, value: AbstractPiezo) -> None:
        self._engine.piezo_right = value

    @property
    def config(self) -> AppConfig | None:
        return self._engine.config

    @config.setter
    def config(self, value: AppConfig | None) -> None:
        self._engine.config = value

    @property
    def is_running(self) -> bool:
        """Whether an alignment, spiral, or mapping operation is currently active."""
        return self._running_event.is_set()

    @property
    def _is_running(self) -> bool:
        return self._running_event.is_set()

    @_is_running.setter
    def _is_running(self, value: bool) -> None:
        if value:
            self._running_event.set()
        else:
            self._running_event.clear()

    @property
    def recovery_required(self) -> bool:
        return self._engine.recovery_required

    @recovery_required.setter
    def recovery_required(self, value: bool) -> None:
        self._engine.recovery_required = value

    @property
    def last_mapping_result(self) -> MappingResult | None:
        return self._engine.last_mapping_result

    @last_mapping_result.setter
    def last_mapping_result(self, value: MappingResult | None) -> None:
        self._engine.last_mapping_result = value

    def begin_operation(self) -> None:
        """Mark an accepted UI operation active before its queued slot runs."""
        self._engine.begin_operation()

    def safety_issue(self) -> CT400SafetyIssue | None:
        """Return the unconfirmed laser-disable safety issue, if recovery is required."""
        return self._engine.safety_issue()

    def clear_safety_issue(self) -> None:
        """Clear unconfirmed laser-disable recovery state after explicit operator recovery."""
        self._engine.clear_safety_issue()

    @Slot()
    def stop(self) -> None:
        """Request cooperative cancellation with zero post-cancel piezo motion."""
        self._engine.stop()

    def _get_laser_power_mw(self, power: float, unit: str) -> float:
        return laser_power_to_mw(power, unit)

    def _prepare_laser(self, settings: AlignmentSettings | MappingSettings) -> None:
        self._engine.prepare_laser(settings)

    def _shutdown_laser(self, settings: AlignmentSettings | MappingSettings) -> None:
        self._engine.shutdown_laser(settings)

    def _read_power(self, num_samples: int) -> float:
        return self._engine.read_power(num_samples)

    def _finish_operation(self, settings: AlignmentSettings | MappingSettings) -> CT400SafetyIssue | None:
        return self._engine.finish_operation(settings)

    @Slot(AlignmentSettings)
    def run_alignment(self, settings: AlignmentSettings) -> None:
        """Run iterative fine hill-climbing alignment."""
        self._engine.run_alignment(settings)

    @Slot(AlignmentSettings, SpiralSearchSettings)
    def run_spiral_alignment(self, align_settings: AlignmentSettings, spiral_settings: SpiralSearchSettings) -> None:
        """Run coarse spiral search followed by fine hill-climbing alignment."""
        self._engine.run_spiral_alignment(align_settings, spiral_settings)

    @Slot(MappingSettings)
    def run_mapping(self, settings: MappingSettings) -> None:
        """Run 2D raster power mapping."""
        self._engine.run_mapping(settings)

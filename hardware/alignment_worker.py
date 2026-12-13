# hardware/alignment_worker.py

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np
from PySide6.QtCore import QObject, QThread, Signal, Slot

from hardware.ct400_types import Detector, Enable, LaserInput
from hardware.interfaces import AbstractCT400, CT400SafetyIssue, is_non_simulated_ct400
from hardware.piezo import PiezoController
from logic.laser_power import (
    DEFAULT_MAX_WAVELENGTH_NM,
    DEFAULT_MIN_WAVELENGTH_NM,
    laser_power_to_mw,
    resolve_safe_disable_parameters,
    validate_wavelength_nm,
)

if TYPE_CHECKING:
    from config_model import AppConfig

logger = logging.getLogger("LabApp.AlignmentWorker")

DEFAULT_BUTT_Z_MAX_DELTA_UM: float = 5.0
DEFAULT_MAX_CLIMB_STEPS: int = 200
MAX_MAPPING_POINTS: int = 10_000
MAX_SPIRAL_POINTS: int = 10_000
_SPIRAL_PROGRESS_INTERVAL_S: float = 0.1
_CLAMP_TOLERANCE_V: float = 1e-6
_VALID_COUPLING_TYPES: tuple[str, str] = ("butt", "top")


def _require_coupling_type(value: str) -> str:
    if value not in _VALID_COUPLING_TYPES:
        raise ValueError(f"coupling_type must be 'butt' or 'top', got {value!r}.")
    return value


class AlignmentCancelledError(Exception):
    """Raised when an operator cancels an active alignment, spiral, or mapping task."""


def _require_finite_positive(value: float, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}.")
    return float(value)


def _require_finite_real(value: float, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}.")
    return float(value)


def _require_positive_int(value: int, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}.")
    return value


def _require_non_negative_int(value: int, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}.")
    return value


def _piezo_volts_per_nm(piezo: PiezoController) -> float:
    raw = getattr(piezo, "volts_per_nm", getattr(piezo, "VOLTS_PER_NM", PiezoController.VOLTS_PER_NM))
    return _require_finite_positive(raw, name="Piezo volts_per_nm")


def estimate_spiral_point_count(radius_um: float, step_um: float) -> int:
    """Estimate point count for an Archimedean spiral without allocating arrays."""
    radius = _require_finite_positive(radius_um, name="Spiral radius_um")
    step = _require_finite_positive(step_um, name="Spiral step_um")
    ratio = radius / step
    if not math.isfinite(ratio):
        raise ValueError(f"Spiral radius_um/step_um ratio overflowed ({radius_um!r} / {step_um!r}).")
    try:
        area_points = math.pi * ratio * ratio
    except OverflowError as exc:
        raise ValueError(f"Spiral point count overflowed for radius_um={radius_um!r}, step_um={step_um!r}.") from exc
    if not math.isfinite(area_points):
        raise ValueError(f"Spiral point count overflowed for radius_um={radius_um!r}, step_um={step_um!r}.")
    return max(1, math.ceil(area_points) + 1)


def estimate_mapping_point_count(
    x_min_nm: float,
    x_max_nm: float,
    x_step_nm: float,
    y_min_nm: float,
    y_max_nm: float,
    y_step_nm: float,
) -> int:
    """Validate mapping bounds/steps and return exact grid point count without allocating."""
    x_min = _require_finite_real(x_min_nm, name="x_min_nm")
    x_max = _require_finite_real(x_max_nm, name="x_max_nm")
    x_step = _require_finite_positive(x_step_nm, name="x_step_nm")
    y_min = _require_finite_real(y_min_nm, name="y_min_nm")
    y_max = _require_finite_real(y_max_nm, name="y_max_nm")
    y_step = _require_finite_positive(y_step_nm, name="y_step_nm")

    if x_min > x_max:
        raise ValueError(f"Mapping X minimum ({x_min:g} nm) must be <= X maximum ({x_max:g} nm).")
    if y_min > y_max:
        raise ValueError(f"Mapping Y/Z minimum ({y_min:g} nm) must be <= maximum ({y_max:g} nm).")

    x_span = x_max - x_min
    y_span = y_max - y_min
    if not math.isfinite(x_span):
        raise ValueError(f"Mapping X span overflowed ({x_min:g}..{x_max:g} nm).")
    if not math.isfinite(y_span):
        raise ValueError(f"Mapping Y/Z span overflowed ({y_min:g}..{y_max:g} nm).")

    x_ratio = x_span / x_step
    y_ratio = y_span / y_step
    if not math.isfinite(x_ratio):
        raise ValueError(f"Mapping X point count overflowed ({x_span:g} / {x_step:g}).")
    if not math.isfinite(y_ratio):
        raise ValueError(f"Mapping Y/Z point count overflowed ({y_span:g} / {y_step:g}).")

    nx = math.floor(x_ratio) + 1
    ny = math.floor(y_ratio) + 1
    return nx * ny


@dataclass
class SpiralSearchSettings:
    """Holds parameters for the coarse spiral search."""

    radius_um: float = 5.0  # Search radius in micrometers
    step_um: float = 0.5  # The distance between points on the spiral path in micrometers
    max_points: int = MAX_SPIRAL_POINTS

    def __post_init__(self) -> None:
        self.radius_um = _require_finite_positive(self.radius_um, name="Spiral radius_um")
        self.step_um = _require_finite_positive(self.step_um, name="Spiral step_um")
        self.max_points = _require_positive_int(self.max_points, name="Spiral max_points")
        estimated = estimate_spiral_point_count(self.radius_um, self.step_um)
        if estimated > self.max_points:
            raise ValueError(
                f"Spiral search with radius={self.radius_um:g} µm and step={self.step_um:g} µm "
                f"requires ~{estimated:,} points, exceeding the safety limit of {self.max_points:,} points."
            )


@dataclass
class AlignmentSettings:
    """Holds all parameters for an alignment task."""

    # Laser settings
    laser_wavelength_nm: float
    laser_power: float
    power_unit: str  # "mW" or "dBm"
    input_port: int

    # Algorithm settings
    iterations: int
    step_nm: float
    samples_per_point: int
    coupling_type: str  # "butt" or "top"
    settling_time_ms: int = 100
    butt_z_max_delta_um: float = DEFAULT_BUTT_Z_MAX_DELTA_UM
    butt_z_max_delta_v: float | None = None
    max_climb_steps: int = DEFAULT_MAX_CLIMB_STEPS

    def __post_init__(self) -> None:
        self.iterations = _require_positive_int(self.iterations, name="Alignment iterations")
        self.step_nm = _require_finite_positive(self.step_nm, name="Alignment step_nm")
        self.samples_per_point = _require_positive_int(self.samples_per_point, name="samples_per_point")
        self.coupling_type = _require_coupling_type(self.coupling_type)
        self.settling_time_ms = _require_non_negative_int(self.settling_time_ms, name="settling_time_ms")
        self.butt_z_max_delta_um = _require_finite_positive(self.butt_z_max_delta_um, name="butt_z_max_delta_um")
        if self.butt_z_max_delta_v is not None:
            self.butt_z_max_delta_v = _require_finite_positive(self.butt_z_max_delta_v, name="butt_z_max_delta_v")
        self.max_climb_steps = _require_positive_int(self.max_climb_steps, name="max_climb_steps")


@dataclass
class MappingSettings:
    """Holds all parameters for a 2D power mapping task."""

    # Laser settings (needed to turn on the laser)
    laser_wavelength_nm: float
    laser_power: float
    power_unit: str  # "mW" or "dBm"
    input_port: int

    # Mapping geometry
    x_min_nm: float
    x_max_nm: float
    x_step_nm: float
    y_min_nm: float
    y_max_nm: float
    y_step_nm: float

    # Algorithm settings
    samples_per_point: int
    stage_to_map: str  # "left" or "right"
    settling_time_ms: int = 100
    coupling_type: str = "top"  # "butt" or "top"
    max_points: int = MAX_MAPPING_POINTS

    def __post_init__(self) -> None:
        validate_mapping_settings(self)


def validate_mapping_settings(settings: MappingSettings) -> int:
    """Validate mapping bounds, steps, stage, and bounded grid point count."""
    if settings.stage_to_map not in {"left", "right"}:
        raise ValueError(f"stage_to_map must be 'left' or 'right', got {settings.stage_to_map!r}.")
    _require_coupling_type(settings.coupling_type)
    _require_positive_int(settings.samples_per_point, name="samples_per_point")
    _require_non_negative_int(settings.settling_time_ms, name="settling_time_ms")
    max_points = _require_positive_int(settings.max_points, name="Mapping max_points")
    total_points = estimate_mapping_point_count(
        settings.x_min_nm,
        settings.x_max_nm,
        settings.x_step_nm,
        settings.y_min_nm,
        settings.y_max_nm,
        settings.y_step_nm,
    )
    if total_points > max_points:
        raise ValueError(
            f"Mapping grid requires {total_points:,} points, exceeding the safety limit of {max_points:,} points."
        )
    return total_points


@dataclass(frozen=True)
class MappingResult:
    """Structured 2D power mapping output with actual clamped voltages and clamp mask."""

    axes: tuple[str, str]
    x_coords_um: np.ndarray
    y_coords_um: np.ndarray
    nominal_x_coords_um: np.ndarray
    nominal_y_coords_um: np.ndarray
    actual_axis1_voltages: np.ndarray
    actual_axis2_voltages: np.ndarray
    clamped_mask: np.ndarray
    power_grid_mw: np.ndarray


class AlignmentWorker(QObject):
    """
    Worker to perform iterative optical alignment using piezo stages and a power meter.
    Runs in a separate thread to avoid blocking the GUI.
    """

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
        piezo_left: PiezoController,
        piezo_right: PiezoController,
        config: AppConfig | None = None,
    ):
        super().__init__()
        self.ct400 = ct400
        self.piezo_left = piezo_left
        self.piezo_right = piezo_right
        self.config = config
        self._running_event = threading.Event()
        self.recovery_required = False
        self._last_safety_issue: CT400SafetyIssue | None = None
        self.last_mapping_result: MappingResult | None = None

    @property
    def _is_running(self) -> bool:
        return self._running_event.is_set()

    @_is_running.setter
    def _is_running(self, value: bool) -> None:
        if value:
            self._running_event.set()
        else:
            self._running_event.clear()

    def _check_running(self, message: str = "Alignment cancelled by user.") -> None:
        if not self._running_event.is_set():
            raise AlignmentCancelledError(message)

    def begin_operation(self):
        """Mark an accepted UI operation active before its queued slot runs."""
        self._running_event.set()
        self.recovery_required = False
        self._last_safety_issue = None

    def safety_issue(self) -> CT400SafetyIssue | None:
        """Return the unconfirmed laser-disable safety issue, if recovery is required."""
        if not self.recovery_required or not is_non_simulated_ct400(self.ct400):
            return None
        return self._last_safety_issue

    def clear_safety_issue(self) -> None:
        """Clear unconfirmed laser-disable recovery state after explicit operator recovery."""
        self.recovery_required = False
        self._last_safety_issue = None

    @staticmethod
    def _stage_axes_for_2d(stage: str, coupling_type: str) -> tuple[str, str]:
        """Return the two safe 2D sweep axes for a stage.

        In butt-coupling mode, the left stage sweeps ('x', 'z') to match
        `_align_stage`'s `['z', 'x']` restriction and never sweeps axial 'y'.
        """
        if coupling_type == "butt" and stage == "left":
            return ("x", "z")
        return ("x", "y")

    def _butt_z_max_delta_v(self, piezo: PiezoController, settings: AlignmentSettings) -> float:
        """Return maximum allowed voltage travel along Z from starting voltage in butt mode."""
        if settings.butt_z_max_delta_v is not None:
            return float(settings.butt_z_max_delta_v)
        return float(settings.butt_z_max_delta_um) * 1000.0 * _piezo_volts_per_nm(piezo)

    def _snapshot_positions(self) -> dict[str, float]:
        return {
            "left_x": self.piezo_left.get_voltage("x"),
            "left_y": self.piezo_left.get_voltage("y"),
            "left_z": self.piezo_left.get_voltage("z"),
            "right_x": self.piezo_right.get_voltage("x"),
            "right_y": self.piezo_right.get_voltage("y"),
            "right_z": self.piezo_right.get_voltage("z"),
        }

    def _finish_operation(self, settings: AlignmentSettings | MappingSettings):
        """Attempt selected-input cleanup before publishing operation completion."""
        safety_issue: CT400SafetyIssue | None = None
        disable_error: Exception | None = None
        try:
            self._shutdown_laser(settings)
        except Exception as exc:
            disable_error = exc
            logger.exception("Alignment laser disable could not be confirmed.")
            if is_non_simulated_ct400(self.ct400):
                try:
                    laser_input: LaserInput | None = LaserInput(settings.input_port)
                except (TypeError, ValueError):
                    laser_input = None
                safety_issue = CT400SafetyIssue(
                    device=self.ct400,
                    laser_input=laser_input,
                    reason=f"Auto-Alignment could not confirm completion of its final laser-disable command: {exc}",
                    failed_stages=("alignment_laser_disable",),
                    cleanup_failed=True,
                    source="alignment",
                )
        finally:
            self._last_safety_issue = safety_issue
            self.recovery_required = safety_issue is not None
            self._running_event.clear()
            if safety_issue is not None:
                self.safety_uncertain.emit(safety_issue)
            if disable_error is not None:
                self.error_occurred.emit(
                    f"Laser disable could not be confirmed for input {settings.input_port}: {disable_error}"
                )
            self.operation_finished.emit()

    @Slot(AlignmentSettings, SpiralSearchSettings)
    def run_spiral_alignment(self, align_settings: AlignmentSettings, spiral_settings: SpiralSearchSettings):
        """
        Performs a coarse spiral search to find the approximate peak, then runs
        a fine-grained hill-climbing alignment from that point.
        """
        logger.info("Starting spiral alignment workflow...")
        try:
            self._check_running("Spiral alignment cancelled before start.")
            _require_coupling_type(align_settings.coupling_type)
            # Re-validate spiral settings in case fields were mutated after construction.
            spiral_settings.__post_init__()

            # Snapshot true pre-alignment positions BEFORE any laser or stage motion.
            initial_positions = self._snapshot_positions()
            z_origins = {"left": initial_positions["left_z"], "right": initial_positions["right_z"]}

            self._prepare_laser(align_settings)
            self._check_running("Spiral alignment cancelled after laser enable.")
            initial_power = self._read_power(align_settings.samples_per_point)

            # Phase 1: Coarse Spiral Search on BOTH stages
            for piezo, name, stage in (
                (self.piezo_left, "Left", "left"),
                (self.piezo_right, "Right", "right"),
            ):
                self._check_running("Cancelled during spiral search prep.")
                axes = self._stage_axes_for_2d(stage, align_settings.coupling_type)
                z_max_delta_v = (
                    self._butt_z_max_delta_v(piezo, align_settings)
                    if align_settings.coupling_type == "butt" and "z" in axes
                    else None
                )
                self.progress_updated.emit(f"Spiral Search: {name} Stage...", math.nan, False)
                best_a1_v, best_a2_v = self._find_coarse_peak_spiral(
                    piezo,
                    spiral_settings,
                    align_settings.samples_per_point,
                    axes=axes,
                    z_origin_v=z_origins[stage] if z_max_delta_v is not None else None,
                    z_max_delta_v=z_max_delta_v,
                )

                # Never move piezos after cancellation (BLIND-006).
                self._check_running("Cancelled after spiral search; skipping peak move.")
                piezo.set_voltage(axes[0], best_a1_v)
                self._check_running("Cancelled during spiral peak move.")
                piezo.set_voltage(axes[1], best_a2_v)
                QThread.msleep(100)
                self._check_running("Cancelled while settling on spiral peak.")
                power = self._read_power(align_settings.samples_per_point)
                self.progress_updated.emit(f"Spiral Found Peak at {power:.2f} dBm", power, False)

            # Phase 2: Fine-grained Hill-Climbing Alignment
            logger.info("Spiral search complete. Starting fine-grained alignment.")
            for i in range(align_settings.iterations):
                self._check_running("Cancelled during fine alignment.")
                self.progress_updated.emit(
                    f"Fine Tune {i + 1}/{align_settings.iterations}: Left Stage", math.nan, False
                )
                self._align_stage(self.piezo_left, align_settings, stage="left", z_origin_v=z_origins["left"])

                self._check_running("Cancelled during fine alignment.")
                self.progress_updated.emit(
                    f"Fine Tune {i + 1}/{align_settings.iterations}: Right Stage", math.nan, False
                )
                self._align_stage(self.piezo_right, align_settings, stage="right", z_origin_v=z_origins["right"])

            self._check_running("Cancelled before recording final spiral alignment position.")
            final_power = self._read_power(align_settings.samples_per_point)
            final_positions = self._snapshot_positions()
            self.alignment_finished.emit(
                "Alignment successful",
                initial_power,
                final_power,
                initial_positions,
                final_positions,
            )

        except AlignmentCancelledError as e:
            logger.warning("Spiral alignment workflow interrupted: %s", e)
            self.alignment_finished.emit("Alignment cancelled", math.nan, math.nan, None, None)
        except Exception as e:
            logger.exception("An error occurred during spiral alignment.")
            self.error_occurred.emit(f"Error during spiral alignment: {e}")
        finally:
            self._finish_operation(align_settings)

    def _find_coarse_peak_spiral(
        self,
        piezo: PiezoController,
        settings: SpiralSearchSettings,
        samples_per_point: int,
        *,
        axes: tuple[str, str] | None = None,
        coupling_type: str | None = None,
        z_origin_v: float | None = None,
        z_max_delta_v: float | None = None,
    ) -> tuple[float, float]:
        """
        Performs an expanding spiral scan to find the location of highest power.
        Returns the (voltage_axis1, voltage_axis2) of the best position found.
        """
        settings.__post_init__()
        if axes is None:
            if coupling_type == "butt" and piezo is self.piezo_left:
                axes = ("x", "z")
            else:
                axes = ("x", "y")
        axis1, axis2 = axes
        volts_per_nm = _piezo_volts_per_nm(piezo)

        initial_a1_v = piezo.get_voltage(axis1)
        initial_a2_v = piezo.get_voltage(axis2)
        a1_min_v = piezo.get_min_voltage(axis1)
        a1_max_v = piezo.get_max_voltage(axis1)
        a2_min_v = piezo.get_min_voltage(axis2)
        a2_max_v = piezo.get_max_voltage(axis2)

        if z_max_delta_v is not None:
            if axis1 == "z":
                origin = initial_a1_v if z_origin_v is None else z_origin_v
                a1_min_v = max(a1_min_v, origin - z_max_delta_v)
                a1_max_v = min(a1_max_v, origin + z_max_delta_v)
            if axis2 == "z":
                origin = initial_a2_v if z_origin_v is None else z_origin_v
                a2_min_v = max(a2_min_v, origin - z_max_delta_v)
                a2_max_v = min(a2_max_v, origin + z_max_delta_v)

        logger.info(
            "Starting spiral scan on %s axes=(%s,%s) from V=(%.2f, %.2f)",
            piezo.port,
            axis1,
            axis2,
            initial_a1_v,
            initial_a2_v,
        )

        max_power = float("-inf")
        best_a1_v, best_a2_v = initial_a1_v, initial_a2_v

        self._check_running("Spiral scan cancelled before initial read.")
        power = self._read_power(samples_per_point)
        if math.isfinite(power):
            max_power = power

        radius = 0.0
        theta = 0.0
        point_num = 0
        last_progress_emit = 0.0
        max_radius_nm = settings.radius_um * 1000.0
        step_nm = settings.step_um * 1000.0

        while radius <= max_radius_nm and point_num < settings.max_points:
            self._check_running("Spiral scan cancelled by user.")
            offset1_nm = radius * math.cos(theta)
            offset2_nm = radius * math.sin(theta)

            target_a1_v = initial_a1_v + (offset1_nm * volts_per_nm)
            target_a2_v = initial_a2_v + (offset2_nm * volts_per_nm)

            clamped_a1_v = max(a1_min_v, min(a1_max_v, target_a1_v))
            clamped_a2_v = max(a2_min_v, min(a2_max_v, target_a2_v))

            self._check_running("Spiral scan cancelled before stage move.")
            piezo.set_voltage(axis1, clamped_a1_v)
            self._check_running("Spiral scan cancelled during stage move.")
            piezo.set_voltage(axis2, clamped_a2_v)
            QThread.msleep(50)
            self._check_running("Spiral scan cancelled while settling.")

            power = self._read_power(samples_per_point)
            now = time.monotonic()
            improved = math.isfinite(power) and power > max_power
            if improved:
                max_power = power
                best_a1_v, best_a2_v = clamped_a1_v, clamped_a2_v
                logger.debug(
                    "New spiral max power: %.2f dBm at V(%s,%s)=(%.2f, %.2f)",
                    max_power,
                    axis1,
                    axis2,
                    best_a1_v,
                    best_a2_v,
                )

            if point_num == 0 or improved or (now - last_progress_emit) >= _SPIRAL_PROGRESS_INTERVAL_S:
                self.progress_updated.emit(f"Spiraling on {piezo.port} ({axis1}/{axis2})...", power, False)
                last_progress_emit = now

            point_num += 1
            if radius > 0.0:
                theta += step_nm / radius
            else:
                theta += math.pi / 4.0

            radius = step_nm * theta / (2.0 * math.pi)

        self._check_running("Spiral scan cancelled before returning peak.")
        logger.info(
            "Spiral scan on %s complete (%d points). Best power %.2f dBm at V(%s,%s)=(%.2f, %.2f)",
            piezo.port,
            point_num,
            max_power,
            axis1,
            axis2,
            best_a1_v,
            best_a2_v,
        )
        return best_a1_v, best_a2_v

    @Slot()
    def stop(self):
        logger.info("Alignment worker stop requested.")
        self._running_event.clear()

    def _get_laser_power_mw(self, power: float, unit: str) -> float:
        """Validate and convert laser power to bounded finite mW."""
        return laser_power_to_mw(power, unit)

    def _prepare_laser(self, settings: AlignmentSettings | MappingSettings):
        """Turns the laser on with the specified settings."""
        logger.info("Worker preparing laser for operation...")
        min_wl = self.config.scan_defaults.min_wavelength_nm if self.config is not None else DEFAULT_MIN_WAVELENGTH_NM
        max_wl = self.config.scan_defaults.max_wavelength_nm if self.config is not None else DEFAULT_MAX_WAVELENGTH_NM
        wavelength_nm = validate_wavelength_nm(
            settings.laser_wavelength_nm,
            min_wavelength_nm=min_wl,
            max_wavelength_nm=max_wl,
            field_name="Alignment laser wavelength",
        )
        power_mw = self._get_laser_power_mw(settings.laser_power, settings.power_unit)
        laser_input = LaserInput(settings.input_port)
        self.ct400.cmd_laser(
            laser_input=laser_input,
            enable=Enable.ENABLE,
            wavelength=wavelength_nm,
            power=power_mw,
        )
        # Give the laser a moment to stabilize after enabling
        QThread.msleep(200)
        logger.info("Laser enabled at %s nm, %.2f mW.", wavelength_nm, power_mw)

    def _shutdown_laser(self, settings: AlignmentSettings | MappingSettings):
        """Turns the laser off using validated safe parking parameters."""
        logger.info("Worker shutting down laser...")
        disable_params = resolve_safe_disable_parameters(
            self.config.scan_defaults if self.config is not None else None,
            active_wavelength_nm=settings.laser_wavelength_nm,
        )
        self.ct400.cmd_laser(
            laser_input=LaserInput(settings.input_port),
            enable=Enable.DISABLE,
            wavelength=disable_params.wavelength_nm,
            power=disable_params.power_mw,
        )
        logger.info("Laser disabled.")

    @Slot(AlignmentSettings)
    def run_alignment(self, settings: AlignmentSettings):
        initial_power = math.nan
        try:
            self._check_running("Alignment cancelled before start.")
            _require_coupling_type(settings.coupling_type)
            initial_positions = self._snapshot_positions()
            z_origins = {"left": initial_positions["left_z"], "right": initial_positions["right_z"]}

            self._prepare_laser(settings)
            self._check_running("Alignment cancelled after laser enable.")
            initial_power = self._read_power(settings.samples_per_point)

            for i in range(settings.iterations):
                self._check_running("Alignment cancelled by user.")
                self.progress_updated.emit(
                    f"Iteration {i + 1}/{settings.iterations}: Aligning Left Stage...", math.nan, False
                )
                self._align_stage(self.piezo_left, settings, stage="left", z_origin_v=z_origins["left"])

                self._check_running("Alignment cancelled by user.")
                self.progress_updated.emit(
                    f"Iteration {i + 1}/{settings.iterations}: Aligning Right Stage...", math.nan, False
                )
                self._align_stage(self.piezo_right, settings, stage="right", z_origin_v=z_origins["right"])

            self._check_running("Alignment cancelled before final readout.")
            final_power = self._read_power(settings.samples_per_point)
            final_positions = self._snapshot_positions()
            self.alignment_finished.emit(
                "Alignment successful", initial_power, final_power, initial_positions, final_positions
            )

        except AlignmentCancelledError:
            self.alignment_finished.emit("Alignment cancelled", math.nan, math.nan, None, None)
        except Exception as e:
            logger.exception("An error occurred during alignment.")
            self.alignment_finished.emit(f"Error: {e}", math.nan, math.nan, None, None)
        finally:
            self._finish_operation(settings)

    def _align_stage(
        self,
        piezo: PiezoController,
        settings: AlignmentSettings,
        *,
        stage: str | None = None,
        z_origin_v: float | None = None,
    ):
        """Performs the hill-climbing algorithm on a single piezo stage."""
        is_left = (stage == "left") if stage is not None else (piezo == self.piezo_left)
        axes_to_align = ("z", "x") if (settings.coupling_type == "butt" and is_left) else ("y", "x")

        for axis in axes_to_align:
            self._check_running("Alignment cancelled before axis climb.")
            self.progress_updated.emit(f"Aligning {piezo.port} Axis-{axis}...", math.nan, False)
            self._climb_hill(
                piezo,
                axis,
                settings,
                z_origin_v=z_origin_v if axis == "z" else None,
            )

    def _climb_hill(
        self,
        piezo: PiezoController,
        axis: str,
        settings: AlignmentSettings,
        *,
        z_origin_v: float | None = None,
    ):
        """Single-axis hill climbing with butt-Z travel limits and zero post-cancel motion."""
        self._check_running(f"Climb for {axis}-axis cancelled before start.")
        start_pos_v = piezo.get_voltage(axis)
        origin_v = start_pos_v if z_origin_v is None else z_origin_v
        volts_per_nm = _piezo_volts_per_nm(piezo)
        enforce_butt_z_limit = settings.coupling_type == "butt" and axis == "z"
        max_delta_v = self._butt_z_max_delta_v(piezo, settings) if enforce_butt_z_limit else None

        initial_power = self._read_power(settings.samples_per_point)
        absolute_max_power = initial_power if math.isfinite(initial_power) else float("-inf")
        absolute_max_pos_v = piezo.get_voltage(axis)
        logger.debug(
            "Starting %s-axis climb. Initial power: %.3f dBm at %.3f V",
            axis,
            initial_power,
            absolute_max_pos_v,
        )
        self.progress_updated.emit(f"Starting {axis}-axis climb...", initial_power, False)

        for direction in (1, -1):
            self._check_running(f"Climb for {axis}-axis cancelled before direction {direction:+d}.")

            # Reset to best known position before exploring the opposite direction.
            piezo.set_voltage(axis, absolute_max_pos_v)
            QThread.msleep(50)
            self._check_running(f"Climb for {axis}-axis cancelled while resetting to best position.")

            power_to_beat = self._read_power(settings.samples_per_point)
            logger.debug("Climbing in direction: %+d from power %.3f dBm", direction, power_to_beat)

            steps_taken = 0
            while self._running_event.is_set():
                if steps_taken >= settings.max_climb_steps:
                    logger.warning(
                        "Max climb step cap (%d) reached on %s-axis (direction %+d); stopping climb.",
                        settings.max_climb_steps,
                        axis,
                        direction,
                    )
                    break

                current_v = piezo.get_voltage(axis)
                next_v = current_v + (direction * settings.step_nm * volts_per_nm)
                if max_delta_v is not None and abs(next_v - origin_v) > (max_delta_v + 1e-9):
                    logger.warning(
                        "Butt-coupling Z travel safety limit (%.3f V from start %.3f V) reached on %s; "
                        "stopping climb in direction %+d.",
                        max_delta_v,
                        origin_v,
                        piezo.port,
                        direction,
                    )
                    self.progress_updated.emit(
                        f"Butt Z safety limit reached on {piezo.port} ({current_v:.2f} V).",
                        power_to_beat,
                        False,
                    )
                    break

                self._check_running(f"Climb for {axis}-axis cancelled before step.")
                piezo.move_nm(axis, direction * settings.step_nm)
                steps_taken += 1
                QThread.msleep(settings.settling_time_ms)
                self._check_running(f"Climb for {axis}-axis cancelled during settling.")

                after_v = piezo.get_voltage(axis)
                current_power = self._read_power(settings.samples_per_point)
                self.progress_updated.emit(f"Climbing {axis}-axis...", current_power, False)

                if math.isfinite(current_power) and current_power > absolute_max_power:
                    absolute_max_power = current_power
                    absolute_max_pos_v = after_v
                    logger.debug(
                        "New ABSOLUTE max power: %.3f dBm at %.3f V",
                        absolute_max_power,
                        absolute_max_pos_v,
                    )

                if abs(after_v - current_v) <= 1e-9:
                    logger.debug(
                        "Axis %s reached rail/no-op at %.3f V; stopping direction %+d.", axis, after_v, direction
                    )
                    break

                if math.isfinite(current_power) and (
                    not math.isfinite(power_to_beat) or current_power > (power_to_beat + 0.005)
                ):
                    power_to_beat = current_power
                else:
                    logger.debug("Power stabilized in direction %+d. Moving to next.", direction)
                    break

        # Move to best position ONLY on normal (non-cancelled) completion.
        self._check_running(f"Climb for {axis}-axis was cancelled; halting stage without repositioning.")
        logger.info(
            "Finished %s-axis climb. Setting to absolute best position: %.3f V for max power %.3f dBm",
            axis,
            absolute_max_pos_v,
            absolute_max_power,
        )
        piezo.set_voltage(axis, absolute_max_pos_v)
        QThread.msleep(settings.settling_time_ms)
        self._check_running(f"Climb for {axis}-axis cancelled during final settle.")
        final_power = self._read_power(settings.samples_per_point)
        self.progress_updated.emit(f"Finished {axis}-axis climb.", final_power, True)

    def _read_power(self, num_samples: int) -> float:
        """Read optical power (dBm) from CT400, averaging multi-sample reads in linear mW."""
        self._check_running("Power read cancelled by user.")
        if num_samples <= 1:
            return float(self.ct400.get_all_powers().detectors[Detector.DE_1])

        linear_samples_mw: list[float] = []
        for _ in range(num_samples):
            self._check_running("Power averaging cancelled by user.")
            sample_dbm = float(self.ct400.get_all_powers().detectors[Detector.DE_1])
            if sample_dbm == float("-inf"):
                linear_samples_mw.append(0.0)
            elif math.isfinite(sample_dbm):
                if sample_dbm > 3000.0:
                    raise ValueError(f"Unphysical optical power reading: {sample_dbm} dBm")
                linear_mw = math.pow(10.0, sample_dbm / 10.0)
                if math.isfinite(linear_mw) and linear_mw >= 0.0:
                    linear_samples_mw.append(linear_mw)
            QThread.msleep(20)

        self._check_running("Power averaging cancelled by user.")
        if not linear_samples_mw:
            return math.nan
        mean_mw = float(np.mean(linear_samples_mw))
        if not math.isfinite(mean_mw) or mean_mw <= 0.0:
            return float("-inf")
        return float(10.0 * math.log10(mean_mw))

    @Slot(MappingSettings)
    def run_mapping(self, settings: MappingSettings):
        """Performs a 2D raster scan to generate a power map."""
        logger.info("Starting power mapping with settings: %s", settings)
        cancelled = False
        restored = False
        piezo_to_use: PiezoController | None = None
        axes: tuple[str, str] | None = None
        initial_a1_v: float | None = None
        initial_a2_v: float | None = None
        self.last_mapping_result = None
        try:
            self._check_running("Mapping cancelled before start.")
            total_points = validate_mapping_settings(settings)
            self._prepare_laser(settings)
            self._check_running("Mapping cancelled after laser enable.")

            piezo_to_use = self.piezo_left if settings.stage_to_map == "left" else self.piezo_right
            axes = self._stage_axes_for_2d(settings.stage_to_map, settings.coupling_type)
            axis1, axis2 = axes
            volts_per_nm = _piezo_volts_per_nm(piezo_to_use)

            a1_min_v = piezo_to_use.get_min_voltage(axis1)
            a1_max_v = piezo_to_use.get_max_voltage(axis1)
            a2_min_v = piezo_to_use.get_min_voltage(axis2)
            a2_max_v = piezo_to_use.get_max_voltage(axis2)
            logger.info(
                "Voltage Limits: %s=[%.2f, %.2f], %s=[%.2f, %.2f]",
                axis1.upper(),
                a1_min_v,
                a1_max_v,
                axis2.upper(),
                a2_min_v,
                a2_max_v,
            )

            nx = math.floor((settings.x_max_nm - settings.x_min_nm) / settings.x_step_nm) + 1
            ny = math.floor((settings.y_max_nm - settings.y_min_nm) / settings.y_step_nm) + 1
            x_range_nm = settings.x_min_nm + np.arange(nx, dtype=np.float64) * settings.x_step_nm
            y_range_nm = settings.y_min_nm + np.arange(ny, dtype=np.float64) * settings.y_step_nm
            if nx == 0 or ny == 0:
                raise ValueError("Mapping grid is empty; check range bounds and steps.")

            power_grid = np.zeros((nx, ny), dtype=np.float64)
            actual_a1_v_grid = np.zeros((nx, ny), dtype=np.float64)
            actual_a2_v_grid = np.zeros((nx, ny), dtype=np.float64)
            clamped_mask = np.zeros((nx, ny), dtype=bool)
            actual_a1_coords_um = np.zeros(nx, dtype=np.float64)
            actual_a2_coords_um = np.zeros(ny, dtype=np.float64)

            points_done = 0
            last_emitted_percent = -1
            clamped_count = 0

            initial_a1_v = piezo_to_use.get_voltage(axis1)
            initial_a2_v = piezo_to_use.get_voltage(axis2)
            logger.info(
                "Mapping started on %s (%s/%s). Initial position: %s=%.3fV, %s=%.3fV",
                settings.stage_to_map,
                axis1.upper(),
                axis2.upper(),
                axis1.upper(),
                initial_a1_v,
                axis2.upper(),
                initial_a2_v,
            )

            for i, x_offset_nm in enumerate(x_range_nm):
                target_a1_v = initial_a1_v + (float(x_offset_nm) * volts_per_nm)
                clamped_a1_v = max(a1_min_v, min(a1_max_v, target_a1_v))
                a1_clamped = abs(clamped_a1_v - target_a1_v) > _CLAMP_TOLERANCE_V
                actual_a1_coords_um[i] = (clamped_a1_v - initial_a1_v) / volts_per_nm / 1000.0

                for j, y_offset_nm in enumerate(y_range_nm):
                    self._check_running("Mapping cancelled by user.")

                    target_a2_v = initial_a2_v + (float(y_offset_nm) * volts_per_nm)
                    clamped_a2_v = max(a2_min_v, min(a2_max_v, target_a2_v))
                    a2_clamped = abs(clamped_a2_v - target_a2_v) > _CLAMP_TOLERANCE_V
                    actual_a2_coords_um[j] = (clamped_a2_v - initial_a2_v) / volts_per_nm / 1000.0

                    is_clamped = a1_clamped or a2_clamped
                    if is_clamped:
                        clamped_count += 1
                        if clamped_count == 1:
                            logger.warning(
                                "Mapping target voltage out of range; clamping (%s=%.2f->%.2fV, %s=%.2f->%.2fV). "
                                "Further clamp events will be summarized on completion.",
                                axis1.upper(),
                                target_a1_v,
                                clamped_a1_v,
                                axis2.upper(),
                                target_a2_v,
                                clamped_a2_v,
                            )

                    self._check_running("Mapping cancelled before axis-1 move.")
                    piezo_to_use.set_voltage(axis1, clamped_a1_v)
                    self._check_running("Mapping cancelled before axis-2 move.")
                    piezo_to_use.set_voltage(axis2, clamped_a2_v)
                    QThread.msleep(settings.settling_time_ms)
                    self._check_running("Mapping cancelled while settling.")

                    power_val = self._read_power(settings.samples_per_point)
                    power_grid[i, j] = power_val
                    actual_a1_v_grid[i, j] = clamped_a1_v
                    actual_a2_v_grid[i, j] = clamped_a2_v
                    clamped_mask[i, j] = is_clamped

                    points_done += 1
                    progress_percent = int(100 * points_done / total_points)
                    if progress_percent != last_emitted_percent or points_done == total_points:
                        self.mapping_progress.emit(progress_percent, total_points)
                        last_emitted_percent = progress_percent

            self._check_running("Mapping cancelled before restoring initial position.")
            if clamped_count > 0:
                logger.warning("Mapping clamped %d/%d point(s) to piezo voltage limits.", clamped_count, total_points)

            logger.info("Mapping scan complete. Returning to initial position.")
            piezo_to_use.set_voltage(axis1, initial_a1_v)
            piezo_to_use.set_voltage(axis2, initial_a2_v)
            restored = True

            power_grid_mw = np.power(10.0, power_grid / 10.0)
            nominal_x_coords_um = x_range_nm / 1000.0
            nominal_y_coords_um = y_range_nm / 1000.0
            mapping_result = MappingResult(
                axes=axes,
                x_coords_um=actual_a1_coords_um,
                y_coords_um=actual_a2_coords_um,
                nominal_x_coords_um=nominal_x_coords_um,
                nominal_y_coords_um=nominal_y_coords_um,
                actual_axis1_voltages=actual_a1_v_grid,
                actual_axis2_voltages=actual_a2_v_grid,
                clamped_mask=clamped_mask,
                power_grid_mw=power_grid_mw,
            )
            self.last_mapping_result = mapping_result
            self.mapping_result_ready.emit(mapping_result)
            self.mapping_finished.emit(actual_a1_coords_um, actual_a2_coords_um, power_grid_mw)

        except AlignmentCancelledError as e:
            cancelled = True
            logger.warning("Mapping process cancelled: %s (stage held at current position).", e)
        except Exception as e:
            logger.exception("An error occurred during mapping.")
            self.error_occurred.emit(f"Error during mapping: {e}")
        finally:
            try:
                if (
                    not cancelled
                    and not restored
                    and piezo_to_use is not None
                    and axes is not None
                    and initial_a1_v is not None
                    and initial_a2_v is not None
                ):
                    piezo_to_use.set_voltage(axes[0], initial_a1_v)
                    piezo_to_use.set_voltage(axes[1], initial_a2_v)
                    restored = True
            except Exception as exc:
                logger.exception("Could not restore mapping stage position during cleanup.")
                self.error_occurred.emit(f"Could not restore mapping stage position: {exc}")
            finally:
                self._finish_operation(settings)

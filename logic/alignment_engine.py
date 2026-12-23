"""Pure Layer 1 zero-Qt optical alignment, coarse spiral search, and 2D power-mapping engine.

Preserves exact settling/stabilization delays (200/100/50/20/settling_time_ms),
butt-coupling Z travel caps, left-stage ('x', 'z') axis identity, BLIND-006
zero post-cancel piezo motion, and selected-input ``finally:`` laser disable
with ``CT400SafetyIssue`` escalation for non-simulated CT400 backends.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import numpy as np

from hardware.ct400_types import Detector, Enable, LaserInput
from hardware.interfaces import AbstractCT400, AbstractPiezo, CT400SafetyIssue, is_non_simulated_ct400
from logic import alignment_models as am
from logic import laser_power as lp

if TYPE_CHECKING:
    from logic.config_model import AppConfig

logger = logging.getLogger("LabApp.AlignmentWorker")
_SPIRAL_PROGRESS_INTERVAL_S: float = 0.1
_CLAMP_TOLERANCE_V: float = 1e-6
_PosMap = dict[str, float] | None
_LaserSettings = am.AlignmentSettings | am.MappingSettings


def _default_sleep_ms(milliseconds: int) -> None:
    if milliseconds > 0:
        time.sleep(milliseconds / 1000.0)


def _piezo_volts_per_nm(piezo: AbstractPiezo) -> float:
    raw = getattr(piezo, "volts_per_nm", getattr(piezo, "VOLTS_PER_NM", AbstractPiezo.VOLTS_PER_NM))
    return am.require_finite_positive(raw, name="Piezo volts_per_nm")


class AlignmentProgressSink(Protocol):
    """Zero-Qt callback sink receiving alignment progress, results, errors, and safety events."""

    def on_progress(self, message: str, power: float, is_final_for_axis: bool) -> None: ...
    def on_alignment_finished(
        self,
        status: str,
        initial_power: float,
        final_power: float,
        initial_positions: _PosMap,
        final_positions: _PosMap,
    ) -> None: ...
    def on_error(self, message: str) -> None: ...
    def on_mapping_progress(self, percent: int, total_points: int) -> None: ...
    def on_mapping_result(self, result: am.MappingResult) -> None: ...
    def on_safety_uncertain(self, issue: CT400SafetyIssue) -> None: ...
    def on_operation_finished(self) -> None: ...


class _NullProgressSink:
    def on_progress(self, *_args: object, **_kwargs: object) -> None: ...
    def on_alignment_finished(self, *_args: object, **_kwargs: object) -> None: ...
    def on_error(self, *_args: object, **_kwargs: object) -> None: ...
    def on_mapping_progress(self, *_args: object, **_kwargs: object) -> None: ...
    def on_mapping_result(self, *_args: object, **_kwargs: object) -> None: ...
    def on_safety_uncertain(self, *_args: object, **_kwargs: object) -> None: ...
    def on_operation_finished(self) -> None: ...


@dataclass(frozen=True, slots=True)
class AlignmentExecutionHooks:
    """Optional injectable clock/sleep, cancellation event, and lifecycle hooks for ``AlignmentEngine``."""

    sleep_ms: Callable[[int], None] | None = None
    monotonic: Callable[[], float] | None = None
    running_event: threading.Event | None = None
    prepare_laser: Callable[[_LaserSettings], None] | None = None
    read_power: Callable[[int], float] | None = None
    shutdown_laser: Callable[[_LaserSettings], None] | None = None
    finish_operation: Callable[[_LaserSettings], CT400SafetyIssue | None] | None = None


@dataclass(frozen=True, slots=True)
class SpiralStagePlan:
    """Axis pair and optional butt-Z travel limits for a single-stage coarse spiral search."""

    axes: tuple[str, str]
    z_origin_v: float | None = None
    z_max_delta_v: float | None = None


@dataclass(frozen=True, slots=True)
class _AxisLimits:
    axes: tuple[str, str]
    init: tuple[float, float]
    bounds1: tuple[float, float]
    bounds2: tuple[float, float]


@dataclass(slots=True)
class _ClimbContext:
    axis: str
    origin_v: float
    volts_per_nm: float
    max_delta_v: float | None
    best_power: float
    best_pos_v: float


@dataclass(slots=True)
class _RasterBuffers:
    power_grid: np.ndarray
    a1_v: np.ndarray
    a2_v: np.ndarray
    clamped: np.ndarray
    done: int = 0
    last_pct: int = -1
    clamped_count: int = 0


def _compute_axis_limits(piezo: AbstractPiezo, plan: SpiralStagePlan) -> _AxisLimits:
    a1, a2 = plan.axes
    init1, init2 = piezo.get_voltage(a1), piezo.get_voltage(a2)
    b1 = (piezo.get_min_voltage(a1), piezo.get_max_voltage(a1))
    b2 = (piezo.get_min_voltage(a2), piezo.get_max_voltage(a2))
    if plan.z_max_delta_v is not None:
        if a1 == "z":
            o = init1 if plan.z_origin_v is None else plan.z_origin_v
            b1 = (max(b1[0], o - plan.z_max_delta_v), min(b1[1], o + plan.z_max_delta_v))
        if a2 == "z":
            o = init2 if plan.z_origin_v is None else plan.z_origin_v
            b2 = (max(b2[0], o - plan.z_max_delta_v), min(b2[1], o + plan.z_max_delta_v))
    return _AxisLimits((a1, a2), (init1, init2), b1, b2)


class AlignmentEngine:
    """Zero-Qt engine for fine hill-climbing alignment, coarse spiral search, and 2D power mapping."""

    def __init__(
        self,
        ct400: AbstractCT400,
        piezo_left: AbstractPiezo,
        piezo_right: AbstractPiezo,
        config: AppConfig | None = None,
        *,
        sink: AlignmentProgressSink | None = None,
        hooks: AlignmentExecutionHooks | None = None,
    ) -> None:
        self.ct400, self.piezo_left, self.piezo_right, self.config = ct400, piezo_left, piezo_right, config
        self._sink: AlignmentProgressSink = sink if sink is not None else _NullProgressSink()
        h = hooks if hooks is not None else AlignmentExecutionHooks()
        self.running_event = h.running_event if h.running_event is not None else threading.Event()
        self._sleep_ms = h.sleep_ms or _default_sleep_ms
        self._monotonic = h.monotonic or time.monotonic
        self._prepare_laser_fn = h.prepare_laser or (lambda settings: self.prepare_laser(settings))
        self._read_power_fn = h.read_power or (lambda num_samples: self.read_power(num_samples))
        self._shutdown_laser_fn = h.shutdown_laser or (lambda settings: self.shutdown_laser(settings))
        self._finish_operation_fn = h.finish_operation or (lambda settings: self.finish_operation(settings))
        self.recovery_required = False
        self._last_safety_issue: CT400SafetyIssue | None = None
        self.last_mapping_result: am.MappingResult | None = None

    @property
    def is_running(self) -> bool:
        return self.running_event.is_set()

    def begin_operation(self) -> None:
        self.running_event.set()
        self.recovery_required = False
        self._last_safety_issue = None

    def stop(self) -> None:
        logger.info("Alignment worker stop requested.")
        self.running_event.clear()

    def safety_issue(self) -> CT400SafetyIssue | None:
        return self._last_safety_issue if (self.recovery_required and is_non_simulated_ct400(self.ct400)) else None

    def clear_safety_issue(self) -> None:
        self.recovery_required = False
        self._last_safety_issue = None

    def _check_running(self, message: str = "Alignment cancelled by user.") -> None:
        if not self.running_event.is_set():
            raise am.AlignmentCancelledError(message)

    @staticmethod
    def stage_axes_for_2d(stage: str, coupling_type: str) -> tuple[str, str]:
        """Return safe 2D sweep axes: left stage in butt mode sweeps ('x', 'z'), never axial 'y'."""
        return ("x", "z") if (coupling_type == "butt" and stage == "left") else ("x", "y")

    @staticmethod
    def _butt_z_max_delta_v(piezo: AbstractPiezo, settings: am.AlignmentSettings) -> float:
        if settings.butt_z_max_delta_v is not None:
            return float(settings.butt_z_max_delta_v)
        return float(settings.butt_z_max_delta_um) * 1000.0 * _piezo_volts_per_nm(piezo)

    def _snapshot_positions(self) -> dict[str, float]:
        stages = (("left", self.piezo_left), ("right", self.piezo_right))
        return {f"{side}_{ax}": piezo.get_voltage(ax) for side, piezo in stages for ax in ("x", "y", "z")}

    def _move_pair_and_settle(
        self, piezo: AbstractPiezo, axes: tuple[str, str], target: tuple[float, float], settle_ms: int, label: str
    ) -> None:
        self._check_running(f"{label} cancelled before axis-1 move.")
        piezo.set_voltage(axes[0], target[0])
        self._check_running(f"{label} cancelled before axis-2 move.")
        piezo.set_voltage(axes[1], target[1])
        self._sleep_ms(settle_ms)
        self._check_running(f"{label} cancelled while settling.")

    def prepare_laser(self, settings: _LaserSettings) -> None:
        """Validate settings, command selected CT400 laser input ENABLE, and wait 200 ms."""
        sd = self.config.scan_defaults if self.config is not None else None
        wl = lp.validate_wavelength_nm(
            settings.laser_wavelength_nm,
            min_wavelength_nm=sd.min_wavelength_nm if sd is not None else lp.DEFAULT_MIN_WAVELENGTH_NM,
            max_wavelength_nm=sd.max_wavelength_nm if sd is not None else lp.DEFAULT_MAX_WAVELENGTH_NM,
            field_name="Alignment laser wavelength",
        )
        power_mw = lp.laser_power_to_mw(settings.laser_power, settings.power_unit)
        self.ct400.cmd_laser(
            laser_input=LaserInput(settings.input_port), enable=Enable.ENABLE, wavelength=wl, power=power_mw
        )
        self._sleep_ms(200)
        logger.info("Laser enabled at %s nm, %.2f mW.", wl, power_mw)

    def shutdown_laser(self, settings: _LaserSettings) -> None:
        """Command selected CT400 laser input DISABLE using validated safe parking parameters."""
        sd = self.config.scan_defaults if self.config is not None else None
        params = lp.resolve_safe_disable_parameters(sd, active_wavelength_nm=settings.laser_wavelength_nm)
        self.ct400.cmd_laser(
            laser_input=LaserInput(settings.input_port),
            enable=Enable.DISABLE,
            wavelength=params.wavelength_nm,
            power=params.power_mw,
        )
        logger.info("Laser disabled.")

    def _make_disable_safety_issue(self, input_port: int, exc: Exception) -> CT400SafetyIssue | None:
        if not is_non_simulated_ct400(self.ct400):
            return None
        try:
            laser_input: LaserInput | None = LaserInput(input_port)
        except (TypeError, ValueError):
            laser_input = None
        reason = f"Auto-Alignment could not confirm completion of its final laser-disable command: {exc}"
        return CT400SafetyIssue(self.ct400, laser_input, reason, ("alignment_laser_disable",), True, source="alignment")

    def finish_operation(self, settings: _LaserSettings) -> CT400SafetyIssue | None:
        """Attempt selected-input laser disable and publish operation completion."""
        safety_issue: CT400SafetyIssue | None = None
        disable_error: Exception | None = None
        try:
            self._shutdown_laser_fn(settings)
        except Exception as exc:
            disable_error = exc
            logger.exception("Alignment laser disable could not be confirmed.")
            safety_issue = self._make_disable_safety_issue(settings.input_port, exc)
        finally:
            self._last_safety_issue = safety_issue
            self.recovery_required = safety_issue is not None
            self.running_event.clear()
            if safety_issue is not None:
                self._sink.on_safety_uncertain(safety_issue)
            if disable_error is not None:
                self._sink.on_error(
                    f"Laser disable could not be confirmed for input {settings.input_port}: {disable_error}"
                )
            self._sink.on_operation_finished()
        return safety_issue

    def read_power(self, num_samples: int) -> float:
        """Read optical power (dBm) from CT400, averaging multi-sample reads in linear mW."""
        self._check_running("Power read cancelled by user.")
        if num_samples <= 1:
            return float(self.ct400.get_all_powers().detectors[Detector.DE_1])

        linear_mw_samples: list[float] = []
        for _ in range(num_samples):
            self._check_running("Power averaging cancelled by user.")
            sample_dbm = float(self.ct400.get_all_powers().detectors[Detector.DE_1])
            if sample_dbm == float("-inf"):
                linear_mw_samples.append(0.0)
            elif math.isfinite(sample_dbm):
                if sample_dbm > 3000.0:
                    raise ValueError(f"Unphysical optical power reading: {sample_dbm} dBm")
                linear_mw = math.pow(10.0, sample_dbm / 10.0)
                if math.isfinite(linear_mw) and linear_mw >= 0.0:
                    linear_mw_samples.append(linear_mw)
            self._sleep_ms(20)

        self._check_running("Power averaging cancelled by user.")
        if not linear_mw_samples:
            return math.nan
        mean_mw = float(np.mean(linear_mw_samples))
        return float("-inf") if (not math.isfinite(mean_mw) or mean_mw <= 0.0) else float(10.0 * math.log10(mean_mw))

    def _run_fine_iterations(
        self, settings: am.AlignmentSettings, z_origins: dict[str, float], labels: tuple[str, str], cancel_msg: str
    ) -> None:
        left_tpl, right_tpl = labels
        for i in range(settings.iterations):
            self._check_running(cancel_msg)
            self._sink.on_progress(left_tpl.format(i=i + 1, n=settings.iterations), math.nan, False)
            self._align_stage(self.piezo_left, settings, stage="left", z_origin_v=z_origins["left"])
            self._check_running(cancel_msg)
            self._sink.on_progress(right_tpl.format(i=i + 1, n=settings.iterations), math.nan, False)
            self._align_stage(self.piezo_right, settings, stage="right", z_origin_v=z_origins["right"])

    def _run_alignment_workflow(
        self, settings: am.AlignmentSettings, spiral_settings: am.SpiralSearchSettings | None
    ) -> None:
        is_spiral = spiral_settings is not None
        try:
            self._check_running("Alignment cancelled before start.")
            am.require_coupling_type(settings.coupling_type)
            if spiral_settings is not None:
                spiral_settings.__post_init__()
            init_pos = self._snapshot_positions()
            z_origins = {"left": init_pos["left_z"], "right": init_pos["right_z"]}
            self._prepare_laser_fn(settings)
            self._check_running("Alignment cancelled after laser enable.")
            init_power = self._read_power_fn(settings.samples_per_point)

            if spiral_settings is not None:
                self._run_coarse_spiral_phase(settings, spiral_settings, z_origins)
                labels = ("Fine Tune {i}/{n}: Left Stage", "Fine Tune {i}/{n}: Right Stage")
                cancel_msg = "Cancelled during fine alignment."
            else:
                labels = ("Iteration {i}/{n}: Aligning Left Stage...", "Iteration {i}/{n}: Aligning Right Stage...")
                cancel_msg = "Alignment cancelled by user."
            self._run_fine_iterations(settings, z_origins, labels, cancel_msg)

            self._check_running("Alignment cancelled before final readout.")
            final_power = self._read_power_fn(settings.samples_per_point)
            self._sink.on_alignment_finished(
                "Alignment successful", init_power, final_power, init_pos, self._snapshot_positions()
            )
        except am.AlignmentCancelledError:
            self._sink.on_alignment_finished("Alignment cancelled", math.nan, math.nan, None, None)
        except Exception as exc:
            logger.exception("An error occurred during %salignment.", "spiral " if is_spiral else "")
            if is_spiral:
                self._sink.on_error(f"Error during spiral alignment: {exc}")
            else:
                self._sink.on_alignment_finished(f"Error: {exc}", math.nan, math.nan, None, None)
        finally:
            self._finish_operation_fn(settings)

    def run_alignment(self, settings: am.AlignmentSettings) -> None:
        """Perform iterative two-stage hill-climbing alignment."""
        self._run_alignment_workflow(settings, None)

    def run_spiral_alignment(
        self, align_settings: am.AlignmentSettings, spiral_settings: am.SpiralSearchSettings
    ) -> None:
        """Perform coarse spiral search on both stages followed by fine hill-climbing alignment."""
        self._run_alignment_workflow(align_settings, spiral_settings)

    def _run_coarse_spiral_phase(
        self,
        align_settings: am.AlignmentSettings,
        spiral_settings: am.SpiralSearchSettings,
        z_origins: dict[str, float],
    ) -> None:
        for piezo, name, stage in ((self.piezo_left, "Left", "left"), (self.piezo_right, "Right", "right")):
            self._check_running("Cancelled during spiral search prep.")
            axes = self.stage_axes_for_2d(stage, align_settings.coupling_type)
            z_cap = (
                self._butt_z_max_delta_v(piezo, align_settings)
                if (align_settings.coupling_type == "butt" and "z" in axes)
                else None
            )
            plan = SpiralStagePlan(axes, z_origins[stage] if z_cap is not None else None, z_cap)
            self._sink.on_progress(f"Spiral Search: {name} Stage...", math.nan, False)
            best = self.find_coarse_peak_spiral(piezo, spiral_settings, align_settings.samples_per_point, plan=plan)
            self._move_pair_and_settle(piezo, axes, best, 100, "Spiral peak")
            power = self._read_power_fn(align_settings.samples_per_point)
            self._sink.on_progress(f"Spiral Found Peak at {power:.2f} dBm", power, False)

    def find_coarse_peak_spiral(
        self,
        piezo: AbstractPiezo,
        settings: am.SpiralSearchSettings,
        samples_per_point: int,
        *,
        plan: SpiralStagePlan | None = None,
    ) -> tuple[float, float]:
        """Run an expanding Archimedean spiral scan and return the best ``(axis1_v, axis2_v)``."""
        settings.__post_init__()
        lim = _compute_axis_limits(piezo, plan if plan is not None else SpiralStagePlan(axes=("x", "y")))
        scale = _piezo_volts_per_nm(piezo)
        self._check_running("Spiral scan cancelled before initial read.")
        p0 = self._read_power_fn(samples_per_point)
        max_power = p0 if math.isfinite(p0) else float("-inf")
        best1, best2 = lim.init

        radius, theta, point_num, last_emit = 0.0, 0.0, 0, 0.0
        max_radius_nm, step_nm = settings.radius_um * 1000.0, settings.step_um * 1000.0
        while radius <= max_radius_nm and point_num < settings.max_points:
            c1 = max(lim.bounds1[0], min(lim.bounds1[1], lim.init[0] + radius * math.cos(theta) * scale))
            c2 = max(lim.bounds2[0], min(lim.bounds2[1], lim.init[1] + radius * math.sin(theta) * scale))
            self._move_pair_and_settle(piezo, lim.axes, (c1, c2), 50, "Spiral scan")
            power = self._read_power_fn(samples_per_point)
            now = self._monotonic()
            improved = math.isfinite(power) and power > max_power
            if improved:
                max_power, best1, best2 = power, c1, c2
            if point_num == 0 or improved or (now - last_emit) >= _SPIRAL_PROGRESS_INTERVAL_S:
                self._sink.on_progress(f"Spiraling on {piezo.port} ({lim.axes[0]}/{lim.axes[1]})...", power, False)
                last_emit = now
            point_num += 1
            theta += (step_nm / radius) if radius > 0.0 else (math.pi / 4.0)
            radius = step_nm * theta / (2.0 * math.pi)

        self._check_running("Spiral scan cancelled before returning peak.")
        return best1, best2

    def _align_stage(
        self,
        piezo: AbstractPiezo,
        settings: am.AlignmentSettings,
        *,
        stage: str | None = None,
        z_origin_v: float | None = None,
    ) -> None:
        is_left = (stage == "left") if stage is not None else (piezo == self.piezo_left)
        for axis in ("z", "x") if (settings.coupling_type == "butt" and is_left) else ("y", "x"):
            self._check_running("Alignment cancelled before axis climb.")
            self._sink.on_progress(f"Aligning {piezo.port} Axis-{axis}...", math.nan, False)
            self.climb_hill(piezo, axis, settings, z_origin_v=z_origin_v if axis == "z" else None)

    def _climb_one_direction(
        self, piezo: AbstractPiezo, settings: am.AlignmentSettings, ctx: _ClimbContext, direction: int
    ) -> None:
        self._check_running(f"Climb for {ctx.axis}-axis cancelled before direction {direction:+d}.")
        piezo.set_voltage(ctx.axis, ctx.best_pos_v)
        self._sleep_ms(50)
        self._check_running(f"Climb for {ctx.axis}-axis cancelled while resetting to best position.")
        power_to_beat = self._read_power_fn(settings.samples_per_point)

        steps_taken = 0
        while self.running_event.is_set():
            if steps_taken >= settings.max_climb_steps:
                logger.warning("Max climb step cap (%d) reached on %s-axis.", settings.max_climb_steps, ctx.axis)
                break
            current_v = piezo.get_voltage(ctx.axis)
            next_v = current_v + direction * settings.step_nm * ctx.volts_per_nm
            if ctx.max_delta_v is not None and abs(next_v - ctx.origin_v) > (ctx.max_delta_v + 1e-9):
                self._sink.on_progress(
                    f"Butt Z safety limit reached on {piezo.port} ({current_v:.2f} V).", power_to_beat, False
                )
                break
            self._check_running(f"Climb for {ctx.axis}-axis cancelled before step.")
            piezo.move_nm(ctx.axis, direction * settings.step_nm)
            steps_taken += 1
            self._sleep_ms(settings.settling_time_ms)
            self._check_running(f"Climb for {ctx.axis}-axis cancelled during settling.")

            after_v = piezo.get_voltage(ctx.axis)
            current_power = self._read_power_fn(settings.samples_per_point)
            self._sink.on_progress(f"Climbing {ctx.axis}-axis...", current_power, False)
            if math.isfinite(current_power) and current_power > ctx.best_power:
                ctx.best_power, ctx.best_pos_v = current_power, after_v
            if abs(after_v - current_v) <= 1e-9:
                break
            if math.isfinite(current_power) and (
                not math.isfinite(power_to_beat) or current_power > power_to_beat + 0.005
            ):
                power_to_beat = current_power
            else:
                break

    def climb_hill(
        self, piezo: AbstractPiezo, axis: str, settings: am.AlignmentSettings, *, z_origin_v: float | None = None
    ) -> None:
        """Single-axis hill climbing with butt-Z travel limits and zero post-cancel motion."""
        self._check_running(f"Climb for {axis}-axis cancelled before start.")
        origin_v = piezo.get_voltage(axis) if z_origin_v is None else z_origin_v
        z_cap = (
            self._butt_z_max_delta_v(piezo, settings) if (settings.coupling_type == "butt" and axis == "z") else None
        )
        p0 = self._read_power_fn(settings.samples_per_point)
        p0_best = p0 if math.isfinite(p0) else float("-inf")
        ctx = _ClimbContext(axis, origin_v, _piezo_volts_per_nm(piezo), z_cap, p0_best, piezo.get_voltage(axis))
        self._sink.on_progress(f"Starting {axis}-axis climb...", p0, False)
        for direction in (1, -1):
            self._climb_one_direction(piezo, settings, ctx, direction)

        self._check_running(f"Climb for {axis}-axis was cancelled; halting stage without repositioning.")
        piezo.set_voltage(axis, ctx.best_pos_v)
        self._sleep_ms(settings.settling_time_ms)
        self._check_running(f"Climb for {axis}-axis cancelled during final settle.")
        self._sink.on_progress(f"Finished {axis}-axis climb.", self._read_power_fn(settings.samples_per_point), True)

    def _sample_mapping_point(
        self,
        piezo: AbstractPiezo,
        lim: _AxisLimits,
        settings: am.MappingSettings,
        buf: _RasterBuffers,
        point: tuple[int, int, float, bool, float, float, int],
    ) -> float:
        i, j, c1, a1_clamped, y_nm, scale, total = point
        t2 = lim.init[1] + y_nm * scale
        c2 = max(lim.bounds2[0], min(lim.bounds2[1], t2))
        clamped = a1_clamped or abs(c2 - t2) > _CLAMP_TOLERANCE_V
        buf.clamped_count += int(clamped)
        self._move_pair_and_settle(piezo, lim.axes, (c1, c2), settings.settling_time_ms, "Mapping")

        buf.power_grid[i, j] = self._read_power_fn(settings.samples_per_point)
        buf.a1_v[i, j], buf.a2_v[i, j], buf.clamped[i, j] = c1, c2, clamped
        buf.done += 1
        pct = int(100 * buf.done / total)
        if pct != buf.last_pct or buf.done == total:
            self._sink.on_mapping_progress(pct, total)
            buf.last_pct = pct
        return (c2 - lim.init[1]) / scale / 1000.0

    def _execute_mapping_raster(
        self, piezo: AbstractPiezo, lim: _AxisLimits, settings: am.MappingSettings, total: int
    ) -> am.MappingResult:
        scale = _piezo_volts_per_nm(piezo)
        nx = math.floor((settings.x_max_nm - settings.x_min_nm) / settings.x_step_nm) + 1
        ny = math.floor((settings.y_max_nm - settings.y_min_nm) / settings.y_step_nm) + 1
        if nx == 0 or ny == 0:
            raise ValueError("Mapping grid is empty; check range bounds and steps.")
        x_nm = settings.x_min_nm + np.arange(nx, dtype=np.float64) * settings.x_step_nm
        y_nm = settings.y_min_nm + np.arange(ny, dtype=np.float64) * settings.y_step_nm
        buf = _RasterBuffers(np.zeros((nx, ny)), np.zeros((nx, ny)), np.zeros((nx, ny)), np.zeros((nx, ny), dtype=bool))
        a1_um, a2_um = np.zeros(nx, dtype=np.float64), np.zeros(ny, dtype=np.float64)
        for i, dx in enumerate(x_nm):
            t1 = lim.init[0] + float(dx) * scale
            c1 = max(lim.bounds1[0], min(lim.bounds1[1], t1))
            a1_clamped = abs(c1 - t1) > _CLAMP_TOLERANCE_V
            a1_um[i] = (c1 - lim.init[0]) / scale / 1000.0
            for j, dy in enumerate(y_nm):
                self._check_running("Mapping cancelled by user.")
                pt = (i, j, c1, a1_clamped, float(dy), scale, total)
                a2_um[j] = self._sample_mapping_point(piezo, lim, settings, buf, pt)

        self._check_running("Mapping cancelled before restoring initial position.")
        if buf.clamped_count > 0:
            logger.warning("Mapping clamped %d/%d point(s) to piezo voltage limits.", buf.clamped_count, total)
        p_mw = np.power(10.0, buf.power_grid / 10.0)
        return am.MappingResult(
            lim.axes, a1_um, a2_um, x_nm / 1000.0, y_nm / 1000.0, buf.a1_v, buf.a2_v, buf.clamped, p_mw
        )

    def run_mapping(self, settings: am.MappingSettings) -> am.MappingResult | None:
        """Perform a 2D raster scan, restoring stage position except after operator cancellation."""
        cancelled, restored = False, False
        piezo: AbstractPiezo | None = None
        lim: _AxisLimits | None = None
        self.last_mapping_result = None
        try:
            self._check_running("Mapping cancelled before start.")
            total = am.validate_mapping_settings(settings)
            self._prepare_laser_fn(settings)
            self._check_running("Mapping cancelled after laser enable.")
            piezo = self.piezo_left if settings.stage_to_map == "left" else self.piezo_right
            axes = self.stage_axes_for_2d(settings.stage_to_map, settings.coupling_type)
            lim = _compute_axis_limits(piezo, SpiralStagePlan(axes))
            result = self._execute_mapping_raster(piezo, lim, settings, total)
            piezo.set_voltage(lim.axes[0], lim.init[0])
            piezo.set_voltage(lim.axes[1], lim.init[1])
            restored = True
            self.last_mapping_result = result
            self._sink.on_mapping_result(result)
            return result
        except am.AlignmentCancelledError as exc:
            cancelled = True
            logger.warning("Mapping process cancelled: %s (stage held at current position).", exc)
            return None
        except Exception as exc:
            logger.exception("An error occurred during mapping.")
            self._sink.on_error(f"Error during mapping: {exc}")
            return None
        finally:
            try:
                if not cancelled and not restored and piezo is not None and lim is not None:
                    piezo.set_voltage(lim.axes[0], lim.init[0])
                    piezo.set_voltage(lim.axes[1], lim.init[1])
            except Exception as exc:
                logger.exception("Could not restore mapping stage position during cleanup.")
                self._sink.on_error(f"Could not restore mapping stage position: {exc}")
            finally:
                self._finish_operation_fn(settings)

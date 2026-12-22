"""Pure zero-Qt availability, summary, peak, and progress formatting helpers for AlignmentPanel."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

__all__ = [
    "DEFAULT_BUTT_Z_MAX_DELTA_UM",
    "DEFAULT_MAX_CLIMB_STEPS",
    "MAX_MAPPING_POINTS",
    "MAX_SPIRAL_POINTS",
    "AlignmentAvailabilityState",
    "AlignmentCancelledError",
    "AlignmentPanelState",
    "AlignmentSettings",
    "AlignmentSummaryView",
    "MappingResult",
    "MappingSettings",
    "MappingSummaryView",
    "SpiralSearchSettings",
    "compute_alignment_availability",
    "estimate_mapping_point_count",
    "estimate_spiral_point_count",
    "format_map_points_summary",
    "format_mapping_completion_message",
    "format_power_reading",
    "require_coupling_type",
    "require_finite_positive",
    "require_finite_real",
    "require_non_negative_int",
    "require_positive_int",
    "should_log_progress_info",
    "summarize_alignment_result",
    "summarize_mapping_result",
    "validate_mapping_settings",
]

DEFAULT_BUTT_Z_MAX_DELTA_UM: float = 5.0
DEFAULT_MAX_CLIMB_STEPS: int = 200
MAX_MAPPING_POINTS: int = 10_000
MAX_SPIRAL_POINTS: int = 10_000
_VALID_COUPLING_TYPES: tuple[str, str] = ("butt", "top")


class AlignmentCancelledError(Exception):
    """Raised when an operator cancels an active alignment, spiral, or mapping task."""


def require_coupling_type(value: str) -> str:
    """Validate that *value* is ``'butt'`` or ``'top'``."""
    if value not in _VALID_COUPLING_TYPES:
        raise ValueError(f"coupling_type must be 'butt' or 'top', got {value!r}.")
    return value


def require_finite_positive(value: float, *, name: str) -> float:
    """Validate a finite strictly positive real number, rejecting booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}.")
    return float(value)


def require_finite_real(value: float, *, name: str) -> float:
    """Validate a finite real number, rejecting booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}.")
    return float(value)


def require_positive_int(value: int, *, name: str) -> int:
    """Validate a strictly positive Python integer, rejecting booleans."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}.")
    return value


def require_non_negative_int(value: int, *, name: str) -> int:
    """Validate a non-negative Python integer, rejecting booleans."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}.")
    return value


def estimate_spiral_point_count(radius_um: float, step_um: float) -> int:
    """Estimate point count for an Archimedean spiral without allocating arrays."""
    radius = require_finite_positive(radius_um, name="Spiral radius_um")
    step = require_finite_positive(step_um, name="Spiral step_um")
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
    x_min = require_finite_real(x_min_nm, name="x_min_nm")
    x_max = require_finite_real(x_max_nm, name="x_max_nm")
    x_step = require_finite_positive(x_step_nm, name="x_step_nm")
    y_min = require_finite_real(y_min_nm, name="y_min_nm")
    y_max = require_finite_real(y_max_nm, name="y_max_nm")
    y_step = require_finite_positive(y_step_nm, name="y_step_nm")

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
        self.radius_um = require_finite_positive(self.radius_um, name="Spiral radius_um")
        self.step_um = require_finite_positive(self.step_um, name="Spiral step_um")
        self.max_points = require_positive_int(self.max_points, name="Spiral max_points")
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
        self.iterations = require_positive_int(self.iterations, name="Alignment iterations")
        self.step_nm = require_finite_positive(self.step_nm, name="Alignment step_nm")
        self.samples_per_point = require_positive_int(self.samples_per_point, name="samples_per_point")
        self.coupling_type = require_coupling_type(self.coupling_type)
        self.settling_time_ms = require_non_negative_int(self.settling_time_ms, name="settling_time_ms")
        self.butt_z_max_delta_um = require_finite_positive(self.butt_z_max_delta_um, name="butt_z_max_delta_um")
        if self.butt_z_max_delta_v is not None:
            self.butt_z_max_delta_v = require_finite_positive(self.butt_z_max_delta_v, name="butt_z_max_delta_v")
        self.max_climb_steps = require_positive_int(self.max_climb_steps, name="max_climb_steps")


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
    require_coupling_type(settings.coupling_type)
    require_positive_int(settings.samples_per_point, name="samples_per_point")
    require_non_negative_int(settings.settling_time_ms, name="settling_time_ms")
    max_points = require_positive_int(settings.max_points, name="Mapping max_points")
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


@dataclass(frozen=True, slots=True)
class AlignmentPanelState:
    """Snapshot of alignment panel flags used to compute control availability."""

    hardware_ready: bool
    shutting_down: bool
    ct400_operation_state: str
    active_mode: str | None
    safety_quarantined: bool
    start_authorized: bool
    stop_requested: bool


@dataclass(frozen=True, slots=True)
class AlignmentAvailabilityState:
    """Pure enablement and label state for AlignmentPanel control groups."""

    laser_group_enabled: bool
    align_group_enabled: bool
    map_group_enabled: bool
    power_group_enabled: bool
    stop_button_enabled: bool
    stop_button_text: str
    idle_ready: bool
    settings_editable: bool
    alignment_owned: bool


@dataclass(frozen=True, slots=True)
class AlignmentSummaryView:
    """Formatted modal and power-display directives for a finished alignment run."""

    succeeded: bool
    modal_severity: Literal["information", "warning"]
    modal_title: str
    modal_body: str
    update_power_value: float | None


@dataclass(frozen=True, slots=True)
class MappingSummaryView:
    """Computed peak metrics, title, and clamping counts for a completed 3D map."""

    has_data: bool
    title: str
    peak_power: float
    peak_x: float
    peak_y: float
    clamped_points: int


def compute_alignment_availability(state: AlignmentPanelState) -> AlignmentAvailabilityState:
    """Compute control enablement while keeping laser settings editable when unauthorized or quarantined."""
    base_ready = state.hardware_ready and not state.shutting_down
    idle_unowned = state.ct400_operation_state == "IDLE" and state.active_mode is None
    authorized = not state.safety_quarantined and state.start_authorized

    settings_editable = base_ready and idle_unowned
    idle_ready = settings_editable and authorized
    alignment_owned = state.ct400_operation_state == "ALIGNMENT" and state.active_mode is not None
    stop_text = (
        f"Stop {state.active_mode.title()}" if alignment_owned and state.active_mode is not None else "Stop Alignment"
    )
    return AlignmentAvailabilityState(
        laser_group_enabled=settings_editable,
        align_group_enabled=idle_ready,
        map_group_enabled=idle_ready,
        power_group_enabled=base_ready and authorized,
        stop_button_enabled=alignment_owned and not state.stop_requested,
        stop_button_text=stop_text,
        idle_ready=idle_ready,
        settings_editable=settings_editable,
        alignment_owned=alignment_owned,
    )


def _format_left_stage_summary(
    initial_positions: Mapping[str, float],
    final_positions: Mapping[str, float],
    *,
    include_left_z: bool,
) -> str:
    delta_lx = final_positions["left_x"] - initial_positions["left_x"]
    delta_ly = final_positions["left_y"] - initial_positions["left_y"]
    parts = [
        f"X={final_positions['left_x']:.2f} <font color='#666'>(Δ{delta_lx:+.2f})</font>",
        f"Y={final_positions['left_y']:.2f} <font color='#666'>(Δ{delta_ly:+.2f})</font>",
    ]
    if "left_z" in final_positions and "left_z" in initial_positions:
        delta_lz = final_positions["left_z"] - initial_positions["left_z"]
        if include_left_z or abs(delta_lz) > 1e-9:
            parts.append(f"Z={final_positions['left_z']:.2f} <font color='#666'>(Δ{delta_lz:+.2f})</font>")
    return ", ".join(parts)


def summarize_alignment_result(
    status: str,
    initial_power: float,
    final_power: float,
    initial_positions: Mapping[str, float] | None,
    final_positions: Mapping[str, float] | None,
    *,
    include_left_z: bool = False,
) -> AlignmentSummaryView:
    """Format an alignment completion status, gain, and piezo voltage delta summary."""
    if status != "Alignment successful" or not initial_positions or not final_positions:
        return AlignmentSummaryView(
            False, "warning", "Alignment Stopped", f"Alignment finished with status: {status}", None
        )

    both_finite = math.isfinite(final_power) and math.isfinite(initial_power)
    gain = final_power - initial_power if both_finite else math.nan
    gain_color = "green" if (math.isfinite(gain) and gain >= 0) else "red"
    gain_text = f"{gain:+.2f} dB" if math.isfinite(gain) else "N/A"
    init_power_text = f"{initial_power:.2f} dBm" if math.isfinite(initial_power) else "N/A"
    final_power_text = f"{final_power:.2f} dBm" if math.isfinite(final_power) else "N/A"

    left_summary = _format_left_stage_summary(initial_positions, final_positions, include_left_z=include_left_z)
    delta_rx = final_positions["right_x"] - initial_positions["right_x"]
    delta_ry = final_positions["right_y"] - initial_positions["right_y"]
    summary_text = f"""<b>Alignment Complete!</b><br><br>
            Status: {status}<br>
            Initial Power: {init_power_text}<br>
            Final Power: <b>{final_power_text}</b><br>
            Total Gain: <font color='{gain_color}'>{gain_text}</font><br><br>
            <u>Final Voltages (V):</u><br>
            Left Stage:  {left_summary}<br>
            Right Stage: X={final_positions["right_x"]:.2f} <font color='#666'>(Δ{delta_rx:+.2f})</font>, Y={final_positions["right_y"]:.2f} <font color='#666'>(Δ{delta_ry:+.2f})</font>
            """
    return AlignmentSummaryView(True, "information", "Alignment Summary", summary_text, final_power)


def summarize_mapping_result(
    x_coords: Any,
    y_coords: Any,
    z_power_grid: Any,
    *,
    axes: tuple[str, str] = ("x", "y"),
    clamped_mask: Any = None,
) -> MappingSummaryView:
    """Compute peak power/coordinates, formatted viewer title, and clamped point count."""
    if (
        x_coords is None
        or y_coords is None
        or z_power_grid is None
        or np.size(x_coords) == 0
        or np.size(y_coords) == 0
        or np.size(z_power_grid) == 0
    ):
        return MappingSummaryView(False, "", math.nan, math.nan, math.nan, 0)

    if np.any(np.isfinite(z_power_grid)):
        peak_indices = np.unravel_index(int(np.nanargmax(z_power_grid)), z_power_grid.shape)
        peak_power = float(z_power_grid[peak_indices])
        peak_x, peak_y = float(x_coords[peak_indices[0]]), float(y_coords[peak_indices[1]])
    else:
        peak_power, peak_x, peak_y = math.nan, float(x_coords[0]), float(y_coords[0])

    ax1, ax2 = axes[0].upper(), axes[1].upper()
    title = f"Power Map (Peak: {peak_power:.3f} mW at {ax1}={peak_x:.2f}, {ax2}={peak_y:.2f} \u00b5m)"
    clamped_points = int(np.sum(clamped_mask)) if clamped_mask is not None else 0
    return MappingSummaryView(True, title, peak_power, peak_x, peak_y, clamped_points)


def format_mapping_completion_message(*, render_failed: bool, clamped_points: int) -> str:
    """Format the Map Complete modal message for render failure or piezo clamping."""
    if render_failed:
        return "Power map data is retained. Select Auto Alignment to retry the 3D viewer."
    if clamped_points > 0:
        return (
            f"Power map has been generated ({clamped_points} point(s) were clamped to piezo voltage limits; "
            "actual applied coordinates are plotted)."
        )
    return "Power map has been generated."


def format_power_reading(power: object, *, min_dbm: int = -80, max_dbm: int = 0) -> tuple[str, int] | None:
    """Format a finite dBm power reading into label text and clamped progress-bar integer."""
    if isinstance(power, bool) or not isinstance(power, (int, float)) or not math.isfinite(power):
        return None
    return (f"{power:.2f} dBm", max(min_dbm, min(max_dbm, round(power))))


def format_map_points_summary(point_count: int | None, *, butt_left: bool, max_points: int) -> str:
    """Format the 2D raster point count and active sweep-axis label."""
    axes_label = "X/Z" if butt_left else "X/Y"
    if point_count is None:
        return f"Invalid bounds ({axes_label})"
    if point_count > max_points:
        return f"{point_count:,} pts ({axes_label}; max {max_points:,})"
    return f"{point_count:,} pts ({axes_label})"


def should_log_progress_info(
    message: str,
    *,
    is_final_for_axis: bool,
    last_message: str,
    elapsed_since_last_s: float,
    min_interval_s: float = 0.5,
) -> bool:
    """Decide whether a worker progress update should log at INFO rather than DEBUG."""
    is_high_rate = message.startswith(("Spiraling ", "Climbing "))
    return is_final_for_axis or (not is_high_rate and message != last_message) or elapsed_since_last_s >= min_interval_s

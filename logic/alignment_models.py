"""Pure zero-Qt availability, summary, peak, and progress formatting helpers for AlignmentPanel."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

__all__ = [
    "AlignmentAvailabilityState",
    "AlignmentPanelState",
    "AlignmentSummaryView",
    "MappingSummaryView",
    "compute_alignment_availability",
    "format_map_points_summary",
    "format_mapping_completion_message",
    "format_power_reading",
    "should_log_progress_info",
    "summarize_alignment_result",
    "summarize_mapping_result",
]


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

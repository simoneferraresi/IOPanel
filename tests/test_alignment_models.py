"""Zero-Qt pure unit tests for logic.alignment_models."""

from __future__ import annotations

import math

import numpy as np
import pytest

from logic.alignment_models import (
    AlignmentPanelState,
    compute_alignment_availability,
    format_map_points_summary,
    format_mapping_completion_message,
    format_power_reading,
    should_log_progress_info,
    summarize_alignment_result,
    summarize_mapping_result,
)


def _state(**overrides: object) -> AlignmentPanelState:
    base: dict[str, object] = {
        "hardware_ready": True,
        "shutting_down": False,
        "ct400_operation_state": "IDLE",
        "active_mode": None,
        "safety_quarantined": False,
        "start_authorized": True,
        "stop_requested": False,
    }
    base.update(overrides)
    return AlignmentPanelState(**base)  # type: ignore[arg-type]


def test_compute_alignment_availability_preserves_laser_group_when_unauthorized_or_quarantined() -> None:
    ready = compute_alignment_availability(_state())
    assert ready.laser_group_enabled is True
    assert ready.align_group_enabled is True
    assert ready.map_group_enabled is True
    assert ready.power_group_enabled is True
    assert ready.stop_button_enabled is False
    assert ready.stop_button_text == "Stop Alignment"
    assert ready.idle_ready is True
    assert ready.settings_editable is True
    assert ready.alignment_owned is False

    # Critical invariant: unauthorized port selection blocks starts without trapping the port picker.
    unauthorized = compute_alignment_availability(_state(start_authorized=False))
    assert unauthorized.laser_group_enabled is True
    assert unauthorized.settings_editable is True
    assert unauthorized.idle_ready is False
    assert unauthorized.align_group_enabled is False
    assert unauthorized.map_group_enabled is False
    assert unauthorized.power_group_enabled is False
    assert unauthorized.stop_button_enabled is False

    # Critical invariant: safety quarantine blocks starts and live power without trapping laser settings.
    quarantined = compute_alignment_availability(_state(safety_quarantined=True))
    assert quarantined.laser_group_enabled is True
    assert quarantined.settings_editable is True
    assert quarantined.idle_ready is False
    assert quarantined.align_group_enabled is False
    assert quarantined.map_group_enabled is False
    assert quarantined.power_group_enabled is False


def test_compute_alignment_availability_active_shutdown_and_stop_states() -> None:
    not_ready = compute_alignment_availability(_state(hardware_ready=False))
    assert not any(
        (
            not_ready.laser_group_enabled,
            not_ready.align_group_enabled,
            not_ready.map_group_enabled,
            not_ready.power_group_enabled,
            not_ready.stop_button_enabled,
        )
    )

    shutting_down = compute_alignment_availability(_state(shutting_down=True))
    assert not shutting_down.laser_group_enabled
    assert not shutting_down.power_group_enabled
    assert not shutting_down.idle_ready

    scanning = compute_alignment_availability(_state(ct400_operation_state="SCANNING"))
    assert scanning.laser_group_enabled is False
    assert scanning.align_group_enabled is False
    assert scanning.map_group_enabled is False
    assert scanning.power_group_enabled is True
    assert scanning.stop_button_enabled is False

    running = compute_alignment_availability(_state(ct400_operation_state="ALIGNMENT", active_mode="spiral"))
    assert running.alignment_owned is True
    assert running.laser_group_enabled is False
    assert running.align_group_enabled is False
    assert running.map_group_enabled is False
    assert running.stop_button_enabled is True
    assert running.stop_button_text == "Stop Spiral"

    stopping = compute_alignment_availability(
        _state(ct400_operation_state="ALIGNMENT", active_mode="fine alignment", stop_requested=True)
    )
    assert stopping.alignment_owned is True
    assert stopping.stop_button_enabled is False
    assert stopping.stop_button_text == "Stop Fine Alignment"


def test_summarize_alignment_result_success_variants_and_stopped() -> None:
    init_pos = {"left_x": 20.0, "left_y": 21.0, "left_z": 10.0, "right_x": 25.0, "right_y": 26.0}
    final_pos = {"left_x": 22.5, "left_y": 20.5, "left_z": 11.25, "right_x": 26.0, "right_y": 25.0}

    ok = summarize_alignment_result("Alignment successful", -25.0, -18.5, init_pos, final_pos, include_left_z=True)
    assert ok.succeeded is True
    assert ok.modal_severity == "information"
    assert ok.modal_title == "Alignment Summary"
    assert ok.update_power_value == pytest.approx(-18.5)
    assert "<font color='green'>+6.50 dB</font>" in ok.modal_body
    assert "Z=11.25 <font color='#666'>(Δ+1.25)</font>" in ok.modal_body

    # Negative gain with unchanged Z omitted when include_left_z=False.
    same_z = {**final_pos, "left_z": 10.0}
    loss = summarize_alignment_result("Alignment successful", -15.0, -18.0, init_pos, same_z, include_left_z=False)
    assert "<font color='red'>-3.00 dB</font>" in loss.modal_body
    assert "Z=10.00" not in loss.modal_body

    # Non-finite power formats cleanly as N/A.
    nan_view = summarize_alignment_result("Alignment successful", math.nan, math.nan, init_pos, same_z)
    assert "Initial Power: N/A" in nan_view.modal_body
    assert "Final Power: <b>N/A</b>" in nan_view.modal_body
    assert "<font color='red'>N/A</font>" in nan_view.modal_body

    # Non-success or missing positions produce warning modal without updating power display.
    cancelled = summarize_alignment_result("Alignment cancelled", -20.0, -20.0, init_pos, final_pos)
    assert cancelled.succeeded is False
    assert cancelled.modal_severity == "warning"
    assert cancelled.modal_title == "Alignment Stopped"
    assert cancelled.update_power_value is None
    assert "Alignment cancelled" in cancelled.modal_body

    missing_pos = summarize_alignment_result("Alignment successful", -20.0, -19.0, {}, final_pos)
    assert missing_pos.succeeded is False
    assert missing_pos.modal_severity == "warning"


def test_summarize_mapping_result_and_completion_messages() -> None:
    empty = summarize_mapping_result(np.array([]), np.array([0.0]), np.zeros((0, 1)))
    assert empty.has_data is False and math.isnan(empty.peak_power)

    none_case = summarize_mapping_result(None, np.array([0.0]), np.ones((1, 1)))
    assert none_case.has_data is False

    x = np.array([-1.0, 0.5, 2.0])
    y = np.array([0.0, 1.5])
    z = np.array([[0.2, 0.4], [1.25, 3.5], [0.8, 2.0]])
    clamped = np.array([[False, False], [True, False], [True, True]])
    summary = summarize_mapping_result(x, y, z, axes=("x", "z"), clamped_mask=clamped)
    assert summary.has_data is True
    assert summary.peak_power == pytest.approx(3.5)
    assert summary.peak_x == pytest.approx(0.5)
    assert summary.peak_y == pytest.approx(1.5)
    assert summary.clamped_points == 3
    assert summary.title == "Power Map (Peak: 3.500 mW at X=0.50, Z=1.50 \u00b5m)"

    all_nan = summarize_mapping_result(x, y, np.full((3, 2), np.nan))
    assert all_nan.has_data is True
    assert math.isnan(all_nan.peak_power)
    assert all_nan.peak_x == pytest.approx(-1.0)
    assert all_nan.peak_y == pytest.approx(0.0)

    assert "retry the 3D viewer" in format_mapping_completion_message(render_failed=True, clamped_points=2)
    assert "3 point(s) were clamped" in format_mapping_completion_message(render_failed=False, clamped_points=3)
    assert format_mapping_completion_message(render_failed=False, clamped_points=0) == "Power map has been generated."


def test_power_reading_map_summary_and_progress_log_helpers() -> None:
    assert format_power_reading(-25.4) == ("-25.40 dBm", -25)
    assert format_power_reading(-120.0) == ("-120.00 dBm", -80)
    assert format_power_reading(12.0) == ("12.00 dBm", 0)
    for bad in (True, False, "10", math.nan, math.inf, -math.inf):
        assert format_power_reading(bad) is None

    assert format_map_points_summary(None, butt_left=True, max_points=1000) == "Invalid bounds (X/Z)"
    assert format_map_points_summary(150, butt_left=False, max_points=1000) == "150 pts (X/Y)"
    assert format_map_points_summary(1500, butt_left=True, max_points=1000) == "1,500 pts (X/Z; max 1,000)"

    assert (
        should_log_progress_info("Spiraling x", is_final_for_axis=False, last_message="prev", elapsed_since_last_s=0.1)
        is False
    )
    assert (
        should_log_progress_info(
            "Spiraling x", is_final_for_axis=False, last_message="Spiraling x", elapsed_since_last_s=0.5
        )
        is True
    )
    assert (
        should_log_progress_info(
            "Finished axis", is_final_for_axis=True, last_message="Finished axis", elapsed_since_last_s=0.0
        )
        is True
    )
    assert (
        should_log_progress_info(
            "Starting axis", is_final_for_axis=False, last_message="Other", elapsed_since_last_s=0.05
        )
        is True
    )

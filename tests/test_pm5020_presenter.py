"""Zero-Qt pure unit tests for PM5020 presenter logic and folded EDFA presentation formatters."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from hardware.edfa_types import (
    EDFAConfiguration,
    EDFAObservationStatusInput,
    EDFAOpticalPower,
    EDFAState,
    EDFAStatus,
    EDFATelemetry,
    PowerUnit,
    format_edfa_alarms,
    format_edfa_configuration_fields,
    format_edfa_observations_status,
    format_edfa_power,
    format_edfa_telemetry_view,
)
from hardware.pm5020_types import ChannelConfig, PM5020State, PowerChannel
from logic.pm5020_presenter import (
    DEFAULT_QUARANTINE_MESSAGE,
    DEFAULT_RECOVERY_MESSAGE,
    DEFAULT_SAVE_TRACES_TOOLTIP,
    PM5020ActivityInput,
    PM5020AvailabilityInputs,
    PM5020InstrumentStateInput,
    PM5020StatusSnapshot,
    PM5020TraceExportGateInput,
    PM5020TraceMetadataInput,
    can_start_trace_export,
    compute_pm5020_control_availability,
    convert_manual_range_text,
    format_interval_for_unit,
    format_save_traces_tooltip,
    format_trace_export_plan,
    format_watts_in_unit,
    parse_interval_ms,
    parse_manual_range_watts,
    power_range_bounds_for_unit,
    resolve_activity_transition,
    resolve_instrument_state_transition,
    validate_start_preconditions,
)


def _base_availability(**overrides: object) -> PM5020AvailabilityInputs:
    defaults: dict[str, object] = {
        "backend_state": PM5020State.IDLE,
        "quarantined": False,
        "can_confirm_recovery": False,
        "quarantine_reason": None,
        "has_error_text": False,
        "sync_active": False,
        "shutting_down": False,
        "shutdown_requested": False,
        "connection_request_pending": False,
        "configuration_applied": True,
        "interval_valid": True,
        "monitor_session": False,
        "paused": False,
        "resuming_interval_pending": False,
        "has_trace_samples": True,
        "trace_recording_active": False,
        "trace_export_busy": False,
        "ch1_auto_range": True,
        "ch2_auto_range": False,
    }
    defaults.update(overrides)
    return PM5020AvailabilityInputs(**defaults)  # type: ignore[arg-type]


def test_pm5020_status_snapshot_and_range_interval_math() -> None:
    snap = PM5020StatusSnapshot(
        state=PM5020State.IDLE,
        activity="Connected / idle",
        shutdown_requested=False,
        sync_active=False,
        connection_request_pending=False,
        quarantined=False,
        can_confirm_recovery=False,
        simulated=True,
        resource_name="USB0::SIM::INSTR",
    )
    assert snap.state is PM5020State.IDLE and snap.simulated is True

    assert format_watts_in_unit(3.0 * 1e-9, "µW") == "0.003"
    assert power_range_bounds_for_unit("mW") == pytest.approx((1e-12, 1e6))
    assert convert_manual_range_text("1", "mW", "µW", acceptable_input=True) == "1000"
    assert convert_manual_range_text("bad", "mW", "µW", acceptable_input=False) == "1000"
    assert convert_manual_range_text("-5", "mW", "W", acceptable_input=True) == "0.001"

    assert parse_manual_range_watts("1e-15", "W", channel_value=1, acceptable_input=True) == pytest.approx(1e-15)
    with pytest.raises(ValueError, match="CH1: enter a valid manual power range"):
        parse_manual_range_watts("1,000", "mW", channel_value=1, acceptable_input=False)
    with pytest.raises(ValueError, match="CH2: manual power range must be positive"):
        parse_manual_range_watts("0", "mW", channel_value=2, acceptable_input=True)

    assert parse_interval_ms("0.25", "s", acceptable_input=True) == 250
    assert parse_interval_ms("5000", "ms", acceptable_input=True) == 5000
    assert format_interval_for_unit(500, "s") == "0.5"
    assert format_interval_for_unit(500, "ms") == "500"
    with pytest.raises(ValueError, match="250 and 5000 ms"):
        parse_interval_ms("200", "ms", acceptable_input=True)

    assert format_save_traces_tooltip(100, 0) == DEFAULT_SAVE_TRACES_TOOLTIP
    assert "4 older samples dropped" in format_save_traces_tooltip(6, 4)


def test_pm5020_control_availability_idle_monitoring_quarantine_and_sync() -> None:
    idle = compute_pm5020_control_availability(_base_availability())
    assert idle.can_start is True
    assert idle.pause_resume_enabled is False
    assert idle.stop_enabled is False
    assert idle.can_save_traces is True
    assert idle.channel_controls_enabled is True
    assert idle.ch1_manual_range_enabled is False and idle.ch2_manual_range_enabled is True

    monitoring = compute_pm5020_control_availability(_base_availability(monitor_session=True))
    assert monitoring.can_start is False
    assert monitoring.pause_resume_enabled is True and monitoring.pause_button_shows_resume is False
    assert monitoring.stop_enabled is True
    assert monitoring.can_save_traces is False
    assert monitoring.channel_controls_enabled is False and monitoring.ch2_manual_range_enabled is False

    paused_bad_iv = compute_pm5020_control_availability(
        _base_availability(monitor_session=True, paused=True, interval_valid=False)
    )
    assert paused_bad_iv.pause_button_shows_resume is True and paused_bad_iv.pause_resume_enabled is False

    quarantined = compute_pm5020_control_availability(
        _base_availability(quarantined=True, can_confirm_recovery=True, quarantine_reason="close failed")
    )
    assert quarantined.confirm_recovery_visible is True and quarantined.confirm_recovery_enabled is True
    assert quarantined.quarantine_error_message == "close failed" and quarantined.can_start is False

    sync_locked = compute_pm5020_control_availability(
        _base_availability(sync_active=True, quarantined=True, can_confirm_recovery=True, has_error_text=True)
    )
    assert sync_locked.confirm_recovery_enabled is False
    assert sync_locked.show_existing_error is True and sync_locked.quarantine_error_message is None


def test_pm5020_instrument_state_and_activity_transitions() -> None:
    stale_disc = resolve_instrument_state_transition(
        PM5020InstrumentStateInput(
            state=PM5020State.DISCONNECTED,
            current_activity="Connecting",
            connection_request_pending=True,
            connection_operation_started=False,
            quarantined=False,
            quarantine_reason=None,
            has_error_text=False,
            configuration_dirty=True,
            has_pending_configuration=False,
        )
    )
    assert stale_disc.ignore is True

    error_tr = resolve_instrument_state_transition(
        PM5020InstrumentStateInput(
            state=PM5020State.ERROR,
            current_activity="Monitoring",
            connection_request_pending=True,
            connection_operation_started=True,
            quarantined=False,
            quarantine_reason=None,
            has_error_text=False,
            configuration_dirty=False,
            has_pending_configuration=False,
        )
    )
    assert error_tr.enter_recovery is True and error_tr.next_activity == "Recovery required"
    assert error_tr.error_message == DEFAULT_RECOVERY_MESSAGE and error_tr.invalidate_configuration is True

    idle_tr = resolve_instrument_state_transition(
        PM5020InstrumentStateInput(
            state=PM5020State.IDLE,
            current_activity="Connecting",
            connection_request_pending=True,
            connection_operation_started=True,
            quarantined=False,
            quarantine_reason=None,
            has_error_text=False,
            configuration_dirty=True,
            has_pending_configuration=False,
        )
    )
    assert idle_tr.clear_connection_pending is True and idle_tr.start_configuration_timer is True

    resume_tr = resolve_activity_transition(
        PM5020ActivityInput(
            activity="Monitoring",
            backend_state=PM5020State.IDLE,
            connection_request_pending=False,
            connection_operation_started=False,
            quarantined=False,
            quarantine_reason=None,
            has_error_text=False,
            shutdown_requested=False,
            shutting_down=False,
            paused=True,
            resuming_interval_ms=500,
            requested_interval_ms=750,
            configuration_dirty=False,
            has_pending_configuration=False,
            redraw_pending=True,
            is_visible=True,
        )
    )
    assert resume_tr.session_action == "monitor"
    assert resume_tr.resumed_interval_ms == 500 and resume_tr.send_interval_update is True
    assert resume_tr.flush_redraw is True

    q_override = resolve_activity_transition(
        PM5020ActivityInput(
            activity="Disconnected",
            backend_state=PM5020State.DISCONNECTED,
            connection_request_pending=False,
            connection_operation_started=False,
            quarantined=True,
            quarantine_reason=None,
            has_error_text=False,
            shutdown_requested=False,
            shutting_down=False,
            paused=False,
            resuming_interval_ms=None,
            requested_interval_ms=1000,
            configuration_dirty=False,
            has_pending_configuration=False,
            redraw_pending=False,
            is_visible=True,
        )
    )
    assert q_override.activity == "Recovery required"
    assert q_override.error_message == DEFAULT_QUARANTINE_MESSAGE and q_override.clear_error is False


def test_pm5020_start_preconditions_and_export_plan() -> None:
    assert (
        validate_start_preconditions((PowerChannel.CH1,), sync_active=True, start_button_enabled=True).can_proceed
        is False
    )
    no_ch = validate_start_preconditions((), sync_active=False, start_button_enabled=True)
    assert no_ch.can_proceed is False and no_ch.error_message is not None
    assert (
        validate_start_preconditions((PowerChannel.CH1,), sync_active=False, start_button_enabled=True).can_proceed
        is True
    )

    assert can_start_trace_export(
        PM5020TraceExportGateInput(
            shutting_down=False,
            trace_recording_active=False,
            monitor_session=False,
            sync_active=False,
            export_busy=False,
            has_trace_samples=True,
        )
    )
    assert not can_start_trace_export(
        PM5020TraceExportGateInput(
            shutting_down=False,
            trace_recording_active=False,
            monitor_session=False,
            sync_active=False,
            export_busy=True,
            has_trace_samples=True,
        )
    )

    t0 = datetime(2026, 12, 5, 12, 0, 10, tzinfo=UTC)
    plan = format_trace_export_plan(
        PM5020TraceMetadataInput(
            channel_configs=((PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0)),),
            started_at_utc=t0,
            completed_at_utc=t0 - timedelta(seconds=2),
            backend="simulation",
            initial_poll_interval_ms=1000,
            final_poll_interval_ms=1000,
            dropped_sample_count=3,
        )
    )
    assert plan.wall_clock_step_detected is True and plan.wall_clock_step_warning is not None
    assert plan.default_base_name == "pm5020_traces_20261205T120010Z"


def test_folded_edfa_types_formatting_alarms_config_invalidation_and_observations() -> None:
    assert format_edfa_power(None) == "—"
    assert format_edfa_power(None, nonnumeric_reply="Off").startswith("Off")
    clamped = EDFAOpticalPower.from_measured_linear_or_dbm(-0.01, PowerUnit.MW)
    assert format_edfa_power(clamped) == "0 mW (dark offset: -0.01 mW)"

    dt_cest = datetime(2026, 12, 5, 14, 30, 0, tzinfo=timezone(timedelta(hours=2)))
    base_status = EDFAStatus((1 << 0) | (1 << 20) | (1 << 21))
    prev_cfg = EDFAConfiguration(
        base_status,
        EDFAOpticalPower(2.0, PowerUnit.W),
        0.5,
        1.2,
        dt_cest,
        gain_setpoint_db=15.0,
        gain_limit_db=30.0,
    )
    cfg_fields = dict(format_edfa_configuration_fields(prev_cfg))
    assert cfg_fields["edfaGainLimitLabel"] == "30 dB"
    assert cfg_fields["edfaConfigUpdatedLabel"] == "2026-12-05 12:30:00 UTC"

    fault_word = (1 << 16) | (1 << 2) | (1 << 3) | (1 << 5) | (1 << 14) | (1 << 21) | (1 << 31)
    report = EDFATelemetry(
        EDFAStatus(fault_word),
        None,
        0.25,
        28.5,
        dt_cest,
        input_power=EDFAOpticalPower(0.1, PowerUnit.MW),
        minimum_input_power=EDFAOpticalPower(0.5, PowerUnit.MW),
        output_power_non_numeric_reply="Off",
    )
    alarms = format_edfa_alarms(report)
    assert alarms.emission_starting_alert is True and alarms.three_second_startup_alert is True
    assert alarms.startup_banner_text is not None and "bit 5" in alarms.startup_banner_text
    assert "Interlock open" in alarms.observations_summary
    assert "Overtemperature" in alarms.observations_summary
    assert "Unassigned status bits set (0x80000000)" in alarms.observations_summary
    assert "Input reading below device threshold" in alarms.observations_summary

    view = format_edfa_telemetry_view(report, previous_configuration=prev_cfg)
    assert view.invalidates_configuration is True
    fields = dict(view.field_texts)
    assert fields["edfaControlModeLabel"] == "ACC"
    assert fields["edfaUpdatedLabel"] == "2026-12-05 12:30:00 UTC"
    assert fields["edfaReflectionLabel"] == "Not available"

    status_err = format_edfa_observations_status(
        EDFAObservationStatusInput(
            backend_mode="simulation",
            state=EDFAState.IDLE,
            activity="Connected",
            operation_pending=False,
            monitoring=False,
            last_error="VISA timeout",
            last_observations="No alarm bits asserted",
        )
    )
    assert status_err == "EDFA [SIM]: Error — see EDFA tab"

    status_gpib = format_edfa_observations_status(
        EDFAObservationStatusInput(
            backend_mode="physical",
            state=EDFAState.IDLE,
            activity="Monitoring (read-only)",
            operation_pending=False,
            monitoring=True,
            last_error=None,
            last_observations=None,
        )
    )
    assert status_gpib == "EDFA [GPIB]: Monitoring — awaiting telemetry"

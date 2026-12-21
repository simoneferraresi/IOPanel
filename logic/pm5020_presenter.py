"""Pure zero-Qt presentation models, range math, and state transition helpers for PM5020Panel."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from hardware.pm5020_types import ChannelConfig, PM5020State, PowerChannel
from logic.pm5020_trace_export import default_pm5020_trace_export_name, validate_pm5020_trace_metadata

HISTORY_SECONDS: tuple[int, ...] = (10, 30, 60, 300, 600)
MAX_HISTORY_POINTS: int = 2400
POWER_RANGE_SCALES: dict[str, float] = {"W": 1.0, "mW": 1e-3, "µW": 1e-6, "nW": 1e-9}
POWER_RANGE_EXPONENTS: dict[str, int] = {"W": 0, "mW": -3, "µW": -6, "nW": -9}
DEFAULT_SAVE_TRACES_TOOLTIP = "Save complete PM5020 recording (CH1 and CH2), not only this plot"
MIN_POLL_INTERVAL_MS = 250
MAX_POLL_INTERVAL_MS = 5000
INTERVAL_ERROR_MESSAGE = "Enter an update interval between 250 and 5000 ms."
DEFAULT_QUARANTINE_MESSAGE = "PM5020 is quarantined until explicit recovery."
DEFAULT_RECOVERY_MESSAGE = "Recovery required. Stop monitoring, disconnect, and reconnect deliberately."

_TERMINAL_ACTIVITIES = frozenset({"Connected / idle", "Disconnected", "Recovery required"})
_REDRAW_FLUSH_ACTIVITIES = frozenset({"Monitoring", "Paused", "Connected / idle", "Disconnected", "Recovery required"})
_MONITORING_ACTIVITIES = frozenset({"Monitoring", "Busy with acquisition"})
_TRANSITION_ACTIVITIES = frozenset({"Connecting", "Disconnecting"})
SessionAction = Literal["unchanged", "pause", "monitor", "stop"]


@dataclass(frozen=True, slots=True)
class PM5020StatusSnapshot:
    state: PM5020State
    activity: str
    shutdown_requested: bool
    sync_active: bool
    connection_request_pending: bool
    quarantined: bool
    can_confirm_recovery: bool
    simulated: bool
    resource_name: str


@dataclass(frozen=True, slots=True)
class PM5020AvailabilityInputs:
    backend_state: PM5020State
    quarantined: bool
    can_confirm_recovery: bool
    quarantine_reason: str | None
    has_error_text: bool
    sync_active: bool
    shutting_down: bool
    shutdown_requested: bool
    connection_request_pending: bool
    configuration_applied: bool
    interval_valid: bool
    monitor_session: bool
    paused: bool
    resuming_interval_pending: bool
    has_trace_samples: bool
    trace_recording_active: bool
    trace_export_busy: bool
    ch1_auto_range: bool
    ch2_auto_range: bool


@dataclass(frozen=True, slots=True)
class PM5020ControlAvailability:
    confirm_recovery_visible: bool
    confirm_recovery_enabled: bool
    quarantine_error_message: str | None
    show_existing_error: bool
    can_start: bool
    pause_button_shows_resume: bool
    pause_resume_enabled: bool
    stop_enabled: bool
    can_save_traces: bool
    channel_controls_enabled: bool
    ch1_manual_range_enabled: bool
    ch2_manual_range_enabled: bool


@dataclass(frozen=True, slots=True)
class PM5020InstrumentStateInput:
    state: PM5020State
    current_activity: str
    connection_request_pending: bool
    connection_operation_started: bool
    quarantined: bool
    quarantine_reason: str | None
    has_error_text: bool
    configuration_dirty: bool
    has_pending_configuration: bool


@dataclass(frozen=True, slots=True)
class PM5020InstrumentStateTransition:
    ignore: bool = False
    clear_connection_pending: bool = False
    invalidate_configuration: bool = False
    enter_recovery: bool = False
    next_activity: str = ""
    error_message: str | None = None
    show_existing_error: bool = False
    start_configuration_timer: bool = False


@dataclass(frozen=True, slots=True)
class PM5020ActivityInput:
    activity: str
    backend_state: PM5020State
    connection_request_pending: bool
    connection_operation_started: bool
    quarantined: bool
    quarantine_reason: str | None
    has_error_text: bool
    shutdown_requested: bool
    shutting_down: bool
    paused: bool
    resuming_interval_ms: int | None
    requested_interval_ms: int
    configuration_dirty: bool
    has_pending_configuration: bool
    redraw_pending: bool
    is_visible: bool


@dataclass(frozen=True, slots=True)
class PM5020ActivityTransition:
    ignore: bool = False
    mark_operation_started: bool = False
    activity: str = ""
    clear_error: bool = False
    error_message: str | None = None
    show_existing_error: bool = False
    session_action: SessionAction = "unchanged"
    resumed_interval_ms: int | None = None
    send_interval_update: bool = False
    start_configuration_timer: bool = False
    clear_connection_pending: bool = False
    flush_redraw: bool = False


@dataclass(frozen=True, slots=True)
class PM5020StartPrecondition:
    can_proceed: bool
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class PM5020TraceExportGateInput:
    shutting_down: bool
    trace_recording_active: bool
    monitor_session: bool
    sync_active: bool
    export_busy: bool
    has_trace_samples: bool


@dataclass(frozen=True, slots=True)
class PM5020TraceExportPlan:
    channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...]
    wall_clock_step_detected: bool
    wall_clock_step_warning: str | None
    default_base_name: str


@dataclass(frozen=True, slots=True)
class PM5020TraceMetadataInput:
    channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...]
    started_at_utc: datetime
    completed_at_utc: datetime
    backend: str
    initial_poll_interval_ms: int
    final_poll_interval_ms: int
    dropped_sample_count: int


def format_range_decimal(value: Decimal) -> str:
    return f"{float(value.normalize()):.12g}"


def format_watts_in_unit(watts: float, unit: str) -> str:
    return format_range_decimal(Decimal(f"{float(watts):.12g}").scaleb(-POWER_RANGE_EXPONENTS[unit]))


def power_range_bounds_for_unit(unit: str) -> tuple[float, float]:
    exp = POWER_RANGE_EXPONENTS[unit]
    return (float(Decimal("1e-15").scaleb(-exp)), float(Decimal("1e3").scaleb(-exp)))


def convert_manual_range_text(text: str, from_unit: str, to_unit: str, *, acceptable_input: bool) -> str:
    target_exp = POWER_RANGE_EXPONENTS[to_unit]
    fallback = Decimal("1e-3").scaleb(-target_exp)
    if not acceptable_input:
        return format_range_decimal(fallback)
    try:
        scaled = Decimal(text.strip()).scaleb(POWER_RANGE_EXPONENTS[from_unit] - target_exp)
    except InvalidOperation:
        return format_range_decimal(fallback)
    return format_range_decimal(scaled if scaled.is_finite() and scaled > 0 else fallback)


def parse_manual_range_watts(text: str, unit: str, *, channel_value: int, acceptable_input: bool) -> float:
    if not acceptable_input:
        raise ValueError(f"CH{channel_value}: enter a valid manual power range")
    try:
        value = Decimal(text.strip())
    except InvalidOperation as exc:
        raise ValueError(f"CH{channel_value}: enter a valid manual power range") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError(f"CH{channel_value}: manual power range must be positive")
    return float(value.scaleb(POWER_RANGE_EXPONENTS[unit]))


def parse_interval_ms(text: str, unit: str, *, acceptable_input: bool) -> int:
    if not acceptable_input:
        raise ValueError(INTERVAL_ERROR_MESSAGE)
    factor = 1000 if unit == "s" else 1
    try:
        milliseconds = round(float(text) * factor)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(INTERVAL_ERROR_MESSAGE) from exc
    if not MIN_POLL_INTERVAL_MS <= milliseconds <= MAX_POLL_INTERVAL_MS:
        raise ValueError(INTERVAL_ERROR_MESSAGE)
    return milliseconds


def format_interval_for_unit(milliseconds: float, unit: str) -> str:
    return f"{milliseconds / 1000:g}" if unit == "s" else f"{milliseconds:g}"


def format_save_traces_tooltip(max_samples: int, dropped_samples: int) -> str:
    if dropped_samples <= 0:
        return DEFAULT_SAVE_TRACES_TOOLTIP
    return (
        f"Save PM5020 recording (CH1 and CH2; ring buffer capped at "
        f"{max_samples:,} samples, {dropped_samples:,} older samples dropped)"
    )


def _quarantine_banner(
    quarantined: bool, has_error: bool, reason: str | None, fallback: str
) -> tuple[str | None, bool]:
    if not quarantined:
        return None, False
    return (None, True) if has_error else (reason or fallback, False)


def _session_buttons(inputs: PM5020AvailabilityInputs, *, recovering: bool) -> tuple[bool, bool, bool]:
    ready = inputs.backend_state is PM5020State.IDLE and not inputs.quarantined
    not_sync = not inputs.sync_active
    can_start = (
        ready
        and inputs.configuration_applied
        and inputs.interval_valid
        and not recovering
        and not inputs.monitor_session
    )
    pause_ok = inputs.monitor_session and not recovering and not inputs.resuming_interval_pending
    can_pause = pause_ok and (not inputs.paused or inputs.interval_valid)
    return (can_start and not_sync, can_pause and not_sync, (inputs.monitor_session or inputs.paused) and not_sync)


def compute_pm5020_control_availability(inputs: PM5020AvailabilityInputs) -> PM5020ControlAvailability:
    recovering = inputs.backend_state is PM5020State.ERROR or inputs.quarantined
    recovery_ok = inputs.can_confirm_recovery and not inputs.sync_active and not inputs.shutting_down
    q_msg, show_existing = _quarantine_banner(
        inputs.quarantined, inputs.has_error_text, inputs.quarantine_reason, DEFAULT_QUARANTINE_MESSAGE
    )
    can_start, can_pause, can_stop = _session_buttons(inputs, recovering=recovering)
    trace_idle = not inputs.trace_recording_active and not inputs.monitor_session and not inputs.trace_export_busy
    can_save = inputs.has_trace_samples and trace_idle and not inputs.sync_active and not inputs.shutdown_requested
    editable = not inputs.monitor_session and not inputs.paused and not inputs.sync_active
    return PM5020ControlAvailability(
        inputs.can_confirm_recovery,
        recovery_ok and not inputs.connection_request_pending,
        q_msg,
        show_existing,
        can_start,
        inputs.paused,
        can_pause,
        can_stop,
        can_save,
        editable,
        editable and not inputs.ch1_auto_range,
        editable and not inputs.ch2_auto_range,
    )


def resolve_instrument_state_transition(inputs: PM5020InstrumentStateInput) -> PM5020InstrumentStateTransition:
    state = inputs.state
    if (
        state is PM5020State.DISCONNECTED
        and inputs.connection_request_pending
        and not inputs.connection_operation_started
    ):
        return PM5020InstrumentStateTransition(ignore=True)
    clear_pending = state in {PM5020State.IDLE, PM5020State.ERROR} or (
        state is PM5020State.DISCONNECTED and inputs.connection_operation_started
    )
    pending_after = False if clear_pending else inputs.connection_request_pending
    invalidate_cfg = state in {PM5020State.DISCONNECTED, PM5020State.ERROR}
    enter_recovery = state is PM5020State.ERROR or inputs.quarantined
    next_activity, err_msg, show_existing = inputs.current_activity, None, False
    if enter_recovery:
        if inputs.current_activity != "Disconnecting" or not pending_after:
            next_activity = "Recovery required"
        err_msg, show_existing = _quarantine_banner(
            True, inputs.has_error_text, inputs.quarantine_reason, DEFAULT_RECOVERY_MESSAGE
        )
    dirty_after = True if invalidate_cfg else inputs.configuration_dirty
    pending_cfg = False if invalidate_cfg else inputs.has_pending_configuration
    start_cfg = state is PM5020State.IDLE and not inputs.quarantined and dirty_after and not pending_cfg
    return PM5020InstrumentStateTransition(
        False, clear_pending, invalidate_cfg, enter_recovery, next_activity, err_msg, show_existing, start_cfg
    )


def _resolve_activity_session(
    activity: str, *, paused: bool, resuming_ms: int | None, requested_ms: int
) -> tuple[SessionAction, int | None, bool]:
    if activity == "Paused":
        return "pause", None, False
    if activity in _MONITORING_ACTIVITIES:
        if not paused:
            return "monitor", None, False
        applied = resuming_ms if resuming_ms is not None else requested_ms
        return "monitor", applied, requested_ms != applied
    return ("stop", None, False) if activity in _TERMINAL_ACTIVITIES else ("unchanged", None, False)


def resolve_activity_transition(inputs: PM5020ActivityInput) -> PM5020ActivityTransition:
    raw = inputs.activity
    if raw == "Disconnected" and inputs.connection_request_pending and not inputs.connection_operation_started:
        return PM5020ActivityTransition(ignore=True)
    force_rec = inputs.backend_state is PM5020State.ERROR or (inputs.quarantined and not inputs.shutdown_requested)
    activity = "Recovery required" if force_rec and raw not in {"Recovery required", "Disconnecting"} else raw
    clear_error = activity in {"Connected / idle", "Disconnected"} and not inputs.quarantined
    err_msg, show_existing = (
        (None, False)
        if clear_error
        else _quarantine_banner(
            inputs.quarantined, inputs.has_error_text, inputs.quarantine_reason, DEFAULT_QUARANTINE_MESSAGE
        )
    )
    action, resumed_ms, send_upd = _resolve_activity_session(
        activity,
        paused=inputs.paused,
        resuming_ms=inputs.resuming_interval_ms,
        requested_ms=inputs.requested_interval_ms,
    )
    cfg_ready = activity == "Connected / idle" and not inputs.quarantined and inputs.configuration_dirty
    flush = inputs.redraw_pending and activity in _REDRAW_FLUSH_ACTIVITIES and inputs.is_visible
    return PM5020ActivityTransition(
        False,
        raw in _TRANSITION_ACTIVITIES,
        activity,
        clear_error,
        err_msg,
        show_existing,
        action,
        resumed_ms,
        send_upd,
        cfg_ready and not inputs.has_pending_configuration,
        activity in _TERMINAL_ACTIVITIES,
        flush and not inputs.shutting_down,
    )


def validate_start_preconditions(
    enabled_channels: tuple[PowerChannel, ...], *, sync_active: bool, start_button_enabled: bool
) -> PM5020StartPrecondition:
    if sync_active or not start_button_enabled:
        return PM5020StartPrecondition(can_proceed=False)
    if not enabled_channels:
        return PM5020StartPrecondition(
            can_proceed=False, error_message="Enable at least one channel before monitoring."
        )
    return PM5020StartPrecondition(can_proceed=True)


def can_start_trace_export(inputs: PM5020TraceExportGateInput) -> bool:
    idle = not inputs.trace_recording_active and not inputs.monitor_session and not inputs.export_busy
    return inputs.has_trace_samples and idle and not inputs.shutting_down and not inputs.sync_active


def format_trace_export_plan(meta: PM5020TraceMetadataInput) -> PM5020TraceExportPlan:
    configs, step_detected, step_warning = validate_pm5020_trace_metadata(
        channel_configs=meta.channel_configs,
        started_at_utc=meta.started_at_utc,
        completed_at_utc=meta.completed_at_utc,
        backend=meta.backend,
        initial_poll_interval_ms=meta.initial_poll_interval_ms,
        final_poll_interval_ms=meta.final_poll_interval_ms,
        dropped_sample_count=meta.dropped_sample_count,
    )
    return PM5020TraceExportPlan(
        configs, step_detected, step_warning, default_pm5020_trace_export_name(meta.started_at_utc)
    )

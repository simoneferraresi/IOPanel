"""Pure zero-Qt stateful session, generation, configuration, and interval tracker for PM5020Panel."""

from __future__ import annotations

from dataclasses import dataclass, field

from hardware.pm5020_types import ChannelConfig, PM5020State, PowerChannel
from logic.device_lease_registry import LeaseState, ResourceSnapshot
from logic.pm5020_presenter import (
    PM5020ActivityInput,
    PM5020ActivityTransition,
    PM5020AvailabilityInputs,
    PM5020ControlAvailability,
    PM5020InstrumentStateInput,
    PM5020InstrumentStateTransition,
    PM5020StatusSnapshot,
    compute_pm5020_control_availability,
    resolve_activity_transition,
    resolve_instrument_state_transition,
)
from logic.pm5020_units import ConfigurationRequest


def pm5020_lease_flags(snap: ResourceSnapshot | None) -> tuple[bool, str | None, bool]:
    """Return ``(is_quarantined, quarantine_reason, can_confirm_recovery)`` for a lease snapshot."""
    if snap is None or snap.state is not LeaseState.UNCERTAIN:
        return False, None, False
    reason = snap.reason or "PM5020 ownership is uncertain; explicit operator recovery is required."
    return True, reason, snap.owner == "pm5020-owner-worker"


@dataclass(frozen=True, slots=True)
class PM5020PanelEnv:
    """Live panel UI/lease flags passed into ``PM5020SessionState`` transition helpers."""

    quarantined: bool
    quarantine_reason: str | None
    can_confirm_recovery: bool
    has_error_text: bool
    shutdown_requested: bool
    shutting_down: bool
    is_visible: bool = False
    redraw_pending: bool = False
    interval_valid: bool = True
    has_trace_samples: bool = False
    trace_recording_active: bool = False
    trace_export_busy: bool = False
    ch1_auto_range: bool = True
    ch2_auto_range: bool = True


@dataclass
class PM5020SessionState:
    """Pure mutable state machine tracking PM5020 connection, configuration, and polling epochs."""

    connection_request_pending: bool = False
    connection_operation_started: bool = False
    sync_active: bool = False
    backend_state: PM5020State = PM5020State.DISCONNECTED
    activity: str = "Disconnected"
    configuration_applied: bool = False
    configuration_dirty: bool = True
    settings_revision: int = 0
    connection_generation: int = 0
    next_connection_generation: int = 0
    configuration_request_id: int = 0
    pending_configuration: tuple[int, int, int] | None = None
    monitor_session_id: int = 0
    interval_request_id: int = 0
    pending_interval_request: tuple[int, int, int] | None = None
    in_flight_interval_requests: dict[tuple[int, int, int], int] = field(default_factory=dict)
    resuming_interval_ms: int | None = None
    requested_interval_ms: int = 1000
    acknowledged_interval_ms: int = 1000
    starting_interval_ms: int = 1000
    monitor_session: bool = False
    paused: bool = False
    last_elapsed: float = 0.0
    pending_start_configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()

    def allocate_connection_generation(self) -> int:
        self.next_connection_generation = max(self.next_connection_generation, self.connection_generation) + 1
        return self.next_connection_generation

    def record_connection_generation(self, generation: int) -> None:
        self.connection_generation = generation
        self.next_connection_generation = max(self.next_connection_generation, generation)

    def reset_monitoring_flags(self) -> None:
        self.monitor_session = self.paused = False
        self.pending_interval_request = self.resuming_interval_ms = None
        self.in_flight_interval_requests.clear()

    def invalidate_configuration(self) -> None:
        self.configuration_applied, self.configuration_dirty, self.pending_configuration = False, True, None

    def bump_settings_revision(self) -> None:
        self.settings_revision += 1
        self.invalidate_configuration()

    def can_auto_configure(self, *, shutdown_requested: bool) -> bool:
        return (
            self.backend_state is PM5020State.IDLE
            and not (self.monitor_session or self.paused or self.sync_active or shutdown_requested)
            and self.configuration_dirty
            and self.pending_configuration is None
        )

    def can_schedule_config_edit(self) -> bool:
        return self.backend_state is PM5020State.IDLE and not self.monitor_session and not self.paused

    def build_configuration_request(
        self, settings: tuple[tuple[PowerChannel, ChannelConfig], ...]
    ) -> ConfigurationRequest:
        self.configuration_request_id += 1
        req = ConfigurationRequest(
            self.connection_generation, self.configuration_request_id, self.settings_revision, settings
        )
        self.pending_configuration = (req.generation, req.request_id, req.settings_revision)
        self.configuration_applied = False
        return req

    def apply_configuration_result(
        self, generation: int, request_id: int, revision: int, *, success: bool
    ) -> tuple[bool, bool, str]:
        if self.pending_configuration != (generation, request_id, revision):
            return False, False, ""
        self.pending_configuration = None
        valid = (
            success
            and generation == self.connection_generation
            and revision == self.settings_revision
            and self.backend_state is PM5020State.IDLE
        )
        self.configuration_applied, self.configuration_dirty = valid, False
        suffix = (
            "configuration acknowledged."
            if valid
            else "setting not confirmed."
            if not success
            else "settings changed before acknowledgement."
        )
        return True, valid, suffix

    def check_connect_gate(self, *, shutting_down: bool, quarantined: bool) -> str:
        """Return ``'ignore'``, ``'quarantined'``, or ``'connect'``."""
        if self.sync_active or shutting_down or self.connection_request_pending:
            return "ignore"
        if quarantined:
            self.activity = "Recovery required"
            return "quarantined"
        if self.backend_state is not PM5020State.DISCONNECTED or self.activity in {"Connecting", "Disconnecting"}:
            return "ignore"
        return "connect"

    def check_disconnect_gate(self, *, shutdown_requested: bool) -> bool:
        if self.sync_active or shutdown_requested or self.connection_request_pending:
            return False
        return self.backend_state is not PM5020State.DISCONNECTED and self.activity not in {
            "Connecting",
            "Disconnecting",
        }

    def check_recovery_gate(self, *, shutting_down: bool, quarantined: bool, can_confirm: bool) -> str:
        """Return ``'ignore'``, ``'external_quarantine'``, or ``'confirm'``."""
        if self.sync_active or shutting_down or self.connection_request_pending or not quarantined:
            return "ignore"
        return "confirm" if can_confirm else "external_quarantine"

    def begin_connect(self) -> int:
        generation = self.allocate_connection_generation()
        self.invalidate_configuration()
        self.connection_request_pending, self.connection_operation_started, self.activity = True, False, "Connecting"
        return generation

    def begin_disconnect(self) -> int:
        generation = self.allocate_connection_generation()
        self.monitor_session_id = 0
        self.reset_monitoring_flags()
        self.invalidate_configuration()
        self.connection_request_pending, self.connection_operation_started, self.activity = True, False, "Disconnecting"
        return generation

    def begin_recovery(self) -> int:
        return self.begin_disconnect()

    def begin_synchronized_handoff(self, *, backend_mode: str, shutting_down: bool) -> int:
        if backend_mode != "simulation" or shutting_down or self.sync_active:
            raise RuntimeError("Synchronized acquisition requires an available simulated PM5020")
        if self.connection_request_pending or self.activity in {"Connecting", "Disconnecting"}:
            raise RuntimeError("PM5020 connection transition must finish first")
        self.sync_active = True
        self.invalidate_configuration()
        return self.connection_generation

    def finish_synchronized_handoff(
        self, *, quarantined: bool, shutdown_requested: bool, quarantine_reason: str | None, has_error_text: bool
    ) -> str | None:
        self.sync_active = False
        self.reset_monitoring_flags()
        self.invalidate_configuration()
        if quarantined and not shutdown_requested:
            self.activity = "Recovery required"
            if not has_error_text:
                return (
                    quarantine_reason
                    or "PM5020 is quarantined after synchronized acquisition; confirm operator recovery."
                )
        return None

    def request_pause_or_resume(self) -> tuple[str, int | None]:
        """Return ``('ignore', None)``, ``('pause', None)``, or ``('resume', interval_ms)``."""
        if self.paused:
            if self.resuming_interval_ms is not None:
                return "ignore", None
            self.resuming_interval_ms = self.requested_interval_ms
            return "resume", self.resuming_interval_ms
        self.resuming_interval_ms = None
        return "pause", None

    def needs_interval_update(self, target_ms: int) -> bool:
        if not self.monitor_session or self.paused:
            return False
        effective = (
            self.in_flight_interval_requests.get(self.pending_interval_request, self.acknowledged_interval_ms)
            if self.pending_interval_request is not None
            else self.acknowledged_interval_ms
        )
        return target_ms != effective

    def allocate_interval_update(self, *, shutdown_requested: bool) -> tuple[int, int, int, int] | None:
        if (
            self.backend_state is not PM5020State.IDLE
            or not self.monitor_session
            or self.paused
            or not self.monitor_session_id
            or shutdown_requested
        ):
            return None
        self.interval_request_id += 1
        key = (self.connection_generation, self.monitor_session_id, self.interval_request_id)
        target_ms = self.requested_interval_ms
        self.pending_interval_request = key
        self.in_flight_interval_requests[key] = target_ms
        return (*key, target_ms)

    def apply_interval_result(
        self, generation: int, session_id: int, request_id: int, *, success: bool
    ) -> tuple[int | None, bool]:
        key = (generation, session_id, request_id)
        requested_ms = self.in_flight_interval_requests.pop(key, None)
        is_latest = self.pending_interval_request == key
        if is_latest:
            self.pending_interval_request = None
        if requested_ms is None:
            return None, False
        if success and generation == self.connection_generation and session_id == self.monitor_session_id:
            self.acknowledged_interval_ms = requested_ms
            return requested_ms, False
        return None, is_latest and self.monitor_session and not self.paused

    def can_accept_monitoring_started(self, generation: int, *, shutting_down: bool) -> bool:
        return not (
            generation != self.connection_generation
            or self.connection_request_pending
            or self.activity == "Disconnecting"
            or shutting_down
        )

    def apply_monitoring_started(self, session_id: int) -> bool:
        self.monitor_session_id = session_id
        self.reset_monitoring_flags()
        self.monitor_session = True
        self.acknowledged_interval_ms = self.starting_interval_ms
        self.activity = "Monitoring"
        return self.requested_interval_ms != self.acknowledged_interval_ms

    def reset_for_external_recovery(self) -> None:
        should_reset = (
            self.activity == "Recovery required"
            or self.backend_state in {PM5020State.DISCONNECTED, PM5020State.ERROR}
            or (self.backend_state is not PM5020State.IDLE and not self.monitor_session and not self.paused)
        )
        if not should_reset:
            return
        self.backend_state, self.activity = PM5020State.DISCONNECTED, "Disconnected"
        self.connection_request_pending = self.connection_operation_started = False
        self.reset_monitoring_flags()
        self.invalidate_configuration()

    def apply_instrument_state(self, state: PM5020State, env: PM5020PanelEnv) -> PM5020InstrumentStateTransition:
        tr = resolve_instrument_state_transition(
            PM5020InstrumentStateInput(
                state,
                self.activity,
                self.connection_request_pending,
                self.connection_operation_started,
                env.quarantined,
                env.quarantine_reason,
                env.has_error_text,
                self.configuration_dirty,
                self.pending_configuration is not None,
            )
        )
        if tr.ignore:
            return tr
        self.backend_state = state
        if tr.clear_connection_pending:
            self.connection_request_pending = self.connection_operation_started = False
        if tr.invalidate_configuration:
            self.invalidate_configuration()
        if tr.enter_recovery:
            self.activity = tr.next_activity
            self.reset_monitoring_flags()
        return tr

    def apply_activity_state(self, activity: str, env: PM5020PanelEnv) -> PM5020ActivityTransition:
        tr = resolve_activity_transition(
            PM5020ActivityInput(
                activity,
                self.backend_state,
                self.connection_request_pending,
                self.connection_operation_started,
                env.quarantined,
                env.quarantine_reason,
                env.has_error_text,
                env.shutdown_requested,
                env.shutting_down,
                self.paused,
                self.resuming_interval_ms,
                self.requested_interval_ms,
                self.configuration_dirty,
                self.pending_configuration is not None,
                env.redraw_pending,
                env.is_visible,
            )
        )
        if tr.ignore:
            return tr
        if tr.mark_operation_started:
            self.connection_operation_started = True
        self.activity = tr.activity
        if tr.session_action == "pause":
            self.paused = True
        elif tr.session_action == "monitor":
            self.monitor_session, self.paused = True, False
            if tr.resumed_interval_ms is not None:
                self.resuming_interval_ms, self.acknowledged_interval_ms = None, tr.resumed_interval_ms
        elif tr.session_action == "stop":
            self.reset_monitoring_flags()
        if tr.clear_connection_pending:
            self.connection_request_pending = self.connection_operation_started = False
        return tr

    def status_snapshot(
        self,
        snap: ResourceSnapshot | None,
        *,
        shutdown_requested: bool,
        simulated: bool,
        resource_name: str,
    ) -> PM5020StatusSnapshot:
        quarantined, _reason, can_confirm = pm5020_lease_flags(snap)
        return PM5020StatusSnapshot(
            self.backend_state,
            self.activity,
            shutdown_requested,
            self.sync_active,
            self.connection_request_pending,
            quarantined,
            can_confirm,
            simulated,
            resource_name,
        )

    def compute_availability(self, env: PM5020PanelEnv) -> PM5020ControlAvailability:
        return compute_pm5020_control_availability(
            PM5020AvailabilityInputs(
                self.backend_state,
                env.quarantined,
                env.can_confirm_recovery,
                env.quarantine_reason,
                env.has_error_text,
                self.sync_active,
                env.shutting_down,
                env.shutdown_requested,
                self.connection_request_pending,
                self.configuration_applied,
                env.interval_valid,
                self.monitor_session,
                self.paused,
                self.resuming_interval_ms is not None,
                env.has_trace_samples,
                env.trace_recording_active,
                env.trace_export_busy,
                env.ch1_auto_range,
                env.ch2_auto_range,
            )
        )

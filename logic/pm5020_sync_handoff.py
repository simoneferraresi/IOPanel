"""Pure Layer-1 state machine and validation helpers for PM5020 monitor/synchronized handoff.

Zero Qt imports. Dynamic dependencies (``lease_registry``, ``simulator_factory``,
``backend``) are supplied per call so runtime swaps take effect immediately.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from hardware.dummy_pm5020 import DummyPM5020
from hardware.interfaces import AbstractPM5020
from hardware.pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020State,
    PowerChannel,
    PowerReading,
    coerce_power_channel,
)
from logic.device_lease_registry import (
    DeviceLease,
    DeviceLeaseRegistry,
    DeviceRecoveryRequired,
    DeviceResource,
    LeaseState,
    ResourceSnapshot,
)

logger = logging.getLogger("LabApp.pm5020_monitor")

_ACTIVITY_BY_STATE: dict[PM5020State, str] = {
    PM5020State.DISCONNECTED: "Disconnected",
    PM5020State.IDLE: "Connected / idle",
    PM5020State.ERROR: "Recovery required",
    PM5020State.ARMED: "Busy with acquisition",
    PM5020State.RETRIEVING: "Busy with acquisition",
}


def activity_for_pm5020_state(backend: AbstractPM5020 | None, *, quarantined: bool) -> str:
    """Map PM5020 backend + quarantine status to its UI activity string."""
    if quarantined:
        return "Recovery required"
    state = PM5020State.DISCONNECTED if backend is None else backend.state
    return _ACTIVITY_BY_STATE[state]


def validate_pm5020_connect_request(
    sync_active: bool, connected: bool, mode: str, resource_name: str
) -> tuple[str, bool] | None:
    """Return ``(error_message, announce_connecting)`` when a connect request must be rejected."""
    if sync_active:
        return ("PM5020 is reserved for synchronized acquisition", True)
    if connected:
        return ("Disconnect the current PM5020 before connecting again.", False)
    if mode not in {"Simulator", "Physical PM5020"}:
        return ("Select Simulator or Physical PM5020.", True)
    if mode == "Physical PM5020" and not resource_name.strip():
        return ("Enter the PM5020 USB/VISA resource identifier.", True)
    return None


def validate_operator_recovery_request(
    sync_active: bool,
    operator_confirmed: bool,
    has_connection_lease: bool,
    snapshot: ResourceSnapshot | None,
) -> tuple[str, bool] | None:
    """Return ``(message, emit_error)`` when operator recovery cannot proceed, else ``None``."""
    if sync_active:
        return ("PM5020 is reserved for synchronized acquisition.", False)
    if operator_confirmed is not True:
        return ("External operator must confirm PM5020 recovery explicitly.", True)
    if not has_connection_lease:
        if snapshot is not None and snapshot.state is LeaseState.UNCERTAIN:
            return (f"PM5020 is quarantined by {snapshot.owner}; confirm recovery from that workflow.", True)
        return ("PM5020 has no quarantined owner lease requiring recovery.", True)
    return None


def quarantine_reason_from_snapshot(snapshot: ResourceSnapshot | None) -> str | None:
    """Return the human-readable quarantine reason when PM5020 is UNCERTAIN, else ``None``."""
    if snapshot is not None and snapshot.state is LeaseState.UNCERTAIN:
        return snapshot.reason or "PM5020 ownership is uncertain; explicit operator recovery is required."
    return None


def validate_monitor_interval_update(*, interval_ms: int, is_session_active: Callable[[], bool]) -> str | None:
    """Validate an in-flight monitor polling interval update; returns an error message or ``None``."""
    if not 250 <= interval_ms <= 5000:
        return "Update interval must be between 250 and 5000 ms."
    if not is_session_active():
        return "The monitoring session is no longer active."
    return None


def check_monitor_backend_access(has_lease: bool, quarantined: bool, backend: AbstractPM5020 | None) -> str | None:
    """Validate pre-read monitor lease, quarantine, and connection state."""
    if not has_lease:
        return "PM5020 has no owner lease; refusing device access."
    if quarantined:
        return "PM5020 ownership is uncertain; refusing device access."
    if backend is None or not backend.is_connected():
        return "Connect to a PM5020 before requesting this operation."
    return None


def _format_exc_message(exc: Exception) -> str:
    return str(exc) or type(exc).__name__


def mark_leases_uncertain(
    registry: DeviceLeaseRegistry,
    connection_lease: DeviceLease | None,
    sync_lease: DeviceLease | None,
    reason: str,
) -> None:
    """Quarantine active monitor and optional synchronized leases with *reason*."""
    if connection_lease is not None:
        registry.mark_uncertain(connection_lease, reason)
    if sync_lease is not None:
        registry.mark_uncertain(sync_lease, reason)


def reconcile_monitor_leases_after_close(
    registry: DeviceLeaseRegistry,
    connection_lease: DeviceLease | None,
    sync_lease: DeviceLease | None,
    still_connected: Callable[[], bool],
    reasons: tuple[str, str],
    *,
    log_unverified: bool = False,
) -> DeviceLease | None:
    """Release *connection_lease* once disconnected, or quarantine active leases if uncertain."""
    still_connected_reason, unverified_reason = reasons
    try:
        if not still_connected():
            if connection_lease is not None:
                registry.release(connection_lease, operations_complete=True)
            return None
        mark_leases_uncertain(registry, connection_lease, sync_lease, still_connected_reason)
    except DeviceRecoveryRequired:
        pass
    except Exception:
        if log_unverified:
            logger.exception(unverified_reason)
        mark_leases_uncertain(registry, connection_lease, sync_lease, unverified_reason)
    return connection_lease


def close_monitor_backend(backend: AbstractPM5020 | None, *, log_message: str, error_prefix: str) -> str | None:
    """Close *backend* if present, returning a formatted error message on exception."""
    if backend is None:
        return None
    try:
        backend.close()
    except Exception as exc:
        logger.exception(log_message)
        return f"{error_prefix}: {_format_exc_message(exc)}"
    return None


def apply_monitor_channel_configs(
    backend: AbstractPM5020,
    channel_configs: Sequence[tuple[PowerChannel, ChannelConfig]],
    on_channel_applied: Callable[[], None],
) -> str | None:
    """Apply monitor channel configs sequentially, returning an error string on failure."""
    try:
        for channel, config in channel_configs:
            backend.configure_channel(coerce_power_channel(channel), config)
            on_channel_applied()
    except Exception as exc:
        logger.exception("PM5020 channel configuration failed")
        return _format_exc_message(exc)
    return None


def poll_monitor_channels(
    backend: AbstractPM5020,
    channels: Sequence[PowerChannel],
    *,
    is_active: Callable[[], bool],
    on_reading: Callable[[PowerReading], object],
) -> str | None:
    """Read each active channel while *is_active* and backend stay ready; returns error or ``None``."""
    try:
        for channel in channels:
            if not is_active() or not backend.is_ready:
                break
            on_reading(backend.read_power(channel))
    except Exception as exc:
        logger.exception("PM5020 monitoring read failed")
        return _format_exc_message(exc)
    return None


@dataclass(frozen=True, slots=True)
class CloseReconcileSpec:
    """Logging and quarantine reason strings for closing and reconciling a monitor backend."""

    log_message: str
    error_prefix: str
    still_connected_reason: str
    unverified_reason: str
    include_sync: bool = False


CLOSE_FOR_DISCONNECT = CloseReconcileSpec(
    log_message="PM5020 disconnect failed",
    error_prefix="PM5020 disconnect failed",
    still_connected_reason="PM5020 disconnect is not confirmed",
    unverified_reason="PM5020 disconnect state could not be verified",
)
CLOSE_FOR_SHUTDOWN = CloseReconcileSpec(
    log_message="PM5020 close failed during application shutdown",
    error_prefix="PM5020 shutdown close failed",
    still_connected_reason="PM5020 remained connected during shutdown",
    unverified_reason="PM5020 shutdown state could not be verified",
    include_sync=True,
)


def close_and_reconcile_monitor_backend(
    backend: AbstractPM5020 | None,
    registry: DeviceLeaseRegistry,
    connection_lease: DeviceLease | None,
    sync_lease: DeviceLease | None,
    spec: CloseReconcileSpec,
) -> tuple[DeviceLease | None, str | None]:
    """Close *backend*, quarantine on error, and reconcile monitor/sync leases."""
    active_sync = sync_lease if spec.include_sync else None
    close_err = close_monitor_backend(backend, log_message=spec.log_message, error_prefix=spec.error_prefix)
    if close_err is not None:
        mark_leases_uncertain(registry, connection_lease, active_sync, close_err)
    still_reason = close_err if (close_err and not spec.include_sync) else spec.still_connected_reason
    remaining_lease = reconcile_monitor_leases_after_close(
        registry,
        connection_lease,
        active_sync,
        lambda: backend is not None and backend.is_connected(),
        (still_reason, spec.unverified_reason),
        log_unverified=spec.include_sync,
    )
    return remaining_lease, close_err


def _close_or_discard_connected_physical(backend: AbstractPM5020 | None, physical_cls: type[object]) -> None:
    if backend is None or not backend.is_connected():
        return
    try:
        backend.close()
    except Exception as exc:  # noqa: BLE001 - operator confirmed recovery of an uncloseable handle.
        logger.warning("PM5020 close retry failed during operator-confirmed recovery; discarding handle: %s", exc)
        if isinstance(backend, physical_cls):
            discard = getattr(backend, "discard_after_operator_recovery", None)
            if callable(discard):
                discard(operator_confirmed=True)


def execute_operator_recovery(
    backend: AbstractPM5020 | None,
    lease: DeviceLease,
    registry: DeviceLeaseRegistry,
    *,
    physical_cls: type[object],
) -> str | None:
    """Close/discard connected backend and confirm lease recovery; returns error message or ``None``."""
    try:
        _close_or_discard_connected_physical(backend, physical_cls)
        registry.confirm_recovery(lease, operator_confirmed=True)
    except Exception as exc:
        logger.exception("PM5020 operator recovery confirmation failed")
        return f"PM5020 recovery failed: {_format_exc_message(exc)}"
    logger.warning("Operator confirmed PM5020 recovery; quarantine cleared.")
    return None


@dataclass(frozen=True, slots=True)
class SyncQuiesceContext:
    """Caller-supplied callbacks and live state for a single quiesce handoff."""

    connection_generation: int
    backend: AbstractPM5020 | None
    stop_timer: Callable[[], None]
    is_poll_in_progress: Callable[[], bool]
    release_connection_lease: Callable[[], None]


@dataclass(frozen=True, slots=True)
class SyncQuiesceResult:
    """Outcome of a synchronized PM5020 quiesce request."""

    ok: bool
    error: str = ""
    quarantine_message: str = ""
    clear_backend: bool = False


@dataclass(frozen=True, slots=True)
class SyncArmRequest:
    """Dynamic parameters required to arm a simulated PM5020 for synchronized burst capture."""

    lease: DeviceLease
    config: BurstAcquisitionConfig
    channel_configs: Sequence[tuple[PowerChannel, ChannelConfig]]
    lease_registry: DeviceLeaseRegistry
    simulator_factory: Callable[[], AbstractPM5020]
    current_backend: AbstractPM5020 | None


@dataclass(frozen=True, slots=True)
class SyncArmResult:
    """Outcome of a synchronized PM5020 arm request."""

    ok: bool
    error: str = ""
    backend: AbstractPM5020 | None = None
    backend_assigned: bool = False


@dataclass(frozen=True, slots=True)
class SyncRetrieveResult:
    """Outcome of a synchronized PM5020 burst retrieval request."""

    data: BurstPowerData | None
    error: str = ""


@dataclass(frozen=True, slots=True)
class SyncCleanupResult:
    """Outcome of a synchronized PM5020 cleanup request (``None`` when stale)."""

    ok: bool
    error: str = ""
    clear_backend: bool = False


def _apply_channel_configs(
    backend: DummyPM5020,
    channel_configs: Sequence[tuple[PowerChannel, ChannelConfig]],
) -> tuple[tuple[PowerChannel, ChannelConfig], ...]:
    for channel, ch_config in channel_configs:
        if not isinstance(ch_config, ChannelConfig):
            raise TypeError("Synchronized PM5020 channel configs must be ChannelConfig instances")
        backend.configure_channel(coerce_power_channel(channel), ch_config)
    return tuple(sorted(backend.channel_configs.items(), key=lambda item: item[0].value))


def _close_or_discard_backend(backend: AbstractPM5020) -> None:
    needs_discard = False
    try:
        backend.close()
        needs_discard = backend.is_connected()
    except Exception:
        needs_discard = True
        logger.exception("PM5020 close failed during operator-confirmed synchronized recovery")
    if needs_discard:
        discard = getattr(backend, "discard_after_operator_recovery", None)
        if callable(discard):
            try:
                discard(operator_confirmed=True)
            except Exception:
                logger.exception("PM5020 discard_after_operator_recovery failed during synchronized recovery")


class PM5020SyncHandoff:
    """Pure state machine governing simulated PM5020 synchronized acquisition handoffs."""

    def __init__(self) -> None:
        self.simulation_allowed: bool = False
        self.token: int | None = None
        self.generation: int = 0
        self.lease: DeviceLease | None = None
        self.trigger_delivery_error: str = ""
        self.applied_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()

    def allow_simulation(self) -> None:
        """Enable simulated-only synchronized handoff."""
        self.simulation_allowed = True

    def matches(self, token: int, generation: int) -> bool:
        """Return True iff *token* and *generation* match the active handoff session."""
        return self.token == token and self.generation == generation

    def require_active_lease(self, lease: DeviceLease, lease_registry: DeviceLeaseRegistry) -> None:
        """Verify that *lease* is the active, uncancelled synchronized PM5020 reservation."""
        snapshot = lease_registry.snapshot_for(DeviceResource.PM5020)
        if (
            snapshot.lease_sequence != lease.sequence
            or snapshot.owner != "synchronized-acquisition"
            or snapshot.state is not LeaseState.RESERVED
            or snapshot.cancel_requested
        ):
            raise RuntimeError("Missing active synchronized PM reservation")

    def quiesce(self, token: int, generation: int, context: SyncQuiesceContext) -> SyncQuiesceResult:
        """Stop monitoring, close a simulated backend, release monitor lease, and latch sync token."""
        if not self.simulation_allowed or self.token is not None:
            return SyncQuiesceResult(ok=False, error="PM owner cannot hand off this session")
        if generation != context.connection_generation:
            return SyncQuiesceResult(ok=False, error="Stale PM connection generation")
        try:
            backend = context.backend
            if backend is not None and not isinstance(backend, DummyPM5020):
                raise RuntimeError("Physical PM5020 handoff is prohibited")
            context.stop_timer()
            if context.is_poll_in_progress():
                raise RuntimeError("PM poll still in progress")
            if backend is not None and backend.is_connected():
                backend.close()
            if backend is not None and backend.is_connected():
                raise RuntimeError("PM5020 could not confirm disconnection")
            context.release_connection_lease()
            self.token = token
            self.generation = generation
            return SyncQuiesceResult(ok=True, clear_backend=True)
        except Exception as exc:  # noqa: BLE001 - ambiguous device close must retain ownership.
            msg = _format_exc_message(exc)
            return SyncQuiesceResult(ok=False, error=msg, quarantine_message=f"Synchronized PM handoff failed: {msg}")

    def arm(self, token: int, generation: int, request: SyncArmRequest) -> SyncArmResult:
        """Validate lease/config, instantiate DummyPM5020, configure channels/burst, and arm."""
        if not self.matches(token, generation):
            return SyncArmResult(ok=False, error="Stale synchronized PM request")
        created_backend: DummyPM5020 | None = None
        try:
            if not isinstance(request.config, BurstAcquisitionConfig) or not self.simulation_allowed:
                raise RuntimeError("Only validated simulated burst configurations are supported")
            self.require_active_lease(request.lease, request.lease_registry)
            if self.lease is not None or request.current_backend is not None:
                raise RuntimeError("PM synchronized request already owns a backend")
            self.lease = request.lease
            self.trigger_delivery_error = ""
            self.applied_channel_configs = ()
            backend = request.simulator_factory()
            if not isinstance(backend, DummyPM5020):
                raise TypeError("Simulated synchronized PM backend must be DummyPM5020")
            created_backend = backend
            backend.connect(None)
            self.applied_channel_configs = _apply_channel_configs(backend, request.channel_configs)
            backend.configure_burst(request.config)
            backend.start_burst()
            if backend.state is not PM5020State.ARMED:
                raise RuntimeError("PM5020 arm did not acknowledge ARMED state")
            return SyncArmResult(ok=True, backend=created_backend, backend_assigned=True)
        except Exception as exc:  # noqa: BLE001 - do not interpret unknown PM state as arm success.
            return SyncArmResult(
                ok=False,
                error=_format_exc_message(exc),
                backend=created_backend,
                backend_assigned=created_backend is not None,
            )

    def deliver_triggers(
        self,
        token: int,
        generation: int,
        pulse_count: int,
        *,
        backend: AbstractPM5020 | None,
        lease_registry: DeviceLeaseRegistry,
    ) -> None:
        """Deliver simulated CT400 trigger pulses while ARMED, latching any delivery failure."""
        if not self.matches(token, generation) or self.lease is None:
            return
        if backend is None or not isinstance(backend, DummyPM5020):
            self.trigger_delivery_error = "Missing simulated PM backend during trigger delivery"
            return
        try:
            self.require_active_lease(self.lease, lease_registry)
            accepted = backend.receive_simulated_triggers(pulse_count)
            if accepted != pulse_count:
                self.trigger_delivery_error = (
                    f"PM5020 accepted {accepted} of {pulse_count} simulated triggers (state={backend.state.name})"
                )
        except Exception as exc:
            self.trigger_delivery_error = f"Simulated synchronized trigger delivery failed: {_format_exc_message(exc)}"
            logger.exception("Simulated synchronized trigger delivery failed")

    def retrieve(
        self,
        token: int,
        generation: int,
        *,
        backend: AbstractPM5020 | None,
        lease_registry: DeviceLeaseRegistry,
    ) -> SyncRetrieveResult:
        """Retrieve the simulated burst once trigger delivery and lease validity are verified."""
        if not self.matches(token, generation) or self.lease is None:
            return SyncRetrieveResult(data=None, error="Stale/unowned PM retrieval")
        try:
            if self.trigger_delivery_error:
                raise RuntimeError(self.trigger_delivery_error)
            if backend is None or not isinstance(backend, DummyPM5020):
                raise RuntimeError("Missing simulated PM backend")
            self.require_active_lease(self.lease, lease_registry)
            return SyncRetrieveResult(data=backend.retrieve_burst())
        except Exception as exc:  # noqa: BLE001 - preserve raw PM exception and reject partial arrays.
            return SyncRetrieveResult(data=None, error=_format_exc_message(exc))

    def cleanup(
        self,
        token: int,
        generation: int,
        *,
        backend: AbstractPM5020 | None,
        stop_timer: Callable[[], None],
    ) -> SyncCleanupResult | None:
        """Close synchronized backend and reset handoff state; returns ``None`` if stale."""
        if not self.matches(token, generation):
            return None
        try:
            stop_timer()
            if backend is not None:
                backend.close()
                if backend.is_connected():
                    raise RuntimeError("PM5020 remains connected after close")
            self.lease = None  # Only coordinator releases the combined lease.
            self.token = None
            self.trigger_delivery_error = ""
            self.applied_channel_configs = ()
            return SyncCleanupResult(ok=True, clear_backend=True)
        except Exception as exc:  # noqa: BLE001 - coordinator quarantines BOTH resources.
            return SyncCleanupResult(ok=False, error=_format_exc_message(exc))

    def recover(
        self,
        operator_confirmed: bool,
        *,
        backend: AbstractPM5020 | None,
        stop_timer: Callable[[], None],
    ) -> bool:
        """Clear wedged synchronized state ONLY after explicit operator confirmation."""
        if operator_confirmed is not True:
            return False
        stop_timer()
        if backend is not None:
            _close_or_discard_backend(backend)
        self.lease = None
        self.token = None
        self.generation = 0
        self.trigger_delivery_error = ""
        self.applied_channel_configs = ()
        return True


__all__ = [
    "CLOSE_FOR_DISCONNECT",
    "CLOSE_FOR_SHUTDOWN",
    "CloseReconcileSpec",
    "PM5020SyncHandoff",
    "SyncArmRequest",
    "SyncArmResult",
    "SyncCleanupResult",
    "SyncQuiesceContext",
    "SyncQuiesceResult",
    "SyncRetrieveResult",
    "activity_for_pm5020_state",
    "apply_monitor_channel_configs",
    "check_monitor_backend_access",
    "close_and_reconcile_monitor_backend",
    "close_monitor_backend",
    "execute_operator_recovery",
    "mark_leases_uncertain",
    "poll_monitor_channels",
    "quarantine_reason_from_snapshot",
    "reconcile_monitor_leases_after_close",
    "validate_monitor_interval_update",
    "validate_operator_recovery_request",
    "validate_pm5020_connect_request",
]

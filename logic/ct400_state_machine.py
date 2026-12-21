"""Pure-Python CT400 connection and ownership state machine with atomic lease-first transitions.

Zero Qt imports. All DeviceLeaseRegistry mutations execute strictly BEFORE
internal state-machine fields are modified so any lease rejection or failure
leaves the FSM completely unchanged (zero split-brain; S-MAJOR-8).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, overload

from hardware.ct400_types import LaserInput
from hardware.interfaces import AbstractCT400, is_non_simulated_ct400, is_simulated_ct400
from logic.device_lease_registry import (
    DeviceLease,
    DeviceLeaseError,
    DeviceLeaseRegistry,
    DeviceRecoveryRequired,
    DeviceResource,
)


class CT400Status(Enum):
    """Defines the possible connection states for the CT400 device."""

    CONNECTED = auto()
    DISCONNECTED = auto()
    CONNECTING = auto()
    DISCONNECTING = auto()
    ERROR = auto()
    DISCONNECT_UNCONFIRMED = auto()
    SCAN_STATE_UNCERTAIN = auto()
    RECOVERY_CONFIRMATION_REQUIRED = auto()
    UNAVAILABLE = auto()
    UNKNOWN = auto()


class CT400OperationState(Enum):
    """Exclusive application owner of the shared CT400 handle."""

    IDLE = auto()
    CONNECTING = auto()
    DISCONNECTING = auto()
    SCANNING = auto()
    MONITORING = auto()
    ALIGNMENT = auto()


@dataclass(frozen=True)
class CT400ConnectionSnapshot:
    """Read-only facade snapshot of MainWindow's CT400 connection and ownership state."""

    device: AbstractCT400 | None
    operation_state_name: str
    connection_configured: bool
    scan_state_uncertain: bool
    recovery_disconnect_completed: bool
    connected_laser_input: LaserInput | None
    cleanup_laser_input: LaserInput | None
    connected_speed_nm_s: int | None
    next_connect_speed_nm_s: int


class ConnectActionKind(Enum):
    """Deterministic action resolved for a CT400 Connect/Disconnect UI trigger."""

    IGNORE = auto()
    UNAVAILABLE = auto()
    BUSY = auto()
    LEASE_OCCUPIED = auto()
    RECOVERY_CONFIRMATION_INFO = auto()
    PROMPT_SAFE_STATE_CONFIRMATION = auto()
    BLOCKED_UNRESOLVED = auto()
    BLOCKED_UNKNOWN_INPUT = auto()
    BLOCKED_INPUT_MISMATCH = auto()
    ALREADY_DISCONNECTED = auto()
    CONNECT = auto()
    DISCONNECT = auto()


@dataclass(frozen=True, slots=True)
class ConnectActionDecision:
    """Structured decision produced by :meth:`CT400StateMachine.resolve_connect_action`."""

    kind: ConnectActionKind
    status: CT400Status | None = None
    message: str = ""
    laser_input: LaserInput | None = None
    connect_speed_nm_s: int | None = None
    action_checked: bool | None = None
    action_enabled: bool | None = None


_CONNECT_ACTION_ENABLED_STATUSES: frozenset[CT400Status] = frozenset(
    {
        CT400Status.CONNECTED,
        CT400Status.DISCONNECTED,
        CT400Status.ERROR,
        CT400Status.DISCONNECT_UNCONFIRMED,
        CT400Status.SCAN_STATE_UNCERTAIN,
        CT400Status.RECOVERY_CONFIRMATION_REQUIRED,
    }
)


_COMPAT_FIELDS: frozenset[str] = frozenset(
    {
        "visual_state",
        "operation_state",
        "operation_lease",
        "device",
        "connection_configured",
        "scan_state_uncertain",
        "uncertain_reason",
        "recovery_disconnect_completed",
        "recovery_input_matches",
        "connected_laser_input",
        "cleanup_laser_input",
        "connected_speed_nm_s",
        "operation_token",
        "pending_connect_speed",
        "next_connect_speed_override_nm_s",
    }
)


def _validate_connect_speed(speed_nm_s: int, *, label: str) -> int:
    if isinstance(speed_nm_s, bool) or not isinstance(speed_nm_s, int) or not 1 <= speed_nm_s <= 100:
        raise ValueError(f"{label} must be an integer between 1 and 100 nm/s.")
    return speed_nm_s


class _ReadOnlyField[T]:
    def __init__(self, attr: str) -> None:
        self._attr = attr

    @overload
    def __get__(self, obj: None, owner: type) -> _ReadOnlyField[T]: ...
    @overload
    def __get__(self, obj: Any, owner: type) -> T: ...
    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        return self if obj is None else getattr(obj, self._attr)


class CT400StateMachine:
    """Authoritative CT400 connection, recovery, and operation-lease state machine."""

    def __init__(self, lease_registry: DeviceLeaseRegistry, *, default_speed_nm_s: int = 10) -> None:
        self._lease_registry = lease_registry
        self._default_speed_nm_s = _validate_connect_speed(default_speed_nm_s, label="CT400 default speed")
        self._next_connect_speed_override_nm_s: int | None = None
        self._device: AbstractCT400 | None = None
        self._visual_state: CT400Status = CT400Status.UNKNOWN
        self._operation_state: CT400OperationState = CT400OperationState.IDLE
        self._operation_lease: DeviceLease | None = None
        self._operation_token: int = 0
        self._pending_connect_speed: tuple[int, int] | None = None
        self._connection_configured: bool = False
        self._scan_state_uncertain: bool = False
        self._uncertain_reason: str = ""
        self._recovery_disconnect_completed: bool = False
        self._recovery_input_matches: bool = True
        self._connected_laser_input: LaserInput | None = None
        self._cleanup_laser_input: LaserInput | None = None
        self._connected_speed_nm_s: int | None = None

    def _clear_connection_state(self) -> None:
        self._connection_configured = self._scan_state_uncertain = self._recovery_disconnect_completed = False
        self._uncertain_reason, self._recovery_input_matches = "", True
        self._connected_laser_input = self._cleanup_laser_input = self._connected_speed_nm_s = None

    visual_state: _ReadOnlyField[CT400Status] = _ReadOnlyField("_visual_state")
    operation_state: _ReadOnlyField[CT400OperationState] = _ReadOnlyField("_operation_state")
    operation_lease: _ReadOnlyField[DeviceLease | None] = _ReadOnlyField("_operation_lease")
    device: _ReadOnlyField[AbstractCT400 | None] = _ReadOnlyField("_device")
    connection_configured: _ReadOnlyField[bool] = _ReadOnlyField("_connection_configured")
    scan_state_uncertain: _ReadOnlyField[bool] = _ReadOnlyField("_scan_state_uncertain")
    uncertain_reason: _ReadOnlyField[str] = _ReadOnlyField("_uncertain_reason")
    recovery_disconnect_completed: _ReadOnlyField[bool] = _ReadOnlyField("_recovery_disconnect_completed")
    recovery_input_matches: _ReadOnlyField[bool] = _ReadOnlyField("_recovery_input_matches")
    connected_laser_input: _ReadOnlyField[LaserInput | None] = _ReadOnlyField("_connected_laser_input")
    cleanup_laser_input: _ReadOnlyField[LaserInput | None] = _ReadOnlyField("_cleanup_laser_input")
    connected_speed_nm_s: _ReadOnlyField[int | None] = _ReadOnlyField("_connected_speed_nm_s")
    operation_token: _ReadOnlyField[int] = _ReadOnlyField("_operation_token")
    pending_connect_speed: _ReadOnlyField[tuple[int, int] | None] = _ReadOnlyField("_pending_connect_speed")
    next_connect_speed_override_nm_s: _ReadOnlyField[int | None] = _ReadOnlyField("_next_connect_speed_override_nm_s")

    @property
    def is_connected(self) -> bool:
        return self._visual_state is CT400Status.CONNECTED

    @property
    def effective_next_connect_speed_nm_s(self) -> int:
        return (
            self._next_connect_speed_override_nm_s
            if self._next_connect_speed_override_nm_s is not None
            else self._default_speed_nm_s
        )

    @property
    def has_unresolved_laser_state(self) -> bool:
        return bool(
            self._scan_state_uncertain
            or self._connection_configured
            or self._cleanup_laser_input is not None
            or self._connected_laser_input is not None
            or self._visual_state is CT400Status.CONNECTED
        )

    def set_default_speed_nm_s(self, speed_nm_s: int) -> None:
        self._default_speed_nm_s = _validate_connect_speed(speed_nm_s, label="CT400 default speed")

    def rebind_lease_registry(
        self, lease_registry: DeviceLeaseRegistry, *, default_speed_nm_s: int | None = None
    ) -> None:
        """Bind a replacement lease registry (used during test window reuse)."""
        self._lease_registry = lease_registry
        if default_speed_nm_s is not None:
            self.set_default_speed_nm_s(default_speed_nm_s)

    def reset(
        self, *, lease_registry: DeviceLeaseRegistry | None = None, default_speed_nm_s: int | None = None
    ) -> None:
        """Reset all CT400 connection, recovery, and ownership fields to initial defaults."""
        if lease_registry is not None:
            self._lease_registry = lease_registry
        if default_speed_nm_s is not None:
            self.set_default_speed_nm_s(default_speed_nm_s)
        self._next_connect_speed_override_nm_s = self._device = self._operation_lease = self._pending_connect_speed = (
            None
        )
        self._visual_state = CT400Status.UNKNOWN
        self._operation_state = CT400OperationState.IDLE
        self._operation_token = 0
        self._clear_connection_state()

    def replace_device(self, device: AbstractCT400 | None) -> AbstractCT400 | None:
        """Adopt *device*; if it differs from current, bump operation token and reset connection flags."""
        old_device = self._device
        self._device = device
        if old_device is not device:
            self._operation_token += 1
            self._clear_connection_state()
        return old_device

    def revoke_connected_input(self, *, bump_token: bool = False) -> None:
        """Revoke active use authorization while retaining cleanup/recovery obligations."""
        if bump_token:
            self._operation_token += 1
        self._connected_laser_input = None

    def set_compat_field(self, name: str, value: Any) -> None:
        """Update a named compatibility field without exposing private attributes across layers."""
        if name not in _COMPAT_FIELDS:
            raise AttributeError(f"Unsupported CT400StateMachine compat field: {name!r}")
        setattr(self, f"_{name}", value)

    def set_device(self, device: AbstractCT400 | None, *, initial_status: CT400Status | None = None) -> None:
        """Bind or clear the active CT400 device handle reference."""
        self._device = device
        if initial_status is not None:
            self.set_visual_state(initial_status)

    def set_visual_state(self, state: CT400Status) -> CT400Status:
        """Update the observable CT400 visual status."""
        if not isinstance(state, CT400Status):
            raise TypeError(f"state must be a CT400Status, got {type(state).__name__}.")
        self._visual_state = state
        return state

    def set_next_connect_speed_override(self, speed_nm_s: int | None) -> None:
        """Stage or clear an in-memory speed override for the next CT400 Connect."""
        if speed_nm_s is None:
            self._next_connect_speed_override_nm_s = None
            return
        self._next_connect_speed_override_nm_s = _validate_connect_speed(
            speed_nm_s,
            label="CT400 next Connect speed override",
        )

    def is_lease_available_for_new_operation(self, *, shutdown_requested: bool = False) -> bool:
        """Return True only when the shared CT400 lease is idle and unowned."""
        ct400_snapshot = self._lease_registry.snapshot_for(DeviceResource.CT400)
        return (
            not shutdown_requested
            and self._operation_state is CT400OperationState.IDLE
            and self._operation_lease is None
            and not self._scan_state_uncertain
            and ct400_snapshot.owner is None
        )

    def set_operation_state(self, state: CT400OperationState) -> CT400OperationState:
        """Atomically project CT400 operation ownership into the lease registry first."""
        if not isinstance(state, CT400OperationState):
            raise TypeError(f"state must be a CT400OperationState, got {type(state).__name__}.")
        previous = self._operation_state
        if state is previous:
            return state
        lease = self._operation_lease
        if previous is CT400OperationState.IDLE and state is not CT400OperationState.IDLE:
            if lease is None:
                acquired = self._lease_registry.acquire(f"ct400-{state.name.lower()}", (DeviceResource.CT400,))
                self._operation_lease = acquired
            elif not (self._scan_state_uncertain and state is CT400OperationState.DISCONNECTING):
                raise DeviceLeaseError("CT400 is quarantined; only explicit recovery disconnect is permitted")
            self._operation_state = state
            return state
        if state is CT400OperationState.IDLE and previous is not CT400OperationState.IDLE:
            if lease is None:
                raise DeviceLeaseError("CT400 completion has no matching operation lease")
            if self._scan_state_uncertain:
                reason = self._uncertain_reason or "CT400 safe-state is not confirmed"
                self._lease_registry.mark_uncertain(lease, reason)
                self._operation_state = CT400OperationState.IDLE
            else:
                self._lease_registry.release(lease, operations_complete=True)
                self._operation_lease = None
                self._operation_state = CT400OperationState.IDLE
            return self._operation_state
        raise DeviceLeaseError("CT400 must complete its current operation before a new owner may start")

    def begin_connect(self, *, speed_nm_s: int | None = None) -> int:
        """Acquire CT400 CONNECTING lease first, then advance connection state."""
        speed = (
            self.effective_next_connect_speed_nm_s
            if speed_nm_s is None
            else _validate_connect_speed(speed_nm_s, label="CT400 connect speed")
        )
        if self.has_unresolved_laser_state:
            raise DeviceLeaseError("Disconnect the previously configured input before connecting another input.")
        self.set_operation_state(CT400OperationState.CONNECTING)
        self._operation_token += 1
        self._pending_connect_speed = (self._operation_token, speed)
        self._visual_state = CT400Status.CONNECTING
        return self._operation_token

    def complete_connect(
        self, laser_input: LaserInput, *, token: int | None = None, release_operation: bool = True
    ) -> bool:
        """Complete an active Connect operation, releasing the lease before mutating state."""
        if not isinstance(laser_input, LaserInput):
            raise TypeError(f"laser_input must be a LaserInput, got {type(laser_input).__name__}.")
        if (token is not None and token != self._operation_token) or self._scan_state_uncertain:
            return False
        speed_info = self._pending_connect_speed
        effective_token = self._operation_token if token is None else token
        connected_speed = speed_info[1] if speed_info is not None and effective_token == speed_info[0] else None
        if release_operation and self._operation_state is CT400OperationState.CONNECTING:
            self.set_operation_state(CT400OperationState.IDLE)
        self._connected_laser_input = self._cleanup_laser_input = laser_input
        self._connected_speed_nm_s = connected_speed
        self._connection_configured = self._recovery_input_matches = True
        self._visual_state = CT400Status.CONNECTED
        return True

    def fail_connect(self, *, token: int | None = None, release_operation: bool = True) -> bool:
        """Record a Connect failure, releasing the lease first and revoking use authorization."""
        if token is not None and token != self._operation_token:
            return False
        if release_operation and self._operation_state is CT400OperationState.CONNECTING:
            self.set_operation_state(CT400OperationState.IDLE)
        self._connected_laser_input = self._connected_speed_nm_s = None
        self._visual_state = CT400Status.ERROR
        return True

    def begin_disconnect(self) -> int:
        """Acquire (or reuse quarantined) CT400 DISCONNECTING lease first, then update state."""
        if self.has_unresolved_laser_state and self._cleanup_laser_input is None:
            raise DeviceLeaseError("Configured input is unknown. Follow the approved laboratory safe-state procedure.")
        if self._scan_state_uncertain and not self._recovery_input_matches:
            raise DeviceLeaseError("Scan input differs from the captured Connect input; automatic recovery is blocked.")
        self.set_operation_state(CT400OperationState.DISCONNECTING)
        self._operation_token += 1
        self._visual_state = CT400Status.DISCONNECTING
        return self._operation_token

    def complete_disconnect(
        self, *, success: bool = True, token: int | None = None, release_operation: bool = True
    ) -> bool:
        """Finish a Disconnect operation; quarantined recovery retains the lease until confirmed."""
        if token is not None and token != self._operation_token:
            return False
        if release_operation and self._operation_state is CT400OperationState.DISCONNECTING:
            self.set_operation_state(CT400OperationState.IDLE)
        if not success:
            self._connected_laser_input = self._connected_speed_nm_s = None
            self._visual_state = (
                CT400Status.SCAN_STATE_UNCERTAIN if self._scan_state_uncertain else CT400Status.DISCONNECT_UNCONFIRMED
            )
            return True
        if self._scan_state_uncertain:
            self._connected_laser_input = self._connected_speed_nm_s = None
            self._recovery_disconnect_completed = True
            self._visual_state = CT400Status.RECOVERY_CONFIRMATION_REQUIRED
            return True
        self._clear_connection_state()
        self._visual_state = CT400Status.DISCONNECTED
        return True

    def mark_scan_state_uncertain(
        self,
        reason: str,
        *,
        issue_laser_input: LaserInput | None = None,
    ) -> CT400Status:
        """Quarantine CT400 in the lease registry first, then revoke use authorization."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("An explicit recovery reason is required.")
        cleaned_reason = reason.strip()
        lease = self._operation_lease
        acquired_quarantine_lease = False
        if lease is None:
            lease = self._lease_registry.acquire("ct400-quarantine", (DeviceResource.CT400,))
            acquired_quarantine_lease = True
        try:
            self._lease_registry.mark_uncertain(lease, cleaned_reason)
        except BaseException:
            if acquired_quarantine_lease:
                self._lease_registry.release(lease, operations_complete=True)
            raise
        self._operation_lease = lease
        self._scan_state_uncertain = True
        self._uncertain_reason = cleaned_reason
        self._connected_laser_input = None
        self._connected_speed_nm_s = None
        captured = self._cleanup_laser_input
        self._recovery_input_matches = (
            captured is not None and issue_laser_input is not None and captured is issue_laser_input
        )
        self._recovery_disconnect_completed = False
        self._visual_state = CT400Status.SCAN_STATE_UNCERTAIN
        return self._visual_state

    def confirm_safe_state_recovery(self, *, operator_confirmed: bool = False) -> CT400Status:
        """Release a quarantined CT400 lease STRICTLY before clearing FSM quarantine state."""
        if not self._recovery_disconnect_completed:
            raise DeviceLeaseError("Recovery disconnect must complete before confirming CT400 safe state.")
        if operator_confirmed is not True:
            raise DeviceRecoveryRequired("External operator must explicitly confirm CT400 safe state.")
        if self._operation_lease is not None:
            self._lease_registry.confirm_recovery(self._operation_lease, operator_confirmed=True)
        self._operation_lease = None
        self._clear_connection_state()
        self._visual_state = CT400Status.DISCONNECTED
        return self._visual_state

    def reset_error_visual_state(self) -> CT400Status:
        """Return an ERROR visual status to its authoritative non-transient state."""
        if self._scan_state_uncertain:
            self._visual_state = CT400Status.SCAN_STATE_UNCERTAIN
        elif self.has_unresolved_laser_state:
            self._visual_state = CT400Status.DISCONNECT_UNCONFIRMED
        else:
            self._visual_state = CT400Status.DISCONNECTED
        return self._visual_state

    def is_connect_action_enabled(self, *, shutdown_requested: bool = False) -> bool:
        """Return whether the CT400 Connect/Disconnect UI action may be enabled."""
        if shutdown_requested or not is_non_simulated_ct400(self._device):
            return False
        if self._operation_state is not CT400OperationState.IDLE:
            return False
        status = self._visual_state
        if status not in _CONNECT_ACTION_ENABLED_STATUSES:
            return False
        if status is CT400Status.DISCONNECT_UNCONFIRMED:
            return self._cleanup_laser_input is not None
        if status in (CT400Status.SCAN_STATE_UNCERTAIN, CT400Status.RECOVERY_CONFIRMATION_REQUIRED):
            return self._cleanup_laser_input is not None and self._recovery_input_matches
        return True

    def is_alignment_authorized(
        self,
        *,
        selected_input: LaserInput | None = None,
        configured_simulation: bool = False,
        campaign_active: bool = False,
        alignment_device: AbstractCT400 | None = None,
        shutdown_requested: bool = False,
    ) -> bool:
        """Authorize alignment only for simulation or the explicitly connected physical input."""
        if campaign_active or not self.is_lease_available_for_new_operation(shutdown_requested=shutdown_requested):
            return False
        if self._scan_state_uncertain or self._recovery_disconnect_completed:
            return False
        device = self._device
        if alignment_device is not None and alignment_device is not device:
            return False
        if is_simulated_ct400(device):
            return configured_simulation
        if not is_non_simulated_ct400(device):
            return False
        captured = self._connected_laser_input
        if not self._connection_configured or captured is None or captured is not self._cleanup_laser_input:
            return False
        return selected_input is captured

    def _resolve_unresolved_connect_action(
        self, checked: bool, *, requested_input: LaserInput | None
    ) -> ConnectActionDecision:
        unresolved = self.has_unresolved_laser_state
        unresolved_status = (
            CT400Status.SCAN_STATE_UNCERTAIN if self._scan_state_uncertain else CT400Status.DISCONNECT_UNCONFIRMED
        )
        if checked and unresolved:
            return ConnectActionDecision(
                ConnectActionKind.BLOCKED_UNRESOLVED,
                status=unresolved_status,
                message="Disconnect the previously configured input before connecting another input.",
                action_checked=True,
            )
        if not checked and unresolved and self._cleanup_laser_input is None:
            return ConnectActionDecision(
                ConnectActionKind.BLOCKED_UNKNOWN_INPUT,
                status=unresolved_status,
                message="Configured input is unknown. Follow the approved laboratory safe-state procedure.",
                action_checked=True,
            )
        if not checked and self._scan_state_uncertain and not self._recovery_input_matches:
            return ConnectActionDecision(
                ConnectActionKind.BLOCKED_INPUT_MISMATCH,
                status=CT400Status.SCAN_STATE_UNCERTAIN,
                message="Scan input differs from the captured Connect input. Follow the approved laboratory safe-state procedure; automatic input selection is blocked.",
                action_checked=True,
            )
        if not checked and not unresolved:
            return ConnectActionDecision(
                ConnectActionKind.ALREADY_DISCONNECTED,
                status=CT400Status.DISCONNECTED,
                message="CT400 Ready (Disconnected)",
                action_checked=False,
            )
        if checked:
            return ConnectActionDecision(
                ConnectActionKind.CONNECT,
                laser_input=requested_input,
                connect_speed_nm_s=self.effective_next_connect_speed_nm_s,
            )
        return ConnectActionDecision(ConnectActionKind.DISCONNECT, laser_input=self._cleanup_laser_input)

    def resolve_connect_action(
        self, checked: bool, *, requested_input: LaserInput | None = None, shutdown_requested: bool = False
    ) -> ConnectActionDecision:
        """Purely resolve the next action when the Connect/Disconnect toggle is triggered."""
        if shutdown_requested:
            return ConnectActionDecision(ConnectActionKind.IGNORE)
        if self._device is None or not is_non_simulated_ct400(self._device):
            return ConnectActionDecision(
                ConnectActionKind.UNAVAILABLE,
                status=CT400Status.UNAVAILABLE,
                message="CT400 Not Initialized or Dummy.",
                action_checked=False,
                action_enabled=False,
            )
        if self._operation_state is not CT400OperationState.IDLE:
            return ConnectActionDecision(ConnectActionKind.BUSY, action_checked=self.is_connected, action_enabled=False)
        recovery_disconnect = not checked and self._scan_state_uncertain and self._operation_lease is not None
        if (
            not (recovery_disconnect or self._recovery_disconnect_completed)
            and not self.is_lease_available_for_new_operation()
        ):
            return ConnectActionDecision(ConnectActionKind.LEASE_OCCUPIED, action_checked=self.is_connected)
        if self._recovery_disconnect_completed:
            if not checked:
                return ConnectActionDecision(
                    ConnectActionKind.RECOVERY_CONFIRMATION_INFO,
                    status=CT400Status.RECOVERY_CONFIRMATION_REQUIRED,
                    message="Follow the approved laboratory safe-state procedure, then explicitly confirm it here. The CmdLaser return alone is not confirmation.",
                    action_checked=False,
                )
            return ConnectActionDecision(
                ConnectActionKind.PROMPT_SAFE_STATE_CONFIRMATION,
                status=CT400Status.RECOVERY_CONFIRMATION_REQUIRED,
                action_checked=False,
            )
        return self._resolve_unresolved_connect_action(checked, requested_input=requested_input)

    def snapshot(self) -> CT400ConnectionSnapshot:
        """Return an immutable snapshot of CT400 connection and ownership state."""
        return CT400ConnectionSnapshot(
            device=self._device,
            operation_state_name=self._operation_state.name,
            connection_configured=self._connection_configured,
            scan_state_uncertain=self._scan_state_uncertain,
            recovery_disconnect_completed=self._recovery_disconnect_completed,
            connected_laser_input=self._connected_laser_input,
            cleanup_laser_input=self._cleanup_laser_input,
            connected_speed_nm_s=self._connected_speed_nm_s,
            next_connect_speed_nm_s=self.effective_next_connect_speed_nm_s,
        )

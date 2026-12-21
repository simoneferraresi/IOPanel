"""Pure formatting for the compact global instrument status indicators."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

from logic.ct400_state_machine import CT400OperationState, CT400Status
from logic.matlab_types import MatlabEngineState


@dataclass(frozen=True, slots=True)
class StatusText:
    text: str
    tooltip: str
    state: str


class CameraStatus(Enum):
    DISABLED = "disabled"
    INITIALIZING = "initializing"
    UNAVAILABLE = "unavailable"
    STREAMING = "streaming"
    RECOVERING = "recovering"
    SIMULATED = "simulated"


_CT400_STATUS_LABELS: dict[str, tuple[str, str, str]] = {
    CT400Status.UNKNOWN.name: ("Initializing", "CT400 initialization is in progress", "initializing"),
    CT400Status.UNAVAILABLE.name: ("Unavailable", "CT400 backend is unavailable", "unavailable"),
    CT400Status.DISCONNECTED.name: (
        "Ready (Disconnected)",
        "CT400 initialized successfully; no laser input is connected",
        "disconnected",
    ),
    CT400Status.CONNECTING.name: ("Connecting", "CT400 laser connection is in progress", "busy"),
    CT400Status.DISCONNECTING.name: ("Disconnecting", "CT400 laser disconnection is in progress", "busy"),
    CT400Status.CONNECTED.name: (
        "Connected",
        "CT400 laser connection was confirmed by the explicit Connect operation",
        "connected",
    ),
    CT400Status.ERROR.name: ("Error", "CT400 native operation failed; physical state may require recovery", "error"),
    CT400Status.DISCONNECT_UNCONFIRMED.name: (
        "State uncertain",
        "CT400 physical disconnect is unconfirmed",
        "error",
    ),
    CT400Status.SCAN_STATE_UNCERTAIN.name: (
        "Scan uncertain",
        "CT400 scan state requires operator recovery",
        "error",
    ),
    CT400Status.RECOVERY_CONFIRMATION_REQUIRED.name: (
        "Confirm safe state",
        "Recovery command returned; physical safe state still requires operator confirmation",
        "error",
    ),
}

_CT400_BUSY_OPERATIONS: frozenset[str] = frozenset(
    {
        CT400OperationState.CONNECTING.name,
        CT400OperationState.DISCONNECTING.name,
    }
)

_MATLAB_STATUS_LABELS: dict[MatlabEngineState, tuple[str, str, str]] = {
    MatlabEngineState.UNAVAILABLE: ("Unavailable", "MATLAB Engine is not available", "unavailable"),
    MatlabEngineState.IDLE: ("Idle", "MATLAB Engine is available but has not started", "idle"),
    MatlabEngineState.STARTING: ("Starting", "MATLAB Engine startup is in progress", "busy"),
    MatlabEngineState.READY: ("Ready", "MATLAB Engine is ready", "ready"),
    MatlabEngineState.FAILED: ("Failed", "MATLAB Engine startup failed", "error"),
    MatlabEngineState.SHUTTING_DOWN: ("Stopping", "MATLAB Engine is shutting down", "busy"),
    MatlabEngineState.SHUT_DOWN: ("Stopped", "MATLAB Engine cleanup completed", "idle"),
    MatlabEngineState.SHUTDOWN_FAILED: ("Stop Failed", "MATLAB Engine cleanup failed; ownership retained", "error"),
}

_ACTIVITY_STATUS_LABELS: dict[str, tuple[str, str, str]] = {
    CT400OperationState.IDLE.name: ("Idle", "No CT400 operation is active", "idle"),
    CT400OperationState.CONNECTING.name: ("Connecting", "CT400 connection is active", "busy"),
    CT400OperationState.DISCONNECTING.name: ("Disconnecting", "CT400 disconnection is active", "busy"),
    CT400OperationState.SCANNING.name: ("Scanning", "CT400 scan is active", "busy"),
    CT400OperationState.MONITORING.name: ("Monitoring", "CT400 power monitoring is active", "busy"),
    CT400OperationState.ALIGNMENT.name: ("Aligning", "Authorized alignment operation is active", "busy"),
}


def format_ct400_status(
    state: CT400Status | Enum,
    *,
    simulated: bool = False,
    operation: CT400OperationState | Enum | None = None,
) -> StatusText:
    if simulated:
        return StatusText("CT400: SIMULATED", "CT400 simulation backend", "simulated")
    state_key = getattr(state, "name", str(state))
    text, tooltip, status = _CT400_STATUS_LABELS.get(
        state_key,
        (str(state_key).replace("_", " ").title(), f"CT400 status: {state_key}", "idle"),
    )
    op_name = getattr(operation, "name", "")
    if op_name in _CT400_BUSY_OPERATIONS:
        text = op_name.title()
        status = "busy"
    return StatusText(f"CT400: {text}", tooltip, status)


def format_cameras_status(states: Sequence[CameraStatus]) -> StatusText:
    if not states:
        return StatusText("Cameras: Disabled", "All cameras are disabled in configuration", "disabled")
    if CameraStatus.RECOVERING in states:
        return StatusText("Cameras: Recovering", "At least one camera is recovering", "busy")
    unique = set(states)
    if unique == {CameraStatus.INITIALIZING}:
        return StatusText("Cameras: Initializing", "Enabled cameras are initializing", "initializing")
    if unique == {CameraStatus.SIMULATED}:
        return StatusText("Cameras: Simulated", "All enabled cameras use the simulation backend", "simulated")
    if unique == {CameraStatus.STREAMING}:
        return StatusText("Cameras: Streaming", "All enabled cameras are streaming", "ready")
    if unique == {CameraStatus.UNAVAILABLE}:
        return StatusText("Cameras: Unavailable", "Enabled cameras failed to initialize or stream", "error")
    counts = {state: states.count(state) for state in unique}
    detail = "Camera states: " + ", ".join(f"{state.value}: {count}" for state, count in counts.items())
    return StatusText("Cameras: Mixed", detail, "mixed")


def format_matlab_status(state: MatlabEngineState) -> StatusText:
    state_key = getattr(state, "name", str(state))
    text, tooltip, status = _MATLAB_STATUS_LABELS.get(
        state,
        (str(state_key).replace("_", " ").title(), f"MATLAB Engine status: {state_key}", "idle"),
    )
    return StatusText(f"MATLAB: {text}", tooltip, status)


def format_activity_status(operation: CT400OperationState | Enum) -> StatusText:
    op_key = getattr(operation, "name", str(operation))
    text, tooltip, state = _ACTIVITY_STATUS_LABELS.get(
        op_key,
        (str(op_key).replace("_", " ").title(), f"CT400 activity: {op_key}", "idle"),
    )
    return StatusText(f"Activity: {text}", tooltip, state)


def format_pm5020_status(
    state: Enum,
    *,
    activity: str,
    simulated: bool,
    resource: str,
) -> StatusText:
    """Summarize confirmed PM5020 state; never read the hardware here."""
    detail = "Simulator" if simulated else (resource or "No VISA resource configured")
    tooltip = f"PM5020 backend: {detail}; activity: {activity}"
    state_name = getattr(state, "name", str(state))
    if activity in {"Connecting", "Disconnecting", "Shutting down"}:
        return StatusText(f"PM5020: {activity}", tooltip, "busy")
    if state_name == "ERROR" or activity == "Recovery required":
        return StatusText("PM5020: Error", tooltip + "; disconnect and reconnect to recover", "error")
    if state_name == "DISCONNECTED":
        return StatusText(
            "PM5020: Sim (Off)" if simulated else "PM5020: Disconnected",
            tooltip,
            "simulated" if simulated else "disconnected",
        )
    if simulated:
        return StatusText("PM5020: SIMULATED", tooltip, "simulated")
    if activity in {"Monitoring", "Busy with acquisition"}:
        return StatusText("PM5020: Monitoring", tooltip, "busy")
    if activity == "Paused":
        return StatusText("PM5020: Paused", tooltip, "idle")
    return StatusText("PM5020: Ready", tooltip, "ready")

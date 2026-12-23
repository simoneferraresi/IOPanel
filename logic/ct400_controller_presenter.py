"""Pure zero-Qt CT400 controller presentation, init tracking, and shutdown safety helpers (Layer 1)."""

from __future__ import annotations

import logging
import weakref
from dataclasses import dataclass
from enum import Enum, auto

from hardware.ct400_types import Enable, LaserInput
from hardware.interfaces import AbstractCT400, is_non_simulated_ct400, is_simulated_ct400
from logic.config_model import ScanDefaults
from logic.ct400_state_machine import CT400OperationState, CT400Status
from logic.laser_power import resolve_safe_disable_parameters

logger = logging.getLogger("LabApp.logic.ct400_controller_presenter")

__all__ = [
    "RECOVERY_DISCONNECT_RETURNED_MESSAGE",
    "SAFE_STATE_CONFIRMED_MESSAGE",
    "SAFE_STATE_CONFIRM_BODY",
    "SAFE_STATE_CONFIRM_TITLE",
    "SAFE_STATE_REJECTED_MESSAGE",
    "CT400InitCandidateDisposition",
    "CT400InitTracker",
    "CT400RetryInputs",
    "CT400SafetyUncertainPresentation",
    "CT400ShutdownAlert",
    "CT400ShutdownOutcome",
    "CT400VisualSpec",
    "classify_ct400_init_candidate",
    "close_non_simulated_quietly",
    "execute_ct400_shutdown_close",
    "execute_ct400_shutdown_disable",
    "format_disconnect_failure_message",
    "format_laser_disable_failed_alert",
    "format_resource_close_failed_alert",
    "format_safety_uncertain_presentation",
    "format_unknown_input_shutdown_alert",
    "is_ct400_retry_allowed",
    "parse_ct400_status_name",
    "resolve_ct400_visual_spec",
    "resolve_deferred_replacement_visual",
    "resolve_error_reset_visual",
    "resolve_retry_block_message",
]

SAFE_STATE_CONFIRM_TITLE = "Confirm CT400 Safe State"
SAFE_STATE_CONFIRM_BODY = (
    "Only continue after completing the approved laboratory procedure and independently verifying "
    "the CT400 and laser are in a safe state. A successful CmdLaser return is not physical "
    "confirmation. Have you completed that procedure and verified the safe state?"
)
SAFE_STATE_REJECTED_MESSAGE = (
    "Recovery remains unresolved. Complete the approved procedure before confirming safe-state."
)
SAFE_STATE_CONFIRMED_MESSAGE = (
    "Operator confirmed the approved safe-state procedure. CT400 is disconnected; Connect remains "
    "a separate explicit action."
)
RECOVERY_DISCONNECT_RETURNED_MESSAGE = (
    "Recovery Disconnect command returned. It does not independently confirm physical safe-state. "
    "Follow the approved laboratory procedure, then explicitly confirm safe-state before reconnecting."
)

_ACTIVE_REPLACEMENT_DEFER_OPS: frozenset[CT400OperationState] = frozenset(
    {
        CT400OperationState.CONNECTING,
        CT400OperationState.DISCONNECTING,
        CT400OperationState.SCANNING,
        CT400OperationState.MONITORING,
    }
)

_TRANSIENT_MESSAGE_STATUSES: frozenset[CT400Status] = frozenset(
    {
        CT400Status.CONNECTED,
        CT400Status.DISCONNECTED,
        CT400Status.ERROR,
    }
)

_SOURCE_DISPLAY_NAMES: dict[str, str] = {
    "scan": "scan",
    "monitor": "power monitor",
    "alignment": "alignment",
}


@dataclass(frozen=True, slots=True)
class CT400VisualSpec:
    """Menu-action and status-message presentation spec for a ``CT400Status``."""

    action_text: str
    icon_key: str
    base_enabled: bool
    action_checked: bool
    status_timeout_ms: int


_VISUAL_STATE_MAP: dict[CT400Status, tuple[str, str, bool, bool]] = {
    CT400Status.CONNECTED: ("Disconnect CT400", "disconnect", True, True),
    CT400Status.DISCONNECTED: ("Connect CT400", "connect", True, False),
    CT400Status.CONNECTING: ("Connecting...", "spinner", False, True),
    CT400Status.DISCONNECTING: ("Disconnecting...", "spinner", False, False),
    CT400Status.ERROR: ("Connect CT400 (Error)", "connect", True, False),
    CT400Status.DISCONNECT_UNCONFIRMED: ("Disconnect CT400 (Retry)", "disconnect", True, True),
    CT400Status.SCAN_STATE_UNCERTAIN: ("Disconnect CT400 (Recovery)", "disconnect", True, True),
    CT400Status.RECOVERY_CONFIRMATION_REQUIRED: ("Confirm CT400 Safe State", "check", True, False),
    CT400Status.UNAVAILABLE: ("CT400 Unavailable", "laser", False, False),
    CT400Status.UNKNOWN: ("CT400 Initializing", "spinner", False, False),
}


class CT400InitCandidateDisposition(Enum):
    """Disposition of a newly initialized CT400 candidate device."""

    ADOPT = auto()
    DEFER_SYNCHRONIZED = auto()
    DEFER_ACTIVE_OPERATION = auto()
    DEFER_UNRESOLVED_LASER = auto()
    REJECT_ALIGNMENT = auto()


@dataclass(frozen=True, slots=True)
class CT400SafetyUncertainPresentation:
    """Formatted messages and quarantine reason for a non-simulated CT400 safety issue."""

    source_display: str
    uncertain_reason: str
    input_detail: str
    status_message: str


@dataclass(frozen=True, slots=True)
class CT400RetryInputs:
    """Snapshot of conditions determining whether CT400 retry initialization is allowed."""

    eligible_device: bool
    physical_backend: bool
    attempt_active: bool
    shutdown_or_init_pending: bool
    operation_idle: bool
    has_unresolved_laser_state: bool
    alignment_blocked: bool


@dataclass(frozen=True, slots=True)
class CT400ShutdownAlert:
    """Operator-visible live-laser exit alert routed through un-suppressed safety modals."""

    title: str
    body: str
    context: str


@dataclass(frozen=True, slots=True)
class CT400ShutdownOutcome:
    """Result of one isolated CT400 shutdown step (disable or resource close)."""

    ok: bool
    alert: CT400ShutdownAlert | None = None
    cleanup_error: tuple[str, str] | None = None


class CT400InitTracker:
    """Pure zero-Qt attempt-id, stale-disposal, and deferred-replacement tracker."""

    def __init__(self) -> None:
        self.init_attempt_id: int = 0
        self.active_init_attempt_id: int | None = None
        self.latest_finished_attempt_id: int = 0
        self.disposed_candidates: weakref.WeakSet[AbstractCT400] = weakref.WeakSet()
        self.pending_device_replacement: AbstractCT400 | None = None

    def begin_attempt(self) -> int:
        self.init_attempt_id += 1
        self.active_init_attempt_id = self.init_attempt_id
        return self.init_attempt_id

    def accept_terminal_attempt(self, attempt_id: int) -> tuple[bool, bool]:
        if attempt_id <= self.latest_finished_attempt_id or attempt_id != self.active_init_attempt_id:
            return (False, attempt_id > self.latest_finished_attempt_id)
        self.latest_finished_attempt_id = attempt_id
        return (True, False)

    def finish_active_attempt(self) -> None:
        self.active_init_attempt_id = None

    def claim_unowned_for_disposal(
        self,
        device: AbstractCT400 | None,
        *,
        owned_devices: tuple[AbstractCT400 | None, ...],
    ) -> AbstractCT400 | None:
        if device is None or not is_non_simulated_ct400(device):
            return None
        if device is self.pending_device_replacement or any(owned is device for owned in owned_devices):
            return None
        if device in self.disposed_candidates:
            return None
        self.disposed_candidates.add(device)
        return device

    def stage_pending_replacement(self, device: AbstractCT400) -> AbstractCT400 | None:
        previous = self.pending_device_replacement
        self.pending_device_replacement = device
        return previous if previous is not None and previous is not device else None

    def reset(self) -> None:
        self.active_init_attempt_id = None
        self.latest_finished_attempt_id = 0
        self.disposed_candidates.clear()
        self.pending_device_replacement = None


def close_non_simulated_quietly(device: AbstractCT400 | None, context_log: str) -> None:
    """Close a non-simulated CT400 handle, logging and swallowing any cleanup exception."""
    if device is None or not is_non_simulated_ct400(device):
        return
    try:
        device.close()
    except Exception:
        logger.exception(context_log)


def parse_ct400_status_name(state_name: str, *, default: CT400Status = CT400Status.UNKNOWN) -> CT400Status:
    """Resolve a worker-emitted status string into a ``CT400Status``."""
    try:
        return CT400Status[state_name.upper()]
    except KeyError:
        return default


def resolve_ct400_visual_spec(state: CT400Status) -> CT400VisualSpec:
    """Return the immutable action presentation and status timeout for *state*."""
    text, icon, base_enabled, checked = _VISUAL_STATE_MAP[state]
    timeout_ms = 5000 if state in _TRANSIENT_MESSAGE_STATUSES else 0
    return CT400VisualSpec(text, icon, base_enabled, checked, timeout_ms)


def resolve_error_reset_visual(
    *,
    scan_state_uncertain: bool,
    has_unresolved_laser_state: bool,
) -> tuple[CT400Status, str]:
    """Resolve the fallback status and message when the transient ERROR timer expires."""
    if scan_state_uncertain:
        return (CT400Status.SCAN_STATE_UNCERTAIN, "Scan state is uncertain. Use operator-controlled recovery.")
    if has_unresolved_laser_state:
        return (CT400Status.DISCONNECT_UNCONFIRMED, "Error occurred. Ready to retry disconnect.")
    return (CT400Status.DISCONNECTED, "Error occurred. Ready to connect.")


def resolve_deferred_replacement_visual(
    *,
    scan_state_uncertain: bool,
    recovery_disconnect_completed: bool,
    cleanup_laser_input: LaserInput | None,
) -> tuple[CT400Status, str]:
    """Resolve status and operator message when CT400 replacement must wait for safe-state clearance."""
    if scan_state_uncertain:
        if recovery_disconnect_completed:
            return (
                CT400Status.RECOVERY_CONFIRMATION_REQUIRED,
                (
                    "Recovery Disconnect command returned; it does not independently confirm physical "
                    "safe-state. Follow the approved procedure, then explicitly confirm safe-state."
                ),
            )
        return (
            CT400Status.SCAN_STATE_UNCERTAIN,
            "CT400 scan state is uncertain; use operator-controlled recovery before replacement.",
        )
    if cleanup_laser_input is not None:
        return (
            CT400Status.DISCONNECT_UNCONFIRMED,
            f"Replacement pending; disconnect the previously configured input {cleanup_laser_input.name} first.",
        )
    return (
        CT400Status.DISCONNECT_UNCONFIRMED,
        (
            "CT400 state is uncertain and its configured input is unknown. "
            "Follow the approved laboratory safe-state procedure."
        ),
    )


def format_disconnect_failure_message(cleanup_laser_input: LaserInput | None, error_message: str) -> str:
    """Format the status-bar warning when a physical CT400 disconnect fails."""
    input_name = cleanup_laser_input.name if cleanup_laser_input is not None else "(unknown)"
    return f"Disconnect was not confirmed. Retry the captured input {input_name}. {error_message}"


def format_safety_uncertain_presentation(
    *,
    source: str | None,
    reason: str,
    captured_input: LaserInput | None,
    issue_laser_input: LaserInput | None,
) -> CT400SafetyUncertainPresentation:
    """Build operator-facing quarantine text and log reason for an uncertain CT400 outcome."""
    source_key = source or "scan"
    source_display = _SOURCE_DISPLAY_NAMES.get(source_key, source_key)
    uncertain_reason = f"CT400 {source_display} safe-state is not confirmed: {reason}"
    recovery_matches = (
        captured_input is not None and issue_laser_input is not None and captured_input is issue_laser_input
    )
    if captured_input is None:
        input_detail = "The Connect input is unknown; use the approved laboratory safe-state procedure."
    elif recovery_matches:
        input_detail = (
            f"The captured Connect input is {captured_input.name}; only explicit Disconnect recovery is allowed."
        )
    else:
        issue_name = issue_laser_input.name if issue_laser_input is not None else "unknown"
        input_detail = (
            f"CT400 {source_display} input {issue_name} differs from captured Connect input "
            f"{captured_input.name}; automatic recovery is blocked."
        )
    status_message = (
        f"Unexpected CT400 {source_display} failure. Scan/Monitor/Alignment authorization revoked. {input_detail} "
        "A successful CmdLaser return does not independently confirm physical safe-state."
    )
    return CT400SafetyUncertainPresentation(source_display, uncertain_reason, input_detail, status_message)


def classify_ct400_init_candidate(
    *,
    is_same_device: bool,
    lease_owner: str | None,
    operation_state: CT400OperationState,
    has_unresolved_laser_state: bool,
    alignment_blocked: bool,
) -> CT400InitCandidateDisposition:
    """Decide whether a newly initialized CT400 candidate should be adopted, deferred, or rejected."""
    if is_same_device:
        return CT400InitCandidateDisposition.ADOPT
    if lease_owner == "synchronized-acquisition":
        return CT400InitCandidateDisposition.DEFER_SYNCHRONIZED
    if operation_state in _ACTIVE_REPLACEMENT_DEFER_OPS:
        return CT400InitCandidateDisposition.DEFER_ACTIVE_OPERATION
    if has_unresolved_laser_state:
        return CT400InitCandidateDisposition.DEFER_UNRESOLVED_LASER
    if alignment_blocked:
        return CT400InitCandidateDisposition.REJECT_ALIGNMENT
    return CT400InitCandidateDisposition.ADOPT


def is_ct400_retry_allowed(inputs: CT400RetryInputs) -> bool:
    """Return True when the Instruments menu Retry CT400 Initialization action may be enabled."""
    return (
        inputs.eligible_device
        and inputs.physical_backend
        and not inputs.attempt_active
        and not inputs.shutdown_or_init_pending
        and inputs.operation_idle
        and not inputs.has_unresolved_laser_state
        and not inputs.alignment_blocked
    )


def resolve_retry_block_message(
    *,
    eligible_device: bool,
    attempt_active: bool,
    active_state_blocked: bool,
) -> str | None:
    """Return an operator status message if manual CT400 retry must be refused, else None."""
    if not eligible_device:
        return "CT400 is already initialized; retry is unavailable."
    if attempt_active:
        return "CT400 initialization is already in progress."
    if active_state_blocked:
        return "Resolve the current CT400 operation or recovery state before retrying."
    return None


def format_unknown_input_shutdown_alert() -> tuple[str, str]:
    """Title and body for the live-laser exit alert when the configured input is unknown."""
    return (
        "CT400 State Uncertain",
        (
            "The configured laser input is unknown. Follow the approved laboratory safe-state "
            "procedure before disconnecting or closing the instrument."
        ),
    )


def format_laser_disable_failed_alert(laser_input: LaserInput, exc: BaseException) -> tuple[str, str]:
    """Title and body for the live-laser exit alert when shutdown CmdLaser(DISABLE) fails."""
    return (
        "Laser Disable Not Confirmed",
        (
            f"Laser disable could not be confirmed for configured input {laser_input.name}.\n\n"
            "The application will continue resource cleanup. CT400 native resource close is a separate "
            "operation.\n\n"
            f"{exc}"
        ),
    )


def format_resource_close_failed_alert(exc: BaseException) -> tuple[str, str]:
    """Title and body for the live-laser exit alert when native CT400 resource close fails."""
    return (
        "CT400 Resource Close Failed",
        f"CT400 native resource close failed:\n\n{exc}",
    )


def execute_ct400_shutdown_disable(
    device: AbstractCT400 | None,
    *,
    laser_input: LaserInput | None,
    scan_defaults: ScanDefaults,
    has_unresolved_laser_state: bool,
) -> CT400ShutdownOutcome:
    """Disable the configured CT400 laser input during shutdown in an isolated error boundary."""
    if laser_input is None:
        if has_unresolved_laser_state:
            title, body = format_unknown_input_shutdown_alert()
            return CT400ShutdownOutcome(
                ok=False,
                alert=CT400ShutdownAlert(title, body, "ct400_state_uncertain"),
                cleanup_error=("ct400_disable_input", "Configured laser input is unknown during shutdown."),
            )
        return CT400ShutdownOutcome(ok=True)
    try:
        if device is None:
            raise RuntimeError("CT400 unavailable during configured-input shutdown")
        disable_params = resolve_safe_disable_parameters(scan_defaults)
        device.cmd_laser(
            laser_input=laser_input,
            enable=Enable.DISABLE,
            wavelength=disable_params.wavelength_nm,
            power=disable_params.power_mw,
        )
        logger.info("Shutdown disabled configured CT400 input %s.", laser_input.name)
        return CT400ShutdownOutcome(ok=True)
    except Exception as exc:
        logger.exception("Shutdown laser disable could not be confirmed for configured input %s", laser_input.name)
        title, body = format_laser_disable_failed_alert(laser_input, exc)
        return CT400ShutdownOutcome(
            ok=False,
            alert=CT400ShutdownAlert(title, body, "ct400_disable_failed"),
            cleanup_error=("ct400_disable_input", str(exc)),
        )


def execute_ct400_shutdown_close(
    device: AbstractCT400 | None,
    *,
    is_connected_state: bool,
) -> CT400ShutdownOutcome:
    """Close an open physical or connected simulated CT400 handle in an isolated error boundary."""
    if device is None:
        return CT400ShutdownOutcome(ok=True)
    if is_non_simulated_ct400(device):
        has_open_resource = (
            getattr(device, "handle", None) is not None
            if hasattr(device, "handle")
            else callable(getattr(device, "close", None))
        )
        if not has_open_resource:
            return CT400ShutdownOutcome(ok=True)
        logger.info("MainWindow.closeEvent: Releasing initialized CT400 resources.")
        try:
            device.close()
        except Exception as exc:
            logger.exception("CT400 native resource close failed")
            title, body = format_resource_close_failed_alert(exc)
            return CT400ShutdownOutcome(
                ok=False,
                alert=CT400ShutdownAlert(title, body, "ct400_close_failed"),
                cleanup_error=("ct400_close", str(exc)),
            )
        return CT400ShutdownOutcome(ok=True)
    if is_simulated_ct400(device) and is_connected_state:
        logger.info("MainWindow.closeEvent: Closing connected DummyCT400 simulation.")
        try:
            device.close()
        except Exception as exc:
            logger.exception("CT400 simulated resource close failed")
            return CT400ShutdownOutcome(ok=False, cleanup_error=("ct400_close", str(exc)))
    return CT400ShutdownOutcome(ok=True)

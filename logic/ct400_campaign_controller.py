"""Pure zero-Qt 10-state FSM, preflight, readiness, and ledger helpers for CT400 ETA campaigns."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from hardware.ct400_types import LaserInput
from logic.ct400_calibration import CalibrationRun
from logic.io.atomic_io import preflight_atomic_directory
from logic.laser_power import validate_laser_power_mw

if TYPE_CHECKING:
    from logic.ct400_state_machine import CT400ConnectionSnapshot

CampaignState = Literal[
    "ready", "running", "in_run", "pausing", "paused", "checkpoint", "stopping", "completed", "failed", "stopped"
]
TERMINAL_CAMPAIGN_STATES: frozenset[str] = frozenset({"completed", "failed", "stopped"})
_TIMING_COPY_KEYS = (
    ("gui_start_to_completion_seconds", "gui_completion_dispatch_latency_seconds", "worker_duration_seconds")
    + ("returned_sample_count", "cleanup_failed", "raw_result_code", "result_message", "terminal_result_kind")
    + ("failure_stage", "failure_type", "stop_failed")
)
_WIDGET_CONTROL_NAMES = (
    ("start_button", "continue_button", "pause_button", "stop_button")
    + ("prepare_initial_speed_button", "prepare_speed_button", "ack_speed_button")
    + ("export_dir_row", "confirm_extra", "auto_next")
)
_OUTCOME_TABLE: dict[object, tuple[Literal["success", "warning", "cancelled", "failed"], str]] = {
    "success": ("success", ""),
    "warning": ("warning", "CT400 worker reported a warning; operator review required"),
    "cancellation": ("cancelled", "CT400 worker reported cancellation"),
}
START_CONFIRM_MESSAGE = (
    "Start a supervised REAL CT400 scan campaign? Your laser and optical setup must remain in their approved safe "
    "state. Existing scans use the normal laser commands. Case F uses four detectors only if explicitly confirmed. "
    "The 5 nm/s block requires operator Disconnect/Connect and a new confirmation."
)


class ConnectSpeedPromptSpec(NamedTuple):
    expected_state: str
    target_speed_nm_s: int
    require_no_recovery_disconnect: bool
    not_disconnected_status: str
    modal_title: str
    modal_message: str
    configured_status: str
    context: str


INITIAL_CONNECT_SPEED_SPEC = ConnectSpeedPromptSpec(
    "ready",
    10,
    False,
    "Disconnect normally and confirm optical safe state before setting the next Connect speed",
    "Prepare initial 10 nm/s connection",
    "The CT400 is disconnected. Set the next ordinary Connect command to 10 nm/s (in-memory configuration only, "
    "no instrument call)? Follow the laboratory safe-state procedure before using the normal Connect action.",
    "Next Connect configured to 10 nm/s, not instrument readback. Connect normally.",
    "prepare_initial_connect_speed",
)
CHECKPOINT_CONNECT_SPEED_SPEC = ConnectSpeedPromptSpec(
    "checkpoint",
    5,
    True,
    "Use ordinary Disconnect and independently confirm safe state before changing Connect speed",
    "Prepare operator-controlled speed change",
    "The CT400 is disconnected. Set the application's NEXT ordinary CT400 Connect speed to 5 nm/s? This modifies the "
    "in-memory configuration only; it does not issue a hardware command. Independently confirm optical safe state, "
    "then use the normal Connect action.",
    "Next Connect configured to 5 nm/s (not instrument readback). Use normal Connect, then confirm.",
    "prepare_next_connect_speed",
)


class PhysicalReadinessCheck(NamedTuple):
    snapshot: CT400ConnectionSnapshot
    panel: Any
    required_speed_nm_s: float
    closing_or_shutting_down: bool
    is_physical_ct400: bool
    selected_input: object | None
    pinned_device: object | None = None
    pinned_laser_input: object | None = None


class CampaignPreflightInput(NamedTuple):
    closing_or_shutting_down: bool
    confirm_safe: bool
    physical_ready: bool
    min_wavelength_nm: float
    max_wavelength_nm: float
    runs: tuple[CalibrationRun, ...]
    laser_power_mw: float
    export_directory_text: str
    campaign_id: str


class DispatchContext(NamedTuple):
    state: str
    owns_panel: bool
    active_run_present: bool
    stop_requested: bool
    closing_or_shutting_down: bool
    confirm_safe: bool
    confirm_extra: bool
    next_index: int
    runs: Sequence[CalibrationRun]
    speed_checkpoint_approved: float | None


class DispatchDecision(NamedTuple):
    action: Literal["noop", "pause", "finish", "checkpoint", "skip", "run"]
    next_state: CampaignState | None = None
    run: CalibrationRun | None = None
    message: str = ""
    clear_confirm_safe: bool = False


class RunOutcomeClassification(NamedTuple):
    outcome: Literal["success", "warning", "cancelled", "failed"]
    reason: str


class PostRunTransition(NamedTuple):
    action: Literal["finish", "pause", "schedule_next"]
    next_state: CampaignState
    message: str = ""
    reason: str = ""


class CampaignRecordContext(NamedTuple):
    laser_input_name: str | None
    entered_power_mw: float | None
    connected_speed_nm_s: float | None
    recorded_at_utc: str | None = None


class CampaignControlAvailability(NamedTuple):
    start_enabled: bool
    continue_enabled: bool
    pause_enabled: bool
    stop_enabled: bool
    prepare_initial_speed_enabled: bool
    prepare_speed_enabled: bool
    ack_speed_enabled: bool
    export_directory_enabled: bool
    confirm_extra_enabled: bool
    auto_next_enabled: bool

    def as_widget_flags(self) -> tuple[tuple[str, bool], ...]:
        return tuple(zip(_WIDGET_CONTROL_NAMES, self, strict=True))


def _device_and_conn_ready(c: PhysicalReadinessCheck) -> bool:
    s, dev = c.snapshot, c.snapshot.device
    pinned_ok = c.pinned_device is None or dev is c.pinned_device
    flags_ok = s.connection_configured and not s.scan_state_uncertain and not s.recovery_disconnect_completed
    hw_ok = not c.closing_or_shutting_down and c.is_physical_ct400 and getattr(dev, "handle", None) is not None
    return hw_ok and pinned_ok and c.panel.ct400 is dev and flags_ok


def is_physical_ct400_ready(check: PhysicalReadinessCheck) -> bool:
    """Fail closed on shutdown, loss of connection, handle, device identity, speed, or input."""
    if not _device_and_conn_ready(check):
        return False
    s, p, spd = check.snapshot, check.panel, check.required_speed_nm_s
    idle = s.operation_state_name == "IDLE" and not p.scanning and p.scan_thread is None
    speed_ok = s.connected_speed_nm_s == spd and float(s.next_connect_speed_nm_s) == spd
    conn_in = s.connected_laser_input
    if not (idle and speed_ok) or conn_in is None or conn_in is not s.cleanup_laser_input:
        return False
    if p.connected_laser_input is not conn_in or not isinstance(check.selected_input, LaserInput):
        return False
    expected = check.pinned_laser_input if check.pinned_laser_input is not None else check.selected_input
    return conn_in is expected


def is_ct400_disconnected_for_speed_change(
    snap: CT400ConnectionSnapshot, *, require_no_recovery_disconnect: bool
) -> bool:
    clean = snap.operation_state_name == "IDLE" and snap.connected_laser_input is None
    idle = not snap.connection_configured and not snap.scan_state_uncertain
    return clean and idle and (not require_no_recovery_disconnect or not snap.recovery_disconnect_completed)


def validate_campaign_preflight(p: CampaignPreflightInput) -> tuple[float, Path]:
    """Validate campaign safety preconditions, power bounds, and durable atomic output directory."""
    if p.closing_or_shutting_down:
        raise ValueError("Application shutdown is pending")
    if not p.confirm_safe:
        raise ValueError("Operator must confirm physical laboratory readiness")
    if not p.physical_ready:
        raise ValueError("CT400 must be idle and explicitly connected at the required Connect-time speed")
    lo, hi = min(r.start_wavelength_nm for r in p.runs), max(r.end_wavelength_nm for r in p.runs)
    if p.min_wavelength_nm > lo or p.max_wavelength_nm < hi:
        raise ValueError("The configured laser wavelength limits do not cover the campaign")
    power_mw, raw_dir = validate_laser_power_mw(p.laser_power_mw), p.export_directory_text.strip()
    if not raw_dir:
        raise ValueError("An export directory is required")
    directory = Path(raw_dir)
    if any((directory / f"{p.campaign_id}.{ext}").exists() for ext in ("jsonl", "json", "csv")):
        raise FileExistsError("A campaign with this ID already exists")
    preflight_atomic_directory(directory, prefix=".ct400-eta-preflight-", payload=b"IOPanel CT400 ETA preflight\n")
    return (power_mw, directory)


def evaluate_next_dispatch(ctx: DispatchContext, *, is_physical_ready: Callable[[float], bool]) -> DispatchDecision:
    if (
        ctx.state != "running"
        or not ctx.owns_panel
        or ctx.active_run_present
        or ctx.stop_requested
        or ctx.closing_or_shutting_down
    ):
        return DispatchDecision("noop")
    if not ctx.confirm_safe:
        return DispatchDecision(
            "pause", "paused", message="Optical readiness confirmation withdrawn; recheck before continuing."
        )
    if ctx.next_index >= len(ctx.runs):
        return DispatchDecision("finish", "completed")
    run = ctx.runs[ctx.next_index]
    if run.speed_block_nm_s != ctx.speed_checkpoint_approved:
        msg = (
            "Speed-block checkpoint. Stop further acquisition. Use the NORMAL CT400 Disconnect, "
            "independently verify safe state, set next Connect speed to 5 nm/s here, "
            "Connect normally, then confirm the reconnected speed and readiness."
        )
        return DispatchDecision("checkpoint", "checkpoint", run=run, clear_confirm_safe=True, message=msg)
    if not is_physical_ready(run.speed_block_nm_s):
        return DispatchDecision(
            "finish", "failed", message="CT400 identity, connected input, ownership or Connect speed changed"
        )
    if set(run.detectors) != {"DE_1"} and not ctx.confirm_extra:
        return DispatchDecision("skip", run=run, message="DE2–DE4 wiring not confirmed; case F deliberately skipped")
    return DispatchDecision("run", "in_run", run=run)


def classify_run_timing(run_id: str, timing: Mapping[str, Any] | None) -> RunOutcomeClassification:
    if timing is None or timing.get("scan_id") != run_id:
        return RunOutcomeClassification(
            "failed", "Matching scan timing summary missing after terminal worker completion"
        )
    raw = timing.get("outcome")
    outcome, reason = _OUTCOME_TABLE.get(raw, ("failed", f"CT400 scan worker outcome: {raw!r}"))
    if timing.get("cleanup_failed") or timing.get("failed_stages"):
        return RunOutcomeClassification("failed", "CT400 cleanup or acquisition stage failure")
    return RunOutcomeClassification(outcome, reason)


def decide_post_run_transition(
    *, outcome: str, reason: str, stop_requested: bool, state: str, auto_next: bool
) -> PostRunTransition:
    if stop_requested:
        return PostRunTransition("finish", "stopped")
    if outcome in ("failed", "cancelled"):
        return PostRunTransition("finish", "failed" if outcome == "failed" else "stopped", reason=reason)
    if outcome == "warning":
        return PostRunTransition(
            "pause", "paused", message="CT400 warning recorded. Review the instrument before manually continuing."
        )
    if state == "pausing" or not auto_next:
        return PostRunTransition(
            "pause", "paused", message="Run recorded. Press Continue next run after checking the setup."
        )
    return PostRunTransition("schedule_next", "running")


def build_campaign_record(
    run: CalibrationRun, outcome: str, timing: Mapping[str, Any] | None, reason: str, ctx: CampaignRecordContext
) -> dict[str, Any]:
    t: Mapping[str, Any] = timing or {}
    rec_at = ctx.recorded_at_utc if ctx.recorded_at_utc is not None else datetime.now(UTC).isoformat()
    row = {**asdict(run), **{key: t.get(key) for key in _TIMING_COPY_KEYS}}
    row["outcome"], row["simulated"], row["laser_input"] = outcome, False, ctx.laser_input_name
    row["entered_power_mw"], row["configured_connect_speed_nm_s"] = ctx.entered_power_mw, ctx.connected_speed_nm_s
    row["stage_seconds"], row["failed_stages"] = t.get("stage_seconds", {}), t.get("failed_stages", [])
    row["reason"], row["recorded_at_utc"] = reason, rec_at
    return row


def compute_campaign_controls(*, state: str, closing: bool, confirm_safe: bool) -> CampaignControlAvailability:
    live, r, c = not closing, not closing and state == "ready", not closing and state == "checkpoint"
    stop = state not in TERMINAL_CAMPAIGN_STATES and state not in ("ready", "stopping")
    auto = live and state not in TERMINAL_CAMPAIGN_STATES and state not in ("in_run", "stopping")
    p_ok, run_ok = live and state == "paused" and confirm_safe, live and state in ("running", "in_run")
    return CampaignControlAvailability(r and confirm_safe, p_ok, run_ok, stop, r, c, c and confirm_safe, r, r, auto)


def pause_transition(state: str) -> tuple[str, bool]:
    return ("paused", True) if state == "running" else (("pausing", False) if state == "in_run" else (state, False))


def is_stop_ignored_state(state: str) -> bool:
    return state in TERMINAL_CAMPAIGN_STATES or state == "stopping"


def format_campaign_finish_summary(
    *, state: str, recorded_count: int, total_runs: int, reason: str, export_directory: str
) -> str:
    return f"Campaign {state}: {recorded_count}/{total_runs} results recorded. {reason} Files: {export_directory}"


def format_checkpoint_approval_message(speed_nm_s: float) -> str:
    return (
        f"Confirm supervised CT400 connection at requested {speed_nm_s:g} nm/s (connection command value, not device "
        "readback), with independently verified optical limits, power and detector wiring. Continue the remaining supervised runs?"
    )

"""Pure-Python shutdown state machine for MainWindow lifecycle coordination.

This module intentionally has ZERO Qt, OpenGL, or hardware-SDK imports so that
its full transition matrix can be exhaustively verified in the zero-Qt ``pure``
pytest partition.

Key invariants encoded by :class:`ShutdownCoordinator`:
- Shutdown admission is fail-closed once requested: no new initialization,
  recovery, piezo operation, scan import, or instrument connection may start.
- Active work deferrals follow a strict deterministic priority order matching
  instrument ownership boundaries (campaign -> SHG -> EDFA -> PM5020 ->
  camera discovery -> scan -> scan import/export -> power monitor export ->
  camera lifecycle -> CT400 connection/monitor/alignment -> init -> piezo).
- Nested ``closeEvent`` re-entry is guarded against Qt's ``in_close`` drop
  behavior: deferred close requests raised synchronously inside ``closeEvent``
  are coalesced and scheduled immediately once ``closeEvent`` unwinds.
- Hardware-first ordering (PR-05 / IOP-010): camera conversion teardown,
  piezo disconnect, CT400 safe-state disable/close, and VimbaSystem exit ALWAYS
  execute before gating on MATLAB Engine retirement (including when MATLAB
  enters ``SHUTDOWN_FAILED``).
- Repeated close calls and emergency safe-state hooks remain strictly
  idempotent once hardware cleanup or shutdown completes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto


class ShutdownPhase(Enum):
    """High-level lifecycle phase of the application window."""

    OPEN = auto()
    PROMPTING_UNSAVED = auto()
    DEFERRING_ACTIVE_WORK = auto()
    RETIRING_PANELS = auto()
    CLEANING_HARDWARE = auto()
    WAITING_MATLAB = auto()
    COMPLETE = auto()


class PendingCloseFlag(Enum):
    """Explicit deferred-close gates tracked across asynchronous shutdown work."""

    EDFA = "edfa"
    PM5020 = "pm5020"
    CAMERA_DISCOVERY = "camera_discovery"
    SCAN = "scan"
    CT400_OPERATION = "ct400_operation"
    SCAN_IMPORT = "scan_import"
    SCAN_EXPORT = "scan_export"
    POWER_MONITOR_EXPORT = "power_monitor_export"
    CAMERA_LIFECYCLE = "camera_lifecycle"
    INIT = "init"
    PIEZO_OPERATION = "piezo_operation"


#: Flags cleared immediately when their owning async work finishes and schedules
#: close resumption.
CLEAR_ON_RESUME_FLAGS: frozenset[PendingCloseFlag] = frozenset(
    {
        PendingCloseFlag.EDFA,
        PendingCloseFlag.PM5020,
        PendingCloseFlag.CAMERA_DISCOVERY,
        PendingCloseFlag.SCAN,
        PendingCloseFlag.CT400_OPERATION,
        PendingCloseFlag.SCAN_IMPORT,
        PendingCloseFlag.SCAN_EXPORT,
        PendingCloseFlag.POWER_MONITOR_EXPORT,
    }
)

#: Flags retained until final shutdown completion so late retries/operations
#: stay blocked even before ``close()`` re-enters (cleared by
#: :meth:`ShutdownCoordinator.clear_pending_flags` / ``mark_shutdown_complete``).
STICKY_UNTIL_COMPLETE_FLAGS: frozenset[PendingCloseFlag] = frozenset(
    {
        PendingCloseFlag.CAMERA_LIFECYCLE,
        PendingCloseFlag.INIT,
        PendingCloseFlag.PIEZO_OPERATION,
    }
)


class ActiveWorkReason(Enum):
    """Ordered deferral reasons preventing panel/hardware retirement."""

    CAMPAIGN = auto()
    SHG = auto()
    EDFA = auto()
    PM5020 = auto()
    CAMERA_DISCOVERY = auto()
    SCAN = auto()
    SCAN_IMPORT = auto()
    SCAN_EXPORT = auto()
    POWER_MONITOR_EXPORT = auto()
    CAMERA_LIFECYCLE = auto()
    CT400_CONNECTION = auto()
    CT400_MONITORING = auto()
    CT400_ALIGNMENT = auto()
    INIT_TASKS = auto()
    PIEZO_OPERATIONS = auto()


@dataclass(frozen=True)
class ActiveWorkSnapshot:
    """Point-in-time pure snapshot of active operations in ``MainWindow``."""

    campaign_active: bool = False
    shg_active: bool = False
    shg_archiving: bool = False
    edfa_present: bool = False
    edfa_shutdown_finished: bool = True
    pm5020_present: bool = False
    pm5020_shutdown_finished: bool = True
    camera_discovery_running: bool = False
    scan_in_progress: bool = False
    scan_thread_running: bool = False
    scan_import_active: bool = False
    scan_export_busy: bool = False
    power_monitor_export_busy: bool = False
    camera_lifecycle_busy: bool = False
    ct400_operation_state_name: str = "IDLE"
    init_tasks_active: bool = False
    piezo_operations_active: bool = False


@dataclass(frozen=True)
class ActiveWorkDecision:
    """Result of evaluating active work during a close request."""

    should_defer: bool
    reason: ActiveWorkReason | None = None
    latched_flags: frozenset[PendingCloseFlag] = frozenset()
    status_message: str = ""


@dataclass(frozen=True)
class ShutdownStageSnapshot:
    """Point-in-time snapshot of panel, camera, and MATLAB retirement progress."""

    power_monitor_shutdown_finished: bool = True
    alignment_shutdown_finished: bool = True
    camera_cleanup_complete: bool = True
    matlab_shutdown_finished: bool = True
    matlab_shutdown_failed: bool = False


class ShutdownStageAction(Enum):
    """Next deterministic step in the post-active-work shutdown sequence."""

    ACCEPT_ALREADY_COMPLETE = auto()
    INITIATE_PANEL_RETIREMENT = auto()
    WAIT_POWER_MONITOR = auto()
    WAIT_ALIGNMENT = auto()
    RUN_CAMERA_CLEANUP = auto()
    WAIT_CAMERA_CLEANUP = auto()
    RUN_HARDWARE_CLEANUP = auto()
    WAIT_MATLAB = auto()
    COMPLETE_SHUTDOWN = auto()


@dataclass(frozen=True)
class ShutdownStageDecision:
    """Deterministic action returned by :meth:`ShutdownCoordinator.evaluate_post_active_work`."""

    action: ShutdownStageAction
    status_message: str = ""
    matlab_shutdown_failed: bool = False


@dataclass(frozen=True, slots=True)
class _ActiveWorkRule:
    reason: ActiveWorkReason
    predicate: Callable[[ActiveWorkSnapshot, str], bool]
    flags: PendingCloseFlag | Callable[[ActiveWorkSnapshot], frozenset[PendingCloseFlag]] | None = None


_CT400_CONN_STATES = frozenset({"CONNECTING", "DISCONNECTING"})
_CT400_OP_FLAGS = frozenset({PendingCloseFlag.CT400_OPERATION})
_SCAN_RUNNING_FLAGS = frozenset({PendingCloseFlag.CT400_OPERATION, PendingCloseFlag.SCAN})
_R = ActiveWorkReason
_F = PendingCloseFlag


def _shg_msg(s: ActiveWorkSnapshot) -> str:
    if s.shg_archiving:
        return "Waiting for synchronized SHG background archive to finish…"
    return "Cancelling synchronized simulation; waiting for both owner cleanups…"


def _scan_flags(s: ActiveWorkSnapshot) -> frozenset[PendingCloseFlag]:
    return _SCAN_RUNNING_FLAGS if s.scan_thread_running else _CT400_OP_FLAGS


def _resolve_rule_flags(
    spec: PendingCloseFlag | Callable[[ActiveWorkSnapshot], frozenset[PendingCloseFlag]] | None,
    snapshot: ActiveWorkSnapshot,
) -> frozenset[PendingCloseFlag]:
    if spec is None:
        return frozenset()
    if callable(spec):
        return spec(snapshot)
    return frozenset({spec})


_ACTIVE_WORK_MESSAGES: dict[ActiveWorkReason, str] = {
    _R.CAMPAIGN: "Stopping CT400 ETA campaign and saving its final record…",
    _R.EDFA: "Releasing EDFA session before application shutdown…",
    _R.PM5020: "Closing PM5020 safely before application shutdown…",
    _R.CAMERA_DISCOVERY: "Cancelling camera discovery before Vimba shutdown…",
    _R.SCAN: "Stopping/waiting for CT400 scan to finish…",
    _R.SCAN_IMPORT: "Waiting for the scan file reader to finish before closing…",
    _R.SCAN_EXPORT: "Waiting for scan data file writing to complete before closing…",
    _R.POWER_MONITOR_EXPORT: "Waiting for Power Monitor file writing to finish…",
    _R.CAMERA_LIFECYCLE: "Waiting for camera operation to finish…",
    _R.CT400_CONNECTION: "Waiting for CT400 connection operation to finish…",
    _R.CT400_MONITORING: "Stopping power monitoring before CT400 shutdown…",
    _R.CT400_ALIGNMENT: "Stopping/waiting for alignment CT400 cleanup…",
    _R.INIT_TASKS: "Waiting for hardware initialization to finish…",
    _R.PIEZO_OPERATIONS: "Waiting for piezo operation to finish…",
}

_ACTIVE_WORK_RULES: tuple[_ActiveWorkRule, ...] = (
    _ActiveWorkRule(_R.CAMPAIGN, lambda s, _op: s.campaign_active),
    _ActiveWorkRule(_R.SHG, lambda s, _op: s.shg_active),
    _ActiveWorkRule(_R.EDFA, lambda s, _op: s.edfa_present and not s.edfa_shutdown_finished, _F.EDFA),
    _ActiveWorkRule(_R.PM5020, lambda s, _op: s.pm5020_present and not s.pm5020_shutdown_finished, _F.PM5020),
    _ActiveWorkRule(_R.CAMERA_DISCOVERY, lambda s, _op: s.camera_discovery_running, _F.CAMERA_DISCOVERY),
    _ActiveWorkRule(_R.SCAN, lambda s, op: s.scan_in_progress or op == "SCANNING", _scan_flags),
    _ActiveWorkRule(_R.SCAN_IMPORT, lambda s, _op: s.scan_import_active, _F.SCAN_IMPORT),
    _ActiveWorkRule(_R.SCAN_EXPORT, lambda s, _op: s.scan_export_busy, _F.SCAN_EXPORT),
    _ActiveWorkRule(_R.POWER_MONITOR_EXPORT, lambda s, _op: s.power_monitor_export_busy, _F.POWER_MONITOR_EXPORT),
    _ActiveWorkRule(_R.CAMERA_LIFECYCLE, lambda s, _op: s.camera_lifecycle_busy, _F.CAMERA_LIFECYCLE),
    _ActiveWorkRule(_R.CT400_CONNECTION, lambda _s, op: op in _CT400_CONN_STATES, _F.CT400_OPERATION),
    _ActiveWorkRule(_R.CT400_MONITORING, lambda _s, op: op == "MONITORING", _F.CT400_OPERATION),
    _ActiveWorkRule(_R.CT400_ALIGNMENT, lambda _s, op: op == "ALIGNMENT", _F.CT400_OPERATION),
    _ActiveWorkRule(_R.INIT_TASKS, lambda s, _op: s.init_tasks_active, _F.INIT),
    _ActiveWorkRule(_R.PIEZO_OPERATIONS, lambda s, _op: s.piezo_operations_active, _F.PIEZO_OPERATION),
)


class ShutdownCoordinator:
    """Pure state machine owning MainWindow's shutdown flags and stage ordering."""

    def __init__(self) -> None:
        self._pending_flags: set[PendingCloseFlag] = set()
        self._deferral_timeouts: dict[ActiveWorkReason, str] = {}
        self._hardware_cleanup_errors: list[tuple[str, str]] = []
        self.reset()

    def reset(self) -> None:
        """Restore the coordinator to a clean initial ``OPEN`` state."""
        self.shutdown_requested = self.shutdown_complete = self.hardware_cleanup_complete = False
        self.in_close_event = self.deferred_close_needed = False
        self.prompting_unsaved_on_close = self.unsaved_close_confirmed = False
        self.shutdown_panels_requested = self.close_resume_connected = False
        self.camera_cleanup_requested = self.camera_cleanup_complete = False
        self._pending_flags.clear()
        self._deferral_timeouts.clear()
        self._matlab_shutdown_failed = False
        self._matlab_shutdown_error = ""
        self._hardware_cleanup_errors.clear()

    def is_pending(self, flag: PendingCloseFlag) -> bool:
        """Return whether *flag* is currently latched."""
        return flag in self._pending_flags

    def set_pending(self, flag: PendingCloseFlag, value: bool) -> None:
        """Latch or clear a single :class:`PendingCloseFlag`."""
        if value:
            self._pending_flags.add(flag)
        else:
            self._pending_flags.discard(flag)

    @property
    def pending_flags(self) -> frozenset[PendingCloseFlag]:
        """Immutable view of currently latched pending-close flags."""
        return frozenset(self._pending_flags)

    def clear_pending_flags(self) -> None:
        """Clear every latched pending-close flag."""
        self._pending_flags.clear()

    # ------------------------------------------------------------------
    # Phase & admission gating queries
    # ------------------------------------------------------------------

    @property
    def phase(self) -> ShutdownPhase:
        """Current high-level lifecycle phase derived strictly from state."""
        if self.shutdown_complete:
            return ShutdownPhase.COMPLETE
        if self.prompting_unsaved_on_close:
            return ShutdownPhase.PROMPTING_UNSAVED
        if not self.shutdown_requested:
            return ShutdownPhase.OPEN
        if self.hardware_cleanup_complete:
            return ShutdownPhase.WAITING_MATLAB
        if self.camera_cleanup_requested or self.camera_cleanup_complete:
            return ShutdownPhase.CLEANING_HARDWARE
        if self.shutdown_panels_requested:
            return ShutdownPhase.RETIRING_PANELS
        return ShutdownPhase.DEFERRING_ACTIVE_WORK

    @property
    def is_shutting_down(self) -> bool:
        """True once close has been requested or hardware/window cleanup completed."""
        return self.shutdown_requested or self.shutdown_complete or self.hardware_cleanup_complete

    @property
    def is_shutdown_in_progress(self) -> bool:
        """True if ANY shutdown, camera-cleanup, or pending-close flag is active."""
        return bool(
            self.shutdown_requested
            or self.shutdown_complete
            or self.hardware_cleanup_complete
            or self.camera_cleanup_requested
            or self.camera_cleanup_complete
            or self._pending_flags
        )

    @property
    def can_admit_operation(self) -> bool:
        """Whether ordinary UI/instrument operations may still start."""
        return not self.is_shutting_down

    def _can_admit_without(self, flag: PendingCloseFlag) -> bool:
        return not self.shutdown_requested and not self.shutdown_complete and flag not in self._pending_flags

    @property
    def can_admit_init(self) -> bool:
        """Whether asynchronous hardware initialization/retry tasks may start."""
        return self._can_admit_without(PendingCloseFlag.INIT)

    @property
    def can_admit_piezo_operation(self) -> bool:
        """Whether piezo connect/disconnect workers may start."""
        return self._can_admit_without(PendingCloseFlag.PIEZO_OPERATION)

    @property
    def can_admit_piezo_init(self) -> bool:
        """Whether piezo discovery/refresh may start."""
        return self.can_admit_init and self.can_admit_piezo_operation

    @property
    def can_admit_camera_recovery(self) -> bool:
        """Whether camera recovery workers may start."""
        return self._can_admit_without(PendingCloseFlag.CAMERA_LIFECYCLE)

    @property
    def can_admit_scan_import(self) -> bool:
        """Whether scan-import dialogs/workers may start or apply results."""
        return not self.is_shutdown_in_progress

    @property
    def should_suppress_modals(self) -> bool:
        """Whether error/warning modals must be suppressed to avoid closeEvent re-entry."""
        return self.shutdown_requested or self.shutdown_complete or bool(self._pending_flags)

    @property
    def can_run_emergency_safe_state(self) -> bool:
        """Whether best-effort abnormal-exit laser disable is still needed."""
        return not self.shutdown_complete and not self.hardware_cleanup_complete

    # ------------------------------------------------------------------
    # Unsaved-data prompt gating
    # ------------------------------------------------------------------

    def should_prompt_unsaved(self, *, has_unsaved: bool) -> bool:
        """Return True iff the close flow should prompt before discarding unsaved data."""
        return bool(
            has_unsaved
            and not self.prompting_unsaved_on_close
            and not self.shutdown_requested
            and not self.shutdown_complete
            and not self.unsaved_close_confirmed
        )

    def begin_unsaved_prompt(self) -> bool:
        """Enter the unsaved-data confirmation modal; returns False if already prompting."""
        if self.prompting_unsaved_on_close:
            return False
        self.prompting_unsaved_on_close = True
        return True

    def finish_unsaved_prompt(self, *, confirmed: bool) -> bool:
        """Exit the unsaved-data modal; returns True iff shutdown should proceed."""
        self.prompting_unsaved_on_close = False
        if self.shutdown_complete:
            return True
        if not confirmed:
            return False
        self.unsaved_close_confirmed = True
        return True

    # ------------------------------------------------------------------
    # Nested closeEvent & deferred-close scheduling
    # ------------------------------------------------------------------

    def enter_close_event(self) -> None:
        """Mark entry into ``MainWindow.closeEvent`` to catch synchronous close resumptions."""
        self.in_close_event = True
        self.deferred_close_needed = False

    def request_deferred_close(self) -> bool:
        """Record a close-resume request.

        Returns True when the caller should schedule an immediate queued close
        (``QTimer.singleShot(0, ...)``), or False when close is already complete
        or ``in_close_event`` is active (in which case ``exit_close_event`` will
        return True once the synchronous ``closeEvent`` stack unwinds).
        """
        if self.shutdown_complete:
            return False
        if self.in_close_event:
            self.deferred_close_needed = True
            return False
        return True

    def exit_close_event(self, *, event_accepted: bool) -> bool:
        """Exit ``closeEvent`` and report whether a coalesced deferred close must be queued."""
        self.in_close_event = False
        if self.deferred_close_needed and not self.shutdown_complete and not event_accepted:
            self.deferred_close_needed = False
            return True
        return False

    # ------------------------------------------------------------------
    # Shutdown request & active-work deferral evaluation
    # ------------------------------------------------------------------

    def request_shutdown(self) -> bool:
        """Latch shutdown request. Returns False if shutdown is already complete."""
        self.shutdown_requested = True
        return not self.shutdown_complete

    def evaluate_active_work(self, snapshot: ActiveWorkSnapshot) -> ActiveWorkDecision:
        """Evaluate active work in strict ownership priority order and latch pending flags."""
        op_state = snapshot.ct400_operation_state_name.upper()
        for rule in _ACTIVE_WORK_RULES:
            if not rule.predicate(snapshot, op_state):
                continue
            latched = _resolve_rule_flags(rule.flags, snapshot)
            if latched:
                self._pending_flags.update(latched)
            message = _shg_msg(snapshot) if rule.reason is ActiveWorkReason.SHG else _ACTIVE_WORK_MESSAGES[rule.reason]
            return ActiveWorkDecision(True, rule.reason, latched, message)
        return ActiveWorkDecision(should_defer=False)

    def notify_work_finished(self, flag: PendingCloseFlag, *, still_busy: bool = False) -> bool:
        """Handle completion of deferred work identified by *flag*.

        Returns True when the caller should schedule an immediate deferred
        ``close()`` retry (see :meth:`request_deferred_close`).
        """
        if flag not in self._pending_flags or still_busy:
            return False
        if flag in CLEAR_ON_RESUME_FLAGS:
            self._pending_flags.discard(flag)
        return self.request_deferred_close()

    def notify_retirement_progress(self) -> bool:
        """Handle asynchronous panel/camera/MATLAB retirement notification."""
        if not self.shutdown_requested or self.shutdown_complete:
            return False
        return self.request_deferred_close()

    # ------------------------------------------------------------------
    # Post-active-work stage machine (strict hardware-first ordering)
    # ------------------------------------------------------------------

    def mark_panel_retirement_requested(self) -> bool:
        """Record panel-worker retirement start; returns False if already requested."""
        if self.shutdown_panels_requested:
            return False
        self.shutdown_panels_requested = True
        return True

    def mark_camera_cleanup_requested(self) -> bool:
        """Record camera producer->consumer teardown start; returns False if already started/done."""
        if self.camera_cleanup_complete or self.camera_cleanup_requested:
            return False
        self.camera_cleanup_requested = True
        return True

    def mark_camera_cleanup_complete(self) -> None:
        """Record that all camera producers and conversion threads have retired."""
        self.camera_cleanup_complete = True

    def mark_hardware_cleanup_complete(self) -> None:
        """Record that cameras, piezos, CT400 safe-state/close, and VimbaSystem have retired."""
        self.hardware_cleanup_complete = True

    def mark_shutdown_complete(self) -> None:
        """Finalize coordinator state after all hardware, MATLAB, and UI cleanup succeeded."""
        self.clear_pending_flags()
        self.close_resume_connected = False
        self.deferred_close_needed = False
        self.shutdown_complete = True

    def evaluate_post_active_work(self, stage: ShutdownStageSnapshot) -> ShutdownStageDecision:
        """Determine the next stage after active-work deferrals have drained.

        Hardware-first invariant: ``RUN_CAMERA_CLEANUP`` and
        ``RUN_HARDWARE_CLEANUP`` ALWAYS precede ``WAIT_MATLAB`` regardless of
        ``stage.matlab_shutdown_finished`` or ``stage.matlab_shutdown_failed``.
        """
        if self.shutdown_complete:
            return ShutdownStageDecision(ShutdownStageAction.ACCEPT_ALREADY_COMPLETE)
        if not self.shutdown_panels_requested:
            return ShutdownStageDecision(ShutdownStageAction.INITIATE_PANEL_RETIREMENT, "Shutting down...")
        if not stage.power_monitor_shutdown_finished:
            return ShutdownStageDecision(
                ShutdownStageAction.WAIT_POWER_MONITOR, "Waiting for power monitor worker retirement…"
            )
        if not stage.alignment_shutdown_finished:
            return ShutdownStageDecision(ShutdownStageAction.WAIT_ALIGNMENT, "Waiting for alignment worker retirement…")
        if not self.hardware_cleanup_complete:
            if not (self.camera_cleanup_complete and stage.camera_cleanup_complete):
                action = (
                    ShutdownStageAction.WAIT_CAMERA_CLEANUP
                    if self.camera_cleanup_requested
                    else ShutdownStageAction.RUN_CAMERA_CLEANUP
                )
                return ShutdownStageDecision(action, "Waiting for camera conversion to finish…")
            return ShutdownStageDecision(ShutdownStageAction.RUN_HARDWARE_CLEANUP)
        if stage.matlab_shutdown_failed:
            self._matlab_shutdown_failed = True
        if not stage.matlab_shutdown_finished:
            failed = stage.matlab_shutdown_failed or self._matlab_shutdown_failed
            msg = (
                "MATLAB shutdown failed; native ownership is retained."
                if failed
                else "Waiting for MATLAB export/startup and Engine cleanup…"
            )
            return ShutdownStageDecision(ShutdownStageAction.WAIT_MATLAB, msg, matlab_shutdown_failed=failed)
        return ShutdownStageDecision(ShutdownStageAction.COMPLETE_SHUTDOWN)

    # ------------------------------------------------------------------
    # Failure & timeout diagnostics
    # ------------------------------------------------------------------

    def record_deferral_timeout(self, reason: ActiveWorkReason, detail: str = "") -> None:
        """Record a deferral timeout (e.g. PM5020/EDFA/SHG) without bypassing safety gates."""
        self._deferral_timeouts[reason] = detail

    @property
    def deferral_timeouts(self) -> dict[ActiveWorkReason, str]:
        """Copy of recorded deferral timeout details keyed by reason."""
        return dict(self._deferral_timeouts)

    def record_matlab_shutdown_failure(self, error: str) -> None:
        """Record a MATLAB Engine shutdown failure while preserving hardware-first guarantees."""
        self._matlab_shutdown_failed = True
        self._matlab_shutdown_error = error

    @property
    def matlab_shutdown_failed(self) -> bool:
        """Whether MATLAB Engine shutdown has reported a failure."""
        return self._matlab_shutdown_failed

    @property
    def matlab_shutdown_error(self) -> str:
        """Last recorded MATLAB Engine shutdown error message."""
        return self._matlab_shutdown_error

    def record_hardware_cleanup_error(self, stage: str, error: str) -> None:
        """Record a best-effort hardware cleanup failure for diagnostics without halting cleanup."""
        self._hardware_cleanup_errors.append((stage, error))

    @property
    def hardware_cleanup_errors(self) -> tuple[tuple[str, str], ...]:
        """Recorded best-effort hardware cleanup errors as ``(stage, message)`` tuples."""
        return tuple(self._hardware_cleanup_errors)

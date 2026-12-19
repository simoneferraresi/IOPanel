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


class ShutdownCoordinator:
    """Pure state machine owning MainWindow's shutdown flags and stage ordering."""

    def __init__(self) -> None:
        self.shutdown_requested: bool = False
        self.shutdown_complete: bool = False
        self.hardware_cleanup_complete: bool = False
        self.in_close_event: bool = False
        self.deferred_close_needed: bool = False
        self.prompting_unsaved_on_close: bool = False
        self.unsaved_close_confirmed: bool = False
        self.shutdown_panels_requested: bool = False
        self.close_resume_connected: bool = False
        self.camera_cleanup_requested: bool = False
        self.camera_cleanup_complete: bool = False
        self._pending_flags: set[PendingCloseFlag] = set()
        self._deferral_timeouts: dict[ActiveWorkReason, str] = {}
        self._matlab_shutdown_failed: bool = False
        self._matlab_shutdown_error: str = ""
        self._hardware_cleanup_errors: list[tuple[str, str]] = []

    def reset(self) -> None:
        """Restore the coordinator to a clean initial ``OPEN`` state."""
        self.shutdown_requested = False
        self.shutdown_complete = False
        self.hardware_cleanup_complete = False
        self.in_close_event = False
        self.deferred_close_needed = False
        self.prompting_unsaved_on_close = False
        self.unsaved_close_confirmed = False
        self.shutdown_panels_requested = False
        self.close_resume_connected = False
        self.camera_cleanup_requested = False
        self.camera_cleanup_complete = False
        self._pending_flags.clear()
        self._deferral_timeouts.clear()
        self._matlab_shutdown_failed = False
        self._matlab_shutdown_error = ""
        self._hardware_cleanup_errors.clear()

    # ------------------------------------------------------------------
    # Pending-flag accessors
    # ------------------------------------------------------------------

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

    @property
    def can_admit_init(self) -> bool:
        """Whether asynchronous hardware initialization/retry tasks may start."""
        return (
            not self.shutdown_requested
            and not self.shutdown_complete
            and PendingCloseFlag.INIT not in self._pending_flags
        )

    @property
    def can_admit_piezo_operation(self) -> bool:
        """Whether piezo connect/disconnect workers may start."""
        return (
            not self.shutdown_requested
            and not self.shutdown_complete
            and PendingCloseFlag.PIEZO_OPERATION not in self._pending_flags
        )

    @property
    def can_admit_piezo_init(self) -> bool:
        """Whether piezo discovery/refresh may start."""
        return self.can_admit_init and self.can_admit_piezo_operation

    @property
    def can_admit_camera_recovery(self) -> bool:
        """Whether camera recovery workers may start."""
        return (
            not self.shutdown_requested
            and not self.shutdown_complete
            and PendingCloseFlag.CAMERA_LIFECYCLE not in self._pending_flags
        )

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
        if snapshot.campaign_active:
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.CAMPAIGN,
                status_message="Stopping CT400 ETA campaign and saving its final record…",
            )
        if snapshot.shg_active:
            status = (
                "Waiting for synchronized SHG background archive to finish…"
                if snapshot.shg_archiving
                else "Cancelling synchronized simulation; waiting for both owner cleanups…"
            )
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.SHG,
                status_message=status,
            )
        if snapshot.edfa_present and not snapshot.edfa_shutdown_finished:
            self._pending_flags.add(PendingCloseFlag.EDFA)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.EDFA,
                latched_flags=frozenset({PendingCloseFlag.EDFA}),
                status_message="Releasing EDFA session before application shutdown…",
            )
        if snapshot.pm5020_present and not snapshot.pm5020_shutdown_finished:
            self._pending_flags.add(PendingCloseFlag.PM5020)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.PM5020,
                latched_flags=frozenset({PendingCloseFlag.PM5020}),
                status_message="Closing PM5020 safely before application shutdown…",
            )
        if snapshot.camera_discovery_running:
            self._pending_flags.add(PendingCloseFlag.CAMERA_DISCOVERY)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.CAMERA_DISCOVERY,
                latched_flags=frozenset({PendingCloseFlag.CAMERA_DISCOVERY}),
                status_message="Cancelling camera discovery before Vimba shutdown…",
            )
        op_state = snapshot.ct400_operation_state_name.upper()
        if snapshot.scan_in_progress or op_state == "SCANNING":
            latched = {PendingCloseFlag.CT400_OPERATION}
            if snapshot.scan_thread_running:
                latched.add(PendingCloseFlag.SCAN)
            self._pending_flags.update(latched)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.SCAN,
                latched_flags=frozenset(latched),
                status_message="Stopping/waiting for CT400 scan to finish…",
            )
        if snapshot.scan_import_active:
            self._pending_flags.add(PendingCloseFlag.SCAN_IMPORT)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.SCAN_IMPORT,
                latched_flags=frozenset({PendingCloseFlag.SCAN_IMPORT}),
                status_message="Waiting for the scan file reader to finish before closing…",
            )
        if snapshot.scan_export_busy:
            self._pending_flags.add(PendingCloseFlag.SCAN_EXPORT)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.SCAN_EXPORT,
                latched_flags=frozenset({PendingCloseFlag.SCAN_EXPORT}),
                status_message="Waiting for scan data file writing to complete before closing…",
            )
        if snapshot.power_monitor_export_busy:
            self._pending_flags.add(PendingCloseFlag.POWER_MONITOR_EXPORT)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.POWER_MONITOR_EXPORT,
                latched_flags=frozenset({PendingCloseFlag.POWER_MONITOR_EXPORT}),
                status_message="Waiting for Power Monitor file writing to finish…",
            )
        if snapshot.camera_lifecycle_busy:
            self._pending_flags.add(PendingCloseFlag.CAMERA_LIFECYCLE)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.CAMERA_LIFECYCLE,
                latched_flags=frozenset({PendingCloseFlag.CAMERA_LIFECYCLE}),
                status_message="Waiting for camera operation to finish…",
            )
        if op_state in {"CONNECTING", "DISCONNECTING"}:
            self._pending_flags.add(PendingCloseFlag.CT400_OPERATION)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.CT400_CONNECTION,
                latched_flags=frozenset({PendingCloseFlag.CT400_OPERATION}),
                status_message="Waiting for CT400 connection operation to finish…",
            )
        if op_state == "MONITORING":
            self._pending_flags.add(PendingCloseFlag.CT400_OPERATION)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.CT400_MONITORING,
                latched_flags=frozenset({PendingCloseFlag.CT400_OPERATION}),
                status_message="Stopping power monitoring before CT400 shutdown…",
            )
        if op_state == "ALIGNMENT":
            self._pending_flags.add(PendingCloseFlag.CT400_OPERATION)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.CT400_ALIGNMENT,
                latched_flags=frozenset({PendingCloseFlag.CT400_OPERATION}),
                status_message="Stopping/waiting for alignment CT400 cleanup…",
            )
        if snapshot.init_tasks_active:
            self._pending_flags.add(PendingCloseFlag.INIT)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.INIT_TASKS,
                latched_flags=frozenset({PendingCloseFlag.INIT}),
                status_message="Waiting for hardware initialization to finish…",
            )
        if snapshot.piezo_operations_active:
            self._pending_flags.add(PendingCloseFlag.PIEZO_OPERATION)
            return ActiveWorkDecision(
                should_defer=True,
                reason=ActiveWorkReason.PIEZO_OPERATIONS,
                latched_flags=frozenset({PendingCloseFlag.PIEZO_OPERATION}),
                status_message="Waiting for piezo operation to finish…",
            )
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
            return ShutdownStageDecision(action=ShutdownStageAction.ACCEPT_ALREADY_COMPLETE)
        if not self.shutdown_panels_requested:
            return ShutdownStageDecision(
                action=ShutdownStageAction.INITIATE_PANEL_RETIREMENT,
                status_message="Shutting down...",
            )
        if not stage.power_monitor_shutdown_finished:
            return ShutdownStageDecision(
                action=ShutdownStageAction.WAIT_POWER_MONITOR,
                status_message="Waiting for power monitor worker retirement…",
            )
        if not stage.alignment_shutdown_finished:
            return ShutdownStageDecision(
                action=ShutdownStageAction.WAIT_ALIGNMENT,
                status_message="Waiting for alignment worker retirement…",
            )
        if not self.hardware_cleanup_complete:
            cameras_done = self.camera_cleanup_complete and stage.camera_cleanup_complete
            if not cameras_done:
                if not self.camera_cleanup_requested:
                    return ShutdownStageDecision(
                        action=ShutdownStageAction.RUN_CAMERA_CLEANUP,
                        status_message="Waiting for camera conversion to finish…",
                    )
                return ShutdownStageDecision(
                    action=ShutdownStageAction.WAIT_CAMERA_CLEANUP,
                    status_message="Waiting for camera conversion to finish…",
                )
            return ShutdownStageDecision(action=ShutdownStageAction.RUN_HARDWARE_CLEANUP)
        if stage.matlab_shutdown_failed:
            self._matlab_shutdown_failed = True
        if not stage.matlab_shutdown_finished:
            failed = stage.matlab_shutdown_failed or self._matlab_shutdown_failed
            message = (
                "MATLAB shutdown failed; native ownership is retained."
                if failed
                else "Waiting for MATLAB export/startup and Engine cleanup…"
            )
            return ShutdownStageDecision(
                action=ShutdownStageAction.WAIT_MATLAB,
                status_message=message,
                matlab_shutdown_failed=failed,
            )
        return ShutdownStageDecision(action=ShutdownStageAction.COMPLETE_SHUTDOWN)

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

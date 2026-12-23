"""CT400 background initialization, retry, and deferred-replacement coordinator (Layer 3B)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMainWindow

from hardware.interfaces import AbstractCT400, is_non_simulated_ct400, is_simulated_ct400
from logic import ct400_controller_presenter as _pres
from logic.config_model import AppConfig
from logic.ct400_state_machine import CT400OperationState, CT400StateMachine, CT400Status
from logic.device_lease_registry import ResourceSnapshot
from logic.shutdown_coordinator import PendingCloseFlag, ShutdownCoordinator
from logic.task_runner import TaskRunner

if TYPE_CHECKING:
    from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog
    from ui.host_protocols import MainWindowHostProtocol

logger = logging.getLogger("LabApp.ct400_init_coordinator")

__all__ = ["CT400InitCoordinator", "CT400InitHooks"]


@dataclass(frozen=True, slots=True)
class CT400InitHooks:
    """Explicit callbacks decoupling ``CT400InitCoordinator`` from ``ui.shell`` and ``MainWindow``."""

    get_config: Callable[[], AppConfig]
    get_fsm: Callable[[], CT400StateMachine]
    get_shutdown_coordinator: Callable[[], ShutdownCoordinator]
    get_retry_action: Callable[[], QAction]
    get_owned_panels: Callable[[], tuple[Any | None, ...]]
    get_scan_and_monitor_panels: Callable[[], tuple[Any | None, Any]]
    ensure_control_panel: Callable[[], Any]
    is_configured_simulation: Callable[[], bool]
    has_unresolved_laser_state: Callable[[], bool]
    ct400_lease_snapshot: Callable[[], ResourceSnapshot | None]
    is_alignment_blocked: Callable[[], bool]
    sync_safe_state: Callable[[], None]
    clear_connected_inputs: Callable[[], None]
    update_visuals: Callable[[CT400Status, str | None], None]
    refresh_global_status: Callable[[], None]
    sync_alignment_hardware: Callable[[], None]
    track_init_task: Callable[[TaskRunner], None]


class CT400InitCoordinator(QObject):
    """Own CT400 background init tasks, attempt-ID filtering, retries, and replacement deferral."""

    attempt_status = Signal(int, str, str)
    _init_task_finished = Signal(int, object, object)

    def __init__(self, window: QMainWindow, parent: QObject, hooks: CT400InitHooks) -> None:
        super().__init__(parent)
        self._window = window
        self._hooks = hooks
        self.tracker = _pres.CT400InitTracker()
        self.ct400_task: TaskRunner | None = None
        self.campaign_dialog: CT400SupervisedCampaignDialog | None = None
        self._worker_attempts: dict[int, int] = {}
        self._thread_contexts: dict[int, tuple[int, TaskRunner, list[Any]]] = {}
        self._init_task_finished.connect(self.on_init_task_finished)
        self.attempt_status.connect(self.on_attempt_status_updated)

    def _init_blocked_by_active_state(self) -> bool:
        return (
            self._hooks.get_fsm().operation_state is not CT400OperationState.IDLE
            or self._hooks.has_unresolved_laser_state()
            or self._hooks.is_alignment_blocked()
        )

    def init_ct400_lazy(self) -> None:
        """Start one owned CT400 initialization attempt on a background thread (lazy hardware import)."""
        if not self._hooks.get_shutdown_coordinator().can_admit_init:
            logger.info("Skipping CT400 initialization while application close is pending.")
            return
        if self.tracker.active_init_attempt_id is not None:
            logger.info("CT400 initialization is already in progress; suppressing duplicate attempt.")
            return
        if self._init_blocked_by_active_state():
            self._window.statusBar().showMessage(
                "Resolve the current CT400 operation or recovery state before retrying.", 5000
            )
            return
        from hardware import ct400_init_worker

        attempt_id = self.tracker.begin_attempt()
        logger.info("Starting lazy initialization of CT400...")
        worker = ct400_init_worker.CT400InitWorker(config=self._hooks.get_config())
        terminal_outcome: list[Any] = [None]
        worker.initialization_completed.connect(
            lambda outcome: terminal_outcome.__setitem__(0, outcome),
            Qt.ConnectionType.DirectConnection,
        )
        self._worker_attempts[id(worker)] = attempt_id
        worker.status_updated.connect(self._on_worker_status_updated)
        task = TaskRunner(worker)
        self.ct400_task = task
        self._thread_contexts[id(task.worker_thread)] = (attempt_id, task, terminal_outcome)
        task.worker_thread.finished.connect(self._on_worker_thread_finished)
        self._hooks.track_init_task(task)
        self.update_retry_action()
        task.start()

    @Slot(str, str)
    def _on_worker_status_updated(self, state: str, message: str) -> None:
        sender = self.sender()
        attempt_id = self._worker_attempts.get(id(sender)) if sender is not None else None
        if attempt_id is not None:
            self.attempt_status.emit(attempt_id, state, message)

    @Slot()
    def _on_worker_thread_finished(self) -> None:
        sender = self.sender()
        context = self._thread_contexts.pop(id(sender), None) if sender is not None else None
        if context is None:
            return
        attempt_id, task, terminal_outcome = context
        self._worker_attempts.pop(id(task.worker), None)
        self._init_task_finished.emit(attempt_id, task, terminal_outcome[0])

    @Slot(str, str)
    def on_status_updated(self, state_name: str, message: str) -> None:
        self._hooks.update_visuals(_pres.parse_ct400_status_name(state_name), message)

    @Slot(int, str, str)
    def on_attempt_status_updated(self, attempt_id: int, state_name: str, message: str) -> None:
        coord = self._hooks.get_shutdown_coordinator()
        if (
            attempt_id != self.tracker.active_init_attempt_id
            or coord.shutdown_requested
            or coord.is_pending(PendingCloseFlag.INIT)
        ):
            logger.debug("Ignoring stale CT400 initialization status for attempt %s.", attempt_id)
            return
        self.on_status_updated(state_name, message)

    @Slot(int, object, object)
    def on_init_task_finished(self, attempt_id: int, task: Any = None, outcome: Any = None) -> None:
        if task is None:
            return
        candidate = outcome.device if outcome is not None else None
        accepted, warn_inactive = self.tracker.accept_terminal_attempt(attempt_id)
        if not accepted:
            if warn_inactive:
                logger.warning("Ignoring CT400 completion for inactive attempt %s.", attempt_id)
            self.dispose_unowned_candidate(candidate)
            return
        if self.ct400_task is task:
            self.ct400_task = None
        self._apply_terminal_init_outcome(outcome)
        self.tracker.finish_active_attempt()
        self.update_retry_action()

    def _apply_terminal_init_outcome(self, outcome: Any) -> None:
        if outcome is None:
            from hardware.ct400_init_worker import CT400InitOutcome

            outcome = CT400InitOutcome(
                device=None,
                state_name="UNAVAILABLE",
                message="CT400 initialization ended without a terminal result. Retry is available.",
            )
        coord = self._hooks.get_shutdown_coordinator()
        if coord.shutdown_requested or coord.is_pending(PendingCloseFlag.INIT):
            self.dispose_unowned_candidate(outcome.device)
            return
        if outcome.device is None:
            self._hooks.update_visuals(
                _pres.parse_ct400_status_name(outcome.state_name, default=CT400Status.UNAVAILABLE),
                outcome.message,
            )
            return
        state_upper = outcome.state_name.upper()
        if state_upper == "UNAVAILABLE":
            self._hooks.update_visuals(CT400Status.UNAVAILABLE, outcome.message)
        self.on_ct400_initialized(outcome.device)
        if state_upper == "SIMULATED":
            self._window.statusBar().showMessage(outcome.message, 5000)

    def dispose_unowned_candidate(self, device: AbstractCT400 | None) -> None:
        fsm = self._hooks.get_fsm()
        panels = self._hooks.get_owned_panels()
        owned = (fsm.device, *(getattr(panel, "ct400", None) for panel in panels if panel is not None))
        target = self.tracker.claim_unowned_for_disposal(device, owned_devices=owned)
        _pres.close_non_simulated_quietly(target, "Could not release an unowned stale CT400 initialization result.")

    @Slot(object)
    def on_ct400_initialized(self, device: AbstractCT400) -> None:
        logger.info("CT400 initialization finished. Received device: %s", type(device))
        fsm = self._hooks.get_fsm()
        lease_snap = self._hooks.ct400_lease_snapshot()
        disposition = _pres.classify_ct400_init_candidate(
            is_same_device=device is fsm.device,
            lease_owner=lease_snap.owner if lease_snap is not None else None,
            operation_state=fsm.operation_state,
            has_unresolved_laser_state=self._hooks.has_unresolved_laser_state(),
            alignment_blocked=self._hooks.is_alignment_blocked(),
        )
        if disposition is _pres.CT400InitCandidateDisposition.ADOPT:
            self._adopt_initialized_device(device)
            return
        if disposition is _pres.CT400InitCandidateDisposition.REJECT_ALIGNMENT:
            logger.warning("Ignoring CT400 replacement while alignment owns the current hardware.")
            _pres.close_non_simulated_quietly(device, "Could not release rejected CT400 resources.")
            return
        if disposition is _pres.CT400InitCandidateDisposition.DEFER_ACTIVE_OPERATION:
            logger.warning("Deferring CT400 replacement until the active operation releases its device.")
        self.defer_device_replacement(device)
        if disposition is _pres.CT400InitCandidateDisposition.DEFER_UNRESOLVED_LASER:
            self.apply_pending_device_replacement()

    def _adopt_initialized_device(self, device: AbstractCT400) -> None:
        old_device = self._hooks.get_fsm().replace_device(device)
        self._hooks.sync_safe_state()
        is_sim = self._hooks.is_configured_simulation() and is_simulated_ct400(device)
        for panel in self._hooks.get_scan_and_monitor_panels():
            if panel is not None:
                panel.set_instrument(device, simulated=is_sim)
                if is_sim:
                    panel.on_instrument_connected(True)
        self._hooks.clear_connected_inputs()
        if old_device is not None and old_device is not device:
            _pres.close_non_simulated_quietly(old_device, "Could not close replaced CT400 device.")
        if is_non_simulated_ct400(device):
            self._hooks.update_visuals(CT400Status.DISCONNECTED, "CT400 Ready (Disconnected)")
        if is_sim:
            self._hooks.refresh_global_status()
        self._hooks.sync_alignment_hardware()

    def defer_device_replacement(self, device: AbstractCT400) -> None:
        superseded = self.tracker.stage_pending_replacement(device)
        _pres.close_non_simulated_quietly(superseded, "Could not close superseded pending CT400 device.")
        fsm = self._hooks.get_fsm()
        if fsm.operation_state is CT400OperationState.IDLE:
            fsm.revoke_connected_input(bump_token=True)
            self._hooks.clear_connected_inputs()
            state, msg = _pres.resolve_deferred_replacement_visual(
                scan_state_uncertain=fsm.scan_state_uncertain,
                recovery_disconnect_completed=fsm.recovery_disconnect_completed,
                cleanup_laser_input=fsm.cleanup_laser_input,
            )
            self._hooks.update_visuals(state, msg)

    def apply_pending_device_replacement(self) -> None:
        replacement = self.tracker.pending_device_replacement
        fsm = self._hooks.get_fsm()
        snap = self._hooks.ct400_lease_snapshot()
        if (
            replacement is None
            or fsm.operation_state is not CT400OperationState.IDLE
            or snap is None
            or snap.owner is not None
        ):
            return
        if self._hooks.has_unresolved_laser_state():
            self.defer_device_replacement(replacement)
            return
        self.tracker.pending_device_replacement = None
        self.on_ct400_initialized(replacement)

    def update_retry_action(self) -> None:
        fsm = self._hooks.get_fsm()
        coord = self._hooks.get_shutdown_coordinator()
        allowed = _pres.is_ct400_retry_allowed(
            _pres.CT400RetryInputs(
                eligible_device=fsm.device is None or is_simulated_ct400(fsm.device),
                physical_backend=not self._hooks.is_configured_simulation(),
                attempt_active=self.tracker.active_init_attempt_id is not None,
                shutdown_or_init_pending=coord.shutdown_requested or coord.is_pending(PendingCloseFlag.INIT),
                operation_idle=fsm.operation_state is CT400OperationState.IDLE,
                has_unresolved_laser_state=self._hooks.has_unresolved_laser_state(),
                alignment_blocked=self._hooks.is_alignment_blocked(),
            )
        )
        self._hooks.get_retry_action().setEnabled(allowed)

    @Slot()
    def retry_initialization(self) -> None:
        if not self._hooks.get_shutdown_coordinator().can_admit_init:
            logger.info("Ignoring CT400 retry while application close is pending.")
            return
        fsm = self._hooks.get_fsm()
        refused = _pres.resolve_retry_block_message(
            eligible_device=fsm.device is None or is_simulated_ct400(fsm.device),
            attempt_active=self.tracker.active_init_attempt_id is not None,
            active_state_blocked=self._init_blocked_by_active_state(),
        )
        if refused is not None:
            self._window.statusBar().showMessage(refused, 5000)
            return
        self._hooks.update_visuals(CT400Status.UNKNOWN, "Operator requested CT400 initialization retry.")
        self.init_ct400_lazy()

    @Slot()
    def show_calibration_dialog(self) -> None:
        if self._hooks.get_shutdown_coordinator().shutdown_requested:
            return
        panel = self._hooks.ensure_control_panel()
        enabled = tuple(det.name for det, cb in panel.scan_detector_cbs.items() if cb.isChecked())
        from ui.ct400_calibration_dialog import CT400CalibrationDialog

        dialog = CT400CalibrationDialog(self._hooks.get_config(), self._window, enabled)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    @Slot()
    def show_supervised_campaign_dialog(self) -> None:
        if self._hooks.get_shutdown_coordinator().shutdown_requested:
            return
        if self.campaign_dialog is not None:
            self.campaign_dialog.show()
            self.campaign_dialog.raise_()
            self.campaign_dialog.activateWindow()
            return
        from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog

        dialog = CT400SupervisedCampaignDialog(cast("MainWindowHostProtocol", self._window))
        self.campaign_dialog = dialog
        dialog.finished.connect(self._on_supervised_campaign_finished)
        dialog.show()

    @Slot(int)
    def _on_supervised_campaign_finished(self, _result: int) -> None:
        sender = self.sender()
        if sender is None:
            return
        dialog = cast("CT400SupervisedCampaignDialog", sender)
        if dialog.active:
            return
        if self.campaign_dialog is dialog:
            self.campaign_dialog = None
            self._hooks.get_fsm().set_next_connect_speed_override(None)
        dialog.deleteLater()

    def is_campaign_active(self) -> bool:
        return bool(self.campaign_dialog is not None and self.campaign_dialog.active)

    def finish_shutdown_ui(self) -> None:
        self._worker_attempts.clear()
        self._thread_contexts.clear()

    def reset_for_test_reuse(self) -> None:
        self.tracker.reset()
        self.ct400_task = None
        self._worker_attempts.clear()
        self._thread_contexts.clear()

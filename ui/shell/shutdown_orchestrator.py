"""MainWindow shutdown orchestrator: unified deferral, child modal rejection, and isolated domain cleanup (Layer 4)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import shiboken6
from PySide6 import QtGui
from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QDialog, QMainWindow, QMessageBox

from logic.ct400_state_machine import CT400OperationState
from logic.matlab_engine_manager import MatlabEngineState
from logic.shutdown_coordinator import (
    ActiveWorkReason,
    ActiveWorkSnapshot,
    PendingCloseFlag,
    ShutdownStageAction,
    ShutdownStageSnapshot,
)
from logic.task_runner import TaskRunner
from ui.shell.app_services import AppServices
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

logger = logging.getLogger("LabApp.shell.shutdown_orchestrator")

__all__ = ["ShutdownHooks", "WindowShutdownOrchestrator"]


@dataclass(frozen=True, slots=True)
class ShutdownHooks:
    """Host queries and stage callbacks keeping ``WindowShutdownOrchestrator`` decoupled from ``ui.main_window``."""

    stop_lazy_init_timer: Callable[[], None]
    initialized_panel: Callable[[str], Any | None]
    ensure_alignment_tab: Callable[[], Any]
    get_histogram_control: Callable[[], Any]
    get_power_monitor_trace_widget: Callable[[], Any | None]
    get_matlab_engine_manager: Callable[[], Any]
    get_ct400_campaign_dialog: Callable[[], Any | None]
    get_ct400_operation_state: Callable[[], CT400OperationState]
    get_all_camera_discovery_dialogs: Callable[[], list[Any]]
    get_active_camera_discovery_dialogs: Callable[[], list[Any]]
    cancel_active_camera_recoveries: Callable[[], None]
    is_camera_lifecycle_busy: Callable[[], bool]
    is_scan_import_busy: Callable[[], bool]
    update_scan_import_actions: Callable[[], None]
    get_piezo_operations_in_flight: Callable[[], set[str]]
    unsaved_acquisition_descriptions: Callable[[], list[str]]
    get_shutdown_actions: Callable[[], tuple[QAction | None, ...]]
    handle_close_event: Callable[[QtGui.QCloseEvent], None]
    defer_close_for_active_work: Callable[[QtGui.QCloseEvent], bool]
    save_ui_preferences: Callable[[], None]
    cleanup_shutdown_panel_workers: Callable[[], None]
    cleanup_cameras: Callable[[], None]
    disconnect_piezos_for_shutdown: Callable[[], None]
    release_ct400_for_shutdown: Callable[[], None]
    cleanup_vimbasystem: Callable[[], None]
    finish_shutdown_ui: Callable[[], None]
    emit_shutdown_complete: Callable[[], None]
    finish_controllers_ui: Callable[[], None]
    disconnect_window_signals: Callable[[], None]


def _is_scan_thread_running(scan_thread: Any | None) -> bool:
    try:
        return bool(scan_thread is not None and scan_thread.isRunning())
    except RuntimeError:
        return False


class WindowShutdownOrchestrator(QObject):
    """Orchestrate unsaved checks, active-work deferral, child modal rejection, and isolated hardware cleanup."""

    _init_task_thread_finished = Signal(object)

    def __init__(self, window: QMainWindow, services: AppServices, hooks: ShutdownHooks) -> None:
        super().__init__(window)
        self._window = window
        self._services = services
        self._hooks = hooks
        self.alignment_shutdown_signal_connected = False
        self._tracked_init_thread_tasks: dict[int, TaskRunner] = {}
        self._retirement_connected_signals: list[Any] = []
        self._init_task_thread_finished.connect(self.on_init_task_thread_finished)

    # ------------------------------------------------------------------
    # Init task ownership & unified close-resumption routing
    # ------------------------------------------------------------------

    def track_init_task(self, task: TaskRunner) -> None:
        self._services.init_tasks.add(task)
        self._tracked_init_thread_tasks[id(task.worker_thread)] = task
        task.worker_thread.finished.connect(self._on_tracked_init_worker_thread_finished)

    @Slot()
    def _on_tracked_init_worker_thread_finished(self) -> None:
        sender = self.sender()
        task = self._tracked_init_thread_tasks.pop(id(sender), None) if sender is not None else None
        if task is not None:
            self._init_task_thread_finished.emit(task)

    @Slot(object)
    def on_init_task_thread_finished(self, task: object) -> None:
        if not self._services.init_tasks.contains(task):
            return
        self._services.init_tasks.remove(cast("TaskRunner", task))
        if self._services.shutdown_coordinator.notify_work_finished(
            PendingCloseFlag.INIT, still_busy=self._services.init_tasks.has_active
        ):
            logger.info("All initialization tasks finished; resuming deferred application close.")
            QTimer.singleShot(0, self._window, self._window.close)

    def notify_work_finished(self, flag: PendingCloseFlag, *, still_busy: bool = False) -> None:
        """Unified close-resume handler replacing all per-subsystem ``_resume_close_after_*`` slots."""
        if self._services.shutdown_coordinator.notify_work_finished(flag, still_busy=still_busy):
            QTimer.singleShot(0, self._window, self._window.close)

    @Slot()
    def on_scan_thread_finished(self) -> None:
        self._services.shutdown_coordinator.close_resume_connected = False
        self.notify_work_finished(PendingCloseFlag.SCAN)

    @Slot()
    def notify_retirement_progress(self) -> None:
        if self._services.shutdown_coordinator.notify_retirement_progress():
            QTimer.singleShot(0, self._window, self._window.close)

    def schedule_deferred_close(self) -> None:
        if self._services.shutdown_coordinator.request_deferred_close():
            QTimer.singleShot(0, self._window, self._window.close)

    @Slot(str)
    def on_pm5020_shutdown_timeout(self, message: str) -> None:
        self._services.shutdown_coordinator.record_deferral_timeout(ActiveWorkReason.PM5020, message)
        self._window.statusBar().showMessage(message, 0)

    @Slot(str)
    def on_edfa_shutdown_timeout(self, message: str) -> None:
        self._services.shutdown_coordinator.record_deferral_timeout(ActiveWorkReason.EDFA, message)
        self._window.statusBar().showMessage(message, 0)

    @Slot(str)
    def report_matlab_shutdown_failure(self, error: str) -> None:
        self._services.shutdown_coordinator.record_matlab_shutdown_failure(error)
        self._window.statusBar().showMessage(f"MATLAB shutdown failed: {error}. Native ownership is retained.", 0)

    # ------------------------------------------------------------------
    # Top-level closeEvent & unsaved confirmation prompt
    # ------------------------------------------------------------------

    def _confirm_unsaved_close(self) -> bool | None:
        coordinator = self._services.shutdown_coordinator
        if not coordinator.should_prompt_unsaved(has_unsaved=True):
            return None
        unsaved = self._hooks.unsaved_acquisition_descriptions()
        if not unsaved:
            return None
        coordinator.begin_unsaved_prompt()
        confirmed = False
        try:
            bullet_list = "\n".join(f"• {label}" for label in unsaved)
            confirmed = confirm_discard_unsaved_acquisition(
                self._window,
                title="Close With Unsaved Measurements?",
                message=(
                    "The following measurements have not been saved:\n\n"
                    f"{bullet_list}\n\n"
                    "Close the application and discard unsaved data?"
                ),
                context="MainWindow.closeEvent",
                message_box_cls=QMessageBox,
            )
        finally:
            proceed = coordinator.finish_unsaved_prompt(confirmed=confirmed)
        if coordinator.shutdown_complete:
            return True
        return None if proceed else False

    def close_event(self, event: QtGui.QCloseEvent) -> None:
        coordinator = self._services.shutdown_coordinator
        if coordinator.prompting_unsaved_on_close:
            event.ignore()
            return
        prompt_outcome = self._confirm_unsaved_close()
        if prompt_outcome is True:
            event.accept()
            return
        if prompt_outcome is False:
            event.ignore()
            return
        coordinator.enter_close_event()
        try:
            self._hooks.handle_close_event(event)
        finally:
            if coordinator.exit_close_event(event_accepted=event.isAccepted()):
                QTimer.singleShot(0, self._window, self._window.close)

    # ------------------------------------------------------------------
    # Shutdown guard broadcast & child modal rejection (S-MAJOR-2)
    # ------------------------------------------------------------------

    def _reject_uncoordinated_child_dialogs(self) -> None:
        """Close active uncoordinated child QDialogs before camera panel teardown (S-MAJOR-2)."""
        campaign_dialog = self._hooks.get_ct400_campaign_dialog()
        discovery_dialogs = set(self._hooks.get_all_camera_discovery_dialogs())
        for dialog in self._window.findChildren(QDialog):
            if not shiboken6.isValid(dialog) or dialog is campaign_dialog or dialog in discovery_dialogs:
                continue
            if dialog.isVisible():
                logger.info("Rejecting uncoordinated child modal %s during shutdown.", type(dialog).__name__)
                dialog.reject()

    def broadcast_shutdown_guards(self) -> None:
        """Latch shutdown guards across panels, reject uncoordinated modals, and disable actions."""
        panel = self._hooks.initialized_panel
        for widget in (panel("scan"), self._hooks.get_histogram_control(), panel("alignment"), panel("pm5020")):
            if widget is not None:
                widget.prepare_shutdown()
        edfa = panel("edfa")
        if edfa is not None:
            edfa.request_shutdown()
        trace = self._hooks.get_power_monitor_trace_widget()
        if trace is not None:
            trace.request_power_monitor_export_close()
        shg = panel("shg")
        if shg is not None and not shg.active:
            shg.request_shutdown()
        for dialog in self._hooks.get_all_camera_discovery_dialogs():
            dialog.request_shutdown()
        self._reject_uncoordinated_child_dialogs()
        self._hooks.cancel_active_camera_recoveries()
        for action in self._hooks.get_shutdown_actions():
            if action is not None:
                action.setEnabled(False)
        plot = panel("plot")
        if plot is not None and hasattr(plot, "load_btn"):
            plot.load_btn.setEnabled(False)

    # ------------------------------------------------------------------
    # Active-work deferral (retired complex function)
    # ------------------------------------------------------------------

    def _build_active_work_snapshot(self, active_discovery: list[Any]) -> tuple[ActiveWorkSnapshot, Any | None, bool]:
        panel = self._hooks.initialized_panel
        shg, edfa, pm = panel("shg"), panel("edfa"), panel("pm5020")
        scan_panel = panel("scan")
        scan_thread = getattr(scan_panel, "scan_thread", None)
        scan_thread_running = _is_scan_thread_running(scan_thread)
        op_state = self._hooks.get_ct400_operation_state()
        scan_in_progress = (
            op_state is CT400OperationState.SCANNING
            or bool(getattr(scan_panel, "scanning", False))
            or scan_thread is not None
            or scan_thread_running
        )
        plot = panel("plot")
        trace = self._hooks.get_power_monitor_trace_widget()
        snapshot = ActiveWorkSnapshot(
            shg_active=bool(shg is not None and shg.active),
            shg_archiving=bool(shg is not None and shg.archiving),
            edfa_present=edfa is not None,
            edfa_shutdown_finished=bool(edfa.shutdown_finished) if edfa is not None else True,
            pm5020_present=pm is not None,
            pm5020_shutdown_finished=bool(pm.shutdown_finished) if pm is not None else True,
            camera_discovery_running=bool(active_discovery),
            scan_in_progress=scan_in_progress,
            scan_thread_running=scan_thread_running,
            scan_import_active=self._hooks.is_scan_import_busy(),
            scan_export_busy=bool(plot is not None and plot.scan_export_busy),
            power_monitor_export_busy=bool(trace is not None and trace.power_monitor_export_busy),
            camera_lifecycle_busy=self._hooks.is_camera_lifecycle_busy(),
            ct400_operation_state_name=op_state.name,
            init_tasks_active=self._services.init_tasks.has_active,
            piezo_operations_active=bool(self._hooks.get_piezo_operations_in_flight()),
        )
        return (snapshot, scan_panel, scan_thread_running)

    @Slot()
    def _on_camera_discovery_finished(self) -> None:
        self.notify_work_finished(
            PendingCloseFlag.CAMERA_DISCOVERY, still_busy=bool(self._hooks.get_active_camera_discovery_dialogs())
        )

    def _stop_camera_discovery_for_close(self, active_discovery: list[Any]) -> None:
        for dialog in active_discovery:
            try:
                dialog.discovery_finished.connect(
                    self._on_camera_discovery_finished, Qt.ConnectionType.UniqueConnection
                )
            except (RuntimeError, TypeError):
                pass
            dialog.request_shutdown()
        logger.info("Deferring application close until %d camera discovery dialog(s) finish.", len(active_discovery))

    def _stop_scan_for_close(self, scan_panel: Any | None, scan_thread_running: bool) -> None:
        logger.info("Deferring application close until the active CT400 scan worker finishes.")
        scan_thread = getattr(scan_panel, "scan_thread", None)
        if scan_thread_running and scan_thread is not None and scan_panel is not None:
            coord = self._services.shutdown_coordinator
            if not coord.close_resume_connected:
                coord.close_resume_connected = True
                scan_thread.finished.connect(self.on_scan_thread_finished)
            scan_panel.request_cancel_scan()

    def _cancel_active_init_tasks(self) -> None:
        tasks = self._services.init_tasks.snapshot()
        logger.info("Deferring application close with %d initialization task(s) active.", len(tasks))
        for task in tasks:
            cancel = getattr(task.worker, "cancel", None) or getattr(task.worker, "stop", None)
            if callable(cancel):
                cancel()

    def _request_deferred_work_stop(
        self,
        reason: ActiveWorkReason,
        *,
        active_discovery: list[Any],
        scan_panel: Any | None,
        scan_thread_running: bool,
    ) -> None:
        panel = self._hooks.initialized_panel
        shg, edfa, pm, plot = panel("shg"), panel("edfa"), panel("pm5020"), panel("plot")
        trace = self._hooks.get_power_monitor_trace_widget()
        handlers: dict[ActiveWorkReason, Callable[[], None]] = {
            ActiveWorkReason.SHG: lambda: shg.request_shutdown() if shg is not None else None,
            ActiveWorkReason.EDFA: lambda: edfa.request_shutdown() if edfa is not None else None,
            ActiveWorkReason.PM5020: lambda: pm.request_shutdown() if pm is not None else None,
            ActiveWorkReason.CAMERA_DISCOVERY: lambda: self._stop_camera_discovery_for_close(active_discovery),
            ActiveWorkReason.SCAN: lambda: self._stop_scan_for_close(scan_panel, scan_thread_running),
            ActiveWorkReason.SCAN_IMPORT: self._hooks.update_scan_import_actions,
            ActiveWorkReason.SCAN_EXPORT: lambda: plot.request_scan_export_close() if plot is not None else None,
            ActiveWorkReason.POWER_MONITOR_EXPORT: lambda: (
                trace.request_power_monitor_export_close() if trace is not None else None
            ),
            ActiveWorkReason.CAMERA_LIFECYCLE: self._stop_camera_lifecycle_for_close,
            ActiveWorkReason.CT400_CONNECTION: lambda: logger.info(
                "Deferring application close until the CT400 Connect/Disconnect operation finishes."
            ),
            ActiveWorkReason.CT400_MONITORING: lambda: self._hooks.get_histogram_control().stop_monitoring(),
            ActiveWorkReason.CT400_ALIGNMENT: self._stop_alignment_for_close,
            ActiveWorkReason.INIT_TASKS: self._cancel_active_init_tasks,
            ActiveWorkReason.PIEZO_OPERATIONS: lambda: logger.info(
                "Deferring application close while piezo operation(s) remain active: %s",
                ", ".join(sorted(self._hooks.get_piezo_operations_in_flight())),
            ),
        }
        handler = handlers.get(reason)
        if handler is not None:
            handler()

    def _stop_camera_lifecycle_for_close(self) -> None:
        self._hooks.cancel_active_camera_recoveries()
        logger.info("Deferring application close until camera recovery/auto operations finish.")

    def _stop_alignment_for_close(self) -> None:
        logger.info("Deferring application close until alignment laser cleanup completes.")
        self._hooks.ensure_alignment_tab().request_stop()

    def defer_close_for_active_work(self, event: QtGui.QCloseEvent) -> bool:
        """Defer native cleanup until higher-priority instrument owners drain."""
        active_discovery = self._hooks.get_active_camera_discovery_dialogs()
        snapshot, scan_panel, scan_thread_running = self._build_active_work_snapshot(active_discovery)
        decision = self._services.shutdown_coordinator.evaluate_active_work(snapshot)
        reason = decision.reason
        edfa = self._hooks.initialized_panel("edfa")
        if reason not in {ActiveWorkReason.SHG, ActiveWorkReason.EDFA} and edfa is not None:
            edfa.request_shutdown()
        pm = self._hooks.initialized_panel("pm5020")
        if reason not in {ActiveWorkReason.SHG, ActiveWorkReason.EDFA, ActiveWorkReason.PM5020} and pm is not None:
            pm.request_shutdown()
        if not decision.should_defer or reason is None:
            return False
        event.ignore()
        self._window.statusBar().showMessage(decision.status_message, 0)
        self._request_deferred_work_stop(
            reason, active_discovery=active_discovery, scan_panel=scan_panel, scan_thread_running=scan_thread_running
        )
        return True

    # ------------------------------------------------------------------
    # Post-active-work stage loop & isolated per-domain cleanup (D18)
    # ------------------------------------------------------------------

    def _collect_stage_snapshot(self, plot: Any | None) -> ShutdownStageSnapshot:
        align = self._hooks.initialized_panel("alignment")
        matlab_mgr = self._hooks.get_matlab_engine_manager()
        return ShutdownStageSnapshot(
            power_monitor_shutdown_finished=bool(self._hooks.get_histogram_control().shutdown_finished),
            alignment_shutdown_finished=bool(getattr(align, "shutdown_finished", True)) if align is not None else True,
            camera_cleanup_complete=self._services.shutdown_coordinator.camera_cleanup_complete,
            matlab_shutdown_finished=bool(plot.shutdown_finished if plot is not None else matlab_mgr.shutdown_finished),
            matlab_shutdown_failed=matlab_mgr.state is MatlabEngineState.SHUTDOWN_FAILED,
        )

    def _connect_retirement_signal(self, signal: Any) -> None:
        signal.connect(self.notify_retirement_progress)
        self._retirement_connected_signals.append(signal)

    def _initiate_panel_retirement(self, plot: Any | None) -> None:
        if not self._services.shutdown_coordinator.mark_panel_retirement_requested():
            return
        self._hooks.save_ui_preferences()
        self._connect_retirement_signal(self._hooks.get_histogram_control().shutdown_complete)
        align = self._hooks.initialized_panel("alignment")
        if align is not None and not self.alignment_shutdown_signal_connected:
            align_signal = getattr(align, "shutdown_complete", None)
            if align_signal is not None:
                self._connect_retirement_signal(align_signal)
                self.alignment_shutdown_signal_connected = True
        self._connect_retirement_signal(
            plot.shutdown_complete if plot is not None else self._hooks.get_matlab_engine_manager().shutdown_complete
        )
        self._hooks.cleanup_shutdown_panel_workers()

    def _run_hardware_cleanup_domains(self) -> None:
        """Execute each hardware cleanup domain in an isolated error boundary (S-MAJOR-8 / D18)."""
        domains: tuple[tuple[str, Callable[[], None]], ...] = (
            ("piezo", self._hooks.disconnect_piezos_for_shutdown),
            ("ct400", self._hooks.release_ct400_for_shutdown),
            ("vimba_system", self._hooks.cleanup_vimbasystem),
        )
        for stage, action in domains:
            try:
                action()
            except Exception as exc:
                logger.exception("Unhandled hardware cleanup failure in stage '%s'", stage)
                self._services.shutdown_coordinator.record_hardware_cleanup_error(stage, str(exc))
        self._services.shutdown_coordinator.mark_hardware_cleanup_complete()

    def _handle_campaign_before_deferral(self, event: QtGui.QCloseEvent) -> bool:
        campaign = self._hooks.get_ct400_campaign_dialog()
        if campaign is None:
            return False
        if campaign.active:
            decision = self._services.shutdown_coordinator.evaluate_active_work(
                ActiveWorkSnapshot(campaign_active=True)
            )
            event.ignore()
            self._window.statusBar().showMessage(decision.status_message, 0)
            campaign.request_shutdown()
            return True
        campaign.request_shutdown()
        return False

    def handle_close_event(self, event: QtGui.QCloseEvent) -> None:
        coordinator = self._services.shutdown_coordinator
        self._hooks.stop_lazy_init_timer()
        if not coordinator.request_shutdown():
            event.accept()
            return
        self.broadcast_shutdown_guards()
        plot = self._hooks.initialized_panel("plot")
        if plot is not None:
            plot.prepare_shutdown()
        else:
            self._hooks.get_matlab_engine_manager().shutdown()
        if self._handle_campaign_before_deferral(event):
            return
        close_started_at = time.perf_counter()
        logger.info("Application close requested. Initiating shutdown sequence...")
        if self._hooks.defer_close_for_active_work(event):
            return
        self._window.statusBar().showMessage("Shutting down...", 0)
        self._run_post_active_work_loop(event, plot, close_started_at)

    def _run_post_active_work_loop(self, event: QtGui.QCloseEvent, plot: Any | None, close_started_at: float) -> None:
        coordinator = self._services.shutdown_coordinator
        wait_actions = {
            ShutdownStageAction.WAIT_POWER_MONITOR,
            ShutdownStageAction.WAIT_ALIGNMENT,
            ShutdownStageAction.WAIT_CAMERA_CLEANUP,
            ShutdownStageAction.WAIT_MATLAB,
        }
        while True:
            decision = coordinator.evaluate_post_active_work(self._collect_stage_snapshot(plot))
            action = decision.action
            if action is ShutdownStageAction.ACCEPT_ALREADY_COMPLETE:
                event.accept()
                return
            if action is ShutdownStageAction.INITIATE_PANEL_RETIREMENT:
                self._initiate_panel_retirement(plot)
                continue
            if action in wait_actions:
                event.ignore()
                self._window.statusBar().showMessage(decision.status_message, 0)
                return
            if action is ShutdownStageAction.RUN_CAMERA_CLEANUP:
                self._hooks.cleanup_cameras()
                if not coordinator.camera_cleanup_complete:
                    event.ignore()
                    self._window.statusBar().showMessage(decision.status_message, 0)
                    return
                continue
            if action is ShutdownStageAction.RUN_HARDWARE_CLEANUP:
                self._run_hardware_cleanup_domains()
                continue
            if action is ShutdownStageAction.COMPLETE_SHUTDOWN:
                logger.info("Shutdown complete.")
                self._hooks.finish_shutdown_ui()
                coordinator.mark_shutdown_complete()
                event.accept()
                self._hooks.emit_shutdown_complete()
                logger.info(
                    "MainWindow.closeEvent cleanup returned after %.2f s.", time.perf_counter() - close_started_at
                )
                return

    def cleanup_shutdown_panel_workers(self) -> None:
        align = self._hooks.initialized_panel("alignment")
        if align is not None:
            align.cleanup()
        hist = self._hooks.get_histogram_control()
        if hist is not None:
            hist.cleanup_worker_thread()
        plot = self._hooks.initialized_panel("plot")
        if plot is not None:
            plot.cleanup()

    def finish_shutdown_ui(self) -> None:
        """Finalize UI timers and explicitly disconnect controller/retirement signals (S-VETO-5)."""
        self._services.shutdown_coordinator.clear_pending_flags()
        self._hooks.stop_lazy_init_timer()
        self._tracked_init_thread_tasks.clear()
        for signal in self._retirement_connected_signals:
            try:
                signal.disconnect(self.notify_retirement_progress)
            except (AttributeError, RuntimeError, TypeError):
                pass
        self._retirement_connected_signals.clear()
        self.alignment_shutdown_signal_connected = False
        self._hooks.finish_controllers_ui()
        self._hooks.disconnect_window_signals()

    def reset_for_test_reuse(self) -> None:
        self._tracked_init_thread_tasks.clear()
        self._retirement_connected_signals.clear()
        self.alignment_shutdown_signal_connected = False

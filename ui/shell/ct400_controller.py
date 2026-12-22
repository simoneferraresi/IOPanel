"""CT400 lifecycle, atomic lease-first state machine, and live-laser shutdown safety controller (Layer 4)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QObject, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QLabel, QMainWindow, QMessageBox

from hardware.ct400_types import LaserInput
from hardware.interfaces import AbstractCT400, CT400SafetyIssue, is_non_simulated_ct400, is_simulated_ct400
from logic import ct400_controller_presenter as _pres
from logic import ct400_state_machine as _sm
from logic.ct400_workers import CT400ConnectionWorker
from logic.device_lease_registry import DeviceLeaseRegistry, DeviceResource, ResourceSnapshot
from logic.global_status import StatusText, format_ct400_status
from logic.shutdown_coordinator import PendingCloseFlag
from logic.task_runner import TaskRunner
from ui.assets import ui_icon
from ui.constants import PROP_STATUS
from ui.primitives.modals import show_shutdown_safety_alert
from ui.shell.app_services import AppServices

logger = logging.getLogger("LabApp.shell.ct400_controller")

__all__ = ["CT400Controller", "CT400Hooks", "CT400Widgets"]

_SAFE_STATE_SYNC_FIELDS: frozenset[str] = frozenset({"device", "connection_configured", "cleanup_laser_input"})
_CT400_STATUS_ICONS: dict[str, str] = {
    "connect": "connect.svg",
    "disconnect": "disconnect.svg",
    "spinner": "spinner.svg",
    "check": "check.svg",
    "laser": "laser.svg",
}


@dataclass(frozen=True, slots=True)
class CT400Widgets:
    """Core CT400 menu actions, status label, and Tab-0 monitor panel bound to ``CT400Controller``."""

    connect_action: QAction
    retry_action: QAction
    status_label: QLabel
    histogram_control: Any


@dataclass(frozen=True, slots=True)
class CT400Hooks:
    """Host queries/callbacks keeping ``CT400Controller`` decoupled from ``ui.main_window``."""

    initialized_panel: Callable[[str], Any | None]
    ensure_control_panel: Callable[[], Any]
    is_alignment_hardware_transition_blocked: Callable[[], bool]
    is_alignment_operation_authorized: Callable[[], bool]
    sync_alignment_hardware: Callable[[], None]
    refresh_alignment_control_availability: Callable[[], None]
    increment_scan_import_generation: Callable[[], None]
    update_scan_import_actions: Callable[[], None]
    refresh_global_status: Callable[[], None]
    track_init_task: Callable[[TaskRunner], None]
    notify_ct400_operation_finished: Callable[[bool], None]


def _render_status_label(label: QLabel, status: StatusText) -> None:
    if (
        label.text() == status.text
        and label.toolTip() == status.tooltip
        and label.property(PROP_STATUS) == status.state
    ):
        return
    label.setText(status.text)
    label.setToolTip(status.tooltip)
    label.setAccessibleName(status.text)
    label.setProperty(PROP_STATUS, status.state)
    label.style().unpolish(label)
    label.style().polish(label)


def _apply_decision_action_state(action: QAction | None, decision: _sm.ConnectActionDecision) -> None:
    if action is not None:
        if decision.action_checked is not None:
            action.setChecked(decision.action_checked)
        if decision.action_enabled is not None:
            action.setEnabled(decision.action_enabled)


class CT400Controller(QObject):
    """Manage CT400 atomic lease-first connection FSM, safe-state mirror, and shutdown safety alerts."""

    attempt_status = Signal(int, str, str)

    def __init__(self, window: QMainWindow, services: AppServices, widgets: CT400Widgets, hooks: CT400Hooks) -> None:
        super().__init__(window)
        self._window, self._services, self._widgets, self._hooks = window, services, widgets, hooks
        self.fsm = _sm.CT400StateMachine(
            services.device_lease_registry, default_speed_nm_s=int(services.config.scan_defaults.speed_nm_s)
        )
        self._connected_state = False
        self.error_reset_timer = QTimer(self)
        self.error_reset_timer.setSingleShot(True)
        self.error_reset_timer.timeout.connect(self.reset_error_visuals)

        from ui.ct400_init_coordinator import CT400InitCoordinator, CT400InitHooks

        init_hooks = CT400InitHooks(
            lambda: self._services.config,
            lambda: self.fsm,
            lambda: self._services.shutdown_coordinator,
            lambda: self._widgets.retry_action,
            lambda: (
                self._hooks.initialized_panel("scan"),
                self._widgets.histogram_control,
                self._hooks.initialized_panel("alignment"),
            ),
            lambda: (self._hooks.initialized_panel("scan"), self._widgets.histogram_control),
            self._hooks.ensure_control_panel,
            self.is_configured_simulation,
            self.has_unresolved_laser_state,
            self.ct400_lease_snapshot,
            self._hooks.is_alignment_hardware_transition_blocked,
            self.sync_safe_state,
            lambda: self._set_connected_inputs(None),
            self.update_visuals,
            self._hooks.refresh_global_status,
            self._hooks.sync_alignment_hardware,
            self._hooks.track_init_task,
        )
        self.init_coordinator = CT400InitCoordinator(window, self, init_hooks)
        self.init_tracker = self.init_coordinator.tracker
        self.init_coordinator.attempt_status.connect(self.attempt_status)

    def sync_safe_state(self) -> None:
        """Mirror authoritative CT400 fields into plain non-QObject ``CT400SafeStateHandle`` (S-VETO-5)."""
        self._services.ct400_safe_state.sync_state(
            device=self.fsm.device,
            cleanup_laser_input=self.fsm.cleanup_laser_input,
            connection_configured=self.fsm.connection_configured,
            is_connected_state=self._connected_state,
            scan_defaults=self._services.config.scan_defaults,
        )

    def rebind_lease_registry(self, registry: DeviceLeaseRegistry) -> None:
        self.fsm.rebind_lease_registry(registry, default_speed_nm_s=int(self._services.config.scan_defaults.speed_nm_s))

    @property
    def is_connected_state(self) -> bool:
        return self._connected_state

    @is_connected_state.setter
    def is_connected_state(self, value: bool) -> None:
        self._connected_state = bool(value)
        self.sync_safe_state()

    def get_fsm_field(self, name: str) -> Any:
        return getattr(self.fsm, name)

    def set_fsm_field(self, name: str, value: Any) -> None:
        if name == "device":
            self.fsm.set_device(value)
        elif name == "visual_state":
            self.fsm.set_visual_state(value)
        elif name == "next_connect_speed_override_nm_s":
            self.fsm.set_next_connect_speed_override(value)
        else:
            self.fsm.set_compat_field(name, value)
        if name in _SAFE_STATE_SYNC_FIELDS:
            self.sync_safe_state()

    def is_configured_simulation(self) -> bool:
        return self._services.config.instruments.ct400_backend == "simulation"

    def has_unresolved_laser_state(self) -> bool:
        return bool(self.fsm.has_unresolved_laser_state or self._connected_state)

    def ct400_lease_snapshot(self) -> ResourceSnapshot | None:
        return next(
            (item for item in self._services.device_lease_registry.snapshot() if item.resource is DeviceResource.CT400),
            None,
        )

    def is_lease_available_for_new_operation(self) -> bool:
        snap = self.ct400_lease_snapshot()
        return (
            snap is not None
            and snap.owner is None
            and self.fsm.is_lease_available_for_new_operation(
                shutdown_requested=self._services.shutdown_coordinator.shutdown_requested
            )
        )

    def effective_next_connect_speed_nm_s(self) -> int:
        self.fsm.set_default_speed_nm_s(int(self._services.config.scan_defaults.speed_nm_s))
        return self.fsm.effective_next_connect_speed_nm_s

    def set_next_connect_speed_override(self, speed_nm_s: int | None) -> None:
        self.fsm.set_next_connect_speed_override(speed_nm_s)

    def connection_snapshot(self) -> _sm.CT400ConnectionSnapshot:
        self.fsm.set_default_speed_nm_s(int(self._services.config.scan_defaults.speed_nm_s))
        return self.fsm.snapshot()

    def status_bar_inputs(self) -> tuple[_sm.CT400Status, bool, _sm.CT400OperationState]:
        return (
            self.fsm.visual_state,
            self.is_configured_simulation() and is_simulated_ct400(self.fsm.device),
            self.fsm.operation_state,
        )

    def alignment_auth_state(self) -> tuple[bool, bool, bool, LaserInput | None, LaserInput | None]:
        return (
            self.fsm.scan_state_uncertain,
            self.fsm.recovery_disconnect_completed,
            self.fsm.connection_configured,
            self.fsm.connected_laser_input,
            self.fsm.cleanup_laser_input,
        )

    def current_display_operation(self) -> str:
        shg = self._hooks.initialized_panel("shg")
        return "SYNCHRONIZED" if shg is not None and shg.has_lease_request else self.fsm.operation_state.name

    def _set_connected_inputs(
        self, laser_input: LaserInput | None, *, configured_speed_nm_s: int | None = None
    ) -> None:
        panel = self._hooks.initialized_panel("scan")
        if panel is not None:
            panel.set_connected_laser_input(laser_input, configured_speed_nm_s=configured_speed_nm_s)
        self._widgets.histogram_control.set_connected_laser_input(laser_input)

    def _propagate_operation_state_name(self, state_name: str) -> None:
        for panel in (
            self._hooks.initialized_panel("scan"),
            self._widgets.histogram_control,
            self._hooks.initialized_panel("alignment"),
        ):
            if panel is not None:
                panel.set_ct400_operation_state(state_name)

    def begin_synchronized_ui(self) -> None:
        self._propagate_operation_state_name("SYNCHRONIZED")
        self._widgets.connect_action.setEnabled(False)

    def restore_synchronized_ui(self) -> None:
        self._propagate_operation_state_name(self.fsm.operation_state.name)
        self.init_coordinator.update_retry_action()

    def synchronize_new_scan_panel(self) -> None:
        panel = self._hooks.initialized_panel("scan")
        if panel is None:
            return
        device = self.fsm.device
        simulated = self.is_configured_simulation() and is_simulated_ct400(device)
        if device is not None:
            panel.set_instrument(device, simulated=simulated)
        panel.set_connected_laser_input(
            self.fsm.connected_laser_input, configured_speed_nm_s=self.fsm.connected_speed_nm_s
        )
        if simulated:
            panel.on_instrument_connected(True)
        panel.set_ct400_operation_state(self.current_display_operation())

    def update_visuals(self, state: _sm.CT400Status, message: str | None = None) -> None:
        spec = _pres.resolve_ct400_visual_spec(state)
        self.fsm.set_visual_state(state)
        action = self._widgets.connect_action
        action.setText(spec.action_text)
        action.setIcon(ui_icon(_CT400_STATUS_ICONS[spec.icon_key]))
        enabled = self.fsm.is_connect_action_enabled(
            shutdown_requested=self._services.shutdown_coordinator.shutdown_requested
        )
        action.setEnabled(spec.base_enabled and enabled)
        action.setChecked(spec.action_checked)
        _render_status_label(
            self._widgets.status_label,
            format_ct400_status(
                state,
                simulated=self.is_configured_simulation() and is_simulated_ct400(self.fsm.device),
                operation=self.fsm.operation_state,
            ),
        )
        if message:
            self._window.statusBar().showMessage(message, spec.status_timeout_ms)
        self._hooks.refresh_alignment_control_availability()
        if state is _sm.CT400Status.ERROR:
            self.error_reset_timer.start(3000)
        elif self.error_reset_timer.isActive():
            self.error_reset_timer.stop()
        self.is_connected_state = state is _sm.CT400Status.CONNECTED
        self._hooks.refresh_global_status()
        self.init_coordinator.update_retry_action()

    @Slot()
    def reset_error_visuals(self) -> None:
        state, msg = _pres.resolve_error_reset_visual(
            scan_state_uncertain=self.fsm.scan_state_uncertain,
            has_unresolved_laser_state=self.has_unresolved_laser_state(),
        )
        self.update_visuals(state, msg)

    def set_operation_state(self, state: _sm.CT400OperationState) -> None:
        """Atomically transition CT400 lease ownership via ``CT400StateMachine`` (S-MAJOR-8)."""
        if state is self.fsm.operation_state:
            return
        self.fsm.set_operation_state(state)
        self._propagate_operation_state_name(state.name)
        self._widgets.connect_action.setEnabled(
            self.fsm.is_connect_action_enabled(
                shutdown_requested=self._services.shutdown_coordinator.shutdown_requested
            )
        )
        self._hooks.update_scan_import_actions()
        self._hooks.refresh_global_status()
        self.init_coordinator.update_retry_action()

    def _handle_safe_state_confirmation_prompt(self, action: QAction | None) -> None:
        answer = QMessageBox.question(
            self._window,
            _pres.SAFE_STATE_CONFIRM_TITLE,
            _pres.SAFE_STATE_CONFIRM_BODY,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            if action is not None:
                action.setChecked(False)
            self.update_visuals(_sm.CT400Status.RECOVERY_CONFIRMATION_REQUIRED, _pres.SAFE_STATE_REJECTED_MESSAGE)
            return
        if self._services.shutdown_coordinator.is_shutting_down:
            if action is not None:
                action.setChecked(False)
                action.setEnabled(False)
            return
        logger.warning("Operator confirmed the approved safe-state procedure after CT400 recovery.")
        self.fsm.confirm_safe_state_recovery(operator_confirmed=True)
        self.sync_safe_state()
        for panel in (self._widgets.histogram_control, self._hooks.initialized_panel("alignment")):
            if panel is not None:
                panel.clear_safety_quarantine()
        self._set_connected_inputs(None)
        self.update_visuals(_sm.CT400Status.DISCONNECTED, _pres.SAFE_STATE_CONFIRMED_MESSAGE)
        self.init_coordinator.apply_pending_device_replacement()

    def _dispatch_connection_worker(self, *, connect: bool, decision: _sm.ConnectActionDecision) -> None:
        device = self.fsm.device
        assert device is not None
        token = (
            self.fsm.begin_connect(speed_nm_s=decision.connect_speed_nm_s) if connect else self.fsm.begin_disconnect()
        )
        self._propagate_operation_state_name(self.fsm.operation_state.name)
        self._hooks.update_scan_import_actions()
        worker = CT400ConnectionWorker(
            device,
            self._services.config,
            connect=connect,
            laser_input=decision.laser_input,
            operation_token=token,
            connect_speed_nm_s=decision.connect_speed_nm_s if connect else None,
        )
        sigs = worker.signals
        sigs.setParent(self._window)
        sigs.connection_succeeded.connect(self.handle_connection_success)
        sigs.connection_failed.connect(self.handle_connection_failure)
        sigs.disconnection_succeeded.connect(self.handle_disconnection_success)
        sigs.disconnection_failed.connect(self.handle_disconnection_failure)
        sigs.finished.connect(self.handle_connection_operation_finished)
        sigs.finished.connect(sigs.deleteLater)
        status = _sm.CT400Status.CONNECTING if connect else _sm.CT400Status.DISCONNECTING
        self.update_visuals(status, "CT400: Attempting to connect..." if connect else "CT400: Disconnecting...")
        QThreadPool.globalInstance().start(worker)

    def _is_connect_lease_blocked(self, checked: bool, decision: _sm.ConnectActionDecision) -> bool:
        if decision.kind is _sm.ConnectActionKind.LEASE_OCCUPIED:
            return True
        if decision.kind not in (_sm.ConnectActionKind.CONNECT, _sm.ConnectActionKind.DISCONNECT):
            return False
        recovery_disconnect = not checked and self.fsm.scan_state_uncertain and self.fsm.operation_lease is not None
        return not recovery_disconnect and not self.is_lease_available_for_new_operation()

    def handle_connect_action_triggered(self, checked: bool, *, sender_action: QAction | None = None) -> None:
        if self._services.shutdown_coordinator.shutdown_requested:
            return
        if sender_action is not None:
            sender_action.setEnabled(False)
        self.fsm.set_default_speed_nm_s(int(self._services.config.scan_defaults.speed_nm_s))
        requested = LaserInput(self._services.config.scan_defaults.input_port) if checked else None
        decision = self.fsm.resolve_connect_action(checked, requested_input=requested)
        if decision.kind is _sm.ConnectActionKind.IGNORE:
            return
        if self._is_connect_lease_blocked(checked, decision):
            logger.warning("Rejecting CT400 connection request while device lease is occupied.")
            if sender_action is not None:
                sender_action.setChecked(self._connected_state)
            return
        if decision.kind is _sm.ConnectActionKind.PROMPT_SAFE_STATE_CONFIRMATION:
            self._handle_safe_state_confirmation_prompt(sender_action)
            return
        if decision.kind in (_sm.ConnectActionKind.CONNECT, _sm.ConnectActionKind.DISCONNECT):
            self._dispatch_connection_worker(connect=decision.kind is _sm.ConnectActionKind.CONNECT, decision=decision)
            return
        _apply_decision_action_state(sender_action, decision)
        if decision.status is not None:
            self.update_visuals(decision.status, decision.message)

    def _finish_operation(self, *expected: _sm.CT400OperationState, safety_panel: Any | None = None) -> None:
        if (
            not self.fsm.scan_state_uncertain
            and safety_panel is not None
            and callable(getattr(safety_panel, "safety_issue", None))
            and (issue := safety_panel.safety_issue()) is not None
        ):
            self.handle_scan_safety_uncertain(issue)
        if self.fsm.operation_state in expected:
            self.set_operation_state(_sm.CT400OperationState.IDLE)
        self.init_coordinator.apply_pending_device_replacement()
        self._hooks.notify_ct400_operation_finished(self.fsm.operation_state is not _sm.CT400OperationState.IDLE)

    @Slot()
    def handle_scan_started(self) -> None:
        if self.fsm.operation_state is _sm.CT400OperationState.IDLE:
            self._hooks.increment_scan_import_generation()
            self.set_operation_state(_sm.CT400OperationState.SCANNING)

    @Slot()
    def handle_scan_finished(self) -> None:
        self._services.shutdown_coordinator.set_pending(PendingCloseFlag.SCAN, False)
        self._services.shutdown_coordinator.close_resume_connected = False
        self._finish_operation(_sm.CT400OperationState.SCANNING)

    @Slot()
    def handle_monitor_started(self) -> None:
        if self.fsm.operation_state is _sm.CT400OperationState.IDLE:
            self.set_operation_state(_sm.CT400OperationState.MONITORING)

    @Slot()
    def handle_monitor_finished(self) -> None:
        self._finish_operation(_sm.CT400OperationState.MONITORING, safety_panel=self._widgets.histogram_control)

    @Slot()
    def handle_alignment_started(self) -> None:
        if self.fsm.operation_state is _sm.CT400OperationState.IDLE and self._hooks.is_alignment_operation_authorized():
            self.set_operation_state(_sm.CT400OperationState.ALIGNMENT)
            return
        logger.error("Rejected unauthorized alignment start while CT400 is %s.", self.fsm.operation_state.name)

    @Slot()
    def handle_alignment_finished(self) -> None:
        self._finish_operation(
            _sm.CT400OperationState.ALIGNMENT, safety_panel=self._hooks.initialized_panel("alignment")
        )

    def _is_current_callback(self, token: int | None, device: AbstractCT400 | None) -> bool:
        return (token is None or token == self.fsm.operation_token) and (device is None or device is self.fsm.device)

    @Slot(int, object)
    def handle_connection_operation_finished(
        self, token: int | None = None, device: AbstractCT400 | None = None
    ) -> None:
        if self._is_current_callback(token, device):
            self._finish_operation(_sm.CT400OperationState.CONNECTING, _sm.CT400OperationState.DISCONNECTING)

    @Slot(str, object, int, object)
    def handle_connection_success(
        self,
        message: str,
        laser_input: LaserInput | None = None,
        token: int | None = None,
        device: AbstractCT400 | None = None,
    ) -> None:
        if not self._is_current_callback(token, device) or self.fsm.scan_state_uncertain:
            return
        resolved = (
            laser_input if laser_input is not None else LaserInput(self._services.config.scan_defaults.input_port)
        )
        speed_info = self.fsm.pending_connect_speed
        matched_speed = speed_info[1] if (speed_info is not None and token == speed_info[0]) else None
        self.fsm.complete_connect(resolved, token=token, release_operation=False)
        self.fsm.set_compat_field("connected_speed_nm_s", matched_speed)
        self.sync_safe_state()
        self.update_visuals(_sm.CT400Status.CONNECTED, message)
        self._set_connected_inputs(resolved, configured_speed_nm_s=matched_speed)

    @Slot(str, int, object)
    def handle_connection_failure(
        self, error_message: str, token: int | None = None, device: AbstractCT400 | None = None
    ) -> None:
        if not self._is_current_callback(token, device):
            return
        self.fsm.fail_connect(token=token, release_operation=False)
        self.sync_safe_state()
        self.update_visuals(_sm.CT400Status.ERROR, error_message)
        self._set_connected_inputs(None)

    @Slot(str, int, object)
    def handle_disconnection_failure(
        self, error_message: str, token: int | None = None, device: AbstractCT400 | None = None
    ) -> None:
        if not self._is_current_callback(token, device):
            return
        self.fsm.complete_disconnect(success=False, token=token, release_operation=False)
        self.sync_safe_state()
        self._set_connected_inputs(None)
        self.update_visuals(
            self.fsm.visual_state, _pres.format_disconnect_failure_message(self.fsm.cleanup_laser_input, error_message)
        )

    @Slot(str, int, object)
    def handle_disconnection_success(
        self, message: str, token: int | None = None, device: AbstractCT400 | None = None
    ) -> None:
        if not self._is_current_callback(token, device):
            return
        was_uncertain = self.fsm.scan_state_uncertain
        self.fsm.complete_disconnect(success=True, token=token, release_operation=False)
        self.sync_safe_state()
        self._set_connected_inputs(None)
        if was_uncertain:
            self.update_visuals(
                _sm.CT400Status.RECOVERY_CONFIRMATION_REQUIRED, _pres.RECOVERY_DISCONNECT_RETURNED_MESSAGE
            )
            return
        self.update_visuals(_sm.CT400Status.DISCONNECTED, message)
        self.init_coordinator.apply_pending_device_replacement()

    @Slot(object)
    def handle_scan_safety_uncertain(self, issue: CT400SafetyIssue) -> None:
        if not is_non_simulated_ct400(issue.device) or issue.device is not self.fsm.device:
            logger.warning("Ignoring stale or simulated CT400 safety outcome.")
            return
        pres = _pres.format_safety_uncertain_presentation(
            source=getattr(issue, "source", "scan"),
            reason=issue.reason,
            captured_input=self.fsm.cleanup_laser_input,
            issue_laser_input=issue.laser_input,
        )
        self.fsm.mark_scan_state_uncertain(pres.uncertain_reason, issue_laser_input=issue.laser_input)
        self.sync_safe_state()
        self._set_connected_inputs(None)
        logger.critical("CT400 physical %s state uncertain: %s", pres.source_display, issue.reason)
        self.update_visuals(_sm.CT400Status.SCAN_STATE_UNCERTAIN, pres.status_message)

    def _emit_shutdown_outcome(self, outcome: _pres.CT400ShutdownOutcome) -> bool:
        if outcome.cleanup_error is not None:
            self._services.shutdown_coordinator.record_hardware_cleanup_error(*outcome.cleanup_error)
        if outcome.alert is not None:
            show_shutdown_safety_alert(
                self._window, "warning", outcome.alert.title, outcome.alert.body, context=outcome.alert.context
            )
        return outcome.ok

    def disable_configured_input_for_shutdown(self) -> bool:
        """Disable configured CT400 laser input before close; alerts bypass modal suppression (S-VETO-5)."""
        return self._emit_shutdown_outcome(
            _pres.execute_ct400_shutdown_disable(
                self.fsm.device,
                laser_input=self.fsm.cleanup_laser_input,
                scan_defaults=self._services.config.scan_defaults,
                has_unresolved_laser_state=self.has_unresolved_laser_state(),
            )
        )

    def release_for_shutdown(self) -> None:
        """Disable configured physical input then close CT400 handle in isolated error boundaries (D18)."""
        device = self.fsm.device
        if device is None:
            return
        if is_non_simulated_ct400(device) and (self._connected_state or self.fsm.connection_configured):
            self.disable_configured_input_for_shutdown()
        self._emit_shutdown_outcome(
            _pres.execute_ct400_shutdown_close(device, is_connected_state=self._connected_state)
        )

    def finish_shutdown_ui(self) -> None:
        self.error_reset_timer.stop()
        self.init_coordinator.finish_shutdown_ui()

    def reset_for_test_reuse(self) -> None:
        self.error_reset_timer.stop()
        self.fsm.reset(
            lease_registry=self._services.device_lease_registry,
            default_speed_nm_s=int(self._services.config.scan_defaults.speed_nm_s),
        )
        self.init_coordinator.reset_for_test_reuse()
        self._connected_state = False
        self.sync_safe_state()
        self.update_visuals(_sm.CT400Status.UNKNOWN, "Initializing...")
        self.error_reset_timer.stop()

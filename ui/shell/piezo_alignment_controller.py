"""Piezo discovery/connection and Auto-Alignment hardware coordination controller (Layer 4)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QObject, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMainWindow, QMessageBox

from hardware.ct400_types import LaserInput
from hardware.interfaces import AbstractCT400, AbstractPiezo, is_non_simulated_ct400, is_simulated_ct400
from logic.config_model import AppConfig
from logic.ct400_state_machine import CT400OperationState
from logic.shutdown_coordinator import PendingCloseFlag
from logic.task_runner import TaskRunner
from ui.assets import ui_icon
from ui.shell.app_services import AppServices

logger = logging.getLogger("LabApp.shell.piezo_alignment_controller")

__all__ = [
    "PiezoAlignmentController",
    "PiezoAlignmentHooks",
    "PiezoWidgets",
    "has_configured_piezo_bindings",
]


def has_configured_piezo_bindings(config: AppConfig) -> bool:
    """Return True when at least one piezo serial or USB binding is configured."""
    instruments = config.instruments
    return any(
        binding.strip()
        for binding in (
            instruments.piezo_left_serial,
            instruments.piezo_right_serial,
            instruments.piezo_left_usb_serial,
            instruments.piezo_right_usb_serial,
        )
    )


@dataclass(frozen=True, slots=True)
class PiezoWidgets:
    """Instruments-menu piezo connection actions managed by ``PiezoAlignmentController``."""

    connect_left_action: QAction
    connect_right_action: QAction


@dataclass(frozen=True, slots=True)
class PiezoAlignmentHooks:
    """Host queries/callbacks keeping ``PiezoAlignmentController`` decoupled from ``ui.main_window``."""

    get_alignment_tab_if_created: Callable[[], Any | None]
    ensure_alignment_tab: Callable[[], Any]
    get_ct400_device: Callable[[], AbstractCT400 | None]
    get_ct400_operation_state: Callable[[], CT400OperationState]
    is_ct400_configured_simulation: Callable[[], bool]
    is_ct400_campaign_active: Callable[[], bool]
    is_ct400_lease_available: Callable[[], bool]
    get_ct400_alignment_auth_state: Callable[[], tuple[bool, bool, bool, LaserInput | None, LaserInput | None]]
    track_init_task: Callable[[TaskRunner], None]


def _resolve_piezo_action_presentation(
    side: str,
    piezo: AbstractPiezo | None,
    *,
    in_flight: bool,
    discovery_pending: bool,
) -> tuple[str, str, bool, bool, str]:
    """Return ``(text, icon_name, enabled, checked, status_tip)`` for one piezo action."""
    title = side.capitalize()
    connected = piezo is not None and piezo.is_connected()
    if in_flight:
        text = f"{'Disconnecting' if connected else 'Connecting'} {title}..."
        icon, enabled = "spinner.svg", False
    elif discovery_pending:
        text, icon, enabled = f"Finding {title} Piezo...", "spinner.svg", False
    elif piezo is None:
        text, icon, enabled = f"{title} Piezo (Not Found)", "connect.svg", False
    else:
        text = f"{'Disconnect' if connected else 'Connect'} {title} Piezo"
        icon, enabled = ("disconnect.svg" if connected else "connect.svg"), True
    if connected:
        tip = "Connected to the configured controller."
    elif piezo is not None:
        tip = "Configured serial port detected; identity is verified only by an explicit Connect."
    else:
        tip = "Configured serial port not detected; use Refresh Instruments after connecting hardware."
    return (text, icon, enabled, connected, tip)


class PiezoAlignmentController(QObject):
    """Coordinate passive piezo discovery, connect/disconnect workers, and alignment binding."""

    piezo_connection_succeeded = Signal(str)
    piezo_connection_failed = Signal(str, str)
    _piezo_init_task_finished = Signal(object)

    def __init__(
        self,
        window: QMainWindow,
        services: AppServices,
        widgets: PiezoWidgets,
        hooks: PiezoAlignmentHooks,
    ) -> None:
        super().__init__(window)
        self._window = window
        self._services = services
        self._widgets = widgets
        self._hooks = hooks

        self.piezo_left: AbstractPiezo | None = None
        self.piezo_right: AbstractPiezo | None = None
        self.piezo_task: TaskRunner | None = None
        self.piezo_discovery_pending = False
        self.piezo_operations_in_flight: set[str] = set()
        self._piezo_init_thread_tasks: dict[int, TaskRunner] = {}

        self.piezo_connection_succeeded.connect(self.on_piezo_connection_success)
        self.piezo_connection_failed.connect(self.on_piezo_connection_failed)
        self._piezo_init_task_finished.connect(self.on_piezo_init_task_finished)

    def has_configured_piezo_bindings(self) -> bool:
        """Return True when at least one piezo serial or USB binding is configured."""
        return has_configured_piezo_bindings(self._services.config)

    def reset_for_test_reuse(self) -> None:
        """Reset transient piezo ownership and refresh actions for reused test windows."""
        self.piezo_left = None
        self.piezo_right = None
        self.piezo_task = None
        self.piezo_discovery_pending = False
        self.piezo_operations_in_flight.clear()
        self._piezo_init_thread_tasks.clear()
        self.update_piezo_action("left")
        self.update_piezo_action("right")

    def finish_shutdown_ui(self) -> None:
        self._piezo_init_thread_tasks.clear()

    def _piezo_and_config_for_side(self, side: str) -> tuple[AbstractPiezo | None, str, str]:
        instruments = self._services.config.instruments
        if side == "left":
            piezo = self.piezo_left
            port = getattr(piezo, "discovered_port", None) or instruments.piezo_left_serial
            return (piezo, port, instruments.piezo_left_usb_serial)
        piezo = self.piezo_right
        port = getattr(piezo, "discovered_port", None) or instruments.piezo_right_serial
        return (piezo, port, instruments.piezo_right_usb_serial)

    @Slot(str)
    def connect_piezo(self, side: str) -> None:
        """Connect or disconnect one piezo controller on the global thread pool."""
        if not self._services.shutdown_coordinator.can_admit_piezo_operation:
            logger.info("Ignoring %s piezo operation while application close is pending.", side)
            return
        if side not in {"left", "right"} or side in self.piezo_operations_in_flight:
            return
        if self.is_alignment_hardware_transition_blocked():
            logger.info("Ignoring %s piezo operation while alignment owns the hardware.", side)
            return
        piezo, port, usb_serial = self._piezo_and_config_for_side(side)
        if not piezo:
            logger.error("Cannot connect %s piezo: object is None.", side)
            return

        from hardware.piezo_connection_worker import PiezoConnectionWorker

        do_connect = not piezo.is_connected()
        worker = PiezoConnectionWorker(piezo, side, port, do_connect, usb_serial=usb_serial)
        # A QRunnable may be released in a pool thread. Keep its signal QObject
        # GUI-owned until the queued result is read.
        worker.signals.setParent(self._window)
        # Connect handlers BEFORE deleteLater so cross-thread QObject::doActivate
        # never destroys worker.signals before queuing the handler MetaCall.
        worker.signals.connection_succeeded.connect(self.piezo_connection_succeeded)
        worker.signals.disconnection_succeeded.connect(self.on_piezo_disconnection_success)
        worker.signals.connection_failed.connect(self.piezo_connection_failed)
        worker.signals.connection_succeeded.connect(worker.signals.deleteLater)
        worker.signals.disconnection_succeeded.connect(worker.signals.deleteLater)
        worker.signals.connection_failed.connect(worker.signals.deleteLater)

        # Reserve the controller before dispatch so Refresh cannot replace it.
        self.piezo_operations_in_flight.add(side)
        self.update_piezo_action(side)
        if not do_connect:
            self.sync_alignment_hardware()
        QThreadPool.globalInstance().start(worker)

    def update_piezo_action(self, side: str) -> None:
        """Render truthful connection state with the CT400/PM5020 menu icon convention."""
        action = self._widgets.connect_left_action if side == "left" else self._widgets.connect_right_action
        piezo = self.piezo_left if side == "left" else self.piezo_right
        text, icon, enabled, connected, tip = _resolve_piezo_action_presentation(
            side,
            piezo,
            in_flight=side in self.piezo_operations_in_flight,
            discovery_pending=self.piezo_discovery_pending,
        )
        coordinator = self._services.shutdown_coordinator
        action.setText(text)
        action.setIcon(ui_icon(icon))
        action.setChecked(connected)
        action.setEnabled(
            enabled
            and not coordinator.shutdown_requested
            and not coordinator.is_pending(PendingCloseFlag.PIEZO_OPERATION)
        )
        action.setStatusTip(tip)

    def init_piezos_lazy(self) -> None:
        """Start passive discovery of configured Piezo serial ports on a background thread."""
        coordinator = self._services.shutdown_coordinator
        if not coordinator.can_admit_piezo_init:
            if not coordinator.shutdown_requested:
                logger.info("Skipping piezo initialization while application close is pending.")
            return
        if self.piezo_operations_in_flight:
            logger.info("Skipping piezo discovery while a piezo connection operation is active.")
            return
        if self.is_alignment_hardware_transition_blocked():
            logger.info("Skipping piezo discovery while alignment owns the hardware.")
            return
        if self.piezo_task is not None and self.piezo_task.worker_thread.isRunning():
            logger.info("Skipping duplicate piezo discovery while another task is running.")
            return
        logger.info("Starting passive discovery of configured Piezo serial ports...")
        self.piezo_discovery_pending = True
        self.update_piezo_action("left")
        self.update_piezo_action("right")

        from hardware.piezo_init_worker import PiezoInitWorker

        worker = PiezoInitWorker(config=self._services.config.instruments)
        worker.piezos_initialized.connect(self.on_piezos_initialized)
        worker.initialization_failed.connect(self.on_piezo_init_failed)

        task = TaskRunner(worker)
        self.piezo_task = task
        self._piezo_init_thread_tasks[id(task.worker_thread)] = task
        task.worker_thread.finished.connect(self._on_piezo_init_worker_thread_finished)
        self._hooks.track_init_task(task)
        task.start()

    @Slot()
    def _on_piezo_init_worker_thread_finished(self) -> None:
        sender = self.sender()
        task = self._piezo_init_thread_tasks.pop(id(sender), None) if sender is not None else None
        if task is not None:
            self._piezo_init_task_finished.emit(task)

    @Slot(object)
    def on_piezo_init_task_finished(self, task: object) -> None:
        """Clear only the piezo task whose thread just finished."""
        if self.piezo_task is task:
            self.piezo_task = None

    def _disconnect_late_piezo_candidates(
        self,
        piezo_left: AbstractPiezo | None,
        piezo_right: AbstractPiezo | None,
    ) -> None:
        for side, candidate in (("left", piezo_left), ("right", piezo_right)):
            if candidate is None or candidate is self.piezo_left or candidate is self.piezo_right:
                continue
            try:
                if candidate.is_connected():
                    candidate.disconnect()
            except Exception:
                logger.exception("Failed to disconnect late %s piezo candidate during shutdown", side)

    def _adopt_piezo_side(self, side: str, candidate: AbstractPiezo | None) -> None:
        if side in self.piezo_operations_in_flight:
            logger.warning("Ignoring %s discovery result while its controller operation is active.", side)
            return
        existing = self.piezo_left if side == "left" else self.piezo_right
        selected = existing if existing is not None and existing.is_connected() else candidate
        if side == "left":
            self.piezo_left = selected
        else:
            self.piezo_right = selected
        self.update_piezo_action(side)

    @Slot(object, object)
    def on_piezos_initialized(
        self,
        piezo_left: AbstractPiezo | None,
        piezo_right: AbstractPiezo | None,
    ) -> None:
        self.piezo_discovery_pending = False
        logger.info("MainWindow: passive Piezo serial discovery finished.")
        coordinator = self._services.shutdown_coordinator
        if coordinator.shutdown_requested or coordinator.is_pending(PendingCloseFlag.INIT):
            logger.info("Ignoring late piezo discovery results during application shutdown.")
            self._disconnect_late_piezo_candidates(piezo_left, piezo_right)
            return
        if self.is_alignment_hardware_transition_blocked():
            logger.warning("Ignoring piezo discovery results while alignment owns the current hardware.")
            return
        self._adopt_piezo_side("left", piezo_left)
        self._adopt_piezo_side("right", piezo_right)
        self.sync_alignment_hardware()

    @Slot(str)
    def on_piezo_init_failed(self, error_message: str) -> None:
        self.piezo_discovery_pending = False
        logger.error("Piezo discovery unavailable: %s", error_message)
        coordinator = self._services.shutdown_coordinator
        if coordinator.shutdown_requested or coordinator.is_pending(PendingCloseFlag.INIT):
            logger.info("Ignoring late piezo discovery failure UI update during shutdown.")
            return
        self._window.statusBar().showMessage(
            "Piezo discovery unavailable; see Log Console or Refresh Instruments.", 5000
        )
        self.update_piezo_action("left")
        self.update_piezo_action("right")
        self.sync_alignment_hardware()

    @Slot(str)
    def on_piezo_connection_success(self, side: str) -> None:
        logger.info("%s Piezo connected successfully.", side.capitalize())
        self.complete_piezo_operation(side)
        self._window.statusBar().showMessage(f"{side.capitalize()} Piezo connected.", 3000)

    @Slot(str)
    def on_piezo_disconnection_success(self, side: str) -> None:
        logger.info("%s Piezo disconnected.", side.capitalize())
        self.complete_piezo_operation(side)
        self._window.statusBar().showMessage(f"{side.capitalize()} Piezo disconnected.", 3000)

    @Slot(str, str)
    def on_piezo_connection_failed(self, side: str, error_message: str) -> None:
        logger.error("Failed to connect %s piezo: %s", side, error_message)
        self.complete_piezo_operation(side)
        coordinator = self._services.shutdown_coordinator
        if coordinator.shutdown_requested or coordinator.is_pending(PendingCloseFlag.PIEZO_OPERATION):
            logger.error("Suppressing %s Piezo Error modal during shutdown: %s", side, error_message)
            self._window.statusBar().showMessage(f"{side.capitalize()} piezo error during shutdown: {error_message}", 0)
            return
        QMessageBox.critical(self._window, f"{side.capitalize()} Piezo Error", f"Operation failed: {error_message}")

    def complete_piezo_operation(self, side: str) -> bool:
        """Release one side's operation ownership and refresh dependent UI."""
        was_in_flight = side in self.piezo_operations_in_flight
        if was_in_flight:
            self.piezo_operations_in_flight.remove(side)
        self.update_piezo_action(side)
        if self._services.shutdown_coordinator.is_pending(PendingCloseFlag.PIEZO_OPERATION):
            panel = self._hooks.get_alignment_tab_if_created()
            if panel is not None:
                panel.clear_hardware()
            if was_in_flight:
                self.resume_close_after_piezo_operation()
        else:
            self.sync_alignment_hardware()
        return was_in_flight

    def resume_close_after_piezo_operation(self) -> None:
        """Schedule close only after all piezo workers release their controllers."""
        if self._services.shutdown_coordinator.notify_work_finished(
            PendingCloseFlag.PIEZO_OPERATION,
            still_busy=bool(self.piezo_operations_in_flight),
        ):
            QTimer.singleShot(0, self._window, self._window.close)

    def disconnect_piezos_for_shutdown(self) -> None:
        """Best-effort piezo cleanup with independent failure boundaries."""
        for side, piezo in (("left", self.piezo_left), ("right", self.piezo_right)):
            try:
                if piezo and piezo.is_connected():
                    piezo.disconnect()
            except Exception as exc:
                logger.exception("Error disconnecting %s piezo hardware during shutdown", side)
                self._services.shutdown_coordinator.record_hardware_cleanup_error(f"piezo_{side}", str(exc))

    @Slot()
    def show_piezo_configuration(self) -> None:
        """Passive metadata viewer; saving hardware identity remains explicit in config.ini."""
        if self._services.shutdown_coordinator.shutdown_requested:
            return
        from ui.piezo_configuration_dialog import PiezoConfigurationDialog

        dialog = PiezoConfigurationDialog(self._services.config.instruments, self._window)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def is_alignment_hardware_transition_blocked(self) -> bool:
        panel = self._hooks.get_alignment_tab_if_created()
        panel_owns = panel is not None and (panel.active_mode is not None or panel.ct400_operation_state == "ALIGNMENT")
        return bool(self._hooks.get_ct400_operation_state() is CT400OperationState.ALIGNMENT or panel_owns)

    def refresh_alignment_control_availability(self) -> None:
        panel = self._hooks.get_alignment_tab_if_created()
        if panel is not None:
            panel.refresh_control_availability()

    def sync_alignment_hardware(self) -> None:
        """Keep the alignment panel bound only to currently usable hardware."""
        panel = self._hooks.get_alignment_tab_if_created()
        if panel is None:
            return
        panel.set_start_authorizer(self.is_alignment_operation_authorized)
        if self.is_alignment_hardware_transition_blocked():
            panel.refresh_control_availability()
            return
        ct400_device = self._hooks.get_ct400_device()
        ready = (
            ct400_device is not None
            and self.piezo_left is not None
            and self.piezo_right is not None
            and self.piezo_left.is_connected()
            and self.piezo_right.is_connected()
            and not self.piezo_operations_in_flight
            and not self._services.shutdown_coordinator.is_pending(PendingCloseFlag.PIEZO_OPERATION)
            and not self.is_alignment_hardware_transition_blocked()
        )
        if ready:
            panel.set_hardware(ct400_device, self.piezo_left, self.piezo_right)
        else:
            panel.clear_hardware()

    def _is_ct400_ready_for_alignment(self) -> bool:
        if self._hooks.is_ct400_campaign_active():
            return False
        if not self._hooks.is_ct400_lease_available():
            return False
        scan_uncertain, recovery_done, _configured, _connected, _cleanup = self._hooks.get_ct400_alignment_auth_state()
        return not (scan_uncertain or recovery_done)

    def _is_physical_alignment_authorized(self, device: AbstractCT400, panel: Any) -> bool:
        _uncertain, _recovery, configured, captured_input, cleanup_input = self._hooks.get_ct400_alignment_auth_state()
        if not configured or captured_input is None or captured_input is not cleanup_input:
            return False
        try:
            selected_input = LaserInput(panel.input_port_combo.currentData())
        except (TypeError, ValueError):
            return False
        return selected_input is captured_input and is_non_simulated_ct400(device)

    def is_alignment_operation_authorized(self) -> bool:
        """Authorize alignment only for simulation or the explicitly connected physical input."""
        if not self._is_ct400_ready_for_alignment():
            return False
        device = self._hooks.get_ct400_device()
        panel = self._hooks.ensure_alignment_tab()
        if panel is None or panel.ct400 is not device:
            return False
        if is_simulated_ct400(device):
            return self._hooks.is_ct400_configured_simulation()
        if device is None or not is_non_simulated_ct400(device):
            return False
        return self._is_physical_alignment_authorized(device, panel)

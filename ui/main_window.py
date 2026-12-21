"""The main window of the application, orchestrating all UI and hardware components.

This module defines the `MainWindow` class, which serves as the primary container
for the entire graphical user interface. Its responsibilities include:
-   Constructing the main UI layout, including camera panels, control tabs,
    menus, and the status bar.
-   Managing the lifecycle of hardware objects, such as the CT400 device and
    Vimba cameras.
-   Orchestrating the "lazy initialization" of hardware on background threads
    to keep the UI responsive on startup.
-   Connecting signals from hardware and worker objects to slots in the UI
    widgets to update the display.
-   Providing top-level application actions, such as connecting/disconnecting
    instruments and showing dialogs.
-   Coordinating a graceful shutdown of all hardware and threads when the
    application closes.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
import weakref
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, cast, override

import shiboken6
from PySide6 import QtGui, QtWidgets
from PySide6.QtCore import QObject, QRunnable, QSignalBlocker, QSize, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDockWidget,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from app_settings import AppSettings
from config_model import AppConfig, CameraConfig
from hardware.camera import VIMBA_AVAILABLE, VimbaCam, VmbSystem, VmbSystemError  # pyright: ignore[reportAttributeAccessIssue] - optional VmbPy exports.
from hardware.camera_init_worker import CameraInitWorker
from hardware.camera_recovery_worker import CameraRecoveryWorker
from hardware.ct400 import CT400  # noqa: F401  # Compatibility export for tests patching main_window.CT400.
from hardware.ct400_init_worker import CT400InitOutcome, CT400InitWorker
from hardware.ct400_types import Enable, LaserInput
from hardware.edfa_types import EDFAState
from hardware.interfaces import (
    AbstractCT400,
    AbstractPiezo,
    CT400SafetyIssue,
    is_non_simulated_ct400,
    is_simulated_ct400,
)
from hardware.piezo_init_worker import PiezoInitWorker
from hardware.pm5020_types import PM5020State
from hardware.simulated_camera import SimulatedCamera
from hardware.vimba_system_init_worker import VimbaSystemInitOutcome, VimbaSystemInitWorker
from logic.device_lease_registry import (
    DeviceLease,
    DeviceLeaseError,
    DeviceLeaseRegistry,
    DeviceResource,
    LeaseState,
)
from logic.laser_power import resolve_safe_disable_parameters
from logic.matlab_engine_manager import MatlabEngineManager, MatlabEngineState
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingSample,
)
from logic.scan_import import load_scan
from logic.scan_import_worker import ScanImportOutcome, ScanImportWorker
from logic.scan_settings import ScanSettings
from logic.shutdown_coordinator import (
    ActiveWorkReason,
    ActiveWorkSnapshot,
    PendingCloseFlag,
    ShutdownCoordinator,
    ShutdownStageAction,
    ShutdownStageSnapshot,
)
from logic.synchronized_owner_leases import SynchronizedOwnerLeases
from logic.task_runner import TaskRunner
from ui.active_page_tabs import ActivePageTabWidget
from ui.application_icons import application_icon
from ui.assets import ui_icon
from ui.camera_widgets import CameraPanel
from ui.constants import (
    ID_CT400_STATUS_LABEL,
    MSG_CAMERA_CONNECTING,
    MSG_CAMERA_WAITING,
    PROP_STATUS,
)
from ui.control_panel import (
    CT400ConnectionWorker,
    CT400ControlPanel,
    HistogramControlPanel,
    ScanSafetyIssue,
)
from ui.global_status import (
    CameraStatus,
    format_activity_status,
    format_cameras_status,
    format_ct400_status,
    format_matlab_status,
    format_pm5020_status,
)
from ui.log_console import LogConsole
from ui.plot_widgets import HistogramWidget, PlotWidget, PowerMonitorTraceWidget
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

if TYPE_CHECKING:
    from ui.alignment_panel import AlignmentPanel
    from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog
    from ui.discovery_dialog import CameraDiscoveryDialog
    from ui.edfa_panel import EDFAReadOnlyPanel
    from ui.pm5020_panel import PM5020Panel
    from ui.shg_synchronized_panel import SimulatedSHGPanel

logger = logging.getLogger("LabApp.main_window")

GLOBAL_STATUS_BAR_STYLE = """
QStatusBar QLabel[status] {
    border-radius: 3px;
    padding: 1px 6px;
}
QStatusBar QLabel[status="error"] {
    background-color: #fdecea;
    color: #8b1e1e;
    border: 1px solid #f5c2c7;
    font-weight: 600;
}
QStatusBar QLabel[status="warning"],
QStatusBar QLabel[status="mixed"] {
    background-color: #fff4e5;
    color: #7a4100;
    border: 1px solid #f5c27b;
    font-weight: 600;
}
QStatusBar QLabel[status="connected"],
QStatusBar QLabel[status="ready"] {
    background-color: #e8f5e9;
    color: #1b5e20;
    border: 1px solid #a5d6a7;
}
QStatusBar QLabel[status="busy"],
QStatusBar QLabel[status="initializing"] {
    background-color: #e3f2fd;
    color: #0d47a1;
    border: 1px solid #90caf9;
}
QStatusBar QLabel[status="simulated"] {
    background-color: #f3e8ff;
    color: #5b21b6;
    border: 1px solid #d8b4fe;
}
QStatusBar QLabel[status="disconnected"],
QStatusBar QLabel[status="unavailable"],
QStatusBar QLabel[status="disabled"],
QStatusBar QLabel[status="idle"] {
    background-color: transparent;
    color: #555555;
    border: 1px solid transparent;
}
"""

CINEMA_MODE_BANNER_STYLE = """
QFrame#cinemaModeBanner {
    background-color: #eef5ff;
    border: 1px solid #b6d4fe;
    border-radius: 4px;
}
QFrame#cinemaModeBanner QLabel {
    color: #0d47a1;
}
"""


class PiezoConnectionSignals(QObject):
    """Signals for the PiezoConnectionWorker."""

    connection_succeeded = Signal(str)  # side: "left" or "right"
    disconnection_succeeded = Signal(str)  # side
    connection_failed = Signal(str, str)  # side, error_message


class PiezoConnectionWorker(QRunnable):
    """A QRunnable to handle connecting/disconnecting a Piezo in the thread pool."""

    def __init__(self, piezo: AbstractPiezo, side: str, port: str, connect: bool, usb_serial: str = ""):
        super().__init__()
        self.piezo = piezo
        self.side = side
        self.port = port
        self.do_connect = connect
        self.usb_serial = usb_serial
        self.signals = PiezoConnectionSignals()

    @Slot()
    @override
    def run(self):
        try:
            if self.do_connect:
                if self.usb_serial:
                    from hardware.piezo_ports import enumerate_piezo_ports, resolve_piezo_port

                    resolved = resolve_piezo_port(enumerate_piezo_ports(), usb_serial=self.usb_serial)
                    if resolved is None or resolved.casefold() != self.port.casefold():
                        raise RuntimeError(
                            f"{self.side.capitalize()} piezo USB identity changed since discovery. "
                            "Refresh Instruments before connecting."
                        )
                self.piezo.connect(self.port)
                self.signals.connection_succeeded.emit(self.side)
            else:
                self.piezo.disconnect()
                self.signals.disconnection_succeeded.emit(self.side)
        except Exception as e:
            logger.exception(f"Piezo {self.side} operation failed")
            self.signals.connection_failed.emit(self.side, str(e))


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


_LEGACY_SHUTDOWN_FLAG_NAMES: tuple[str, ...] = (
    "_shutdown_requested",
    "_shutdown_complete",
    "_hardware_cleanup_complete",
    "_pending_scan_close",
    "_pending_scan_import_close",
    "_pending_scan_export_close",
    "_pending_power_monitor_export_close",
    "_pending_init_close",
    "_pending_camera_lifecycle_close",
    "_pending_camera_discovery_close",
    "_pending_ct400_operation_close",
    "_pending_piezo_operation_close",
    "_pending_pm5020_close",
    "_pending_edfa_close",
    "_camera_cleanup_requested",
    "_camera_cleanup_complete",
)


class MainWindow(QMainWindow):
    """The main application window.

    This class builds the user interface, manages hardware initialization and
    cleanup, and connects all the components of the application.

    Attributes:
        config (AppConfig): The validated application configuration object.
        cameras (list[VimbaCam]): A list of successfully initialized camera objects.
        camera_panels (dict[str, CameraPanel]): A dictionary mapping camera
            identifiers to their corresponding UI panel widgets.
        ct400_device (AbstractCT400 | None): The active CT400 device instance,
            which could be a real or dummy implementation.
    """

    _ct400_init_task_finished = Signal(int, object, object)
    _ct400_attempt_status = Signal(int, str, str)
    _piezo_init_task_finished = Signal(object)
    _init_task_thread_finished = Signal(object)
    _vimba_init_thread_finished = Signal(object, object)
    _camera_recovery_thread_finished = Signal(str, object)
    shutdown_complete = Signal()

    def __init__(
        self,
        config: AppConfig,
        parent=None,
        settings: AppSettings | None = None,
        *,
        suppress_unsaved_prompts: bool = False,
    ):
        """Initializes the MainWindow.

        Sets up the main UI components and defers the slow hardware
        initialization to a later stage to ensure the window appears quickly.

        Args:
            config: The validated AppConfig object containing all startup settings.
            parent: The parent widget, typically None for the main window.
        """
        super().__init__(parent)
        self.config = config
        self.settings = settings if settings is not None else AppSettings()
        self.shutdown_coordinator = ShutdownCoordinator()
        self._suppress_unsaved_prompts = bool(suppress_unsaved_prompts)
        self._application_icon_id = self.settings.application_icon()
        self._set_application_icon(self._application_icon_id)
        logger.info("Initializing MainWindow...")
        # --- Member variable initialization ---
        self.cameras: list[VimbaCam] = []
        self.camera_panels: dict[str, CameraPanel] = {}
        self._camera_shutdown_panels: list[CameraPanel] = []
        self._init_tasks: set[TaskRunner] = set()
        self._vimba_init_task: TaskRunner | None = None
        self._camera_recovery_tasks: dict[str, TaskRunner] = {}
        self._ct400_init_worker_attempts: dict[int, int] = {}
        self._ct400_init_thread_contexts: dict[int, tuple[int, TaskRunner, list[CT400InitOutcome | None]]] = {}
        self._piezo_init_thread_tasks: dict[int, TaskRunner] = {}
        self._tracked_init_thread_tasks: dict[int, TaskRunner] = {}
        self._vimba_init_thread_contexts: dict[int, tuple[TaskRunner, list[VimbaSystemInitOutcome | None]]] = {}
        self._camera_recovery_thread_contexts: dict[int, tuple[str, TaskRunner]] = {}
        self._emergency_safe_state_lock = threading.Lock()
        self._scan_import_task: TaskRunner | None = None
        self._owned_scan_import_tasks: dict[int, TaskRunner] = {}
        self._scan_import_context: tuple[bool, str, str, object, int] | None = None
        self._scan_import_outcome: ScanImportOutcome | None = None
        self._scan_import_thread_stopped = False
        self._scan_import_generation = 0

        # M4-E2B: one logical registry per application window. The synchronized
        # feature remains disabled until all Qt/native call sites are lease-aware.
        self.device_lease_registry = DeviceLeaseRegistry()
        self.synchronized_owner_leases = SynchronizedOwnerLeases(self.device_lease_registry)
        self._ct400_operation_lease: DeviceLease | None = None

        # --- CT400 and Piezo hardware will be None until workers finish ---
        self.ct400_device: AbstractCT400 | None = None
        self.piezo_left: AbstractPiezo | None = None
        self.piezo_right: AbstractPiezo | None = None

        # --- CT400 Worker ---
        self.ct400_task: TaskRunner | None = None
        self._ct400_init_attempt_id = 0
        self._active_ct400_init_attempt_id: int | None = None
        self._ct400_latest_finished_attempt_id = 0
        self._ct400_disposed_candidates: weakref.WeakSet[AbstractCT400] = weakref.WeakSet()

        # --- Piezo Worker ---
        self.piezo_task: TaskRunner | None = None
        self._piezo_discovery_pending = False

        self.shared_scan_settings = ScanSettings()
        self.vmb_instance: VmbSystem | None = None
        self.is_ct400_connected_state: bool = False
        self._ct400_connected_laser_input: LaserInput | None = None
        self._ct400_cleanup_laser_input: LaserInput | None = None
        self._ct400_connection_operation_token = 0
        self._ct400_pending_connect_speed: tuple[int, int] | None = None
        self._ct400_connected_speed_nm_s: int | None = None
        self._ct400_next_connect_speed_override_nm_s: int | None = None
        self._ct400_campaign_dialog: CT400SupervisedCampaignDialog | None = None
        self._pending_ct400_device_replacement: AbstractCT400 | None = None
        self._ct400_connection_configured: bool = False
        self._ct400_scan_state_uncertain = False
        self._ct400_uncertain_reason = ""
        self._ct400_recovery_input_matches = True
        self._ct400_recovery_disconnect_completed = False
        self._ct400_operation_state = CT400OperationState.IDLE
        self._active_camera_discovery_dialogs: set[CameraDiscoveryDialog] = set()
        self._retired_camera_discovery_dialogs: set[CameraDiscoveryDialog] = set()
        self._piezo_operations_in_flight: set[str] = set()
        self._lazy_init_started = False
        self.power_monitor_trace_widget: PowerMonitorTraceWidget | None = None
        self._control_panel: CT400ControlPanel | None = None
        self._plot_widget: PlotWidget | None = None
        self._first_tab: QWidget | None = None
        # Read the current module capability at runtime (also honored by test
        # doubles) rather than freezing it during main_window import.
        from ui import plot_widgets as scan_plot_module

        matlab_available = scan_plot_module.MATLAB_ENGINE_AVAILABLE
        self.matlab_engine_manager = MatlabEngineManager(
            available=matlab_available,
            start_engine=scan_plot_module._start_matlab_for_plot if matlab_available else None,
            parent=self,
        )
        self.matlab_engine_manager.state_changed.connect(self._refresh_global_status)
        self.matlab_engine_manager.shutdown_failed.connect(self._report_matlab_shutdown_failure)
        self._pm5020_panel: PM5020Panel | None = None
        self._edfa_panel: EDFAReadOnlyPanel | None = None
        self._alignment_tab: AlignmentPanel | None = None
        self._alignment_shutdown_signal_connected = False
        self._shg_tab: SimulatedSHGPanel | None = None
        self._lazy_tab_placeholders: dict[int, QWidget] = {}
        self._constructing_lazy_tab = False
        self._ct400_error_reset_timer = QTimer(self)
        self._ct400_error_reset_timer.setSingleShot(True)
        self._ct400_error_reset_timer.timeout.connect(self._reset_ct400_error_visuals)
        self.cameras_menu: QMenu | None = None
        self.open_scan_action: QAction | None = None
        self.add_scan_action: QAction | None = None

        self.piezo_connection_succeeded.connect(self._on_piezo_connection_success)
        self.piezo_connection_failed.connect(self._on_piezo_connection_failed)

        # --- UI and deferred initialization ---
        self._init_ui()
        self._restore_log_console_preferences()
        self._restore_ui_preferences()
        self._load_defaults_from_config()
        self._connect_signals()
        self._ct400_init_task_finished.connect(self._on_ct400_init_task_finished)
        self._ct400_attempt_status.connect(self._on_ct400_attempt_status_updated)
        self._piezo_init_task_finished.connect(self._on_piezo_init_task_finished)
        self._init_task_thread_finished.connect(self._on_init_task_thread_finished)
        self._vimba_init_thread_finished.connect(self._on_vimba_init_thread_finished)
        self._camera_recovery_thread_finished.connect(self._on_camera_recovery_thread_finished)

        # Start slow hardware initializations after the main event loop has started.
        # This ensures the GUI is responsive immediately upon launch.
        self._lazy_init_timer = QTimer(self)
        self._lazy_init_timer.setSingleShot(True)
        self._lazy_init_timer.timeout.connect(self._begin_lazy_init)
        self._lazy_init_timer.start(100)
        logger.info("MainWindow __init__ complete. Hardware initialization deferred.")

    # ------------------------------------------------------------------
    # ShutdownCoordinator compatibility shims (single source of truth)
    # ------------------------------------------------------------------

    @property
    def _shutdown_requested(self) -> bool:
        return self.shutdown_coordinator.shutdown_requested

    @_shutdown_requested.setter
    def _shutdown_requested(self, value: bool) -> None:
        self.shutdown_coordinator.shutdown_requested = bool(value)

    @property
    def _shutdown_complete(self) -> bool:
        return self.shutdown_coordinator.shutdown_complete

    @_shutdown_complete.setter
    def _shutdown_complete(self, value: bool) -> None:
        self.shutdown_coordinator.shutdown_complete = bool(value)

    @property
    def _hardware_cleanup_complete(self) -> bool:
        return self.shutdown_coordinator.hardware_cleanup_complete

    @_hardware_cleanup_complete.setter
    def _hardware_cleanup_complete(self, value: bool) -> None:
        self.shutdown_coordinator.hardware_cleanup_complete = bool(value)

    @property
    def _in_close_event(self) -> bool:
        return self.shutdown_coordinator.in_close_event

    @_in_close_event.setter
    def _in_close_event(self, value: bool) -> None:
        self.shutdown_coordinator.in_close_event = bool(value)

    @property
    def _deferred_close_needed(self) -> bool:
        return self.shutdown_coordinator.deferred_close_needed

    @_deferred_close_needed.setter
    def _deferred_close_needed(self, value: bool) -> None:
        self.shutdown_coordinator.deferred_close_needed = bool(value)

    @property
    def _prompting_unsaved_on_close(self) -> bool:
        return self.shutdown_coordinator.prompting_unsaved_on_close

    @_prompting_unsaved_on_close.setter
    def _prompting_unsaved_on_close(self, value: bool) -> None:
        self.shutdown_coordinator.prompting_unsaved_on_close = bool(value)

    @property
    def _unsaved_close_confirmed(self) -> bool:
        return self.shutdown_coordinator.unsaved_close_confirmed

    @_unsaved_close_confirmed.setter
    def _unsaved_close_confirmed(self, value: bool) -> None:
        self.shutdown_coordinator.unsaved_close_confirmed = bool(value)

    @property
    def _shutdown_panels_requested(self) -> bool:
        return self.shutdown_coordinator.shutdown_panels_requested

    @_shutdown_panels_requested.setter
    def _shutdown_panels_requested(self, value: bool) -> None:
        self.shutdown_coordinator.shutdown_panels_requested = bool(value)

    @property
    def _close_resume_connected(self) -> bool:
        return self.shutdown_coordinator.close_resume_connected

    @_close_resume_connected.setter
    def _close_resume_connected(self, value: bool) -> None:
        self.shutdown_coordinator.close_resume_connected = bool(value)

    @property
    def _camera_cleanup_requested(self) -> bool:
        return self.shutdown_coordinator.camera_cleanup_requested

    @_camera_cleanup_requested.setter
    def _camera_cleanup_requested(self, value: bool) -> None:
        self.shutdown_coordinator.camera_cleanup_requested = bool(value)

    @property
    def _camera_cleanup_complete(self) -> bool:
        return self.shutdown_coordinator.camera_cleanup_complete

    @_camera_cleanup_complete.setter
    def _camera_cleanup_complete(self, value: bool) -> None:
        self.shutdown_coordinator.camera_cleanup_complete = bool(value)

    @property
    def _pending_ct400_operation_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.CT400_OPERATION)

    @_pending_ct400_operation_close.setter
    def _pending_ct400_operation_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.CT400_OPERATION, bool(value))

    @property
    def _pending_scan_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.SCAN)

    @_pending_scan_close.setter
    def _pending_scan_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.SCAN, bool(value))

    @property
    def _pending_init_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.INIT)

    @_pending_init_close.setter
    def _pending_init_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.INIT, bool(value))

    @property
    def _pending_camera_lifecycle_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.CAMERA_LIFECYCLE)

    @_pending_camera_lifecycle_close.setter
    def _pending_camera_lifecycle_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.CAMERA_LIFECYCLE, bool(value))

    @property
    def _pending_camera_discovery_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.CAMERA_DISCOVERY)

    @_pending_camera_discovery_close.setter
    def _pending_camera_discovery_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.CAMERA_DISCOVERY, bool(value))

    @property
    def _pending_piezo_operation_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.PIEZO_OPERATION)

    @_pending_piezo_operation_close.setter
    def _pending_piezo_operation_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.PIEZO_OPERATION, bool(value))

    @property
    def _pending_edfa_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.EDFA)

    @_pending_edfa_close.setter
    def _pending_edfa_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.EDFA, bool(value))

    @property
    def _pending_pm5020_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.PM5020)

    @_pending_pm5020_close.setter
    def _pending_pm5020_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.PM5020, bool(value))

    @property
    def _pending_scan_import_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.SCAN_IMPORT)

    @_pending_scan_import_close.setter
    def _pending_scan_import_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.SCAN_IMPORT, bool(value))

    @property
    def _pending_scan_export_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.SCAN_EXPORT)

    @_pending_scan_export_close.setter
    def _pending_scan_export_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.SCAN_EXPORT, bool(value))

    @property
    def _pending_power_monitor_export_close(self) -> bool:
        return self.shutdown_coordinator.is_pending(PendingCloseFlag.POWER_MONITOR_EXPORT)

    @_pending_power_monitor_export_close.setter
    def _pending_power_monitor_export_close(self, value: bool) -> None:
        self.shutdown_coordinator.set_pending(PendingCloseFlag.POWER_MONITOR_EXPORT, bool(value))

    # ------------------------------------------------------------------
    # Narrow public host facades for peer panels/dialogs (IOP-056)
    # ------------------------------------------------------------------

    def is_shutdown_requested(self) -> bool:
        """Whether window shutdown has been requested."""
        return self.shutdown_coordinator.shutdown_requested

    def is_shutdown_complete(self) -> bool:
        """Whether window shutdown has finished."""
        return self.shutdown_coordinator.shutdown_complete

    def is_shutdown_in_progress(self) -> bool:
        """Whether any shutdown phase or pending-close deferral gate is active."""
        return self.shutdown_coordinator.is_shutdown_in_progress

    def request_deferred_close(self) -> None:
        """Schedule a close retry after an asynchronous panel/dialog releases ownership."""
        self._schedule_deferred_close()

    def ct400_connection_snapshot(self) -> CT400ConnectionSnapshot:
        """Return an immutable snapshot of CT400 connection and operation ownership state."""
        return CT400ConnectionSnapshot(
            device=self.ct400_device,
            operation_state_name=self._ct400_operation_state.name,
            connection_configured=self._ct400_connection_configured,
            scan_state_uncertain=self._ct400_scan_state_uncertain,
            recovery_disconnect_completed=self._ct400_recovery_disconnect_completed,
            connected_laser_input=self._ct400_connected_laser_input,
            cleanup_laser_input=self._ct400_cleanup_laser_input,
            connected_speed_nm_s=self._ct400_connected_speed_nm_s,
            next_connect_speed_nm_s=self.effective_ct400_next_connect_speed_nm_s(),
        )

    def is_ct400_available_for_new_operation(self) -> bool:
        """Whether the shared CT400 lease is idle and available for a new owner."""
        return self._ct400_lease_available_for_new_operation()

    def is_ct400_campaign_active(self) -> bool:
        """Whether the operator-supervised CT400 calibration campaign currently owns CT400."""
        campaign = self._ct400_campaign_dialog
        return bool(campaign is not None and campaign.active)

    def initialized_pm5020_panel(self) -> PM5020Panel | None:
        """Return the PM5020 panel if already constructed, without triggering lazy tab creation."""
        return self._pm5020_panel

    def is_edfa_disconnected(self) -> bool:
        """Return True when EDFA is uninitialized or disconnected, without constructing the EDFA tab."""
        edfa_panel = self._edfa_panel
        return edfa_panel is None or edfa_panel.backend_state is EDFAState.DISCONNECTED

    def begin_synchronized_acquisition_ui(self) -> None:
        """Project an active synchronized reservation into already-constructed CT400 views."""
        if self._control_panel is not None:
            self._control_panel.set_ct400_operation_state("SYNCHRONIZED")
        self.histogram_control.set_ct400_operation_state("SYNCHRONIZED")
        if self._alignment_tab is not None:
            self._alignment_tab.set_ct400_operation_state("SYNCHRONIZED")
        self.ct400_connect_action.setEnabled(False)

    def restore_synchronized_ct400_ui(self) -> None:
        """Restore already-constructed CT400 views after synchronized acquisition finishes or recovers."""
        state_name = self._ct400_operation_state.name
        if self._control_panel is not None:
            self._control_panel.set_ct400_operation_state(state_name)
        self.histogram_control.set_ct400_operation_state(state_name)
        if self._alignment_tab is not None:
            self._alignment_tab.set_ct400_operation_state(state_name)
        self._update_ct400_retry_action()

    def refresh_synchronized_status_ui(self, *, refresh_ct400_visuals: bool = False) -> None:
        """Refresh menu actions and status bar after synchronized acquisition state changes."""
        if refresh_ct400_visuals:
            visual_state = getattr(self, "_ct400_visual_state", None)
            if visual_state is not None:
                self._update_ct400_visuals(visual_state)
        self._update_pm5020_action()
        self._refresh_global_status()

    def _restore_ui_preferences(self) -> None:
        """Apply stored presentation preferences after all UI widgets exist."""
        saved_geometry = self.settings.geometry()
        if saved_geometry is not None:
            self.restoreGeometry(saved_geometry)
        saved_sizes = self.settings.splitter_sizes(self.main_splitter.count())
        if saved_sizes is not None:
            self.main_splitter.setSizes(saved_sizes)
        # The laboratory workflow always begins with Power Monitor.
        # Ignore stored tab selection, including older legacy QSettings keys.
        # Apply scan detector choices only when the scan view is constructed.

    def _restore_log_console_preferences(self) -> None:
        layout_version = self.settings.log_console_layout_version()
        if layout_version != 2:
            # Version 1 stored a bottom-docked state. Give existing users the
            # floating-first layout once, while retaining their visibility.
            self.log_console_dock.setFloating(True)
            self._place_log_console_on_primary_screen()
        else:
            state = self.settings.log_console_state()
            if state is not None:
                self.restoreState(state)
            if self.log_console_dock.isFloating():
                geometry = self.settings.log_console_geometry()
                if geometry is None or not self.log_console_dock.restoreGeometry(geometry):
                    self._place_log_console_on_primary_screen()
                else:
                    self._keep_log_console_on_available_screen()
        self.log_console.level_filter.setCurrentText(self.settings.log_console_level())
        console_visible = self.settings.log_console_visible(False)
        self.log_console_dock.setVisible(console_visible)
        self.log_console_action.setChecked(console_visible)

    def _place_log_console_on_primary_screen(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            self.log_console_dock.resize(900, 380)
            return
        available = screen.availableGeometry()
        width = min(920, max(1, available.width() - 32))
        height = min(380, max(1, available.height() - 64))
        self.log_console_dock.resize(width, height)
        self.log_console_dock.move(
            available.x() + max(0, (available.width() - width) // 2),
            available.y() + max(0, (available.height() - height) // 2),
        )

    def _keep_log_console_on_available_screen(self) -> None:
        frame = self.log_console_dock.frameGeometry()
        screens = QApplication.screens()
        intersecting = [screen for screen in screens if screen.availableGeometry().intersects(frame)]
        if not intersecting:
            self._place_log_console_on_primary_screen()
            return
        screen = max(
            intersecting,
            key=lambda candidate: (
                candidate.availableGeometry().intersected(frame).width()
                * candidate.availableGeometry().intersected(frame).height()
            ),
        )
        available = screen.availableGeometry()
        width = min(frame.width(), available.width())
        height = min(frame.height(), available.height())
        x = min(max(frame.x(), available.left()), available.right() - width + 1)
        y = min(max(frame.y(), available.top()), available.bottom() - height + 1)
        self.log_console_dock.resize(width, height)
        self.log_console_dock.move(x, y)

    piezo_connection_succeeded = Signal(str)
    piezo_connection_failed = Signal(str, str)

    @Slot(str)
    def connect_piezo(self, side: str):
        """Connects or disconnects a piezo controller on a worker thread."""
        if not self.shutdown_coordinator.can_admit_piezo_operation:
            logger.info("Ignoring %s piezo operation while application close is pending.", side)
            return
        if side not in {"left", "right"} or side in self._piezo_operations_in_flight:
            return
        if self._alignment_hardware_transition_blocked():
            logger.info("Ignoring %s piezo operation while alignment owns the hardware.", side)
            return
        if side == "left":
            piezo = self.piezo_left
            port = getattr(piezo, "discovered_port", None) or self.config.instruments.piezo_left_serial
        else:
            piezo = self.piezo_right
            port = getattr(piezo, "discovered_port", None) or self.config.instruments.piezo_right_serial

        if not piezo:
            logger.error(f"Cannot connect {side} piezo: object is None.")
            return

        do_connect = not piezo.is_connected()

        usb_serial = (
            self.config.instruments.piezo_left_usb_serial
            if side == "left"
            else self.config.instruments.piezo_right_usb_serial
        )
        worker = PiezoConnectionWorker(piezo, side, port, do_connect, usb_serial=usb_serial)
        # A QRunnable may be released in a pool thread. Its GUI-affine signal
        # QObject needs native GUI ownership until the queued result is read.
        worker.signals.setParent(self)
        # Connect signals to the main thread's *slots* BEFORE deleteLater so
        # cross-thread QObject::doActivate never lets DeferredDelete destroy
        # worker.signals before the handler MetaCall is queued.
        worker.signals.connection_succeeded.connect(self.piezo_connection_succeeded)
        worker.signals.disconnection_succeeded.connect(self._on_piezo_disconnection_success)
        worker.signals.connection_failed.connect(self.piezo_connection_failed)
        worker.signals.connection_succeeded.connect(worker.signals.deleteLater)
        worker.signals.disconnection_succeeded.connect(worker.signals.deleteLater)
        worker.signals.connection_failed.connect(worker.signals.deleteLater)

        # Reserve the controller before dispatch so Refresh cannot replace it.
        self._piezo_operations_in_flight.add(side)
        self._update_piezo_action(side)
        if not do_connect:
            self._sync_alignment_hardware()

        QThreadPool.globalInstance().start(worker)

    def _update_piezo_action(self, side: str):
        """Render truthful connection state with the CT400/PM5020 menu icon convention."""
        action = self.piezo_connect_left_action if side == "left" else self.piezo_connect_right_action
        piezo = self.piezo_left if side == "left" else self.piezo_right
        title = side.capitalize()
        connected = piezo is not None and piezo.is_connected()
        if side in self._piezo_operations_in_flight:
            text = f"{'Disconnecting' if connected else 'Connecting'} {title}..."
            icon, enabled = "spinner.svg", False
        elif self._piezo_discovery_pending:
            text, icon, enabled = f"Finding {title} Piezo...", "spinner.svg", False
        elif piezo is None:
            text, icon, enabled = f"{title} Piezo (Not Found)", "connect.svg", False
        else:
            text = f"{'Disconnect' if connected else 'Connect'} {title} Piezo"
            icon, enabled = ("disconnect.svg" if connected else "connect.svg"), True
        action.setText(text)
        action.setIcon(ui_icon(icon))
        action.setChecked(connected)
        action.setEnabled(enabled and not self._shutdown_requested and not self._pending_piezo_operation_close)
        action.setStatusTip(
            "Connected to the configured controller."
            if connected
            else "Configured serial port detected; identity is verified only by an explicit Connect."
            if piezo is not None
            else "Configured serial port not detected; use Refresh Instruments after connecting hardware."
        )

    def _ct400_lease_snapshot(self):
        return next(
            (item for item in self.device_lease_registry.snapshot() if item.resource is DeviceResource.CT400),
            None,
        )

    def _pm5020_lease_snapshot(self):
        return next(
            (item for item in self.device_lease_registry.snapshot() if item.resource is DeviceResource.PM5020),
            None,
        )

    def _pm5020_is_synchronized_quarantined(self) -> bool:
        snapshot = self._pm5020_lease_snapshot()
        return (
            snapshot is not None
            and snapshot.state is LeaseState.UNCERTAIN
            and snapshot.owner == "synchronized-acquisition"
        )

    @Slot()
    def _handle_pm5020_connect_action_triggered(self) -> None:
        if self._shutdown_requested:
            self._update_pm5020_action()
            return
        panel = self.pm5020_panel
        if panel is None:
            return
        if panel._sync_active:
            self._update_pm5020_action()
            return
        if panel.can_confirm_recovery:
            panel.prompt_operator_recovery()
            self._update_pm5020_action()
            return
        if panel.is_quarantined or self._pm5020_is_synchronized_quarantined():
            panel._show_error("PM5020 is quarantined by a synchronized acquisition; confirm recovery on the SHG tab.")
            self._update_pm5020_action()
            return
        if panel._backend_state is PM5020State.DISCONNECTED:
            panel.request_connect()
        else:
            panel.request_disconnect()

    @Slot(object, str)
    def _on_pm5020_connection_status_changed(self, _state: object, _activity: str) -> None:
        self._update_pm5020_action()
        if hasattr(self, "pm5020_status_label"):
            self._refresh_global_status()

    def _update_pm5020_action(self) -> None:
        """Use the same state-dependent menu text, icon and checkmark as CT400."""
        action = getattr(self, "pm5020_connect_action", None)
        if action is None:
            return
        panel = getattr(self, "_pm5020_panel", None)
        sync_quarantined = self._pm5020_is_synchronized_quarantined()
        if panel is None:
            if sync_quarantined:
                text, icon, enabled, checked = (
                    "PM5020 Quarantined (SHG Recovery)",
                    "disconnect.svg",
                    False,
                    False,
                )
            else:
                # Deferred construction is not device unavailability. The explicit
                # Instruments action may instantiate the panel and connect later.
                text, icon, enabled, checked = "Connect PM5020", "connect.svg", True, False
        else:
            state = panel._backend_state
            activity = panel._activity
            quarantined = panel.is_quarantined
            can_recover = panel.can_confirm_recovery
            checked = state is not PM5020State.DISCONNECTED or quarantined
            if panel._shutdown_requested or activity == "Shutting down":
                text, icon, enabled = "PM5020 Shutting Down…", "spinner.svg", False
            elif panel._sync_active:
                text, icon, enabled = "PM5020 Reserved (SHG)", "spinner.svg", False
            elif sync_quarantined:
                text, icon, enabled = "PM5020 Quarantined (SHG Recovery)", "disconnect.svg", False
            elif activity in {"Connecting", "Disconnecting"} or panel._connection_request_pending:
                text = "Disconnecting PM5020…" if activity == "Disconnecting" else "Connecting PM5020…"
                icon, enabled = "spinner.svg", False
            elif can_recover:
                text, icon, enabled = "Confirm PM5020 Recovery", "disconnect.svg", True
            elif quarantined:
                text, icon, enabled = "PM5020 Quarantined (SHG Recovery)", "disconnect.svg", False
            elif state is PM5020State.DISCONNECTED:
                text, icon, enabled = "Connect PM5020", "connect.svg", True
            elif state is PM5020State.ERROR:
                text, icon, enabled = "Disconnect PM5020 (Recovery)", "disconnect.svg", True
            else:
                text, icon, enabled = "Disconnect PM5020", "disconnect.svg", True
        action.setText(text)
        action.setIcon(ui_icon(icon))
        action.setChecked(checked)
        action.setEnabled(enabled and not self._shutdown_requested)

    @Slot()
    def _handle_edfa_connect_action_triggered(self) -> None:
        """Use the Instruments menu as the sole EDFA connection entry point."""
        if self._shutdown_requested:
            self._update_edfa_action()
            return
        panel = self.edfa_panel
        if panel is None:
            return
        if panel._backend_state is EDFAState.DISCONNECTED:
            panel.request_connect()
        else:
            panel.request_disconnect()
        # A denied physical confirmation must restore the menu checkmark.
        self._update_edfa_action()

    @Slot(object, str)
    def _on_edfa_connection_status_changed(self, _state: object, _activity: str) -> None:
        self._update_edfa_action()

    @Slot(str)
    def _on_edfa_observations_changed(self, observation: str) -> None:
        """Independent, persistent left-hand status widget; do not steal showMessage."""
        label = self.edfa_observations_status_label
        label.setText(observation)
        panel = self._edfa_panel
        identity = panel._identity_text if panel is not None else ""
        resource = panel.resource_name if panel is not None and panel.backend_mode == "physical" else ""
        context = [f"Instrument: {identity}" if identity else "", f"GPIB: {resource}" if resource else ""]
        label.setToolTip("\n".join([observation, *(line for line in context if line)]))

    def _update_edfa_action(self) -> None:
        """Match the PM5020 checkmark, icon, spinner and recovery conventions."""
        action = getattr(self, "edfa_connect_action", None)
        if action is None:
            return
        panel = self._edfa_panel
        if panel is None:
            text, icon, enabled, checked = "Connect EDFA", "connect.svg", True, False
        else:
            state = panel._backend_state
            activity = panel._activity
            checked = state is not EDFAState.DISCONNECTED
            if panel._shutdown_requested:
                text, icon, enabled = "EDFA Shutting Down…", "spinner.svg", False
            elif panel._operation_pending or activity in {"Connecting", "Disconnecting"}:
                text = "Disconnecting EDFA…" if activity == "Disconnecting" else "Connecting EDFA…"
                icon, enabled = "spinner.svg", False
            elif state is EDFAState.DISCONNECTED:
                text, icon, enabled = "Connect EDFA", "connect.svg", True
            elif state is EDFAState.ERROR:
                text, icon, enabled = "Disconnect EDFA (Recovery)", "disconnect.svg", True
            else:
                text, icon, enabled = "Disconnect EDFA", "disconnect.svg", True
        action.setText(text)
        action.setIcon(ui_icon(icon))
        action.setChecked(checked)
        action.setEnabled(enabled and not self._shutdown_requested)

    def _alignment_hardware_transition_blocked(self) -> bool:
        panel = getattr(self, "_alignment_tab", None)
        return bool(
            self._ct400_operation_state is CT400OperationState.ALIGNMENT
            or (panel is not None and (panel._active_mode is not None or panel._ct400_operation_state == "ALIGNMENT"))
        )

    def _sync_alignment_hardware(self):
        """Keep the alignment panel bound only to currently usable hardware."""
        panel = getattr(self, "_alignment_tab", None)
        if panel is None:
            return
        panel.set_start_authorizer(self._is_alignment_operation_authorized)
        if self._alignment_hardware_transition_blocked():
            panel._update_control_availability()
            return
        ready = (
            self.ct400_device is not None
            and self.piezo_left is not None
            and self.piezo_right is not None
            and self.piezo_left.is_connected()
            and self.piezo_right.is_connected()
            and not self._piezo_operations_in_flight
            and not self._pending_piezo_operation_close
            and not self._alignment_hardware_transition_blocked()
        )
        if ready:
            panel.set_hardware(self.ct400_device, self.piezo_left, self.piezo_right)
        else:
            panel.clear_hardware()

    def _ct400_lease_available_for_new_operation(self) -> bool:
        """Preflight the shared CT400 owner before dispatching native work."""
        ct400_snapshot = self._ct400_lease_snapshot()
        return (
            not self._shutdown_requested
            and self._ct400_operation_state is CT400OperationState.IDLE
            and self._ct400_operation_lease is None
            and not self._ct400_scan_state_uncertain
            and ct400_snapshot is not None
            and ct400_snapshot.owner is None
        )

    def _is_alignment_operation_authorized(self) -> bool:
        """Authorize alignment only for simulation or the explicitly connected physical input."""
        dialog = self._ct400_campaign_dialog
        if dialog is not None and dialog.active:
            return False
        if not self._ct400_lease_available_for_new_operation():
            return False
        if self._ct400_scan_state_uncertain or self._ct400_recovery_disconnect_completed:
            return False
        device = self.ct400_device
        if is_simulated_ct400(device):
            return (
                self._ct400_is_configured_simulation()
                and self.alignment_tab is not None
                and self.alignment_tab.ct400 is device
            )
        if not is_non_simulated_ct400(device) or self.alignment_tab is None or self.alignment_tab.ct400 is not device:
            return False
        captured_input = self._ct400_connected_laser_input
        if (
            not self._ct400_connection_configured
            or captured_input is None
            or captured_input is not self._ct400_cleanup_laser_input
        ):
            return False
        try:
            selected_input = LaserInput(self.alignment_tab.input_port_combo.currentData())
        except (TypeError, ValueError):
            return False
        return selected_input is captured_input

    @Slot(str)
    def _on_piezo_connection_success(self, side: str):
        logger.info(f"{side.capitalize()} Piezo connected successfully.")
        self._complete_piezo_operation(side)
        self.statusBar().showMessage(f"{side.capitalize()} Piezo connected.", 3000)

    @Slot(str)
    def _on_piezo_disconnection_success(self, side: str):
        logger.info(f"{side.capitalize()} Piezo disconnected.")
        self._complete_piezo_operation(side)
        self.statusBar().showMessage(f"{side.capitalize()} Piezo disconnected.", 3000)

    @Slot(str, str)
    def _on_piezo_connection_failed(self, side: str, error_message: str):
        logger.error(f"Failed to connect {side} piezo: {error_message}")
        self._complete_piezo_operation(side)
        if self._shutdown_requested or self._pending_piezo_operation_close:
            logger.error("Suppressing %s Piezo Error modal during shutdown: %s", side, error_message)
            self.statusBar().showMessage(f"{side.capitalize()} piezo error during shutdown: {error_message}", 0)
            return
        QMessageBox.critical(self, f"{side.capitalize()} Piezo Error", f"Operation failed: {error_message}")

    def _complete_piezo_operation(self, side: str) -> bool:
        """Release one side's operation ownership and refresh dependent UI."""
        was_in_flight = side in self._piezo_operations_in_flight
        if was_in_flight:
            self._piezo_operations_in_flight.remove(side)
        self._update_piezo_action(side)
        if self._pending_piezo_operation_close:
            if self._alignment_tab is not None:
                self._alignment_tab.clear_hardware()
            if was_in_flight:
                self._resume_close_after_piezo_operation()
        else:
            self._sync_alignment_hardware()
        return was_in_flight

    def _resume_close_after_piezo_operation(self):
        """Schedule close only after all piezo workers release their controllers."""
        if self.shutdown_coordinator.notify_work_finished(
            PendingCloseFlag.PIEZO_OPERATION,
            still_busy=bool(self._piezo_operations_in_flight),
        ):
            QTimer.singleShot(0, self, self.close)

    @Slot(str, str)
    def _on_ct400_status_updated(self, state_name: str, message: str):
        """Updates the status bar from the CT400 init worker."""
        try:
            state = CT400Status[state_name.upper()]
        except KeyError:
            state = CT400Status.UNKNOWN

        self._update_ct400_visuals(state=state, message=message)

    @Slot(int, str, str)
    def _on_ct400_attempt_status_updated(self, attempt_id: int, state_name: str, message: str):
        if attempt_id != self._active_ct400_init_attempt_id or self._shutdown_requested or self._pending_init_close:
            logger.debug("Ignoring stale CT400 initialization status for attempt %s.", attempt_id)
            return
        self._on_ct400_status_updated(state_name, message)

    @Slot(AbstractCT400)
    def _on_ct400_initialized(self, device: AbstractCT400):
        """
        Receives the initialized CT400 device (real or dummy) from the worker.
        This slot is now responsible for populating the rest of the UI
        that depends on the CT400.
        """
        logger.info(f"CT400 initialization finished. Received device: {type(device)}")
        ct400_snapshot = self._ct400_lease_snapshot()
        if (
            device is not self.ct400_device
            and ct400_snapshot is not None
            and ct400_snapshot.owner == "synchronized-acquisition"
        ):
            self._defer_ct400_device_replacement(device)
            return
        if device is not self.ct400_device and self._ct400_operation_state in (
            CT400OperationState.CONNECTING,
            CT400OperationState.DISCONNECTING,
            CT400OperationState.SCANNING,
            CT400OperationState.MONITORING,
        ):
            logger.warning("Deferring CT400 replacement until the active operation releases its device.")
            self._defer_ct400_device_replacement(device)
            return
        if device is not self.ct400_device and self._ct400_device_has_unresolved_laser_state():
            self._defer_ct400_device_replacement(device)
            self._apply_pending_ct400_device_replacement()
            return
        if self._alignment_hardware_transition_blocked() and device is not self.ct400_device:
            logger.warning("Ignoring CT400 replacement while alignment owns the current hardware.")
            if is_non_simulated_ct400(device):
                try:
                    device.close()
                except Exception:
                    logger.exception("Could not release rejected CT400 resources.")
            return
        old_device = self.ct400_device
        self.ct400_device = device
        if old_device is not device:
            self._ct400_connection_operation_token += 1
            self._ct400_connected_laser_input = None
            self._ct400_cleanup_laser_input = None
            self._ct400_connection_configured = False
            self._ct400_scan_state_uncertain = False
            self._ct400_uncertain_reason = ""
            self._ct400_recovery_input_matches = True
            self._ct400_recovery_disconnect_completed = False

        # Now that the device exists, pass it to the control panels
        is_configured_simulation = self._ct400_is_configured_simulation() and is_simulated_ct400(self.ct400_device)
        if self._control_panel is not None:
            self._control_panel.set_instrument(self.ct400_device, simulated=is_configured_simulation)
        self.histogram_control.set_instrument(self.ct400_device, simulated=is_configured_simulation)

        # Update UI visuals based on whether the device is real or dummy
        is_real_ct400 = is_non_simulated_ct400(self.ct400_device)
        is_simulated_device = is_configured_simulation and is_simulated_ct400(self.ct400_device)
        # DummyCT400 exposes the same scan interface and is safe to operate in
        # development mode. Keep it unavailable to connection controls, but
        # allow scans and label their results as simulated below.
        self._set_scan_connected_laser_input(None)
        self.histogram_control.set_connected_laser_input(None)
        if is_simulated_device:
            if self._control_panel is not None:
                self._control_panel.on_instrument_connected(True)
            self.histogram_control.on_instrument_connected(True)

        if old_device is not None and old_device is not device and is_non_simulated_ct400(old_device):
            try:
                old_device.close()
            except Exception:
                logger.exception("Could not close replaced CT400 device.")

        if is_real_ct400:
            self._update_ct400_visuals(state=CT400Status.DISCONNECTED, message="CT400 Ready (Disconnected)")
        else:
            # The status was already set to UNAVAILABLE by the worker's error
            pass

        if is_simulated_device:
            self._refresh_global_status()

        self._sync_alignment_hardware()

    def _ct400_device_has_unresolved_laser_state(self) -> bool:
        return bool(
            self._ct400_scan_state_uncertain
            or self._ct400_connection_configured
            or self._ct400_cleanup_laser_input is not None
            or self._ct400_connected_laser_input is not None
            or self.is_ct400_connected_state
        )

    def _ct400_is_configured_simulation(self) -> bool:
        return self.config.instruments.ct400_backend == "simulation"

    def _defer_ct400_device_replacement(self, device: AbstractCT400):
        previous = self._pending_ct400_device_replacement
        if previous is not None and previous is not device and is_non_simulated_ct400(previous):
            try:
                previous.close()
            except Exception:
                logger.exception("Could not close superseded pending CT400 device.")
        self._pending_ct400_device_replacement = device
        if self._ct400_operation_state is CT400OperationState.IDLE:
            self._ct400_connection_operation_token += 1
            self._ct400_connected_laser_input = None
            self._set_scan_connected_laser_input(None)
            self.histogram_control.set_connected_laser_input(None)
            if self._ct400_scan_state_uncertain:
                if self._ct400_recovery_disconnect_completed:
                    state = CT400Status.RECOVERY_CONFIRMATION_REQUIRED
                    message = (
                        "Recovery Disconnect command returned; it does not independently confirm physical "
                        "safe-state. Follow the approved procedure, then explicitly confirm safe-state."
                    )
                else:
                    state = CT400Status.SCAN_STATE_UNCERTAIN
                    message = "CT400 scan state is uncertain; use operator-controlled recovery before replacement."
                self._update_ct400_visuals(state, message)
            elif self._ct400_cleanup_laser_input is not None:
                self._update_ct400_visuals(
                    CT400Status.DISCONNECT_UNCONFIRMED,
                    f"Replacement pending; disconnect the previously configured input "
                    f"{self._ct400_cleanup_laser_input.name} first.",
                )
            else:
                self._update_ct400_visuals(
                    CT400Status.DISCONNECT_UNCONFIRMED,
                    "CT400 state is uncertain and its configured input is unknown. "
                    "Follow the approved laboratory safe-state procedure.",
                )

    def _apply_pending_ct400_device_replacement(self):
        replacement = self._pending_ct400_device_replacement
        ct400_snapshot = self._ct400_lease_snapshot()
        if (
            replacement is None
            or self._ct400_operation_state is not CT400OperationState.IDLE
            or ct400_snapshot is None
            or ct400_snapshot.owner is not None
        ):
            return
        if self._ct400_device_has_unresolved_laser_state():
            self._defer_ct400_device_replacement(replacement)
            return
        self._pending_ct400_device_replacement = None
        self._on_ct400_initialized(replacement)

    def _begin_lazy_init(self):
        """Starts all slow hardware initializations on background threads."""
        if self._shutdown_requested or self._lazy_init_started:
            return
        self._lazy_init_started = True
        logger.info("Starting lazy initialization of hardware...")

        # Optional piezo discovery is passive and only starts when a port is
        # configured. Hardware-free installations should launch without a task.
        if any(
            binding.strip()
            for binding in (
                self.config.instruments.piezo_left_serial,
                self.config.instruments.piezo_right_serial,
                self.config.instruments.piezo_left_usb_serial,
                self.config.instruments.piezo_right_usb_serial,
            )
        ):
            self._init_piezos_lazy()

        # CT400 initialization remains asynchronous.
        self._init_ct400_lazy()

        # Start the proprietary Vimba system only when a physical camera is
        # explicitly configured. Simulated cameras use the same panel workflow
        # and remain available on driver-free development machines.
        needs_vimba = any(cam.enabled and cam.backend == "vimba" for cam in self.config.cameras.values())
        if needs_vimba:
            # SDK startup can take seconds and MUST NOT run on the Qt GUI thread.
            # Camera workers start only after the startup worker has fully retired.
            self._start_vimbasystem()
        else:
            self._init_cameras_lazy()

    def _init_ct400_lazy(self):
        """Start one owned CT400 initialization attempt on a background thread."""
        if not self.shutdown_coordinator.can_admit_init:
            logger.info("Skipping CT400 initialization while application close is pending.")
            return
        if self._active_ct400_init_attempt_id is not None:
            logger.info("CT400 initialization is already in progress; suppressing duplicate attempt.")
            return
        if (
            self._ct400_operation_state is not CT400OperationState.IDLE
            or self._ct400_device_has_unresolved_laser_state()
            or self._alignment_hardware_transition_blocked()
        ):
            self.statusBar().showMessage("Resolve the current CT400 operation or recovery state before retrying.", 5000)
            return
        self._ct400_init_attempt_id += 1
        attempt_id = self._ct400_init_attempt_id
        self._active_ct400_init_attempt_id = attempt_id
        logger.info("Starting lazy initialization of CT400...")
        worker = CT400InitWorker(config=self.config)
        terminal_outcome: list[CT400InitOutcome | None] = [None]
        worker.initialization_completed.connect(
            lambda outcome: terminal_outcome.__setitem__(0, outcome),
            Qt.ConnectionType.DirectConnection,
        )
        self._ct400_init_worker_attempts[id(worker)] = attempt_id
        worker.status_updated.connect(self._on_ct400_init_worker_status_updated)
        task = TaskRunner(worker)
        self.ct400_task = task
        self._ct400_init_thread_contexts[id(task.worker_thread)] = (attempt_id, task, terminal_outcome)
        task.worker_thread.finished.connect(self._on_ct400_init_worker_thread_finished)
        self._track_init_task(task)
        self._update_ct400_retry_action()
        task.start()

    @Slot(str, str)
    def _on_ct400_init_worker_status_updated(self, state: str, message: str) -> None:
        """Forward background CT400 init status updates on the GUI thread."""
        sender = self.sender()
        attempt_id = self._ct400_init_worker_attempts.get(id(sender)) if sender is not None else None
        if attempt_id is None:
            return
        self._ct400_attempt_status.emit(attempt_id, state, message)

    @Slot()
    def _on_ct400_init_worker_thread_finished(self) -> None:
        """Relay CT400 init thread completion via a receiver-bound GUI slot."""
        sender = self.sender()
        context = self._ct400_init_thread_contexts.pop(id(sender), None) if sender is not None else None
        if context is None:
            return
        attempt_id, task, terminal_outcome = context
        self._ct400_init_worker_attempts.pop(id(task.worker), None)
        self._ct400_init_task_finished.emit(attempt_id, task, terminal_outcome[0])

    @Slot(int, object, object)
    def _on_ct400_init_task_finished(self, attempt_id: int, task=None, outcome: CT400InitOutcome | None = None):
        """Transfer an outcome only after its worker thread has released ownership."""
        if task is None:
            return
        if attempt_id <= self._ct400_latest_finished_attempt_id:
            self._dispose_unowned_ct400_candidate(outcome.device if outcome is not None else None)
            return
        if attempt_id != self._active_ct400_init_attempt_id:
            logger.warning("Ignoring CT400 completion for inactive attempt %s.", attempt_id)
            self._dispose_unowned_ct400_candidate(outcome.device if outcome is not None else None)
            return
        if self.ct400_task is task:
            self.ct400_task = None
        self._ct400_latest_finished_attempt_id = attempt_id
        if outcome is None:
            outcome = CT400InitOutcome(
                device=None,
                state_name="UNAVAILABLE",
                message="CT400 initialization ended without a terminal result. Retry is available.",
            )
        if self._shutdown_requested or self._pending_init_close:
            self._dispose_unowned_ct400_candidate(outcome.device)
            self._active_ct400_init_attempt_id = None
            self._update_ct400_retry_action()
            return
        if outcome.device is None:
            try:
                terminal_state = CT400Status[outcome.state_name.upper()]
            except KeyError:
                terminal_state = CT400Status.UNAVAILABLE
            self._update_ct400_visuals(terminal_state, outcome.message)
        else:
            if outcome.state_name.upper() == "UNAVAILABLE":
                self._update_ct400_visuals(CT400Status.UNAVAILABLE, outcome.message)
            self._on_ct400_initialized(outcome.device)
            if outcome.state_name.upper() == "SIMULATED":
                self.statusBar().showMessage(outcome.message, 5000)
        self._active_ct400_init_attempt_id = None
        self._update_ct400_retry_action()

    def _dispose_unowned_ct400_candidate(self, device: AbstractCT400 | None) -> None:
        if device is None or not is_non_simulated_ct400(device) or self._ct400_device_is_owned(device):
            return
        if device in self._ct400_disposed_candidates:
            return
        self._ct400_disposed_candidates.add(device)
        try:
            device.close()
        except Exception:
            logger.exception("Could not release an unowned stale CT400 initialization result.")

    def _ct400_device_is_owned(self, device: AbstractCT400) -> bool:
        if device is self.ct400_device or device is self._pending_ct400_device_replacement:
            return True
        for panel in (self._control_panel, self.histogram_control, self._alignment_tab):
            if panel is not None and getattr(panel, "ct400", None) is device:
                return True
        return False

    def _update_ct400_retry_action(self) -> None:
        action = getattr(self, "ct400_retry_action", None)
        if action is None:
            return
        eligible_device = self.ct400_device is None or is_simulated_ct400(self.ct400_device)
        physical_backend = self.config.instruments.ct400_backend != "simulation"
        allowed = (
            eligible_device
            and physical_backend
            and self._active_ct400_init_attempt_id is None
            and not self._shutdown_requested
            and not self._pending_init_close
            and self._ct400_operation_state is CT400OperationState.IDLE
            and not self._ct400_device_has_unresolved_laser_state()
            and not self._alignment_hardware_transition_blocked()
        )
        action.setEnabled(allowed)

    @Slot()
    def _retry_ct400_initialization(self) -> None:
        if not self.shutdown_coordinator.can_admit_init:
            logger.info("Ignoring CT400 retry while application close is pending.")
            return
        if not (self.ct400_device is None or is_simulated_ct400(self.ct400_device)):
            self.statusBar().showMessage("CT400 is already initialized; retry is unavailable.", 5000)
            return
        if self._active_ct400_init_attempt_id is not None:
            self.statusBar().showMessage("CT400 initialization is already in progress.", 5000)
            return
        if (
            self._ct400_operation_state is not CT400OperationState.IDLE
            or self._ct400_device_has_unresolved_laser_state()
            or self._alignment_hardware_transition_blocked()
        ):
            self.statusBar().showMessage("Resolve the current CT400 operation or recovery state before retrying.", 5000)
            return
        self._update_ct400_visuals(CT400Status.UNKNOWN, "Operator requested CT400 initialization retry.")
        self._init_ct400_lazy()

    def _init_piezos_lazy(self):
        """Initializes the Piezo controllers on a background thread."""
        if not self.shutdown_coordinator.can_admit_piezo_init:
            if not self._shutdown_requested:
                logger.info("Skipping piezo initialization while application close is pending.")
            return
        if self._piezo_operations_in_flight:
            logger.info("Skipping piezo discovery while a piezo connection operation is active.")
            return
        if self._alignment_hardware_transition_blocked():
            logger.info("Skipping piezo discovery while alignment owns the hardware.")
            return
        if self.piezo_task is not None and self.piezo_task.worker_thread.isRunning():
            logger.info("Skipping duplicate piezo discovery while another task is running.")
            return
        logger.info("Starting passive discovery of configured Piezo serial ports...")
        self._piezo_discovery_pending = True
        self._update_piezo_action("left")
        self._update_piezo_action("right")

        worker = PiezoInitWorker(config=self.config.instruments)

        # Connect specific data signals
        worker.piezos_initialized.connect(self._on_piezos_initialized)
        worker.initialization_failed.connect(self._on_piezo_init_failed)

        # TaskRunner owns the worker and thread for this one-shot operation.
        task = TaskRunner(worker)
        self.piezo_task = task
        self._piezo_init_thread_tasks[id(task.worker_thread)] = task
        task.worker_thread.finished.connect(self._on_piezo_init_worker_thread_finished)
        self._track_init_task(task)
        task.start()

    def _track_init_task(self, task: TaskRunner):
        """Own an initialization task until its thread reaches its final boundary."""
        self._init_tasks.add(task)
        self._tracked_init_thread_tasks[id(task.worker_thread)] = task
        task.worker_thread.finished.connect(self._on_tracked_init_worker_thread_finished)

    @Slot()
    def _on_piezo_init_worker_thread_finished(self) -> None:
        sender = self.sender()
        task = self._piezo_init_thread_tasks.pop(id(sender), None) if sender is not None else None
        if task is not None:
            self._piezo_init_task_finished.emit(task)

    @Slot()
    def _on_tracked_init_worker_thread_finished(self) -> None:
        sender = self.sender()
        task = self._tracked_init_thread_tasks.pop(id(sender), None) if sender is not None else None
        if task is not None:
            self._init_task_thread_finished.emit(task)

    @Slot(object)
    def _on_init_task_thread_finished(self, task):
        """Release exactly the initialization task whose thread finished."""
        if task not in self._init_tasks:
            return
        self._init_tasks.remove(task)
        if self.shutdown_coordinator.notify_work_finished(
            PendingCloseFlag.INIT,
            still_busy=bool(self._init_tasks),
        ):
            logger.info("All initialization tasks finished; resuming deferred application close.")
            QTimer.singleShot(0, self, self.close)

    @Slot(object)
    def _on_piezo_init_task_finished(self, task):
        """Clear only the piezo task whose thread just finished."""
        if self.piezo_task is task:
            self.piezo_task = None

    def _start_vimbasystem(self):
        """Start the proprietary Vimba SDK off the GUI thread.

        A Vimba context is published to MainWindow only at the final QThread
        boundary, never while native startup/discovery is still in progress.
        """
        if self._shutdown_requested or self._pending_init_close:
            return
        if self.vmb_instance is not None or self._vimba_init_task is not None:
            logger.info("VmbSystem already active or startup in progress.")
            return
        if not VIMBA_AVAILABLE:
            logger.warning("Vimba camera support is not installed; physical cameras are unavailable.")
            self._init_cameras_lazy()
            return

        logger.info("Scheduling asynchronous VmbSystem startup...")
        worker = VimbaSystemInitWorker(VmbSystem.get_instance)
        outcome_holder: list[VimbaSystemInitOutcome | None] = [None]
        # Collect the immutable result synchronously on the emitting thread.
        # A queued result callback may otherwise be processed after finished,
        # racing closeEvent's native-resource cleanup.
        worker.initialization_completed.connect(
            lambda outcome: outcome_holder.__setitem__(0, outcome),
            Qt.ConnectionType.DirectConnection,
        )
        task = TaskRunner(worker)
        self._vimba_init_task = task
        # This task has a dedicated terminal handler: it must adopt the native
        # context BEFORE removing the task from the close-defer ownership set.
        self._init_tasks.add(task)
        self._vimba_init_thread_contexts[id(task.worker_thread)] = (task, outcome_holder)
        task.worker_thread.finished.connect(self._on_vimba_init_worker_thread_finished)
        task.start()

    @Slot()
    def _on_vimba_init_worker_thread_finished(self) -> None:
        sender = self.sender()
        context = self._vimba_init_thread_contexts.pop(id(sender), None) if sender is not None else None
        if context is None:
            return
        task, outcome_holder = context
        self._vimba_init_thread_finished.emit(task, outcome_holder[0])

    @Slot(object, object)
    def _on_vimba_init_thread_finished(self, task: TaskRunner, outcome: VimbaSystemInitOutcome | None):
        """Adopt an initialized SDK context only after the worker thread exits."""
        if task is not self._vimba_init_task:
            logger.warning("Ignoring stale VmbSystem initialization result.")
            return
        self._vimba_init_task = None
        if outcome is not None and outcome.instance is not None:
            self.vmb_instance = outcome.instance
            logger.info("VmbSystem startup completed; system context is active.")
        else:
            message = outcome.error if outcome is not None else "Startup worker returned no result"
            logger.error("VmbSystem unavailable: %s", message)
            self.statusBar().showMessage("Vimba X startup failed; physical cameras are unavailable.", 10000)

        # Do not remove this ownership guard earlier: a close requested during
        # the native SDK call must still defer camera and VmbSystem teardown.
        self._init_tasks.discard(task)
        if not self.shutdown_coordinator.can_admit_init:
            if self.shutdown_coordinator.notify_work_finished(
                PendingCloseFlag.INIT,
                still_busy=bool(self._init_tasks),
            ):
                QTimer.singleShot(0, self, self.close)
            return
        self._init_cameras_lazy()

    def _cleanup_vimbasystem(self):
        """Exits the VimbaSystem context cleanly."""
        if self.vmb_instance:
            logger.info("Attempting to exit VmbSystem...")
            try:
                self.vmb_instance.__exit__(None, None, None)
                logger.info("VmbSystem exited successfully.")
            except VmbSystemError:
                logger.exception("Failed to exit VmbSystem")
            except Exception as e:
                logger.critical(f"Unexpected error exiting VmbSystem: {e}", exc_info=True)
            finally:
                self.vmb_instance = None

    def _load_defaults_from_config(self):
        """Load default values from config into UI elements."""
        logger.debug("Loading UI defaults from configuration...")
        try:
            if self._control_panel is not None:
                self._load_scan_defaults_from_config()
            if hasattr(self, "histogram_control") and self.histogram_control:
                self.histogram_control.load_defaults_from_config(self.config)
        except Exception:
            logger.exception("Error loading defaults from config")
            self.statusBar().showMessage("Error loading defaults from config", 5000)

    def _load_scan_defaults_from_config(self) -> None:
        """Populate scan-only defaults without resetting the monitor UI."""
        panel = self._control_panel
        if panel is None:
            return
        panel.load_defaults_from_config(self.config)
        enabled = set(self.settings.scan_detectors())
        for detector, checkbox in panel.scan_detector_cbs.items():
            checkbox.setChecked(detector.value in enabled)

    def _synchronize_new_scan_panel(self) -> None:
        """Replay passive CT400 state when a scan view is opened later."""
        panel = self._control_panel
        if panel is None:
            return
        simulated = self._ct400_is_configured_simulation() and is_simulated_ct400(self.ct400_device)
        if self.ct400_device is not None:
            panel.set_instrument(self.ct400_device, simulated=simulated)
        panel.set_connected_laser_input(
            self._ct400_connected_laser_input,
            configured_speed_nm_s=self._ct400_connected_speed_nm_s,
        )
        if simulated:
            panel.on_instrument_connected(True)
        panel.set_ct400_operation_state(self._current_ct400_display_operation())

    def _current_ct400_display_operation(self) -> str:
        """Reflect an active synchronized reservation in views opened later."""
        shg = self._shg_tab
        if shg is not None and shg.has_lease_request:
            return "SYNCHRONIZED"
        return self._ct400_operation_state.name

    def _connect_scan_signals(self) -> None:
        """Connect scan signals only once, after deferred widget construction."""
        plot, panel = self._plot_widget, self._control_panel
        if plot is None or panel is None:
            return
        plot.open_scan_requested.connect(self._open_scan_file)
        plot.add_scan_requested.connect(self._add_scan_to_plot)
        plot.scan_export_idle.connect(self._resume_close_after_scan_export)
        panel.set_lease_start_authorizer(self._ct400_lease_available_for_new_operation)
        panel.set_unsaved_acquisition_checker(self._has_unsaved_scan_acquisition)
        panel.scan_data_ready.connect(self._handle_scan_data)
        panel.operation_started.connect(self._handle_ct400_scan_started)
        panel.operation_finished.connect(self._handle_ct400_scan_finished)
        panel.scan_safety_uncertain.connect(self._handle_ct400_scan_safety_uncertain)
        panel.scan_warning.connect(lambda message: self.statusBar().showMessage(message, 10000))

    def _set_scan_connected_laser_input(self, laser_input: LaserInput | None, **kwargs) -> None:
        if self._control_panel is not None:
            self._control_panel.set_connected_laser_input(laser_input, **kwargs)

    def _init_ui(self):
        """Constructs the main user interface of the application."""
        logger.debug("Initializing UI...")
        self.setWindowTitle(self.config.app_name)
        self.setMinimumSize(1200, 800)

        try:
            screen = QApplication.primaryScreen().availableGeometry()
            width_ratio = self.config.ui.initial_width_ratio
            height_ratio = self.config.ui.initial_height_ratio
            self.resize(int(screen.width() * width_ratio), int(screen.height() * height_ratio))
        except Exception as e:  # noqa: BLE001  # Preserve best-effort platform and hardware cleanup.
            logger.warning(f"Could not set initial size based on screen: {e}")
            self.resize(1280, 850)

        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(5, 5, 5, 5)
        main_layout.setSpacing(5)
        self._cinema_mode = False
        self.cinema_mode_banner = QFrame(central_widget)
        self.cinema_mode_banner.setObjectName("cinemaModeBanner")
        self.cinema_mode_banner.setStyleSheet(CINEMA_MODE_BANNER_STYLE)
        banner_layout = QHBoxLayout(self.cinema_mode_banner)
        banner_layout.setContentsMargins(8, 3, 8, 3)
        banner_layout.setSpacing(8)
        self.cinema_mode_banner_label = QLabel(
            "Cinema Mode active — press Esc, F11, or double-click a camera to restore controls.",
            self.cinema_mode_banner,
        )
        self.exit_cinema_mode_btn = QPushButton("Exit Cinema Mode", self.cinema_mode_banner)
        self.exit_cinema_mode_btn.setObjectName("exitCinemaModeButton")
        self.exit_cinema_mode_btn.clicked.connect(self.exit_cinema_mode)
        banner_layout.addWidget(self.cinema_mode_banner_label)
        banner_layout.addStretch(1)
        banner_layout.addWidget(self.exit_cinema_mode_btn)
        self.cinema_mode_banner.hide()
        main_layout.addWidget(self.cinema_mode_banner)
        self._cinema_mode_escape_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._cinema_mode_escape_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._cinema_mode_escape_shortcut.setEnabled(False)
        self._cinema_mode_escape_shortcut.activated.connect(self.exit_cinema_mode)
        splitter = QSplitter(Qt.Orientation.Vertical)
        self.main_splitter = splitter
        splitter.setHandleWidth(6)
        splitter.setChildrenCollapsible(False)
        self.camera_container = QWidget()
        cam_layout = QHBoxLayout(self.camera_container)
        self.camera_layout = cam_layout
        cam_layout.setContentsMargins(0, 0, 0, 0)
        cam_layout.setSpacing(5)
        self.control_container = QWidget()
        control_layout = QVBoxLayout(self.control_container)  # Update variable name usage here too
        control_layout.setContentsMargins(0, 0, 0, 0)
        control_layout.setSpacing(5)
        self.tab_widget = ActivePageTabWidget()
        self.tab_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        control_layout.addWidget(self.tab_widget)
        splitter.addWidget(self.camera_container)
        splitter.addWidget(self.control_container)
        initial_cam_height = int(self.height() * 0.6)
        splitter.setSizes([initial_cam_height, self.height() - initial_cam_height])
        main_layout.addWidget(splitter)

        self.second_tab = QWidget()
        second_tab_layout = QHBoxLayout(self.second_tab)
        self.histogram_control = HistogramControlPanel(None, self.config)
        hist_detector_keys = [cb.text() for cb in self.histogram_control.detector_cbs]
        self.histogram_widget = HistogramWidget(self.histogram_control, hist_detector_keys)
        self.histogram_plot_container = QWidget()
        self.histogram_plot_layout = QVBoxLayout(self.histogram_plot_container)
        self.histogram_plot_layout.setContentsMargins(0, 0, 0, 0)
        self.histogram_plot_layout.setSpacing(4)
        self.histogram_plot_layout.addWidget(self.histogram_widget, stretch=1)
        second_tab_layout.addWidget(self.histogram_control, stretch=0)
        second_tab_layout.addWidget(self.histogram_plot_container, stretch=1)
        self.tab_widget.addTab(self.second_tab, "Power Monitor")

        # Keep real Power Monitor usable without constructing inactive views.
        # MATLAB is owned by MainWindow and prewarms independently.
        for label in ("Wavelength Scan", "Auto Alignment", "Thorlabs PM5020", "IPG EDFA", "SHG (Simulation)"):
            index = self.tab_widget.count()
            placeholder = QWidget(self.tab_widget)
            placeholder.setObjectName(f"DeferredTab{index}")
            placeholder_layout = QVBoxLayout(placeholder)
            loading = QLabel(f"Select {label} to initialize this view", placeholder)
            loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
            placeholder_layout.addWidget(loading)
            self._lazy_tab_placeholders[index] = placeholder
            self.tab_widget.addTab(placeholder, label)
        self.tab_widget.setCurrentIndex(0)

        status_bar = QStatusBar()
        status_bar.setStyleSheet(GLOBAL_STATUS_BAR_STYLE)
        self.setStatusBar(status_bar)
        self.edfa_observations_status_label = QLabel(
            "EDFA [SIM]: Disconnected"
            if self.config.instruments.edfa_backend == "simulation"
            else "EDFA [GPIB]: Disconnected"
        )
        self.edfa_observations_status_label.setObjectName("edfaObservationsStatusLabel")
        self.edfa_observations_status_label.setToolTip(self.edfa_observations_status_label.text())
        self.edfa_observations_status_label.setMinimumWidth(150)
        self.edfa_observations_status_label.setContentsMargins(6, 0, 4, 0)
        self.edfa_observations_status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        # First, expanding permanent widget sits to the left of instrument indicators,
        # and stays visible when other operations use temporary status messages.
        self.statusBar().addPermanentWidget(self.edfa_observations_status_label, 1)
        self.ct400_status_label = QLabel("CT400: Initializing...")
        self.ct400_status_label.setObjectName(ID_CT400_STATUS_LABEL)
        self.statusBar().addPermanentWidget(self.ct400_status_label)
        self.cameras_status_label = QLabel("Cameras: Initializing")
        self.pm5020_status_label = QLabel("PM5020: Disconnected")
        self.matlab_status_label = QLabel("MATLAB: Idle")
        self.activity_status_label = QLabel("Activity: Idle")
        for label, name in (
            (self.cameras_status_label, "camerasStatusLabel"),
            (self.pm5020_status_label, "pm5020StatusLabel"),
            (self.matlab_status_label, "matlabStatusLabel"),
            (self.activity_status_label, "activityStatusLabel"),
        ):
            label.setObjectName(name)
            label.setMargin(4)
            self.statusBar().addPermanentWidget(label)
        self.statusBar().showMessage("Ready.", 3000)

        self._create_menus()

        self.log_console = LogConsole(parent=self)
        self.log_console_dock = QDockWidget("Log Console", self)
        self.log_console_dock.setObjectName("LogConsoleDock")
        self.log_console_dock.setWidget(self.log_console)
        self.log_console_dock.setMinimumHeight(100)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.log_console_dock)
        self.log_console_dock.setFloating(True)
        self.log_console_dock.hide()
        self.application_icon_action = QAction("Application Icon…", self)
        self.application_icon_action.setObjectName("applicationIconAction")
        self.application_icon_action.setStatusTip("Choose the icon shown by IOPanel while it is running")
        self.application_icon_action.triggered.connect(self._show_appearance_dialog)
        self.view_menu.addAction(self.application_icon_action)
        self.log_console_action = QAction("Log Console", self)
        self.log_console_action.setCheckable(True)
        self.log_console_action.setShortcut("F12")
        self.log_console_action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self.log_console_action.triggered.connect(self._toggle_log_console)
        self.log_console_dock.visibilityChanged.connect(self.log_console_action.setChecked)
        self.view_menu.addAction(self.log_console_action)

        self.cinema_mode_action = QAction("Cinema Mode", self)
        self.cinema_mode_action.setObjectName("cinemaModeAction")
        self.cinema_mode_action.setCheckable(True)
        self.cinema_mode_action.setShortcut(QKeySequence("F11"))
        self.cinema_mode_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.cinema_mode_action.setStatusTip(
            "Hide lower control tabs and status bar for unobstructed camera view (Esc or F11 to exit)"
        )
        self.cinema_mode_action.triggered.connect(self.set_cinema_mode)
        self.view_menu.addAction(self.cinema_mode_action)

        self._update_ct400_visuals(state=CT400Status.UNKNOWN, message="Initializing...")
        self._refresh_global_status()
        self.tab_widget.currentChanged.connect(self._on_lazy_tab_selected)
        logger.debug("UI Initialization finished.")

    @property
    def first_tab(self) -> QWidget:
        self._ensure_lazy_tab(1)
        assert self._first_tab is not None
        return self._first_tab

    @property
    def control_panel(self) -> CT400ControlPanel:
        self._ensure_lazy_tab(1)
        assert self._control_panel is not None
        return self._control_panel

    @property
    def plot_widget(self) -> PlotWidget:
        self._ensure_lazy_tab(1)
        assert self._plot_widget is not None
        return self._plot_widget

    @property
    def alignment_tab(self) -> AlignmentPanel:
        self._ensure_lazy_tab(2)
        assert self._alignment_tab is not None
        return self._alignment_tab

    @property
    def pm5020_panel(self) -> PM5020Panel:
        self._ensure_lazy_tab(3)
        assert self._pm5020_panel is not None
        return self._pm5020_panel

    @property
    def edfa_panel(self) -> EDFAReadOnlyPanel:
        self._ensure_lazy_tab(4)
        assert self._edfa_panel is not None
        return self._edfa_panel

    @property
    def shg_tab(self) -> SimulatedSHGPanel:
        self._ensure_lazy_tab(5)
        assert self._shg_tab is not None
        return self._shg_tab

    @Slot(int)
    def _on_lazy_tab_selected(self, index: int) -> None:
        if index in self._lazy_tab_placeholders and not self._shutdown_requested:
            self._ensure_lazy_tab(index)

    def _ensure_lazy_tab(self, index: int) -> None:
        """Construct an inactive panel once on the GUI thread when requested.

        Replacing the placeholder never changes tab indices. Qt signals are
        blocked only during tab replacement, avoiding recursive initialization.
        Shared hardware owners remain on MainWindow and are not recreated.
        Imports follow the same per-tab boundary; dispatch by index so registering
        one panel never imports its inactive siblings.
        """
        if index not in self._lazy_tab_placeholders or self._constructing_lazy_tab:
            return
        if self._shutdown_requested:
            return
        # SHG's existing simulation owner uses the PM5020 worker. Initialize
        # that dependency on demand *before* entering the construction guard;
        # otherwise the nested property access would find no PM5020 panel.
        if index == 5 and self._pm5020_panel is None:
            self._ensure_lazy_tab(3)
        self._constructing_lazy_tab = True
        placeholder = self._lazy_tab_placeholders[index]
        panel = None
        try:
            if index == 1:
                container = QWidget(self.tab_widget)
                panel = container
                layout = QHBoxLayout(container)
                scan_panel = CT400ControlPanel(self.shared_scan_settings, None, self.config, parent=container)
                scan_plot = PlotWidget(
                    self.shared_scan_settings,
                    parent=container,
                    settings=self.settings,
                    matlab_engine_manager=self.matlab_engine_manager,
                )
                layout.addWidget(scan_panel, stretch=0)
                layout.addWidget(scan_plot, stretch=1)
            elif index == 2:
                from ui.alignment_panel import AlignmentPanel

                panel = AlignmentPanel(None, None, None, self, config=self.config)
            elif index == 3:
                from ui.pm5020_panel import PM5020Panel

                panel = PM5020Panel(
                    self,
                    backend_mode=self.config.instruments.pm5020_backend,
                    resource_name=self.config.instruments.pm5020_resource_name,
                    wrapper_path=self.config.instruments.pm5020_wrapper_path,
                    dll_path=self.config.instruments.pm5020_dll_path,
                    wrapper_sha256=self.config.instruments.pm5020_wrapper_sha256,
                    lease_registry=self.device_lease_registry,
                    settings=self.settings,
                )
                panel.connection_status_changed.connect(self._on_pm5020_connection_status_changed)
                panel.shutdown_complete.connect(self._resume_close_after_pm5020)
                panel.shutdown_timeout.connect(self._on_pm5020_shutdown_timeout)
            elif index == 4:
                from ui.edfa_panel import EDFAReadOnlyPanel

                edfa_options = self.config.instruments
                panel = EDFAReadOnlyPanel(
                    self,
                    backend_mode=edfa_options.edfa_backend,
                    resource_name=edfa_options.edfa_gpib_resource_name,
                    timeout_ms=edfa_options.edfa_gpib_timeout_ms,
                    write_termination=edfa_options.edfa_gpib_write_termination,
                    read_termination=edfa_options.edfa_gpib_read_termination,
                )
                panel.shutdown_complete.connect(self._resume_close_after_edfa)
                panel.shutdown_timeout.connect(self._on_edfa_shutdown_timeout)
                panel.connection_status_changed.connect(self._on_edfa_connection_status_changed)
                panel.observations_changed.connect(self._on_edfa_observations_changed)
            elif index == 5:
                from ui.shg_synchronized_panel import SimulatedSHGPanel

                panel = SimulatedSHGPanel(self)
            else:
                return

            if index == 1:
                # Fully initialize the scan graph while it is still owned by
                # this temporary container and the placeholder remains intact.
                self._first_tab = container
                self._control_panel = scan_panel
                self._plot_widget = scan_plot
                self._load_scan_defaults_from_config()
                self._connect_scan_signals()
                self._synchronize_new_scan_panel()
                if self.matlab_engine_manager.state is MatlabEngineState.READY:
                    scan_plot._on_matlab_engine_ready()
                self._update_scan_import_actions()

            # Keep the widget inactive until fully constructed and registered.
            current = self.tab_widget.currentIndex()
            label = self.tab_widget.tabText(index)
            with QSignalBlocker(self.tab_widget):
                # Qt can select the next page when removing the current tab,
                # even if currentChanged is blocked. Select the replacement
                # *before* removing the placeholder to avoid a transient
                # alignment/OpenGL showEvent on a neighboring tab.
                self.tab_widget.insertTab(index, panel, label)
                if current == index:
                    self.tab_widget.setCurrentIndex(index)
                self.tab_widget.removeTab(index + 1)
                self.tab_widget.setCurrentIndex(current)
            self._lazy_tab_placeholders.pop(index)
            placeholder.deleteLater()
            # The replacement was performed with tab signals blocked. Refresh
            # the selected page's minimum so the camera splitter can shrink.
            self.tab_widget.updateGeometry()
            if index == 2:
                alignment_panel = cast("AlignmentPanel", panel)
                self._alignment_tab = alignment_panel
                alignment_panel.alignment_safety_uncertain.connect(self._handle_ct400_scan_safety_uncertain)
                alignment_panel.operation_started.connect(self._handle_alignment_operation_started)
                alignment_panel.operation_finished.connect(self._handle_alignment_operation_finished)
                alignment_panel.set_ct400_operation_state(self._current_ct400_display_operation())
                self._sync_alignment_hardware()
            elif index == 3:
                self._pm5020_panel = cast("PM5020Panel", panel)
                self._update_pm5020_action()
                self._refresh_global_status()
            elif index == 4:
                self._edfa_panel = cast("EDFAReadOnlyPanel", panel)
                self._update_edfa_action()
            elif index == 5:
                self._shg_tab = cast("SimulatedSHGPanel", panel)
        except Exception:
            logger.exception("Could not construct deferred tab %d", index)
            # A constructor failure leaves the placeholder selected, and a
            # later tab switch can retry. Never report a half-built panel ready.
            if index == 1:
                self._first_tab = None
                self._control_panel = None
                self._plot_widget = None
            if panel is not None:
                panel.deleteLater()
            if index in self._lazy_tab_placeholders:
                loading = placeholder.findChild(QLabel)
                if loading is not None:
                    loading.setText("View initialization failed; switch away and back to retry")
            raise
        finally:
            self._constructing_lazy_tab = False

    def _set_application_icon(self, icon_id: str) -> None:
        """Apply the chosen icon to this window and Qt's application default."""
        icon = application_icon(icon_id)
        self._application_icon_id = icon_id
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.setWindowIcon(icon)
        self.setWindowIcon(icon)

    @Slot(str)
    def _select_application_icon(self, icon_id: str) -> None:
        """Apply and persist a menu selection without touching hardware state."""
        if icon_id not in self.settings.APPLICATION_ICON_IDS:
            return
        if icon_id == self._application_icon_id:
            return
        self.settings.set_application_icon(icon_id)
        self._set_application_icon(icon_id)

    @Slot()
    def _show_appearance_dialog(self) -> None:
        if self._shutdown_requested:
            return
        from ui.appearance_dialog import AppearanceDialog

        dialog = AppearanceDialog(self._application_icon_id, self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and not self._shutdown_requested:
                self._select_application_icon(dialog.selected_icon_id)
        finally:
            dialog.deleteLater()

    @Slot(object, object)
    def _on_piezos_initialized(self, piezo_left: AbstractPiezo | None, piezo_right: AbstractPiezo | None):
        self._piezo_discovery_pending = False
        logger.info("MainWindow: passive Piezo serial discovery finished.")
        if self._shutdown_requested or self._pending_init_close:
            logger.info("Ignoring late piezo discovery results during application shutdown.")
            for side, candidate in (("left", piezo_left), ("right", piezo_right)):
                if candidate is not None and candidate is not self.piezo_left and candidate is not self.piezo_right:
                    try:
                        if candidate.is_connected():
                            candidate.disconnect()
                    except Exception:
                        logger.exception("Failed to disconnect late %s piezo candidate during shutdown", side)
            return
        if self._alignment_hardware_transition_blocked():
            logger.warning("Ignoring piezo discovery results while alignment owns the current hardware.")
            return
        for side, candidate in (("left", piezo_left), ("right", piezo_right)):
            existing = self.piezo_left if side == "left" else self.piezo_right
            if side in self._piezo_operations_in_flight:
                logger.warning("Ignoring %s discovery result while its controller operation is active.", side)
                continue
            if existing is not None and existing.is_connected():
                selected = existing
            else:
                selected = candidate
            if side == "left":
                self.piezo_left = selected
            else:
                self.piezo_right = selected
            self._update_piezo_action(side)
        self._sync_alignment_hardware()

    @Slot(bool)
    def set_cinema_mode(self, enabled: bool) -> None:
        """Show or hide the lower control tabs and status bar with clear exit affordances."""
        enabled = bool(enabled)
        self._cinema_mode = enabled
        self.control_container.setVisible(not enabled)
        self.statusBar().setVisible(not enabled)
        self.cinema_mode_banner.setVisible(enabled)
        self._cinema_mode_escape_shortcut.setEnabled(enabled)
        if hasattr(self, "cinema_mode_action"):
            with QSignalBlocker(self.cinema_mode_action):
                self.cinema_mode_action.setChecked(enabled)
        logger.debug("Cinema Mode %s", "Enabled" if enabled else "Disabled")

    @Slot()
    def toggle_cinema_mode(self) -> None:
        """Toggles the visibility of the bottom control section."""
        self.set_cinema_mode(not self._cinema_mode)

    @Slot()
    def exit_cinema_mode(self) -> None:
        """Restore controls and status bar when Cinema Mode is active."""
        if self._cinema_mode:
            self.set_cinema_mode(False)

    @override
    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._cinema_mode:
            self.exit_cinema_mode()
            event.accept()
            return
        super().keyPressEvent(event)

    @Slot(bool)
    def _toggle_log_console(self, visible: bool) -> None:
        self.log_console_dock.setVisible(visible)
        if visible:
            self.log_console_dock.raise_()
            self.log_console_dock.activateWindow()

    @Slot(str)
    def _on_piezo_init_failed(self, error_message: str):
        self._piezo_discovery_pending = False
        logger.error("Piezo discovery unavailable: %s", error_message)
        if self._shutdown_requested or self._pending_init_close:
            logger.info("Ignoring late piezo discovery failure UI update during shutdown.")
            return
        # Piezo hardware is optional. Avoid a modal error on ordinary startup;
        # details remain in the log console, with explicit Refresh available.
        self.statusBar().showMessage("Piezo discovery unavailable; see Log Console or Refresh Instruments.", 5000)
        self._update_piezo_action("left")
        self._update_piezo_action("right")
        self._sync_alignment_hardware()

    def _update_ct400_visuals(self, state: CT400Status, message: str | None = None):
        """Updates all UI elements related to the CT400 connection status.

        This centralizes the logic for updating the menu action, status bar label,
        and main status message based on the device's state.

        Args:
            state: The new CT400Status to reflect in the UI.
            message: An optional message to display in the status bar.
        """
        action = getattr(self, "ct400_connect_action", None)
        label = getattr(self, "ct400_status_label", None)
        if not action or not label:
            return

        action_enabled, action_checked = True, False

        state_map = {
            CT400Status.CONNECTED: ("Disconnect CT400", "disconnect.svg", True, True),
            CT400Status.DISCONNECTED: ("Connect CT400", "connect.svg", True, False),
            CT400Status.CONNECTING: ("Connecting...", "spinner.svg", False, True),
            CT400Status.DISCONNECTING: ("Disconnecting...", "spinner.svg", False, False),
            CT400Status.ERROR: ("Connect CT400 (Error)", "connect.svg", True, False),
            CT400Status.DISCONNECT_UNCONFIRMED: ("Disconnect CT400 (Retry)", "disconnect.svg", True, True),
            CT400Status.SCAN_STATE_UNCERTAIN: ("Disconnect CT400 (Recovery)", "disconnect.svg", True, True),
            CT400Status.RECOVERY_CONFIRMATION_REQUIRED: ("Confirm CT400 Safe State", "check.svg", True, False),
            CT400Status.UNAVAILABLE: ("CT400 Unavailable", "laser.svg", False, False),
            CT400Status.UNKNOWN: ("CT400 Initializing", "spinner.svg", False, False),
        }

        text, icon, action_enabled, action_checked = state_map[state]
        action.setText(text)
        action.setIcon(ui_icon(icon))
        self._ct400_visual_state = state
        action.setEnabled(
            action_enabled
            and not self._shutdown_requested
            and is_non_simulated_ct400(self.ct400_device)
            and self._ct400_operation_state is CT400OperationState.IDLE
            and (state is not CT400Status.DISCONNECT_UNCONFIRMED or self._ct400_cleanup_laser_input is not None)
            and (
                state is not CT400Status.SCAN_STATE_UNCERTAIN
                or (self._ct400_cleanup_laser_input is not None and self._ct400_recovery_input_matches)
            )
            and (
                state is not CT400Status.RECOVERY_CONFIRMATION_REQUIRED
                or (self._ct400_cleanup_laser_input is not None and self._ct400_recovery_input_matches)
            )
        )
        action.setChecked(action_checked)

        self._render_status_label(
            label,
            format_ct400_status(
                state,
                simulated=self._ct400_is_configured_simulation() and is_simulated_ct400(self.ct400_device),
                operation=self._ct400_operation_state,
            ),
        )

        if message:
            timeout = 5000 if state in [CT400Status.CONNECTED, CT400Status.DISCONNECTED, CT400Status.ERROR] else 0
            self.statusBar().showMessage(message, timeout)

        alignment_panel = getattr(self, "_alignment_tab", None)
        if alignment_panel is not None:
            alignment_panel._update_control_availability()

        if state == CT400Status.ERROR:
            self._ct400_error_reset_timer.start(3000)
        elif self._ct400_error_reset_timer.isActive():
            self._ct400_error_reset_timer.stop()

        self.is_ct400_connected_state = state == CT400Status.CONNECTED
        self._refresh_global_status()
        self._update_ct400_retry_action()

    @staticmethod
    def _render_status_label(label: QLabel, status) -> None:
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

    def _refresh_global_status(self) -> None:
        """Render compact status from existing lifecycle owners without device reads."""
        if not hasattr(self, "cameras_status_label"):
            return
        self._render_status_label(
            self.ct400_status_label,
            format_ct400_status(
                getattr(self, "_ct400_visual_state", CT400Status.UNKNOWN),
                simulated=self._ct400_is_configured_simulation() and is_simulated_ct400(self.ct400_device),
                operation=self._ct400_operation_state,
            ),
        )
        camera_states = []
        for identifier, config in self.config.cameras.items():
            if not config.enabled:
                continue
            if not identifier or identifier.startswith("PUT_"):
                camera_states.append(CameraStatus.UNAVAILABLE)
                continue
            panel = self.camera_panels.get(identifier)
            if panel is None:
                camera_states.append(CameraStatus.INITIALIZING)
            elif panel._recovery_active or identifier in self._camera_recovery_tasks:
                camera_states.append(CameraStatus.RECOVERING)
            elif panel.camera is None or panel._camera_error_active or panel._recovery_failed:
                camera_states.append(CameraStatus.UNAVAILABLE)
            elif config.backend == "simulation":
                camera_states.append(CameraStatus.SIMULATED)
            elif panel.camera.is_streaming:
                camera_states.append(CameraStatus.STREAMING)
            else:
                camera_states.append(CameraStatus.UNAVAILABLE)
        self._render_status_label(self.cameras_status_label, format_cameras_status(camera_states))
        panel = self._pm5020_panel
        pm_snapshot = self._pm5020_lease_snapshot()
        pm_quarantined = (
            panel.is_quarantined
            if panel is not None
            else (pm_snapshot is not None and pm_snapshot.state is LeaseState.UNCERTAIN)
        )
        if panel is not None:
            state, activity, simulated, resource = (
                panel._backend_state,
                "Recovery required" if pm_quarantined and not panel._shutdown_requested else panel._activity,
                panel.backend_mode == "simulation",
                panel.resource_name,
            )
        else:
            state, activity, simulated, resource = (
                PM5020State.DISCONNECTED,
                "Recovery required" if pm_quarantined else "",
                self.config.instruments.pm5020_backend == "simulation",
                self.config.instruments.pm5020_resource_name,
            )
        self._render_status_label(
            self.pm5020_status_label,
            format_pm5020_status(state, activity=activity, simulated=simulated, resource=resource),
        )
        self._render_status_label(self.matlab_status_label, format_matlab_status(self.matlab_engine_manager.state))
        self._render_status_label(self.activity_status_label, format_activity_status(self._ct400_operation_state))

    @Slot()
    def _reset_ct400_error_visuals(self):
        """Return an error status to disconnected while owned by this window."""
        state = (
            CT400Status.SCAN_STATE_UNCERTAIN
            if self._ct400_scan_state_uncertain
            else CT400Status.DISCONNECT_UNCONFIRMED
            if self._ct400_device_has_unresolved_laser_state()
            else CT400Status.DISCONNECTED
        )
        message = (
            "Scan state is uncertain. Use operator-controlled recovery."
            if state is CT400Status.SCAN_STATE_UNCERTAIN
            else "Error occurred. Ready to retry disconnect."
            if state is CT400Status.DISCONNECT_UNCONFIRMED
            else "Error occurred. Ready to connect."
        )
        self._update_ct400_visuals(state, message)

    def _create_menus(self):
        """Creates the main menu bar and all its actions."""
        logger.debug("Creating menus...")
        menu_bar = self.menuBar()

        file_menu = self.file_menu = menu_bar.addMenu("&File")
        self.open_scan_action = QAction("Open Scan...", self)
        self.open_scan_action.setObjectName("openScanAction")
        self.open_scan_action.setStatusTip("Open a saved IOPanel schema-v2 scan for offline plotting")
        self.open_scan_action.triggered.connect(self._open_scan_file)
        file_menu.addAction(self.open_scan_action)
        self.add_scan_action = QAction("Add Scan to Plot...", self)
        self.add_scan_action.setObjectName("addScanToPlotAction")
        self.add_scan_action.setStatusTip("Add a saved IOPanel schema-v2 scan as a separate plot overlay")
        self.add_scan_action.triggered.connect(self._add_scan_to_plot)
        file_menu.addAction(self.add_scan_action)
        file_menu.addSeparator()
        exit_action = QAction(ui_icon("exit.svg"), "E&xit", self)
        exit_action.setStatusTip("Exit the application")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        # Create top-level menus in conventional desktop order. View actions
        # are populated once the dock widgets exist later in _init_ui.
        self.view_menu = menu_bar.addMenu("&View")
        self.instrument_menu = menu_bar.addMenu("&Instruments")
        # --- NEW: Refresh Action ---
        refresh_action = QAction(ui_icon("refresh.svg"), "Refresh Instruments", self)
        refresh_action.setStatusTip("Scan for newly connected CT400 or Piezo devices")
        refresh_action.triggered.connect(self._on_refresh_instruments_triggered)
        self.instrument_menu.addAction(refresh_action)
        self.ct400_retry_action = QAction("Retry CT400 Initialization", self)
        self.ct400_retry_action.setObjectName("retryCT400InitializationAction")
        self.ct400_retry_action.setStatusTip("Retry physical CT400 initialization without scanning other instruments")
        self.ct400_retry_action.triggered.connect(self._retry_ct400_initialization)
        self.instrument_menu.addAction(self.ct400_retry_action)
        self._update_ct400_retry_action()
        self.instrument_menu.addSeparator()
        # ---------------------------
        self.ct400_connect_action = QAction(self)
        self.ct400_connect_action.setCheckable(True)
        self.ct400_connect_action.setStatusTip("Connect/Disconnect CT400 device")
        self.ct400_connect_action.triggered.connect(self._handle_ct400_connect_action_triggered)
        self.instrument_menu.addAction(self.ct400_connect_action)

        self.pm5020_connect_action = QAction("Connect PM5020", self)
        self.pm5020_connect_action.setObjectName("pm5020ConnectAction")
        self.pm5020_connect_action.setCheckable(True)
        self.pm5020_connect_action.setStatusTip("Connect or disconnect the configured PM5020 backend")
        self.pm5020_connect_action.triggered.connect(self._handle_pm5020_connect_action_triggered)
        self.instrument_menu.addAction(self.pm5020_connect_action)

        self.edfa_connect_action = QAction("Connect EDFA", self)
        self.edfa_connect_action.setObjectName("edfaConnectAction")
        self.edfa_connect_action.setCheckable(True)
        self.edfa_connect_action.setStatusTip("Connect or disconnect the read-only IPG EDFA backend")
        self.edfa_connect_action.triggered.connect(self._handle_edfa_connect_action_triggered)
        self.instrument_menu.addAction(self.edfa_connect_action)

        self.cameras_menu = menu_bar.addMenu("&Cameras")
        discover_action = QAction("Discover Cameras...", self)
        discover_action.setStatusTip("List all available Vimba cameras and their IDs")
        discover_action.triggered.connect(self._show_camera_discovery_dialog)
        self.cameras_menu.addAction(discover_action)

        self.piezo_connect_left_action = QAction("Connect Left Piezo", self)
        self.piezo_connect_left_action.setObjectName("connectLeftPiezoAction")
        self.piezo_connect_left_action.setCheckable(True)
        self.piezo_connect_left_action.triggered.connect(lambda: self.connect_piezo("left"))
        self.instrument_menu.addAction(self.piezo_connect_left_action)

        self.piezo_connect_right_action = QAction("Connect Right Piezo", self)
        self.piezo_connect_right_action.setObjectName("connectRightPiezoAction")
        self.piezo_connect_right_action.setCheckable(True)
        self.piezo_connect_right_action.triggered.connect(lambda: self.connect_piezo("right"))
        self.instrument_menu.addAction(self.piezo_connect_right_action)
        self.piezo_config_action = QAction("Configure Piezo Controllers…", self)
        self.piezo_config_action.setObjectName("configurePiezoControllersAction")
        self.piezo_config_action.setStatusTip("Inspect USB identities and prepare explicit Left/Right bindings")
        self.piezo_config_action.triggered.connect(self._show_piezo_configuration)
        self.instrument_menu.addAction(self.piezo_config_action)
        self._update_piezo_action("left")
        self._update_piezo_action("right")
        self.instrument_menu.addSeparator()
        calibration_action = QAction("CT400 ETA Calibration…", self)
        calibration_action.setObjectName("ct400EtaCalibrationAction")
        calibration_action.setStatusTip("Preview and configure a supervised CT400 calibration campaign")
        calibration_action.triggered.connect(self._show_ct400_calibration)
        self.instrument_menu.addAction(calibration_action)
        supervised_calibration_action = QAction("CT400 ETA Campaign (Supervised)…", self)
        supervised_calibration_action.setObjectName("ct400SupervisedCampaignAction")
        supervised_calibration_action.setStatusTip("Operator-supervised CT400 ETA campaign; no unattended execution")
        supervised_calibration_action.triggered.connect(self._show_ct400_supervised_campaign)
        self.instrument_menu.addAction(supervised_calibration_action)
        self._update_scan_import_actions()
        self._update_pm5020_action()
        self._update_edfa_action()

        help_menu = self.help_menu = menu_bar.addMenu("&Help")
        third_party_notices_action = QAction("&Third-Party Notices…", self)
        third_party_notices_action.setObjectName("thirdPartyNoticesAction")
        third_party_notices_action.setStatusTip("View third-party open-source licenses and font notices")
        third_party_notices_action.triggered.connect(self._show_third_party_notices_dialog)
        self.third_party_notices_action = third_party_notices_action
        help_menu.addAction(third_party_notices_action)
        help_menu.addSeparator()
        about_action = QAction("&About", self)
        about_action.setStatusTip("Show application information")
        about_action.triggered.connect(self._show_about_dialog)
        self.about_action = about_action
        help_menu.addAction(about_action)
        logger.debug("Menus created.")

    @Slot()
    def _show_piezo_configuration(self) -> None:
        """Passive metadata viewer; saving hardware identity remains explicit in config.ini."""
        if self._shutdown_requested:
            return
        from ui.piezo_configuration_dialog import PiezoConfigurationDialog

        dialog = PiezoConfigurationDialog(self.config.instruments, self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    @Slot()
    def _show_ct400_calibration(self) -> None:
        """Open calibration planning without claiming or operating the instrument."""
        if self._shutdown_requested:
            return
        enabled_detectors = tuple(
            detector.name for detector, checkbox in self.control_panel.scan_detector_cbs.items() if checkbox.isChecked()
        )
        from ui.ct400_calibration_dialog import CT400CalibrationDialog

        dialog = CT400CalibrationDialog(self.config, self, enabled_detectors)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    @Slot()
    def _show_ct400_supervised_campaign(self) -> None:
        """Open one modeless session; ordinary Connect remains under operator control."""
        if self._shutdown_requested:
            return
        dialog = self._ct400_campaign_dialog
        if dialog is not None:
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            return
        from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog

        dialog = CT400SupervisedCampaignDialog(self)
        self._ct400_campaign_dialog = dialog
        dialog.finished.connect(self._handle_ct400_supervised_campaign_finished)
        dialog.show()

    @Slot(int)
    def _handle_ct400_supervised_campaign_finished(self, _result: int) -> None:
        sender = self.sender()
        if sender is None:
            return
        self._on_ct400_supervised_campaign_closed(cast("CT400SupervisedCampaignDialog", sender))

    def _on_ct400_supervised_campaign_closed(self, dialog: CT400SupervisedCampaignDialog) -> None:
        if dialog.active:
            logger.warning("Ignoring premature CT400 campaign close while calibration ownership is still held.")
            return
        if self._ct400_campaign_dialog is dialog:
            self._ct400_campaign_dialog = None
            self.set_ct400_next_connect_speed_override(None)
        dialog.deleteLater()

    def effective_ct400_next_connect_speed_nm_s(self) -> int:
        """Return the explicit next-Connect speed override if active, else config default."""
        if self._ct400_next_connect_speed_override_nm_s is not None:
            return self._ct400_next_connect_speed_override_nm_s
        return int(self.config.scan_defaults.speed_nm_s)

    def set_ct400_next_connect_speed_override(self, speed_nm_s: int | None) -> None:
        """Stage or clear an in-memory speed for the next ordinary CT400 Connect without mutating AppConfig."""
        if speed_nm_s is None:
            self._ct400_next_connect_speed_override_nm_s = None
            return
        if isinstance(speed_nm_s, bool) or not isinstance(speed_nm_s, int) or not 1 <= speed_nm_s <= 100:
            raise ValueError("CT400 next Connect speed override must be an integer between 1 and 100 nm/s.")
        self._ct400_next_connect_speed_override_nm_s = speed_nm_s

    @Slot()
    def _open_scan_file(self) -> None:
        """Open a saved scan as the current foreground measurement."""
        self.tab_widget.setCurrentIndex(1)
        self._import_scan(add_overlay=False)

    @Slot()
    def _add_scan_to_plot(self) -> None:
        """Add a saved scan without replacing the current measurement or reference."""
        self.tab_widget.setCurrentIndex(1)
        self._import_scan(add_overlay=True)

    def _import_scan(self, *, add_overlay: bool) -> None:
        """Shared schema-v2 file selection, validation, and parsing path."""
        mode = "Add Scan to Plot" if add_overlay else "Open Scan"
        if self._scan_import_shutdown_in_progress():
            return
        if self._scan_import_task is not None:
            self.statusBar().showMessage("A saved scan is already loading.", 5000)
            return
        if self._scan_import_is_blocked():
            self.statusBar().showMessage("Wait for the CT400 scan to finish before importing a saved scan.", 5000)
            return
        filename, _selected_filter = QFileDialog.getOpenFileName(
            self,
            mode,
            str(self.settings.directory("Paths/scan_import")),
            "IOPanel CSV (*.csv);;IOPanel MATLAB Data (*.mat)",
        )
        if not filename:
            return
        if self._scan_import_shutdown_in_progress() or self._scan_import_task is not None:
            return
        if self._scan_import_is_blocked():
            self.statusBar().showMessage(
                "The CT400 scan started while the file dialog was open; import cancelled.", 5000
            )
            return
        # Keep every dialog and plot operation on the GUI thread. Only the
        # validated schema-v2 file parse runs on a worker-owned QThread.
        self._scan_import_context = (
            add_overlay,
            mode,
            filename,
            self.plot_widget.current_measurement,
            self._scan_import_generation,
        )
        self._scan_import_outcome = None
        self._scan_import_thread_stopped = False
        worker = ScanImportWorker(filename, loader=load_scan)
        task = TaskRunner(worker)
        # Keep the native QThread owned by this GUI object until Qt processes
        # its deferred deleteLater, even after the Python TaskRunner reference
        # is cleared on the queued thread-finished notification.
        task.worker_thread.setParent(self)
        task_id = id(task)
        self._owned_scan_import_tasks[task_id] = task
        task.worker_thread.destroyed.connect(
            lambda _obj=None, key=task_id: self._owned_scan_import_tasks.pop(key, None)
        )
        self._scan_import_task = task
        worker.outcome.connect(self._on_scan_import_parsed, Qt.ConnectionType.QueuedConnection)
        task.worker_thread.finished.connect(self._on_scan_import_thread_finished, Qt.ConnectionType.QueuedConnection)
        self._update_scan_import_actions()
        self.statusBar().showMessage(f"Reading {filename}…", 0)
        task.start()

    @Slot(object)
    def _on_scan_import_parsed(self, outcome: ScanImportOutcome) -> None:
        self._scan_import_outcome = outcome
        self._complete_scan_import_if_ready()

    @Slot()
    def _on_scan_import_thread_finished(self) -> None:
        self._scan_import_thread_stopped = True
        self._complete_scan_import_if_ready()

    def _complete_scan_import_if_ready(self) -> None:
        # Qt does not promise queued outcome/thread-finished delivery order.
        if self._scan_import_task is None or not self._scan_import_thread_stopped:
            return
        outcome = self._scan_import_outcome
        if outcome is None:
            return
        context = self._scan_import_context
        self._scan_import_task = None
        self._scan_import_context = None
        self._scan_import_outcome = None
        self._scan_import_thread_stopped = False
        self._update_scan_import_actions()
        if self.shutdown_coordinator.is_pending(PendingCloseFlag.SCAN_IMPORT):
            if self.shutdown_coordinator.notify_work_finished(PendingCloseFlag.SCAN_IMPORT):
                QTimer.singleShot(0, self, self.close)
            return
        if context is None or self._scan_import_shutdown_in_progress():
            return
        add_overlay, mode, filename, original_measurement, original_generation = context
        if (
            self._scan_import_is_blocked()
            or original_generation != self._scan_import_generation
            or self.plot_widget.current_measurement is not original_measurement
        ):
            self.statusBar().showMessage("A scan changed while the file was loading; import cancelled.", 5000)
            return
        if outcome.error is not None:
            if outcome.unexpected:
                logger.error("Unexpected scan import failure for %s: %s", filename, outcome.error)
                QMessageBox.warning(self, f"Could Not {mode}", f"The scan could not be read: {outcome.error}")
            else:
                logger.warning("Rejected imported scan %s: %s", filename, outcome.error)
                QMessageBox.warning(self, f"Could Not {mode}", outcome.error)
            return
        scan = outcome.scan
        if scan is None:
            logger.error("Scan parser returned no result for %s", filename)
            QMessageBox.warning(self, f"Could Not {mode}", "The scan parser returned no result.")
            return
        self._apply_imported_scan(scan, add_overlay=add_overlay)

    def _apply_imported_scan(self, scan, *, add_overlay: bool) -> None:
        """Complete parsed imports exclusively on the Qt GUI thread."""
        if add_overlay:
            if not self.plot_widget.add_imported_overlay(scan):
                self.statusBar().showMessage("Overlay already present or the overlay limit was reached.", 5000)
                return
            self.settings.set_directory("Paths/scan_import", scan.source_path.parent)
            self.statusBar().showMessage(f"Added overlay {scan.source_path.name}", 5000)
            return
        while self.plot_widget.has_unsaved_acquisition():
            existing_measurement = self.plot_widget.current_measurement
            if not confirm_discard_unsaved_acquisition(
                self,
                title="Replace Unsaved Scan?",
                message=(
                    "The current acquired scan has not been successfully saved. Replace it with this imported scan?"
                ),
                context="MainWindow._apply_imported_scan",
                message_box_cls=QMessageBox,
            ):
                return
            if self._scan_import_is_blocked():
                self.statusBar().showMessage("The CT400 scan started during confirmation; import cancelled.", 5000)
                return
            if self._scan_import_shutdown_in_progress():
                return
            if self.plot_widget.current_measurement is not existing_measurement:
                continue
            break
        if self._scan_import_is_blocked():
            self.statusBar().showMessage("The CT400 scan is still completing; import cancelled.", 5000)
            return
        if self._scan_import_shutdown_in_progress():
            return
        if not self.plot_widget.set_imported_scan(scan):
            QMessageBox.warning(self, "Could Not Plot Scan", "The scan was read but its traces could not be plotted.")
            return
        self.settings.set_directory("Paths/scan_import", scan.source_path.parent)
        self.statusBar().showMessage(f"Imported {scan.source_path.name}", 5000)

    def _scan_import_is_blocked(self) -> bool:
        """Keep imports blocked until the scan worker lifecycle has fully unwound."""
        panel = self._control_panel
        return (
            getattr(self, "_ct400_operation_state", None) is CT400OperationState.SCANNING
            or bool(getattr(panel, "scanning", False))
            or getattr(panel, "scan_thread", None) is not None
        )

    def _update_scan_import_actions(self) -> None:
        enabled = (
            self._scan_import_task is None
            and not self._scan_import_is_blocked()
            and not self._scan_import_shutdown_in_progress()
        )
        action = getattr(self, "open_scan_action", None)
        if action is not None:
            action.setEnabled(enabled)
        action = getattr(self, "add_scan_action", None)
        if action is not None:
            action.setEnabled(enabled)
        plot_widget = self._plot_widget
        if plot_widget is not None and hasattr(plot_widget, "load_btn"):
            plot_widget.load_btn.setEnabled(enabled)

    def _scan_import_shutdown_in_progress(self) -> bool:
        coordinator = getattr(self, "shutdown_coordinator", None)
        if coordinator is not None:
            return coordinator.is_shutdown_in_progress
        return any(bool(getattr(self, name, False)) for name in _LEGACY_SHUTDOWN_FLAG_NAMES)

    @Slot()
    def _on_refresh_instruments_triggered(self):
        """
        Manually triggers discovery for Piezos and CT400.
        Useful if instruments were turned on after the GUI started.
        """
        logger.info("Manual Instrument Refresh requested.")
        if self._shutdown_requested or self._pending_init_close:
            logger.info("Ignoring instrument refresh while application close is pending.")
            return
        if self._pending_piezo_operation_close:
            logger.info("Ignoring instrument refresh while piezo operation shutdown is pending.")
            return
        if self._alignment_hardware_transition_blocked():
            self.statusBar().showMessage("Stop alignment before refreshing instruments.", 5000)
            return
        self.statusBar().showMessage("Scanning for instruments...", 3000)

        # 1. Refresh Piezos
        # We always try to find piezos if requested, unless a scan is already running.
        piezo_task = self.piezo_task
        if self._piezo_operations_in_flight:
            logger.info("Skipping piezo discovery while a piezo connection operation is active.")
        elif piezo_task is not None and piezo_task.worker_thread.isRunning():
            logger.info("Piezo discovery already running. Skipping.")
        else:
            self._init_piezos_lazy()

        # 2. Refresh CT400
        # Only try to re-initialize CT400 if we are currently using a Dummy device
        # or if no device is set. We don't want to kill a live connection.
        is_dummy = is_simulated_ct400(self.ct400_device)
        is_none = self.ct400_device is None

        if is_dummy or is_none:
            ct400_task = self.ct400_task
            if ct400_task is not None and ct400_task.worker_thread.isRunning():
                logger.info("CT400 init already running. Skipping.")
            else:
                logger.info("Current CT400 is Dummy/None. Re-scanning for real hardware...")
                self._update_ct400_visuals(state=CT400Status.UNKNOWN, message="Searching for CT400...")

                self._init_ct400_lazy()
        else:
            logger.info("CT400 is already connected to real hardware. Skipping refresh.")
            self.statusBar().showMessage("CT400 connected. Scanning Piezos only...", 3000)

    def _all_camera_discovery_dialogs(self) -> list[CameraDiscoveryDialog]:
        discovery_mod = sys.modules.get("ui.discovery_dialog")
        if discovery_mod is None and not self._active_camera_discovery_dialogs:
            return []
        dialog_cls = getattr(discovery_mod, "CameraDiscoveryDialog", None)
        discovered = self.findChildren(dialog_cls) if isinstance(dialog_cls, type) else ()
        dialogs: list[CameraDiscoveryDialog] = []
        seen: set[int] = set()
        for dialog in (*tuple(self._active_camera_discovery_dialogs), *discovered):
            if not shiboken6.isValid(dialog):
                continue
            dialog_id = id(dialog)
            if dialog_id in seen:
                continue
            seen.add(dialog_id)
            dialogs.append(dialog)
        return dialogs

    def _active_camera_discovery_dialogs_running(self) -> list[CameraDiscoveryDialog]:
        return [dialog for dialog in self._all_camera_discovery_dialogs() if dialog.discovery_active]

    @Slot()
    def _on_camera_discovery_dialog_finished(self) -> None:
        sender = self.sender()
        if sender is not None:
            dialog = cast("CameraDiscoveryDialog", sender)
            self._active_camera_discovery_dialogs.discard(dialog)
            if dialog in self._retired_camera_discovery_dialogs:
                self._retired_camera_discovery_dialogs.discard(dialog)
                if shiboken6.isValid(dialog):
                    dialog.deleteLater()
        self._resume_close_after_camera_discovery()

    @Slot()
    def _resume_close_after_camera_discovery(self) -> None:
        if self.shutdown_coordinator.notify_work_finished(
            PendingCloseFlag.CAMERA_DISCOVERY,
            still_busy=bool(self._active_camera_discovery_dialogs_running()),
        ):
            QTimer.singleShot(0, self, self.close)

    @Slot()
    def _show_camera_discovery_dialog(self):
        """Shows the camera discovery dialog.

        Ensures the Vimba system is running before creating and executing the
        modal dialog to discover connected cameras.
        """
        if self._shutdown_requested:
            return
        if self.vmb_instance is None:
            QMessageBox.warning(
                self,
                "Vimba System Not Ready",
                "The Vimba API has not been initialized. Cannot discover cameras.\n"
                "Please ensure the Vimba SDK is installed correctly.",
            )
            return

        dialog: CameraDiscoveryDialog | None = None
        try:
            from ui.discovery_dialog import CameraDiscoveryDialog

            dialog = CameraDiscoveryDialog(self)
            self._active_camera_discovery_dialogs.add(dialog)
            dialog.discovery_finished.connect(self._on_camera_discovery_dialog_finished)
            dialog.exec()
        except Exception as e:
            logger.exception("Failed to create or show camera discovery dialog")
            if not self._shutdown_requested:
                QMessageBox.critical(self, "Dialog Error", f"Could not open the discovery dialog: {e}")
        finally:
            if dialog is not None and shiboken6.isValid(dialog):
                if dialog.discovery_active:
                    self._retired_camera_discovery_dialogs.add(dialog)
                    dialog.request_shutdown()
                else:
                    self._active_camera_discovery_dialogs.discard(dialog)
                    self._retired_camera_discovery_dialogs.discard(dialog)
                    dialog.deleteLater()
                    self._resume_close_after_camera_discovery()

    @Slot(bool)
    def _handle_ct400_connect_action_triggered(self, checked: bool):
        """Handles the CT400 connect/disconnect menu action.

        Starts a CT400ConnectionWorker on the global thread pool to perform
        the hardware operation without blocking the GUI. Updates the UI to
        reflect the connecting/disconnecting state.

        Args:
            checked: True if the action is toggled to a "checked" state (connect),
                     False otherwise (disconnect).
        """
        if self._shutdown_requested:
            return
        sender = self.sender()
        action = sender if isinstance(sender, QAction) else None
        if action:
            action.setEnabled(False)  # Prevent rapid re-clicks

        if self.ct400_device is None or not is_non_simulated_ct400(self.ct400_device):
            self._update_ct400_visuals(state=CT400Status.UNAVAILABLE, message="CT400 Not Initialized or Dummy.")
            if action:
                action.setChecked(False)
                action.setEnabled(False)
            return

        if self._ct400_operation_state is not CT400OperationState.IDLE:
            logger.warning("Ignoring CT400 Connect/Disconnect request while an operation is active.")
            if action:
                action.setChecked(self.is_ct400_connected_state)
                action.setEnabled(False)
            return
        # A quarantined physical scan permits only the existing explicit
        # recovery-disconnect route. A synchronized lease never authorizes
        # ordinary CT400 connect/disconnect dispatch.
        recovery_disconnect = (
            not checked and self._ct400_scan_state_uncertain and self._ct400_operation_lease is not None
        )
        if (
            not (recovery_disconnect or self._ct400_recovery_disconnect_completed)
            and not self._ct400_lease_available_for_new_operation()
        ):
            logger.warning("Rejecting CT400 connection request while device lease is occupied.")
            if action:
                action.setChecked(self.is_ct400_connected_state)
            return

        if self._ct400_recovery_disconnect_completed:
            if not checked:
                if action:
                    action.setChecked(False)
                self._update_ct400_visuals(
                    CT400Status.RECOVERY_CONFIRMATION_REQUIRED,
                    "Follow the approved laboratory safe-state procedure, then explicitly confirm it here. "
                    "The CmdLaser return alone is not confirmation.",
                )
                return
            answer = QMessageBox.question(
                self,
                "Confirm CT400 Safe State",
                "Only continue after completing the approved laboratory procedure and independently verifying "
                "the CT400 and laser are in a safe state. A successful CmdLaser return is not physical "
                "confirmation. Have you completed that procedure and verified the safe state?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                if action:
                    action.setChecked(False)
                self._update_ct400_visuals(
                    CT400Status.RECOVERY_CONFIRMATION_REQUIRED,
                    "Recovery remains unresolved. Complete the approved procedure before confirming safe-state.",
                )
                return
            if self._shutdown_requested or self._shutdown_complete or self._hardware_cleanup_complete:
                logger.info(
                    "Ignoring CT400 safe-state confirmation because application shutdown started while modal was open."
                )
                if action:
                    action.setChecked(False)
                    action.setEnabled(False)
                return
            logger.warning("Operator confirmed the approved safe-state procedure after CT400 recovery.")
            self._ct400_scan_state_uncertain = False
            self._ct400_uncertain_reason = ""
            self._ct400_recovery_disconnect_completed = False
            self._ct400_recovery_input_matches = True
            # The approved safe-state confirmation is the only path that may
            # release a quarantined CT400 lease. CmdLaser alone cannot do so.
            if self._ct400_operation_lease is not None:
                self.device_lease_registry.confirm_recovery(self._ct400_operation_lease, operator_confirmed=True)
                self._ct400_operation_lease = None
            self._ct400_connection_configured = False
            self._ct400_connected_laser_input = None
            self._ct400_cleanup_laser_input = None
            self.histogram_control.clear_safety_quarantine()
            if self._alignment_tab is not None:
                self._alignment_tab.clear_safety_quarantine()
            self._set_scan_connected_laser_input(None)
            self.histogram_control.set_connected_laser_input(None)
            self._update_ct400_visuals(
                CT400Status.DISCONNECTED,
                "Operator confirmed the approved safe-state procedure. CT400 is disconnected; Connect remains "
                "a separate explicit action.",
            )
            self._apply_pending_ct400_device_replacement()
            return

        unresolved = self._ct400_device_has_unresolved_laser_state()
        if checked and unresolved:
            if action:
                action.setChecked(True)
            state = (
                CT400Status.SCAN_STATE_UNCERTAIN
                if self._ct400_scan_state_uncertain
                else CT400Status.DISCONNECT_UNCONFIRMED
            )
            self._update_ct400_visuals(
                state,
                "Disconnect the previously configured input before connecting another input.",
            )
            return
        if not checked and unresolved and self._ct400_cleanup_laser_input is None:
            if action:
                action.setChecked(True)
            state = (
                CT400Status.SCAN_STATE_UNCERTAIN
                if self._ct400_scan_state_uncertain
                else CT400Status.DISCONNECT_UNCONFIRMED
            )
            self._update_ct400_visuals(
                state,
                "Configured input is unknown. Follow the approved laboratory safe-state procedure.",
            )
            return
        if not checked and self._ct400_scan_state_uncertain and not self._ct400_recovery_input_matches:
            if action:
                action.setChecked(True)
            self._update_ct400_visuals(
                CT400Status.SCAN_STATE_UNCERTAIN,
                "Scan input differs from the captured Connect input. Follow the approved laboratory "
                "safe-state procedure; automatic input selection is blocked.",
            )
            return
        if not checked and not unresolved:
            self._update_ct400_visuals(CT400Status.DISCONNECTED, "CT400 Ready (Disconnected)")
            return
        laser_input = LaserInput(self.config.scan_defaults.input_port) if checked else self._ct400_cleanup_laser_input
        self._ct400_connection_operation_token += 1
        token = self._ct400_connection_operation_token
        device = self.ct400_device
        connect_speed = self.effective_ct400_next_connect_speed_nm_s() if checked else None
        if checked and connect_speed is not None:
            self._ct400_pending_connect_speed = (token, connect_speed)
        worker = CT400ConnectionWorker(
            device,
            self.config,
            connect=checked,
            laser_input=laser_input,
            operation_token=token,
            connect_speed_nm_s=connect_speed,
        )
        worker.signals.setParent(self)
        # Connect handlers BEFORE deleteLater so cross-thread QObject::doActivate
        # cannot process DeferredDelete on worker.signals before queuing finished.
        worker.signals.connection_succeeded.connect(self._handle_ct400_connection_success)
        worker.signals.connection_failed.connect(self._handle_ct400_connection_failure)
        worker.signals.disconnection_succeeded.connect(self._handle_ct400_disconnection_success)
        worker.signals.disconnection_failed.connect(self._handle_ct400_disconnection_failure)
        worker.signals.finished.connect(self._handle_ct400_connection_operation_finished)
        worker.signals.finished.connect(worker.signals.deleteLater)

        self._set_ct400_operation_state(
            CT400OperationState.CONNECTING if checked else CT400OperationState.DISCONNECTING
        )
        if checked:
            self._update_ct400_visuals(state=CT400Status.CONNECTING, message="CT400: Attempting to connect...")
        else:
            self._update_ct400_visuals(state=CT400Status.DISCONNECTING, message="CT400: Disconnecting...")

        QThreadPool.globalInstance().start(worker)

    def _set_ct400_operation_state(self, state: CT400OperationState):
        """Project CT400 operation ownership into the window-scoped lease registry.

        The operation-start signal is emitted synchronously on the GUI thread,
        before a scan/monitor/alignment worker is dispatched. Completion signals
        are emitted only after the relevant worker has completed cleanup.
        An uncertain physical scan retains its lease for explicit recovery.
        """
        previous = self._ct400_operation_state
        if state is previous:
            return
        lease = self._ct400_operation_lease
        if previous is CT400OperationState.IDLE and state is not CT400OperationState.IDLE:
            if lease is None:
                lease = self.device_lease_registry.acquire(f"ct400-{state.name.lower()}", (DeviceResource.CT400,))
                self._ct400_operation_lease = lease
            elif not (self._ct400_scan_state_uncertain and state is CT400OperationState.DISCONNECTING):
                raise DeviceLeaseError("CT400 is quarantined; only explicit recovery disconnect is permitted")
        elif state is CT400OperationState.IDLE and previous is not CT400OperationState.IDLE:
            if lease is None:
                raise DeviceLeaseError("CT400 completion has no matching operation lease")
            if self._ct400_scan_state_uncertain:
                reason = getattr(self, "_ct400_uncertain_reason", "") or "CT400 safe-state is not confirmed"
                self.device_lease_registry.mark_uncertain(lease, reason)
            else:
                self.device_lease_registry.release(lease, operations_complete=True)
                self._ct400_operation_lease = None
        elif state is not CT400OperationState.IDLE:
            raise DeviceLeaseError("CT400 must complete its current operation before a new owner may start")
        self._ct400_operation_state = state
        if self._control_panel is not None:
            self._control_panel.set_ct400_operation_state(state.name)
        if hasattr(self, "histogram_control") and self.histogram_control:
            self.histogram_control.set_ct400_operation_state(state.name)
        if self._alignment_tab:
            self.alignment_tab.set_ct400_operation_state(state.name)
        action = getattr(self, "ct400_connect_action", None)
        if action is not None:
            if state is CT400OperationState.IDLE:
                status = getattr(self, "_ct400_visual_state", CT400Status.DISCONNECTED)
                statuses_enabled = (
                    CT400Status.CONNECTED,
                    CT400Status.DISCONNECTED,
                    CT400Status.ERROR,
                    CT400Status.DISCONNECT_UNCONFIRMED,
                    CT400Status.SCAN_STATE_UNCERTAIN,
                    CT400Status.RECOVERY_CONFIRMATION_REQUIRED,
                )
                enabled = (
                    status in statuses_enabled
                    and (
                        status is not CT400Status.DISCONNECT_UNCONFIRMED or self._ct400_cleanup_laser_input is not None
                    )
                    and (
                        status is not CT400Status.SCAN_STATE_UNCERTAIN
                        or (self._ct400_cleanup_laser_input is not None and self._ct400_recovery_input_matches)
                    )
                    and (
                        status is not CT400Status.RECOVERY_CONFIRMATION_REQUIRED
                        or (self._ct400_cleanup_laser_input is not None and self._ct400_recovery_input_matches)
                    )
                )
                action.setEnabled(
                    enabled and not self._shutdown_requested and is_non_simulated_ct400(self.ct400_device)
                )
            else:
                action.setEnabled(False)
        self._update_scan_import_actions()
        self._refresh_global_status()
        self._update_ct400_retry_action()

    @Slot()
    def _handle_ct400_scan_started(self):
        if self._ct400_operation_state is CT400OperationState.IDLE:
            self._scan_import_generation += 1
            self._set_ct400_operation_state(CT400OperationState.SCANNING)

    @Slot()
    def _handle_ct400_scan_finished(self):
        self._pending_scan_close = False
        self._close_resume_connected = False
        if self._ct400_operation_state is CT400OperationState.SCANNING:
            self._set_ct400_operation_state(CT400OperationState.IDLE)
        self._apply_pending_ct400_device_replacement()
        self._resume_close_after_ct400_operation()

    @Slot()
    def _handle_ct400_monitor_started(self):
        if self._ct400_operation_state is CT400OperationState.IDLE:
            self._set_ct400_operation_state(CT400OperationState.MONITORING)

    @Slot()
    def _handle_ct400_monitor_finished(self):
        panel = getattr(self, "histogram_control", None)
        if (
            not self._ct400_scan_state_uncertain
            and panel is not None
            and callable(getattr(panel, "safety_issue", None))
        ):
            issue = panel.safety_issue()
            if issue is not None:
                if hasattr(self, "_handle_ct400_scan_safety_uncertain"):
                    self._handle_ct400_scan_safety_uncertain(issue)
                else:
                    self._ct400_scan_state_uncertain = True
                    self._ct400_uncertain_reason = issue.reason
        if self._ct400_operation_state is CT400OperationState.MONITORING:
            self._set_ct400_operation_state(CT400OperationState.IDLE)
        self._apply_pending_ct400_device_replacement()
        self._resume_close_after_ct400_operation()

    @Slot()
    def _handle_alignment_operation_started(self):
        if self._ct400_operation_state is CT400OperationState.IDLE and self._is_alignment_operation_authorized():
            self._set_ct400_operation_state(CT400OperationState.ALIGNMENT)
        else:
            logger.error(
                "Rejected unauthorized alignment start while CT400 is %s (physical connection/input or "
                "scan recovery requirement not satisfied).",
                self._ct400_operation_state.name,
            )

    @Slot()
    def _handle_alignment_operation_finished(self):
        panel = getattr(self, "_alignment_tab", None)
        if (
            not self._ct400_scan_state_uncertain
            and panel is not None
            and callable(getattr(panel, "safety_issue", None))
        ):
            issue = panel.safety_issue()
            if issue is not None:
                if hasattr(self, "_handle_ct400_scan_safety_uncertain"):
                    self._handle_ct400_scan_safety_uncertain(issue)
                else:
                    self._ct400_scan_state_uncertain = True
                    self._ct400_uncertain_reason = issue.reason
        if self._ct400_operation_state is CT400OperationState.ALIGNMENT:
            self._set_ct400_operation_state(CT400OperationState.IDLE)
        self._apply_pending_ct400_device_replacement()
        self._resume_close_after_ct400_operation()

    def _resume_close_after_ct400_operation(self):
        if self.shutdown_coordinator.notify_work_finished(
            PendingCloseFlag.CT400_OPERATION,
            still_busy=self._ct400_operation_state is not CT400OperationState.IDLE,
        ):
            QTimer.singleShot(0, self, self.close)

    def _is_current_ct400_connection_callback(self, token: int | None, device: AbstractCT400 | None) -> bool:
        return (token is None or token == self._ct400_connection_operation_token) and (
            device is None or device is self.ct400_device
        )

    @Slot(int, object)
    def _handle_ct400_connection_operation_finished(
        self, token: int | None = None, device: AbstractCT400 | None = None
    ):
        """Release connection-operation ownership and resume deferred shutdown."""
        if not self._is_current_ct400_connection_callback(token, device):
            logger.info("Ignoring stale CT400 connection completion callback.")
            return
        if self._ct400_operation_state in (CT400OperationState.CONNECTING, CT400OperationState.DISCONNECTING):
            self._set_ct400_operation_state(CT400OperationState.IDLE)
        self._apply_pending_ct400_device_replacement()

        self._resume_close_after_ct400_operation()

    @Slot(str, object, int, object)
    def _handle_ct400_connection_success(
        self,
        message: str,
        laser_input: LaserInput | None = None,
        token: int | None = None,
        device: AbstractCT400 | None = None,
    ):
        """Slot to handle a successful CT400 connection."""
        if not self._is_current_ct400_connection_callback(token, device):
            logger.info("Ignoring stale CT400 connection-success callback.")
            return
        if self._ct400_scan_state_uncertain:
            logger.error("Ignoring CT400 Connect success while scan-state recovery remains unresolved.")
            return
        if laser_input is None:
            laser_input = LaserInput(self.config.scan_defaults.input_port)
        self._ct400_connected_laser_input = laser_input
        # This is the value submitted to CT400_SetLaser at Connect, not a device readback.
        speed_info = self._ct400_pending_connect_speed
        self._ct400_connected_speed_nm_s = speed_info[1] if speed_info is not None and token == speed_info[0] else None
        self._ct400_cleanup_laser_input = laser_input
        self._ct400_connection_configured = True
        self._ct400_recovery_input_matches = True
        self._update_ct400_visuals(state=CT400Status.CONNECTED, message=message)
        self._set_scan_connected_laser_input(laser_input, configured_speed_nm_s=self._ct400_connected_speed_nm_s)
        self.histogram_control.set_connected_laser_input(laser_input)

    @Slot(str, int, object)
    def _handle_ct400_connection_failure(
        self, error_message: str, token: int | None = None, device: AbstractCT400 | None = None
    ):
        """Slot to handle a failed CT400 connection or disconnection."""
        if not self._is_current_ct400_connection_callback(token, device):
            logger.info("Ignoring stale CT400 connection-failure callback.")
            return
        self._update_ct400_visuals(state=CT400Status.ERROR, message=error_message)
        # A failed operation revokes use authorization. Keep the last
        # successfully configured input separately for shutdown cleanup.
        self._ct400_connected_laser_input = None
        self._ct400_connected_speed_nm_s = None
        self._set_scan_connected_laser_input(None)
        self.histogram_control.set_connected_laser_input(None)

    @Slot(str, int, object)
    def _handle_ct400_disconnection_failure(
        self, error_message: str, token: int | None = None, device: AbstractCT400 | None = None
    ):
        """Revoke use authorization while retaining the explicit cleanup obligation."""
        if not self._is_current_ct400_connection_callback(token, device):
            logger.info("Ignoring stale CT400 disconnection-failure callback.")
            return
        self._ct400_connected_laser_input = None
        self._ct400_connected_speed_nm_s = None
        self._set_scan_connected_laser_input(None)
        self.histogram_control.set_connected_laser_input(None)
        state = (
            CT400Status.SCAN_STATE_UNCERTAIN if self._ct400_scan_state_uncertain else CT400Status.DISCONNECT_UNCONFIRMED
        )
        self._update_ct400_visuals(
            state,
            f"Disconnect was not confirmed. Retry the captured input "
            f"{self._ct400_cleanup_laser_input.name if self._ct400_cleanup_laser_input else '(unknown)'}. "
            f"{error_message}",
        )

    @Slot(str, int, object)
    def _handle_ct400_disconnection_success(
        self, message: str, token: int | None = None, device: AbstractCT400 | None = None
    ):
        """Slot to handle a successful CT400 disconnection."""
        if not self._is_current_ct400_connection_callback(token, device):
            logger.info("Ignoring stale CT400 disconnection-success callback.")
            return
        was_scan_uncertain = self._ct400_scan_state_uncertain
        if was_scan_uncertain:
            self._ct400_connected_laser_input = None
            self._ct400_recovery_disconnect_completed = True
            self._set_scan_connected_laser_input(None)
            self.histogram_control.set_connected_laser_input(None)
            self._update_ct400_visuals(
                CT400Status.RECOVERY_CONFIRMATION_REQUIRED,
                "Recovery Disconnect command returned. It does not independently confirm physical safe-state. "
                "Follow the approved laboratory procedure, then explicitly confirm safe-state before reconnecting.",
            )
            return
        self._ct400_connection_configured = False
        self._ct400_connected_laser_input = None
        self._ct400_connected_speed_nm_s = None
        self._ct400_cleanup_laser_input = None
        self._ct400_scan_state_uncertain = False
        self._ct400_uncertain_reason = ""
        self._ct400_recovery_input_matches = True
        self._ct400_recovery_disconnect_completed = False
        status_message = message
        self._update_ct400_visuals(state=CT400Status.DISCONNECTED, message=status_message)
        self._set_scan_connected_laser_input(None)
        self.histogram_control.set_connected_laser_input(None)
        self._apply_pending_ct400_device_replacement()

    @Slot(object)
    def _handle_ct400_scan_safety_uncertain(self, issue: CT400SafetyIssue | ScanSafetyIssue):
        """Revoke physical use authorization after worker cleanup and thread completion."""
        if not is_non_simulated_ct400(issue.device) or issue.device is not self.ct400_device:
            logger.warning("Ignoring stale or simulated CT400 safety outcome.")
            return
        source_name = getattr(issue, "source", "scan") or "scan"
        source_display = {
            "scan": "scan",
            "monitor": "power monitor",
            "alignment": "alignment",
        }.get(source_name, source_name)
        self._ct400_scan_state_uncertain = True
        self._ct400_uncertain_reason = f"CT400 {source_display} safe-state is not confirmed: {issue.reason}"
        if self._ct400_operation_lease is not None:
            self.device_lease_registry.mark_uncertain(self._ct400_operation_lease, self._ct400_uncertain_reason)
        self._ct400_connected_laser_input = None
        self._ct400_connected_speed_nm_s = None
        captured_input = self._ct400_cleanup_laser_input
        self._ct400_recovery_input_matches = (
            captured_input is not None and issue.laser_input is not None and captured_input is issue.laser_input
        )
        self._set_scan_connected_laser_input(None)
        self.histogram_control.set_connected_laser_input(None)
        if captured_input is None:
            input_detail = "The Connect input is unknown; use the approved laboratory safe-state procedure."
        elif self._ct400_recovery_input_matches:
            input_detail = (
                f"The captured Connect input is {captured_input.name}; only explicit Disconnect recovery is allowed."
            )
        else:
            issue_input_name = issue.laser_input.name if issue.laser_input is not None else "unknown"
            input_detail = (
                f"CT400 {source_display} input {issue_input_name} differs from captured Connect input "
                f"{captured_input.name}; automatic recovery is blocked."
            )
        logger.critical(
            "CT400 physical %s state uncertain; authorization revoked (input=%s, failed_stages=%s, "
            "cleanup_failed=%s): %s",
            source_display,
            captured_input.name if captured_input is not None else "unknown",
            issue.failed_stages,
            issue.cleanup_failed,
            issue.reason,
        )
        self._update_ct400_visuals(
            CT400Status.SCAN_STATE_UNCERTAIN,
            f"Unexpected CT400 {source_display} failure. Scan/Monitor/Alignment authorization revoked. {input_detail} "
            "A successful CmdLaser return does not independently confirm physical safe-state.",
        )

    @staticmethod
    def _notice_search_roots() -> tuple[object, ...]:
        from pathlib import Path

        roots: list[Path] = []
        if getattr(sys, "frozen", False):
            roots.append(Path(sys.executable).resolve().parent)
            meipass = getattr(sys, "_MEIPASS", None)
            if meipass:
                roots.append(Path(meipass))
        roots.append(Path(__file__).resolve().parents[1])
        deduped: list[Path] = []
        for root in roots:
            if root not in deduped:
                deduped.append(root)
        return tuple(deduped)

    @classmethod
    def _read_notice_text(
        cls,
        relative_candidates: tuple[str, ...],
        *,
        fallback: str,
    ) -> str:
        from pathlib import Path

        for root_obj in cls._notice_search_roots():
            root = Path(str(root_obj))
            for relative in relative_candidates:
                candidate = root / relative
                try:
                    if not candidate.is_file():
                        continue
                    text = candidate.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if text:
                    return text
        return fallback

    def _build_third_party_notices_dialog(self) -> QDialog:
        from PySide6.QtWidgets import QDialogButtonBox, QPlainTextEdit, QTabWidget

        from ui.typography import make_font

        dialog = QDialog(self)
        dialog.setObjectName("ThirdPartyNoticesDialog")
        dialog.setWindowTitle("Third-Party Notices")
        dialog.resize(760, 540)

        layout = QVBoxLayout(dialog)
        tabs = QTabWidget(dialog)
        tabs.setObjectName("ThirdPartyNoticesTabs")

        notices_fallback = (
            "IOPanel uses open-source third-party components including PySide6 / Qt 6 (LGPL-3.0), "
            "OpenCV (Apache-2.0), NumPy/SciPy/OpenBLAS/PySerial/PyOpenGL (BSD-3-Clause), "
            "PyQtGraph/Pydantic/PyVISA (MIT), and Geist fonts (SIL OFL 1.1).\n"
            "See THIRD_PARTY_NOTICES.md and licenses/LGPL-3.0.txt in the installation directory."
        )
        ofl_fallback = (
            "Geist Sans and Geist Mono fonts are licensed under the SIL Open Font License 1.1 "
            "(Copyright 2024 The Geist Project Authors, https://github.com/vercel/geist-font)."
        )
        lgpl_fallback = (
            "PySide6 / shiboken6 / Qt 6 are licensed under the GNU Lesser General Public License "
            "version 3.0 (LGPL-3.0), incorporating GNU GPL v3.0. Full text: "
            "https://www.gnu.org/licenses/lgpl-3.0.txt"
        )
        mit_fallback = "IOPanel is distributed under the MIT License (Copyright (c) 2025-2026 Simone Ferraresi)."

        entries = (
            (
                "Notices",
                "thirdPartyNoticesText",
                self._read_notice_text(("THIRD_PARTY_NOTICES.md",), fallback=notices_fallback),
            ),
            (
                "Geist Font (OFL 1.1)",
                "geistOflLicenseText",
                self._read_notice_text(
                    ("licenses/OFL.txt", "packaging/licenses/OFL.txt"),
                    fallback=ofl_fallback,
                ),
            ),
            (
                "Qt / PySide6 (LGPL-3.0)",
                "lgplLicenseText",
                self._read_notice_text(
                    ("licenses/LGPL-3.0.txt", "packaging/licenses/LGPL-3.0.txt"),
                    fallback=lgpl_fallback,
                ),
            ),
            (
                "IOPanel (MIT)",
                "iopanelLicenseText",
                self._read_notice_text(("LICENSE",), fallback=mit_fallback),
            ),
        )

        mono_font = make_font("mono", 9)
        for tab_title, object_name, content in entries:
            editor = QPlainTextEdit(tabs)
            editor.setObjectName(object_name)
            editor.setReadOnly(True)
            editor.setFont(mono_font)
            editor.setPlainText(content)
            tabs.addTab(editor, tab_title)

        layout.addWidget(tabs, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, dialog)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return dialog

    @Slot()
    def _show_third_party_notices_dialog(self) -> None:
        """Display bundled third-party open-source and font license notices."""
        if self._shutdown_requested:
            return
        dialog = self._build_third_party_notices_dialog()
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _show_about_dialog(self):
        """Displays the 'About' message box with application info."""
        app_name = self.config.app_name
        app_version = QApplication.applicationVersion()
        QMessageBox.about(
            self,
            f"About {app_name}",
            f"<b>{app_name}</b><br>"
            f"Version: {app_version}<br><br>"
            "IOPanel App.<br>"
            "(c) 2025-2026 Simone Ferraresi / IOP Lab @ UniFe<br><br>"
            "Uses Qt 6 / PySide6 (LGPL-3.0) and other open-source components.<br>"
            "See <b>Help → Third-Party Notices…</b> for full license details.",
        )

    def _init_cameras_lazy(self):
        """Initializes all enabled cameras asynchronously.

        For each valid camera in the config, this method creates a placeholder
        UI panel, then spawns a dedicated worker thread (CameraInitWorker) to
        open the camera. This prevents the UI from freezing while waiting for
        multiple cameras to connect.
        """
        if self._shutdown_requested:
            return
        logger.info("Initializing cameras lazily...")
        if not all([self.camera_container, self.camera_layout, self.cameras_menu]):
            logger.error("UI components for camera initialization are not ready. Aborting.")
            return

        # Get a dictionary of valid camera configs, keyed by their identifier.
        camera_configs_to_init = {
            identifier: config
            for identifier, config in self.config.cameras.items()
            if self._should_initialize_camera(identifier, config)
        }

        if not camera_configs_to_init:
            no_cameras_action = QAction("No enabled cameras found in config", self)
            no_cameras_action.setEnabled(False)
            if self.cameras_menu is not None:
                self.cameras_menu.addAction(no_cameras_action)
            logger.info("No valid, enabled cameras to initialize.")
            return

        for identifier, config in camera_configs_to_init.items():
            logger.debug(f"Setting up initialization for camera '{config.name}' (ID: {identifier})")

            # 1. Create and add the placeholder panel to the UI
            placeholder_panel = self._create_camera_panel(None, config)
            self.camera_panels[identifier] = placeholder_panel
            self.camera_layout.addWidget(placeholder_panel)

        # Finish the entire GUI graph before any camera can publish a result
        # or destroy its initialization worker concurrently with construction.
        for identifier, config in camera_configs_to_init.items():
            # Create Worker
            worker = CameraInitWorker(identifier=identifier, cam_config=config)
            worker.camera_initialized.connect(self._on_camera_initialized)

            # Create Runner
            task = TaskRunner(worker)

            self._track_init_task(task)
            task.start()

    @Slot(str, object, CameraConfig)
    def _on_camera_initialized(self, identifier: str, camera_instance: VimbaCam | None, cam_config: CameraConfig):
        """Slot to handle a camera that has finished initializing.

        This method is called when a `CameraInitWorker` finishes. If the camera
        was initialized successfully, it connects the camera's signals to the
        UI panel, adds it to the list of active cameras, and creates a menu
        action for it. If it failed, it updates the panel to show an error state.

        Args:
            identifier: The unique ID of the camera that was initialized.
            camera_instance: The live `VimbaCam` object if successful, else `None`.
            cam_config: The configuration object for the camera.
        """
        if camera_instance is not None:
            camera_instance.setParent(self)
        if self._shutdown_requested:
            if camera_instance is not None:
                camera_instance.close()
                camera_instance.deleteLater()
            return
        panel = self.camera_panels.get(identifier)  # Find panel by identifier
        if not panel:
            logger.error(f"Could not find panel for camera config: {cam_config.name}")
            if camera_instance:
                camera_instance.close()
            return

        if isinstance(camera_instance, SimulatedCamera) and not camera_instance.open():
            camera_instance.close()
            camera_instance = None

        if camera_instance:
            logger.info(f"Camera '{cam_config.name}' is online. Connecting to UI.")
            self.cameras.append(camera_instance)

            panel.set_camera(camera_instance)
            self._connect_camera_signals(camera_instance, panel)
            panel.status_changed.connect(self._refresh_global_status)
            panel._arm_watchdog()

            panel.video_label.setText(MSG_CAMERA_WAITING)
        else:
            logger.error(f"Failed to initialize camera '{cam_config.name}'.")
            error_msg = f"{cam_config.name}\n(Failed to Open)"
            panel.video_label.setText(error_msg)
            panel.video_label.setStyleSheet("background-color: #ffebee; color: #c62828;")
        self._refresh_global_status()

    def _should_initialize_camera(self, identifier: str, cam_config: CameraConfig) -> bool:
        """Checks if a camera from the config should be initialized."""
        if not cam_config.enabled:
            logger.info(f"Skipping disabled camera: {cam_config.name}")
            return False
        if not identifier or identifier.startswith("PUT_"):
            logger.warning(f"Skipping camera '{cam_config.name}': Invalid or placeholder identifier.")
            error_msg = f"{cam_config.name}\n(Config Error: Invalid ID)"
            placeholder = self._create_camera_error_placeholder(error_msg)
            self.camera_layout.addWidget(placeholder)
            return False
        return True

    def _create_camera_panel(self, cam_instance: VimbaCam | None, cam_config: CameraConfig) -> CameraPanel:
        title = f"{cam_config.name} [SIMULATED]" if cam_config.backend == "simulation" else cam_config.name
        panel = CameraPanel(
            cam_instance,
            title,
            config=cam_config,
            parent=self.camera_container,
            settings=self.settings,
        )
        panel.set_controls_visibility(self.settings.camera_controls_visible(cam_config.identifier))
        if not cam_instance:
            panel.video_label.setText(MSG_CAMERA_CONNECTING.format(cam_config.name))

        # --- NEW: Connect double-click signal ---
        panel.maximize_requested.connect(self.toggle_cinema_mode)
        # ----------------------------------------

        return panel

    def _connect_camera_signals(self, cam_instance: VimbaCam, panel: CameraPanel):
        """Connects signals between a camera instance and its UI panel."""
        # The connection to the worker is now handled inside CameraPanel.
        # We only need to connect the signals that the panel itself consumes.

        # FPS is recalculated at the camera's ~0.5 s cadence and serves as the
        # low-rate activity heartbeat for recovery/watchdog state.
        cam_instance.fps_updated.connect(panel.update_fps)
        cam_instance.error.connect(panel._handle_camera_error_message)
        panel.recovery_requested.connect(self._request_camera_recovery)
        panel.auto_operation_finished.connect(self._on_camera_auto_operation_finished)

    @Slot(str)
    def _request_camera_recovery(self, identifier: str):
        """Own at most one recovery TaskRunner per camera identifier."""
        if not self.shutdown_coordinator.can_admit_camera_recovery or identifier in self._camera_recovery_tasks:
            return
        camera = next((candidate for candidate in self.cameras if candidate.identifier == identifier), None)
        panel = self.camera_panels.get(identifier)
        if camera is None or panel is None:
            return

        if not panel._recovery_active:
            panel.recovery_started()
        cancel_event = getattr(camera, "_discovery_cancel_event", None)
        if cancel_event is not None and hasattr(cancel_event, "clear"):
            cancel_event.clear()

        worker = CameraRecoveryWorker(camera, identifier)
        task = TaskRunner(worker)
        self._camera_recovery_tasks[identifier] = task
        self._refresh_global_status()
        worker.task = task
        worker.recovery_finished.connect(self._on_camera_recovery_result)
        self._camera_recovery_thread_contexts[id(task.worker_thread)] = (identifier, task)
        task.worker_thread.finished.connect(self._on_camera_recovery_worker_thread_finished)
        task.start()

    @Slot()
    def _on_camera_recovery_worker_thread_finished(self) -> None:
        sender = self.sender()
        context = self._camera_recovery_thread_contexts.pop(id(sender), None) if sender is not None else None
        if context is None:
            return
        camera_id, task = context
        self._camera_recovery_thread_finished.emit(camera_id, task)

    @Slot(str, bool, str, object)
    def _on_camera_recovery_result(self, identifier: str, success: bool, message: str, task: TaskRunner):
        current_task = self._camera_recovery_tasks.get(identifier)
        if current_task is not None and current_task is not task:
            return
        panel = self.camera_panels.get(identifier)
        if panel is None:
            return
        if success:
            panel.recovery_succeeded()
        else:
            panel.recovery_failed(message)
        self._refresh_global_status()

    @Slot(str, object)
    def _on_camera_recovery_thread_finished(self, identifier: str, task: TaskRunner):
        """Release ownership only at the exact QThread.finished boundary."""
        if self._camera_recovery_tasks.get(identifier) is task:
            del self._camera_recovery_tasks[identifier]
        self._refresh_global_status()
        self._resume_close_after_camera_lifecycle_if_ready()

    @Slot()
    def _on_camera_auto_operation_finished(self):
        self._resume_close_after_camera_lifecycle_if_ready()

    def _cancel_active_camera_recoveries(self) -> None:
        """Signal any in-flight camera recovery discovery waits to abort promptly."""
        for task in tuple(self._camera_recovery_tasks.values()):
            worker = getattr(task, "worker", None)
            camera = getattr(worker, "camera", None)
            cancel_event = getattr(camera, "_discovery_cancel_event", None)
            if cancel_event is not None and hasattr(cancel_event, "set"):
                cancel_event.set()
        for camera in tuple(self.cameras):
            cancel_event = getattr(camera, "_discovery_cancel_event", None)
            if cancel_event is not None and hasattr(cancel_event, "set"):
                cancel_event.set()

    def _camera_lifecycle_busy(self) -> bool:
        return bool(self._camera_recovery_tasks) or any(
            panel.auto_operation_active or getattr(panel, "_camera_mode_change_active", False)
            for panel in self.camera_panels.values()
        )

    def _resume_close_after_camera_lifecycle_if_ready(self):
        if self.shutdown_coordinator.notify_work_finished(
            PendingCloseFlag.CAMERA_LIFECYCLE,
            still_busy=self._camera_lifecycle_busy(),
        ):
            QTimer.singleShot(0, self, self.close)

    def _create_camera_error_placeholder(self, message: str) -> QWidget:
        """Helper to create a consistent placeholder for camera errors."""
        placeholder_widget = QFrame()
        placeholder_widget.setObjectName("cameraErrorPlaceholder")
        placeholder_widget.setStyleSheet(
            "QFrame#cameraErrorPlaceholder {"
            "  border: 1px solid #ffcdd2;"
            "  border-radius: 5px;"
            "  background-color: #ffebee;"
            "}"
            "QLabel { color: #c62828; font-weight: normal; background: transparent; }"
        )
        placeholder_widget.setMinimumSize(220, 120)
        placeholder_widget.setMaximumWidth(350)
        placeholder_widget.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)

        layout = QVBoxLayout(placeholder_widget)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(5)

        icon_label = QLabel()
        try:
            std_icon = self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MessageBoxWarning)
            if not std_icon.isNull():
                icon_label.setPixmap(std_icon.pixmap(QSize(32, 32)))
        except Exception as e_icon:  # noqa: BLE001  # Preserve best-effort platform and hardware cleanup.
            logger.warning(f"Could not load standard warning icon: {e_icon}")
            icon_label.setText("⚠️")
            icon_label.setFont(QFont("Segoe UI Symbol", 20))

        icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        text_label = QLabel(message)
        text_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        text_label.setWordWrap(True)

        layout.addWidget(icon_label)
        layout.addWidget(text_label)

        placeholder_widget.setToolTip(f"Camera Initialization Error: {message.replace('\n', ' ')}")
        return placeholder_widget

    @Slot(object)
    def _handle_scan_data(self, measurement):
        logger.debug(f"Received scan measurement. Wavelength points: {len(measurement.wavelengths_nm)}")

        if self._plot_widget is not None:
            try:
                self.plot_widget.set_measurement(measurement)
                if is_simulated_ct400(self.ct400_device):
                    self.plot_widget.set_plot_title("SIMULATED CT400 DATA", color="darkorange")
            except Exception:
                logger.exception("Error updating plot widget")

    @Slot(dict)
    def handle_power_data(self, power_data: dict):
        logger.debug(f"Received power data: {power_data}")
        if self.histogram_widget and hasattr(self.histogram_widget, "schedule_update"):
            try:
                self.histogram_widget.schedule_update(power_data)
            except Exception:
                logger.exception("Error updating histogram widget")
        else:
            logger.warning("Histogram widget not available or does not have schedule_update method.")

    @Slot(object)
    def _handle_power_monitor_recording_started(self, settings: PowerMonitorAcquisitionSettings) -> None:
        try:
            trace_widget = self.power_monitor_trace_widget
            if trace_widget is None:
                trace_widget = PowerMonitorTraceWidget(settings=self.settings, parent=self.histogram_plot_container)
                trace_widget.export_idle.connect(
                    self._resume_close_after_power_monitor_export, Qt.ConnectionType.QueuedConnection
                )
                self.histogram_plot_layout.addWidget(trace_widget, stretch=1)
                self.power_monitor_trace_widget = trace_widget
            trace_widget.start_recording(settings)
            trace_widget.show()
        except Exception:
            logger.exception("Error starting Power Monitor recording trace")

    @Slot(object)
    def _handle_power_monitor_recording_sample(self, sample: PowerMonitorRecordingSample) -> None:
        trace_widget = self.power_monitor_trace_widget
        if trace_widget is None:
            return
        try:
            trace_widget.append_sample(sample)
        except Exception:
            logger.exception("Error updating Power Monitor recording trace")

    @Slot(object)
    def _handle_power_monitor_recording_completed(self, recording: PowerMonitorRecording) -> None:
        trace_widget = self.power_monitor_trace_widget
        if trace_widget is None:
            return
        try:
            trace_widget.set_completed_recording(recording)
            if not trace_widget._user_hidden:
                trace_widget.show()
        except Exception:
            logger.exception("Error finalizing Power Monitor recording trace")

    def set_unsaved_prompts_suppressed(self, suppressed: bool) -> None:
        """Enable or disable unsaved-acquisition confirmation dialogs for this window."""
        self._suppress_unsaved_prompts = bool(suppressed)

    def _has_unsaved_scan_acquisition(self) -> bool:
        plot = self._plot_widget
        return bool(plot is not None and plot.has_unsaved_acquisition())

    def _has_unsaved_power_monitor_recording(self) -> bool:
        trace = self.power_monitor_trace_widget
        if trace is not None and trace.has_unsaved_acquisition():
            return True
        monitor = getattr(self, "histogram_control", None)
        if monitor is not None:
            if getattr(monitor, "_recording_active", False) and getattr(monitor, "_recording_elapsed", None):
                return True
            if trace is None:
                recording = getattr(monitor, "last_recording", None)
                if recording is not None and len(recording.elapsed_s) > 0:
                    return True
        return False

    def _has_unsaved_pm5020_traces(self) -> bool:
        panel = self._pm5020_panel
        return bool(panel is not None and panel.has_unsaved_acquisition())

    def unsaved_acquisition_descriptions(self) -> list[str]:
        """Return human-readable labels for every unsaved acquisition currently in memory."""
        items: list[str] = []
        if self._has_unsaved_scan_acquisition():
            items.append("Wavelength Scan measurement")
        if self._has_unsaved_power_monitor_recording():
            items.append("CT400 Power Monitor recording")
        if self._has_unsaved_pm5020_traces():
            items.append("PM5020 channel traces")
        return items

    def has_unsaved_acquisition(self) -> bool:
        """Whether any active or completed acquisition in memory has not yet been saved."""
        return bool(self.unsaved_acquisition_descriptions())

    @Slot()
    def _handle_power_monitor_recording_discarded(self) -> None:
        monitor = getattr(self, "histogram_control", None)
        if monitor is not None:
            monitor.discard_last_recording()
        trace_widget = self.power_monitor_trace_widget
        if trace_widget is None:
            return
        try:
            trace_widget.discard_recording()
        except Exception:
            logger.exception("Error clearing discarded Power Monitor recording trace")

    @Slot(str)
    def _handle_power_monitor_recording_finalization_failed(self, message: str) -> None:
        self.statusBar().showMessage(message, 0)

    def _cleanup_cameras(self):
        if self.shutdown_coordinator.camera_cleanup_complete:
            return
        if self.shutdown_coordinator.mark_camera_cleanup_requested():
            logger.info("Closing %d camera(s)...", len(self.cameras))
            panels = list(
                dict.fromkeys([*self.camera_panels.values(), *self.camera_container.findChildren(CameraPanel)])
            )
            self._camera_shutdown_panels = panels
            for panel in panels:
                panel.conversion_shutdown_complete.connect(self._schedule_camera_retirement)
                panel.prepare_camera_shutdown()
            # Every producer stops before any converter is asked to retire.
            for camera in self.cameras:
                try:
                    camera.close()
                except Exception:
                    logger.exception("Error closing camera %s", camera.camera_name)
            for panel in panels:
                panel._teardown_conversion_pipeline()

        if any(not panel._conversion_shutdown_complete for panel in self._camera_shutdown_panels):
            return

        # No live converter remains. Only now may panel/native owners go away.
        layout = self.camera_container.layout()
        if layout is not None:
            while layout.count():
                item = layout.takeAt(0)
                if item is None:
                    break
                widget = item.widget()
                if widget is not None and not isinstance(widget, CameraPanel):
                    widget.close()
                    widget.deleteLater()
        for panel in self._camera_shutdown_panels:
            panel.close()
            panel.deleteLater()
        self._camera_shutdown_panels.clear()
        self.cameras.clear()
        self.camera_panels.clear()
        self.shutdown_coordinator.mark_camera_cleanup_complete()
        logger.info("Camera cleanup finished.")

    @Slot()
    def _schedule_camera_retirement(self):
        QTimer.singleShot(0, self, self._finish_camera_retirement)

    @Slot()
    def _finish_camera_retirement(self):
        if not self._camera_cleanup_complete:
            self._cleanup_cameras()
        if self._camera_cleanup_complete:
            self._resume_close_after_monitor_retirement()

    def emergency_hardware_safe_state(self) -> bool:
        """Best-effort, widget-free laser safe-state disable for abnormal exits or crashes.

        Safe to invoke from any thread (including ``sys.excepthook`` or
        ``aboutToQuit``): never touches Qt widgets and never blocks on an
        already-held lock.
        """
        if not self.shutdown_coordinator.can_run_emergency_safe_state:
            return False
        if not self._emergency_safe_state_lock.acquire(blocking=False):
            logger.warning("Emergency hardware safe-state cleanup already in progress; skipping duplicate call.")
            return False
        try:
            if not self.shutdown_coordinator.can_run_emergency_safe_state:
                return False
            device = self.ct400_device
            if device is None or not is_non_simulated_ct400(device):
                return False
            if not (self.is_ct400_connected_state or self._ct400_connection_configured):
                return False
            if hasattr(device, "handle") and getattr(device, "handle", None) is None:
                return False
            laser_input = self._ct400_cleanup_laser_input
            if laser_input is None:
                logger.critical(
                    "Emergency hardware safe-state: CT400 laser input is unknown; "
                    "verify laser emission manually using the laboratory safe-state procedure."
                )
                return False
            disable_params = resolve_safe_disable_parameters(self.config.scan_defaults)
            device.cmd_laser(
                laser_input=laser_input,
                enable=Enable.DISABLE,
                wavelength=disable_params.wavelength_nm,
                power=disable_params.power_mw,
            )
            logger.warning(
                "Emergency hardware safe-state disabled CT400 input %s at %.3f nm / %.3f mW.",
                laser_input.name,
                disable_params.wavelength_nm,
                disable_params.power_mw,
            )
            return True
        except Exception:
            logger.exception("Emergency hardware safe-state CT400 laser disable failed.")
            return False
        finally:
            self._emergency_safe_state_lock.release()

    def _disable_configured_ct400_input_for_shutdown(self) -> bool:
        """Apply the connection-level selected-input cleanup before close."""
        laser_input = self._ct400_cleanup_laser_input
        if laser_input is None:
            if self._ct400_device_has_unresolved_laser_state():
                QMessageBox.warning(
                    self,
                    "CT400 State Uncertain",
                    "The configured laser input is unknown. Follow the approved laboratory safe-state "
                    "procedure before disconnecting or closing the instrument.",
                )
                return False
            return True
        try:
            if self.ct400_device is None:
                raise RuntimeError("CT400 unavailable during configured-input shutdown")
            disable_params = resolve_safe_disable_parameters(self.config.scan_defaults)
            self.ct400_device.cmd_laser(
                laser_input=laser_input,
                enable=Enable.DISABLE,
                wavelength=disable_params.wavelength_nm,
                power=disable_params.power_mw,
            )
            logger.info("Shutdown disabled configured CT400 input %s.", laser_input.name)
            return True
        except Exception as exc:
            logger.exception(
                "Shutdown laser disable could not be confirmed for configured input %s",
                laser_input.name,
            )
            QMessageBox.warning(
                self,
                "Laser Disable Not Confirmed",
                f"Laser disable could not be confirmed for configured input {laser_input.name}.\n\n"
                "The application will continue resource cleanup. CT400 native resource close is a separate "
                "operation.\n\n"
                f"{exc}",
            )
            return False

    def _schedule_deferred_close(self) -> None:
        """Schedule a close retry after any active closeEvent() stack unwinds.

        Qt's QWidgetPrivate::close_helper ignores nested close() calls while its
        in_close guard is active. Deferring QTimer.singleShot until closeEvent()
        returns prevents synchronous signal callbacks from losing close resumption.
        """
        if self.shutdown_coordinator.request_deferred_close():
            QTimer.singleShot(0, self, self.close)

    def _broadcast_shutdown_guards(self) -> None:
        """Latch shutdown admission and modal-suppression guards across all constructed panels."""
        if self._control_panel is not None:
            self._control_panel.prepare_shutdown()
        if hasattr(self, "histogram_control") and self.histogram_control is not None:
            self.histogram_control.prepare_shutdown()
        if self._alignment_tab is not None:
            self._alignment_tab.prepare_shutdown()
        edfa_panel = getattr(self, "_edfa_panel", None)
        if edfa_panel is not None:
            edfa_panel.request_shutdown()
        pm5020_panel = getattr(self, "_pm5020_panel", None)
        if pm5020_panel is not None:
            pm5020_panel.prepare_shutdown()
        trace = self.power_monitor_trace_widget
        if trace is not None:
            trace.request_power_monitor_export_close()
        shg = getattr(self, "_shg_tab", None)
        if shg is not None and not shg.active:
            shg.request_shutdown()
        for dialog in self._all_camera_discovery_dialogs():
            dialog.request_shutdown()
        self._cancel_active_camera_recoveries()
        for action_name in (
            "ct400_connect_action",
            "ct400_retry_action",
            "pm5020_connect_action",
            "edfa_connect_action",
            "piezo_connect_left_action",
            "piezo_connect_right_action",
            "open_scan_action",
            "add_scan_action",
        ):
            action = getattr(self, action_name, None)
            if action is not None:
                action.setEnabled(False)
        plot_widget = self._plot_widget
        if plot_widget is not None and hasattr(plot_widget, "load_btn"):
            plot_widget.load_btn.setEnabled(False)

    @override
    def closeEvent(self, event: QtGui.QCloseEvent):
        """
        Handles the user closing the window. Ensures all hardware and threads
        are shut down gracefully. This is the single source of truth for cleanup.
        """
        coordinator = self.shutdown_coordinator
        if coordinator.prompting_unsaved_on_close:
            event.ignore()
            return
        if coordinator.should_prompt_unsaved(has_unsaved=True):
            unsaved = self.unsaved_acquisition_descriptions()
            if unsaved:
                coordinator.begin_unsaved_prompt()
                confirmed = False
                try:
                    bullet_list = "\n".join(f"• {label}" for label in unsaved)
                    confirmed = confirm_discard_unsaved_acquisition(
                        self,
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
                    event.accept()
                    return
                if not proceed:
                    event.ignore()
                    return

        coordinator.enter_close_event()
        try:
            self._handle_close_event(event)
        finally:
            if coordinator.exit_close_event(event_accepted=event.isAccepted()):
                QTimer.singleShot(0, self, self.close)

    def _collect_shutdown_stage_snapshot(self, plot: PlotWidget | None) -> ShutdownStageSnapshot:
        """Build a pure-Python snapshot of panel, camera, and MATLAB retirement progress."""
        alignment_done = (
            bool(getattr(self._alignment_tab, "shutdown_finished", True)) if self._alignment_tab is not None else True
        )
        matlab_done = plot.shutdown_finished if plot is not None else self.matlab_engine_manager.shutdown_finished
        return ShutdownStageSnapshot(
            power_monitor_shutdown_finished=bool(self.histogram_control.shutdown_finished),
            alignment_shutdown_finished=alignment_done,
            camera_cleanup_complete=self.shutdown_coordinator.camera_cleanup_complete,
            matlab_shutdown_finished=bool(matlab_done),
            matlab_shutdown_failed=self.matlab_engine_manager.state is MatlabEngineState.SHUTDOWN_FAILED,
        )

    def _initiate_panel_retirement(self, plot: PlotWidget | None) -> None:
        """Save UI preferences, wire retirement signals, and stop panel workers once."""
        if not self.shutdown_coordinator.mark_panel_retirement_requested():
            return
        self._save_ui_preferences()
        self.histogram_control.shutdown_complete.connect(self._resume_close_after_monitor_retirement)
        if self._alignment_tab is not None and not getattr(self, "_alignment_shutdown_signal_connected", False):
            alignment_shutdown_signal = getattr(self._alignment_tab, "shutdown_complete", None)
            if alignment_shutdown_signal is not None:
                alignment_shutdown_signal.connect(self._resume_close_after_monitor_retirement)
                self._alignment_shutdown_signal_connected = True
        if plot is not None:
            plot.shutdown_complete.connect(self._resume_close_after_monitor_retirement)
        else:
            # Install only after deferrals (camera recovery, active hardware,
            # etc.) have completed. An early synchronous MATLAB completion
            # must not queue a redundant close during another owner.
            self.matlab_engine_manager.shutdown_complete.connect(self._resume_close_after_monitor_retirement)
        self._cleanup_shutdown_panel_workers()

    def _handle_close_event(self, event: QtGui.QCloseEvent) -> None:
        coordinator = self.shutdown_coordinator
        self._lazy_init_timer.stop()
        if not coordinator.request_shutdown():
            event.accept()
            return
        self._broadcast_shutdown_guards()
        plot = self._plot_widget
        if plot is not None:
            plot.prepare_shutdown()
        else:
            # A window that never opened Wavelength Scan still owns MATLAB.
            self.matlab_engine_manager.shutdown()
        # A paused/checkpoint campaign still owns the scan panel even if no scan
        # thread exists. Defer all native cleanup until its final record is
        # committed and the CT400 reservation is released.
        campaign_dialog = getattr(self, "_ct400_campaign_dialog", None)
        if campaign_dialog is not None:
            if campaign_dialog.active:
                decision = coordinator.evaluate_active_work(ActiveWorkSnapshot(campaign_active=True))
                event.ignore()
                self.statusBar().showMessage(decision.status_message, 0)
                campaign_dialog.request_shutdown()
                return
            campaign_dialog.request_shutdown()

        close_started_at = time.perf_counter()
        logger.info("Application close requested. Initiating shutdown sequence...")
        if self._defer_close_for_active_work(event):
            return

        self.statusBar().showMessage("Shutting down...", 0)

        # Post-active-work stage loop (at most 4 transitions per closeEvent):
        # panel retirement -> camera conversion -> hardware-first cleanup
        # (piezos, CT400 safe-state/close, VimbaSystem) -> MATLAB -> UI finalize.
        while True:
            stage = self._collect_shutdown_stage_snapshot(plot)
            stage_decision = coordinator.evaluate_post_active_work(stage)
            action = stage_decision.action
            if action is ShutdownStageAction.ACCEPT_ALREADY_COMPLETE:
                event.accept()
                return
            if action is ShutdownStageAction.INITIATE_PANEL_RETIREMENT:
                self._initiate_panel_retirement(plot)
                continue
            if action in {
                ShutdownStageAction.WAIT_POWER_MONITOR,
                ShutdownStageAction.WAIT_ALIGNMENT,
                ShutdownStageAction.WAIT_CAMERA_CLEANUP,
                ShutdownStageAction.WAIT_MATLAB,
            }:
                event.ignore()
                self.statusBar().showMessage(stage_decision.status_message, 0)
                return
            if action is ShutdownStageAction.RUN_CAMERA_CLEANUP:
                self._cleanup_cameras()
                if not coordinator.camera_cleanup_complete:
                    event.ignore()
                    self.statusBar().showMessage(stage_decision.status_message, 0)
                    return
                continue
            if action is ShutdownStageAction.RUN_HARDWARE_CLEANUP:
                self._disconnect_piezos_for_shutdown()
                self._release_ct400_for_shutdown()
                self._cleanup_vimbasystem()
                coordinator.mark_hardware_cleanup_complete()
                continue
            if action is ShutdownStageAction.COMPLETE_SHUTDOWN:
                logger.info("Shutdown complete.")
                self._finish_shutdown_ui()
                coordinator.mark_shutdown_complete()
                event.accept()
                self.shutdown_complete.emit()
                logger.info(
                    "MainWindow.closeEvent cleanup returned after %.2f s.",
                    time.perf_counter() - close_started_at,
                )
                return

    def _defer_close_for_active_work(self, event: QtGui.QCloseEvent) -> bool:
        """Defer native cleanup until owners and active tasks finish, in original priority."""
        shg = getattr(self, "_shg_tab", None)
        edfa_panel = getattr(self, "_edfa_panel", None)
        pm5020_panel = getattr(self, "_pm5020_panel", None)
        active_discovery = self._active_camera_discovery_dialogs_running()
        scan_panel = self._control_panel
        scan_thread = getattr(scan_panel, "scan_thread", None)
        try:
            scan_thread_running = scan_thread is not None and scan_thread.isRunning()
        except RuntimeError:
            scan_thread_running = False
        scan_in_progress = (
            self._ct400_operation_state is CT400OperationState.SCANNING
            or bool(getattr(scan_panel, "scanning", False))
            or scan_thread is not None
            or scan_thread_running
        )
        trace = self.power_monitor_trace_widget
        snapshot = ActiveWorkSnapshot(
            shg_active=bool(shg is not None and shg.active),
            shg_archiving=bool(shg is not None and shg.archiving),
            edfa_present=edfa_panel is not None,
            edfa_shutdown_finished=bool(edfa_panel.shutdown_finished) if edfa_panel is not None else True,
            pm5020_present=pm5020_panel is not None,
            pm5020_shutdown_finished=bool(pm5020_panel.shutdown_finished) if pm5020_panel is not None else True,
            camera_discovery_running=bool(active_discovery),
            scan_in_progress=scan_in_progress,
            scan_thread_running=scan_thread_running,
            scan_import_active=self._scan_import_task is not None,
            scan_export_busy=bool(self._plot_widget is not None and self._plot_widget.scan_export_busy),
            power_monitor_export_busy=bool(trace is not None and trace.power_monitor_export_busy),
            camera_lifecycle_busy=self._camera_lifecycle_busy(),
            ct400_operation_state_name=self._ct400_operation_state.name,
            init_tasks_active=bool(self._init_tasks),
            piezo_operations_active=bool(self._piezo_operations_in_flight),
        )
        decision = self.shutdown_coordinator.evaluate_active_work(snapshot)
        reason = decision.reason

        # Ensure already-idle EDFA / PM5020 panels still record shutdown once
        # higher-priority owners (SHG) have drained.
        if reason not in {ActiveWorkReason.SHG, ActiveWorkReason.EDFA} and edfa_panel is not None:
            edfa_panel.request_shutdown()
        if (
            reason not in {ActiveWorkReason.SHG, ActiveWorkReason.EDFA, ActiveWorkReason.PM5020}
            and pm5020_panel is not None
        ):
            pm5020_panel.request_shutdown()

        if not decision.should_defer:
            return False

        event.ignore()
        self.statusBar().showMessage(decision.status_message, 0)
        if reason is ActiveWorkReason.SHG and shg is not None:
            shg.request_shutdown()
        elif reason is ActiveWorkReason.EDFA and edfa_panel is not None:
            edfa_panel.request_shutdown()
        elif reason is ActiveWorkReason.PM5020 and pm5020_panel is not None:
            pm5020_panel.request_shutdown()
        elif reason is ActiveWorkReason.CAMERA_DISCOVERY:
            for dialog in active_discovery:
                try:
                    dialog.discovery_finished.connect(
                        self._resume_close_after_camera_discovery, Qt.ConnectionType.UniqueConnection
                    )
                except (RuntimeError, TypeError):
                    pass
                dialog.request_shutdown()
            logger.info(
                "Deferring application close until %d camera discovery dialog(s) finish.", len(active_discovery)
            )
        elif reason is ActiveWorkReason.SCAN:
            logger.info("Deferring application close until the active CT400 scan worker finishes.")
            if scan_thread_running and scan_thread is not None and scan_panel is not None:
                if not self.shutdown_coordinator.close_resume_connected:
                    self.shutdown_coordinator.close_resume_connected = True
                    scan_thread.finished.connect(self._resume_close_after_scan)
                scan_panel.request_cancel_scan()
        elif reason is ActiveWorkReason.SCAN_IMPORT:
            self._update_scan_import_actions()
        elif reason is ActiveWorkReason.SCAN_EXPORT and self._plot_widget is not None:
            self._plot_widget.request_scan_export_close()
        elif reason is ActiveWorkReason.POWER_MONITOR_EXPORT and trace is not None:
            trace.request_power_monitor_export_close()
        elif reason is ActiveWorkReason.CAMERA_LIFECYCLE:
            self._cancel_active_camera_recoveries()
            logger.info("Deferring application close until camera recovery/auto operations finish.")
        elif reason is ActiveWorkReason.CT400_CONNECTION:
            logger.info("Deferring application close until the CT400 Connect/Disconnect operation finishes.")
        elif reason is ActiveWorkReason.CT400_MONITORING:
            self.histogram_control._stop_monitoring()
        elif reason is ActiveWorkReason.CT400_ALIGNMENT:
            logger.info("Deferring application close until alignment laser cleanup completes.")
            self.alignment_tab.request_stop()
        elif reason is ActiveWorkReason.INIT_TASKS:
            logger.info("Deferring application close with %d initialization task(s) active.", len(self._init_tasks))
            for task in tuple(self._init_tasks):
                cancel = getattr(task.worker, "cancel", None) or getattr(task.worker, "stop", None)
                if callable(cancel):
                    cancel()
        elif reason is ActiveWorkReason.PIEZO_OPERATIONS:
            active_sides = ", ".join(sorted(self._piezo_operations_in_flight))
            logger.info("Deferring application close while piezo operation(s) remain active: %s", active_sides)
        return True

    @Slot()
    def _resume_close_after_monitor_retirement(self):
        if self.shutdown_coordinator.notify_retirement_progress():
            QTimer.singleShot(0, self, self.close)

    @Slot(str)
    def _on_pm5020_shutdown_timeout(self, message: str) -> None:
        self.shutdown_coordinator.record_deferral_timeout(ActiveWorkReason.PM5020, message)
        self.statusBar().showMessage(message, 0)

    @Slot(str)
    def _on_edfa_shutdown_timeout(self, message: str) -> None:
        self.shutdown_coordinator.record_deferral_timeout(ActiveWorkReason.EDFA, message)
        self.statusBar().showMessage(message, 0)

    @Slot(str)
    def _report_matlab_shutdown_failure(self, error: str):
        self.shutdown_coordinator.record_matlab_shutdown_failure(error)
        self.statusBar().showMessage(f"MATLAB shutdown failed: {error}. Native ownership is retained.", 0)

    def _cleanup_shutdown_panel_workers(self) -> None:
        """Release panel worker resources before stopping cameras."""
        if self._alignment_tab is not None:
            self._alignment_tab.cleanup()

        if hasattr(self, "histogram_control") and self.histogram_control:
            self.histogram_control.cleanup_worker_thread()

        if self._plot_widget is not None:
            self._plot_widget.cleanup()

    def _disconnect_piezos_for_shutdown(self) -> None:
        """Best-effort piezo cleanup with independent failure boundaries."""
        for side, piezo in (("left", self.piezo_left), ("right", self.piezo_right)):
            try:
                if piezo and piezo.is_connected():
                    piezo.disconnect()
            except Exception:
                logger.exception("Error disconnecting %s piezo hardware during shutdown", side)

    def _release_ct400_for_shutdown(self) -> None:
        """Retain the CT400 input safe-state and native handle close ordering."""
        # Stop monitoring above so its own selected input is handled before
        # releasing the CT400. A successful GUI disconnect already disabled
        # the configured input. Retain that knowledge separately from the UI
        # connection flag so an error-state disconnect is retried at shutdown.
        device = self.ct400_device
        if device is not None and is_non_simulated_ct400(device):
            if self.is_ct400_connected_state or self._ct400_connection_configured:
                self._disable_configured_ct400_input_for_shutdown()
            has_open_resource = (
                getattr(device, "handle", None) is not None
                if hasattr(device, "handle")
                else callable(getattr(device, "close", None))
            )
            if has_open_resource:
                logger.info("MainWindow.closeEvent: Releasing initialized CT400 resources.")
                try:
                    device.close()
                except Exception as exc:
                    logger.exception("CT400 native resource close failed")
                    QMessageBox.warning(
                        self,
                        "CT400 Resource Close Failed",
                        f"CT400 native resource close failed:\n\n{exc}",
                    )
        elif device is not None and is_simulated_ct400(device) and self.is_ct400_connected_state:
            # Retain the existing simulation close path; never treat the dummy
            # as a native handle owner or send configured physical commands.
            logger.info("MainWindow.closeEvent: Closing connected DummyCT400 simulation.")
            device.close()

    def _finish_shutdown_ui(self) -> None:
        """Finalize UI resources only after hardware cleanup."""
        self.shutdown_coordinator.clear_pending_flags()
        self._active_camera_discovery_dialogs.clear()
        self._retired_camera_discovery_dialogs.clear()
        self._ct400_init_worker_attempts.clear()
        self._ct400_init_thread_contexts.clear()
        self._piezo_init_thread_tasks.clear()
        self._tracked_init_thread_tasks.clear()
        self._vimba_init_thread_contexts.clear()
        self._camera_recovery_thread_contexts.clear()
        try:
            self.matlab_engine_manager.state_changed.disconnect(self._refresh_global_status)
        except (AttributeError, RuntimeError, TypeError):
            pass
        self.log_console.stop_updates()
        self.log_console_dock.hide()

    def _save_ui_preferences(self) -> None:
        """Save only presentation state and the selected scan detector IDs."""
        if not self.isFullScreen():
            self.settings.set_geometry(self.saveGeometry())
        if self.control_container.isVisible():
            self.settings.set_splitter_sizes(self.main_splitter.sizes())
        # Selected tab intentionally not persisted: next launch opens Power Monitor.
        self.settings.set_log_console_visible(self.log_console_dock.isVisible())
        self.settings.set_log_console_state(self.saveState())
        self.settings.set_log_console_layout_version(2)
        if self.log_console_dock.isFloating():
            self.settings.set_log_console_geometry(self.log_console_dock.saveGeometry())
        self.settings.set_log_console_level(self.log_console.level_filter.currentText())
        if self._control_panel is not None:
            detector_getter = getattr(
                self._control_panel,
                "selected_scan_detectors",
                self._control_panel._selected_scan_detectors,
            )
            self.settings.set_scan_detectors([detector.value for detector in detector_getter()])
        pm5020_panel = getattr(self, "_pm5020_panel", None)
        if pm5020_panel is not None:
            pm5020_panel.save_preferences(self.settings)
        for camera_id, panel in self.camera_panels.items():
            self.settings.set_camera_controls_visible(camera_id, panel.get_controls_visible())
        self.settings.sync()

    @Slot()
    def _resume_close_after_scan_export(self) -> None:
        if self.shutdown_coordinator.notify_work_finished(PendingCloseFlag.SCAN_EXPORT):
            QTimer.singleShot(0, self, self.close)

    @Slot()
    def _resume_close_after_power_monitor_export(self) -> None:
        if self.shutdown_coordinator.notify_work_finished(PendingCloseFlag.POWER_MONITOR_EXPORT):
            QTimer.singleShot(0, self, self.close)

    @Slot()
    def _resume_close_after_edfa(self) -> None:
        if self.shutdown_coordinator.notify_work_finished(PendingCloseFlag.EDFA):
            QTimer.singleShot(0, self, self.close)

    @Slot()
    def _resume_close_after_pm5020(self) -> None:
        if self.shutdown_coordinator.notify_work_finished(PendingCloseFlag.PM5020):
            QTimer.singleShot(0, self, self.close)

    @Slot()
    def _resume_close_after_scan(self):
        """Resume a deferred close on the GUI thread after scan cleanup."""
        self.shutdown_coordinator.close_resume_connected = False
        if self.shutdown_coordinator.notify_work_finished(PendingCloseFlag.SCAN):
            QTimer.singleShot(0, self, self.close)

    def _connect_signals(self):
        """Connects signals between different components of the application."""
        if hasattr(self, "histogram_control") and self.histogram_control:
            logger.debug("Connecting histogram_control signals")
            self.histogram_control.set_lease_start_authorizer(self._ct400_lease_available_for_new_operation)
            self.histogram_control.set_unsaved_recording_checker(self._has_unsaved_power_monitor_recording)
            self.histogram_control.power_data_ready.connect(self.handle_power_data)
            self.histogram_control.recording_started.connect(self._handle_power_monitor_recording_started)
            self.histogram_control.recording_sample_captured.connect(self._handle_power_monitor_recording_sample)
            self.histogram_control.recording_completed.connect(self._handle_power_monitor_recording_completed)
            self.histogram_control.recording_discarded.connect(self._handle_power_monitor_recording_discarded)
            self.histogram_control.recording_finalization_failed.connect(
                self._handle_power_monitor_recording_finalization_failed
            )
            self.histogram_control.monitor_safety_uncertain.connect(self._handle_ct400_scan_safety_uncertain)
            self.histogram_control.operation_started.connect(self._handle_ct400_monitor_started)
            self.histogram_control.operation_finished.connect(self._handle_ct400_monitor_finished)
        else:
            logger.warning("Histogram Control Panel not initialized, skipping signal connection.")

        if self._alignment_tab:
            self.alignment_tab.alignment_safety_uncertain.connect(self._handle_ct400_scan_safety_uncertain)
            self.alignment_tab.operation_started.connect(self._handle_alignment_operation_started)
            self.alignment_tab.operation_finished.connect(self._handle_alignment_operation_finished)

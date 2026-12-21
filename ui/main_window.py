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
import time
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, overload, override

import shiboken6
from PySide6 import QtGui, QtWidgets
from PySide6.QtCore import QSignalBlocker, QSize, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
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
from hardware.simulated_camera import SimulatedCamera
from hardware.vimba_system_init_worker import VimbaSystemInitOutcome, VimbaSystemInitWorker
from logic.ct400_state_machine import (
    CT400ConnectionSnapshot,
    CT400OperationState,
    CT400Status,
)
from logic.ct400_workers import CT400ConnectionWorker
from logic.device_lease_registry import (
    DeviceLease,
    DeviceLeaseError,
    DeviceLeaseRegistry,
    DeviceResource,
)
from logic.laser_power import resolve_safe_disable_parameters
from logic.matlab_engine_manager import MatlabEngineManager, MatlabEngineState  # noqa: F401 - compatibility re-export.
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingSample,
)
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
)
from ui.ct400_monitor_panel import HistogramControlPanel
from ui.global_status import format_ct400_status
from ui.plots.histogram_widget import HistogramWidget
from ui.shell.app_services import AppServices, UiWidgetFactories
from ui.shell.chrome_controller import (
    ChromeHooks,
    ChromeWidgets,
    WindowChromeController,
    keep_dock_on_available_screen,
    place_dock_on_primary_screen,
    render_status_label,
    restore_dock_preferences,
)
from ui.shell.lazy_tab_registry import (
    DEFERRED_TAB_LABELS,
    LazyTabBindings,
    LazyTabHooks,
    LazyTabRegistry,
)
from ui.shell.piezo_alignment_controller import (
    PiezoAlignmentController,
    PiezoAlignmentHooks,
    PiezoWidgets,
)
from ui.shell.scan_io_controller import (
    ScanIOController,
    ScanIOHooks,
    ScanIOWidgets,
    finalize_power_monitor_trace_recording,
    is_scan_import_shutdown_in_progress,
)
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

if TYPE_CHECKING:
    from PySide6.QtWidgets import QDockWidget

    from ui.alignment_panel import AlignmentPanel
    from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog
    from ui.ct400_scan_panel import CT400ControlPanel
    from ui.discovery_dialog import CameraDiscoveryDialog
    from ui.edfa_panel import EDFAReadOnlyPanel
    from ui.plots.power_monitor_trace import PowerMonitorTraceWidget
    from ui.plots.scan_plot_widget import PlotWidget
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


class _ForwardAttr[T]:
    """Typed read/write descriptor forwarding compatibility attributes onto a shell controller."""

    def __init__(self, target: str, attr: str) -> None:
        self._target = target
        self._attr = attr

    @overload
    def __get__(self, obj: None, owner: type) -> _ForwardAttr[T]: ...

    @overload
    def __get__(self, obj: Any, owner: type) -> T: ...

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        return self if obj is None else getattr(getattr(obj, self._target), self._attr)

    def __set__(self, obj: Any, value: T) -> None:
        setattr(getattr(obj, self._target), self._attr, value)


class _ReadOnlyForwardAttr[T]:
    """Typed read-only descriptor forwarding compatibility attributes onto a shell controller."""

    def __init__(self, target: str, attr: str) -> None:
        self._target = target
        self._attr = attr

    @overload
    def __get__(self, obj: None, owner: type) -> _ReadOnlyForwardAttr[T]: ...

    @overload
    def __get__(self, obj: Any, owner: type) -> T: ...

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        return self if obj is None else getattr(getattr(obj, self._target), self._attr)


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
    _init_task_thread_finished = Signal(object)
    _vimba_init_thread_finished = Signal(object, object)
    _camera_recovery_thread_finished = Signal(str, object)
    piezo_connection_succeeded = Signal(str)
    piezo_connection_failed = Signal(str, str)
    shutdown_complete = Signal()

    def __init__(
        self,
        config: AppConfig,
        parent=None,
        settings: AppSettings | None = None,
        *,
        suppress_unsaved_prompts: bool = False,
        services: AppServices | None = None,
    ):
        """Initialize MainWindow with core widgets constructed before QObject controllers."""
        super().__init__(parent)
        self._services: AppServices | None = None
        self._config: AppConfig = services.config if services is not None else config
        self._settings: AppSettings = (
            services.settings if services is not None else (settings if settings is not None else AppSettings())
        )
        self._shutdown_coordinator: ShutdownCoordinator = (
            services.shutdown_coordinator if services is not None else ShutdownCoordinator()
        )
        factories = services.factories if services is not None else UiWidgetFactories()
        self._suppress_unsaved_prompts = bool(suppress_unsaved_prompts)
        self._application_icon_id = self._settings.application_icon()
        self._set_application_icon(self._application_icon_id)
        logger.info("Initializing MainWindow...")

        self._init_state_fields()
        # Construct core widgets strictly BEFORE AppServices and QObject controllers (S-VETO-5).
        self._init_ui(factories)
        self._init_shell_controllers(services, factories)

        self._restore_log_console_preferences()
        self._restore_ui_preferences()
        self._load_defaults_from_config()
        self._connect_signals()
        self._ct400_init_task_finished.connect(self._on_ct400_init_task_finished)
        self._ct400_attempt_status.connect(self._on_ct400_attempt_status_updated)
        self._init_task_thread_finished.connect(self._on_init_task_thread_finished)
        self._vimba_init_thread_finished.connect(self._on_vimba_init_thread_finished)
        self._camera_recovery_thread_finished.connect(self._on_camera_recovery_thread_finished)

        self._lazy_init_timer = QTimer(self)
        self._lazy_init_timer.setSingleShot(True)
        self._lazy_init_timer.timeout.connect(self._begin_lazy_init)
        if factories.enable_lazy_init_timer:
            self._lazy_init_timer.start(100)
        logger.info("MainWindow __init__ complete. Hardware initialization deferred.")

    def _init_state_fields(self) -> None:
        self.cameras: list[VimbaCam] = []
        self.camera_panels: dict[str, CameraPanel] = {}
        self._camera_shutdown_panels: list[CameraPanel] = []
        self._vimba_init_task: TaskRunner | None = None
        self._camera_recovery_tasks: dict[str, TaskRunner] = {}
        self._ct400_init_worker_attempts: dict[int, int] = {}
        self._ct400_init_thread_contexts: dict[int, tuple[int, TaskRunner, list[CT400InitOutcome | None]]] = {}
        self._tracked_init_thread_tasks: dict[int, TaskRunner] = {}
        self._vimba_init_thread_contexts: dict[int, tuple[TaskRunner, list[VimbaSystemInitOutcome | None]]] = {}
        self._camera_recovery_thread_contexts: dict[int, tuple[str, TaskRunner]] = {}
        self._ct400_operation_lease: DeviceLease | None = None
        self._ct400_device_ref: AbstractCT400 | None = None
        self.ct400_task: TaskRunner | None = None
        self._ct400_init_attempt_id = 0
        self._active_ct400_init_attempt_id: int | None = None
        self._ct400_latest_finished_attempt_id = 0
        self._ct400_disposed_candidates: weakref.WeakSet[AbstractCT400] = weakref.WeakSet()
        self.shared_scan_settings = ScanSettings()
        self.vmb_instance: VmbSystem | None = None
        self._ct400_connected_state = False
        self._ct400_connected_laser_input: LaserInput | None = None
        self._ct400_cleanup_laser_input_ref: LaserInput | None = None
        self._ct400_connection_operation_token = 0
        self._ct400_pending_connect_speed: tuple[int, int] | None = None
        self._ct400_connected_speed_nm_s: int | None = None
        self._ct400_next_connect_speed_override_nm_s: int | None = None
        self._ct400_campaign_dialog: CT400SupervisedCampaignDialog | None = None
        self._pending_ct400_device_replacement: AbstractCT400 | None = None
        self._ct400_connection_configured_flag = False
        self._ct400_scan_state_uncertain = False
        self._ct400_uncertain_reason = ""
        self._ct400_recovery_input_matches = True
        self._ct400_recovery_disconnect_completed = False
        self._ct400_operation_state = CT400OperationState.IDLE
        self._ct400_visual_state = CT400Status.UNKNOWN
        self._active_camera_discovery_dialogs: set[CameraDiscoveryDialog] = set()
        self._retired_camera_discovery_dialogs: set[CameraDiscoveryDialog] = set()
        self._lazy_init_started = False
        self._alignment_shutdown_signal_connected = False
        self._initial_tab_placeholders: dict[int, QWidget] = {}
        self.cameras_menu: QMenu | None = None
        self.open_scan_action: QAction | None = None
        self.add_scan_action: QAction | None = None

    def _init_shell_controllers(self, services: AppServices | None, factories: UiWidgetFactories) -> None:
        self._services = (
            services
            if services is not None
            else AppServices.create(
                self._config,
                settings=self._settings,
                factories=factories,
                shutdown_coordinator=self._shutdown_coordinator,
            )
        )
        from ui.plots.matlab_fig_export import create_matlab_engine_manager

        self.matlab_engine_manager = create_matlab_engine_manager(self)
        self.matlab_engine_manager.state_changed.connect(self._refresh_global_status)
        self.matlab_engine_manager.shutdown_failed.connect(self._report_matlab_shutdown_failure)
        self._ct400_error_reset_timer = QTimer(self)
        self._ct400_error_reset_timer.setSingleShot(True)
        self._ct400_error_reset_timer.timeout.connect(self._reset_ct400_error_visuals)

        self._lazy_tabs = LazyTabRegistry(
            self,
            self._services,
            LazyTabBindings(
                tab_widget=self.tab_widget,
                shared_scan_settings=self.shared_scan_settings,
                get_matlab_engine_manager=lambda: self.matlab_engine_manager,
                placeholders=self._initial_tab_placeholders,
            ),
            LazyTabHooks(
                initialize_scan_tab=self._on_scan_tab_initialized,
                on_alignment_tab_ready=self._on_alignment_tab_ready,
                connect_pm5020_signals=self._connect_pm5020_signals,
                on_pm5020_tab_ready=self._on_pm5020_tab_ready,
                connect_edfa_signals=self._connect_edfa_signals,
                on_edfa_tab_ready=self._on_edfa_tab_ready,
            ),
        )
        self._chrome = WindowChromeController(
            self,
            self._services,
            ChromeWidgets(
                main_splitter=self.main_splitter,
                control_container=self.control_container,
                log_console_action=self.log_console_action,
                pm5020_connect_action=self.pm5020_connect_action,
                edfa_connect_action=self.edfa_connect_action,
                edfa_observations_status_label=self.edfa_observations_status_label,
                ct400_status_label=self.ct400_status_label,
                cameras_status_label=self.cameras_status_label,
                pm5020_status_label=self.pm5020_status_label,
                matlab_status_label=self.matlab_status_label,
                activity_status_label=self.activity_status_label,
            ),
            ChromeHooks(
                get_control_panel_if_created=lambda: self._lazy_tabs.control_panel,
                get_pm5020_panel_if_created=lambda: self._lazy_tabs.pm5020_panel,
                ensure_pm5020_panel=lambda: self.pm5020_panel,
                get_edfa_panel_if_created=lambda: self._lazy_tabs.edfa_panel,
                ensure_edfa_panel=lambda: self.edfa_panel,
                get_ct400_status_inputs=self._ct400_status_bar_inputs,
                get_camera_panels=lambda: self.camera_panels,
                get_camera_recovery_ids=lambda: self._camera_recovery_tasks,
                get_matlab_state=lambda: self.matlab_engine_manager.state,
            ),
        )
        self._scan_io = ScanIOController(
            self,
            self._services,
            ScanIOWidgets(
                histogram_control=self.histogram_control,
                histogram_widget=self.histogram_widget,
                histogram_plot_container=self.histogram_plot_container,
                histogram_plot_layout=self.histogram_plot_layout,
                open_scan_action=self.open_scan_action,
                add_scan_action=self.add_scan_action,
            ),
            ScanIOHooks(
                select_scan_tab=lambda: self.tab_widget.setCurrentIndex(1),
                get_plot_widget_if_created=lambda: self._lazy_tabs.plot_widget,
                ensure_plot_widget=lambda: self.plot_widget,
                get_control_panel_if_created=lambda: self._lazy_tabs.control_panel,
                get_pm5020_panel_if_created=lambda: self._lazy_tabs.pm5020_panel,
                get_ct400_device=lambda: self.ct400_device,
                get_ct400_operation_state=lambda: self._ct400_operation_state,
                on_power_monitor_export_idle=self._resume_close_after_power_monitor_export,
            ),
        )
        self._piezo_alignment = PiezoAlignmentController(
            self,
            self._services,
            PiezoWidgets(
                connect_left_action=self.piezo_connect_left_action,
                connect_right_action=self.piezo_connect_right_action,
            ),
            PiezoAlignmentHooks(
                get_alignment_tab_if_created=lambda: self._lazy_tabs.alignment_tab,
                ensure_alignment_tab=lambda: self.alignment_tab,
                get_ct400_device=lambda: self.ct400_device,
                get_ct400_operation_state=lambda: self._ct400_operation_state,
                is_ct400_configured_simulation=self._ct400_is_configured_simulation,
                is_ct400_campaign_active=self.is_ct400_campaign_active,
                is_ct400_lease_available=self._ct400_lease_available_for_new_operation,
                get_ct400_alignment_auth_state=self._ct400_alignment_auth_state,
                track_init_task=self._track_init_task,
            ),
        )
        self._piezo_alignment.piezo_connection_succeeded.connect(self.piezo_connection_succeeded)
        self._piezo_alignment.piezo_connection_failed.connect(self.piezo_connection_failed)

        self._update_ct400_retry_action()
        self._piezo_alignment.update_piezo_action("left")
        self._piezo_alignment.update_piezo_action("right")
        self._scan_io.update_scan_import_actions()
        self._chrome.update_pm5020_action()
        self._chrome.update_edfa_action()
        self._update_ct400_visuals(state=CT400Status.UNKNOWN, message="Initializing...")
        self._refresh_global_status()
        self.tab_widget.currentChanged.connect(self._on_lazy_tab_selected)

    def _ct400_status_bar_inputs(self) -> tuple[CT400Status, bool, CT400OperationState]:
        simulated = self._ct400_is_configured_simulation() and is_simulated_ct400(self.ct400_device)
        return (self._ct400_visual_state, simulated, self._ct400_operation_state)

    def _ct400_alignment_auth_state(self) -> tuple[bool, bool, bool, LaserInput | None, LaserInput | None]:
        return (
            self._ct400_scan_state_uncertain,
            self._ct400_recovery_disconnect_completed,
            self._ct400_connection_configured,
            self._ct400_connected_laser_input,
            self._ct400_cleanup_laser_input,
        )

    def _on_scan_tab_initialized(self, _scan_panel: Any, _scan_plot: Any) -> None:
        self._load_scan_defaults_from_config()
        self._connect_scan_signals()
        self._synchronize_new_scan_panel()
        self._update_scan_import_actions()

    def _on_alignment_tab_ready(self, alignment_panel: AlignmentPanel) -> None:
        alignment_panel.alignment_safety_uncertain.connect(self._handle_ct400_scan_safety_uncertain)
        alignment_panel.operation_started.connect(self._handle_alignment_operation_started)
        alignment_panel.operation_finished.connect(self._handle_alignment_operation_finished)
        alignment_panel.set_ct400_operation_state(self._current_ct400_display_operation())
        self._sync_alignment_hardware()

    def _connect_pm5020_signals(self, panel: PM5020Panel) -> None:
        panel.connection_status_changed.connect(self._on_pm5020_connection_status_changed)
        panel.shutdown_complete.connect(self._resume_close_after_pm5020)
        panel.shutdown_timeout.connect(self._on_pm5020_shutdown_timeout)

    def _on_pm5020_tab_ready(self, _panel: PM5020Panel) -> None:
        self._update_pm5020_action()
        self._refresh_global_status()

    def _connect_edfa_signals(self, panel: EDFAReadOnlyPanel) -> None:
        panel.shutdown_complete.connect(self._resume_close_after_edfa)
        panel.shutdown_timeout.connect(self._on_edfa_shutdown_timeout)
        panel.connection_status_changed.connect(self._on_edfa_connection_status_changed)
        panel.observations_changed.connect(self._on_edfa_observations_changed)

    def _on_edfa_tab_ready(self, _panel: EDFAReadOnlyPanel) -> None:
        self._update_edfa_action()

    # ------------------------------------------------------------------
    # Public AppServices and shell controller facades
    # ------------------------------------------------------------------

    @property
    def services(self) -> AppServices:
        assert self._services is not None
        return self._services

    @property
    def config(self) -> AppConfig:
        return self._services.config if self._services is not None else self._config

    @config.setter
    def config(self, value: AppConfig) -> None:
        self._config = value
        if self._services is not None:
            self._services.config = value
            if isinstance(value, AppConfig):
                self._services.ct400_safe_state.sync_state(scan_defaults=value.scan_defaults)

    @property
    def settings(self) -> AppSettings:
        return self._services.settings if self._services is not None else self._settings

    @settings.setter
    def settings(self, value: AppSettings) -> None:
        self._settings = value
        if self._services is not None:
            self._services.settings = value

    @property
    def shutdown_coordinator(self) -> ShutdownCoordinator:
        return self._shutdown_coordinator

    @property
    def device_lease_registry(self) -> DeviceLeaseRegistry:
        return self.services.device_lease_registry

    @device_lease_registry.setter
    def device_lease_registry(self, value: DeviceLeaseRegistry) -> None:
        self.services.device_lease_registry = value

    @property
    def synchronized_owner_leases(self) -> SynchronizedOwnerLeases:
        return self.services.synchronized_owner_leases

    @synchronized_owner_leases.setter
    def synchronized_owner_leases(self, value: SynchronizedOwnerLeases) -> None:
        self.services.synchronized_owner_leases = value

    @property
    def _init_tasks(self) -> set[TaskRunner]:
        return self.services.init_tasks.backing_set

    @property
    def _emergency_safe_state_lock(self) -> Any:
        return self.services.ct400_safe_state.lock

    @property
    def ct400_device(self) -> AbstractCT400 | None:
        return self._ct400_device_ref

    @ct400_device.setter
    def ct400_device(self, value: AbstractCT400 | None) -> None:
        self._ct400_device_ref = value
        if self._services is not None:
            self._services.ct400_safe_state.sync_state(device=value)

    @property
    def is_ct400_connected_state(self) -> bool:
        return self._ct400_connected_state

    @is_ct400_connected_state.setter
    def is_ct400_connected_state(self, value: bool) -> None:
        self._ct400_connected_state = bool(value)
        if self._services is not None:
            self._services.ct400_safe_state.sync_state(is_connected_state=self._ct400_connected_state)

    @property
    def _ct400_connection_configured(self) -> bool:
        return self._ct400_connection_configured_flag

    @_ct400_connection_configured.setter
    def _ct400_connection_configured(self, value: bool) -> None:
        self._ct400_connection_configured_flag = bool(value)
        if self._services is not None:
            self._services.ct400_safe_state.sync_state(connection_configured=self._ct400_connection_configured_flag)

    @property
    def _ct400_cleanup_laser_input(self) -> LaserInput | None:
        return self._ct400_cleanup_laser_input_ref

    @_ct400_cleanup_laser_input.setter
    def _ct400_cleanup_laser_input(self, value: LaserInput | None) -> None:
        self._ct400_cleanup_laser_input_ref = value
        if self._services is not None:
            self._services.ct400_safe_state.sync_state(cleanup_laser_input=value)

    @property
    def has_log_console(self) -> bool:
        """Whether the lazy ``LogConsole`` widget has been instantiated."""
        return self._chrome.has_log_console

    @property
    def log_console(self) -> Any:
        return self._chrome.log_console

    @property
    def log_console_dock(self) -> QDockWidget:
        return self._chrome.log_console_dock

    def configure_log_paths(
        self,
        *,
        log_file: Path | None = None,
        config_path: Path | None = None,
    ) -> None:
        """Record active log and config paths without triggering eager ``LogConsole`` construction."""
        self._chrome.configure_log_paths(log_file=log_file, config_path=config_path)

    def initialized_panel(self, tab_key: str) -> Any | None:
        """Return an already-constructed deferred panel by key without triggering lazy creation."""
        return self._lazy_tabs.initialized_panel(tab_key)

    @property
    def scan_import_busy(self) -> bool:
        """Whether an asynchronous scan import task or its native QThread is still owned."""
        return self._scan_io.is_import_busy

    def stop_lazy_init_timer(self) -> None:
        """Stop the deferred startup initialization timer."""
        self._lazy_init_timer.stop()

    def reset_shell_controllers_for_reuse(self) -> None:
        """Reset R-17 extracted shell controllers and services for module-scoped test reuse."""
        self._lazy_init_timer.stop()
        self.services.init_tasks.clear()
        self.services.ct400_safe_state.reset(scan_defaults=self.config.scan_defaults)
        self._lazy_tabs.reset_for_test_reuse()
        self._scan_io.reset_for_test_reuse()
        self._piezo_alignment.reset_for_test_reuse()
        self._chrome.reset_for_test_reuse()

    # Controller-backed compatibility attributes (zero duplicate state).
    _first_tab: _ForwardAttr[QWidget | None] = _ForwardAttr("_lazy_tabs", "first_tab")
    _control_panel: _ForwardAttr[CT400ControlPanel | None] = _ForwardAttr("_lazy_tabs", "control_panel")
    _plot_widget: _ForwardAttr[PlotWidget | None] = _ForwardAttr("_lazy_tabs", "plot_widget")
    _alignment_tab: _ForwardAttr[AlignmentPanel | None] = _ForwardAttr("_lazy_tabs", "alignment_tab")
    _pm5020_panel: _ForwardAttr[PM5020Panel | None] = _ForwardAttr("_lazy_tabs", "pm5020_panel")
    _edfa_panel: _ForwardAttr[EDFAReadOnlyPanel | None] = _ForwardAttr("_lazy_tabs", "edfa_panel")
    _shg_tab: _ForwardAttr[SimulatedSHGPanel | None] = _ForwardAttr("_lazy_tabs", "shg_tab")
    _lazy_tab_placeholders: _ReadOnlyForwardAttr[dict[int, QWidget]] = _ReadOnlyForwardAttr(
        "_lazy_tabs", "placeholders"
    )
    _constructing_lazy_tab: _ForwardAttr[bool] = _ForwardAttr("_lazy_tabs", "is_constructing")
    piezo_left: _ForwardAttr[AbstractPiezo | None] = _ForwardAttr("_piezo_alignment", "piezo_left")
    piezo_right: _ForwardAttr[AbstractPiezo | None] = _ForwardAttr("_piezo_alignment", "piezo_right")
    piezo_task: _ForwardAttr[TaskRunner | None] = _ForwardAttr("_piezo_alignment", "piezo_task")
    _piezo_discovery_pending: _ForwardAttr[bool] = _ForwardAttr("_piezo_alignment", "piezo_discovery_pending")
    _piezo_operations_in_flight: _ForwardAttr[set[str]] = _ForwardAttr("_piezo_alignment", "piezo_operations_in_flight")
    power_monitor_trace_widget: _ForwardAttr[PowerMonitorTraceWidget | None] = _ForwardAttr(
        "_scan_io", "power_monitor_trace_widget"
    )
    _scan_import_task: _ReadOnlyForwardAttr[TaskRunner | None] = _ReadOnlyForwardAttr("_scan_io", "active_import_task")
    _owned_scan_import_tasks: _ReadOnlyForwardAttr[dict[int, TaskRunner]] = _ReadOnlyForwardAttr(
        "_scan_io", "owned_import_tasks"
    )
    _scan_import_context: _ForwardAttr[Any] = _ForwardAttr("_scan_io", "import_context")
    _scan_import_generation: _ForwardAttr[int] = _ForwardAttr("_scan_io", "import_generation")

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

    def is_lazy_init_complete(self) -> bool:
        """Whether deferred startup initialization has started and all init tasks have finished."""
        return self._lazy_init_started and not self._init_tasks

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
        chrome = getattr(self, "_chrome", None)
        if chrome is not None:
            chrome.restore_ui_preferences()
            return
        saved_geometry = self.settings.geometry()
        if saved_geometry is not None:
            self.restoreGeometry(saved_geometry)
        saved_sizes = self.settings.splitter_sizes(self.main_splitter.count())
        if saved_sizes is not None:
            self.main_splitter.setSizes(saved_sizes)

    def _restore_log_console_preferences(self) -> None:
        chrome = getattr(self, "_chrome", None)
        if chrome is not None:
            chrome.restore_log_console_preferences()
            return
        console_visible = restore_dock_preferences(
            self,
            self.settings,
            self.log_console_dock,
            self.log_console,
            place_on_primary=lambda: self._place_log_console_on_primary_screen(),
            keep_on_screen=lambda: self._keep_log_console_on_available_screen(),
        )
        self.log_console_dock.setVisible(console_visible)
        self.log_console_action.setChecked(console_visible)

    def _place_log_console_on_primary_screen(self) -> None:
        chrome = getattr(self, "_chrome", None)
        if chrome is not None:
            chrome.place_log_console_on_primary_screen()
            return
        place_dock_on_primary_screen(self.log_console_dock)

    def _keep_log_console_on_available_screen(self) -> None:
        chrome = getattr(self, "_chrome", None)
        if chrome is not None:
            chrome.keep_log_console_on_available_screen()
            return
        keep_dock_on_available_screen(
            self.log_console_dock,
            place_on_primary=self._place_log_console_on_primary_screen,
        )

    @Slot(str)
    def connect_piezo(self, side: str) -> None:
        """Connects or disconnects a piezo controller on a worker thread."""
        self._piezo_alignment.connect_piezo(side)

    def _update_piezo_action(self, side: str) -> None:
        self._piezo_alignment.update_piezo_action(side)

    def _ct400_lease_snapshot(self):
        return next(
            (item for item in self.device_lease_registry.snapshot() if item.resource is DeviceResource.CT400),
            None,
        )

    @Slot()
    def _handle_pm5020_connect_action_triggered(self) -> None:
        self._chrome.handle_pm5020_connect_action_triggered()

    @Slot(object, str)
    def _on_pm5020_connection_status_changed(self, state: object, activity: str) -> None:
        self._chrome.on_pm5020_connection_status_changed(state, activity)

    def _update_pm5020_action(self) -> None:
        self._chrome.update_pm5020_action()

    @Slot()
    def _handle_edfa_connect_action_triggered(self) -> None:
        self._chrome.handle_edfa_connect_action_triggered()

    @Slot(object, str)
    def _on_edfa_connection_status_changed(self, state: object, activity: str) -> None:
        self._chrome.on_edfa_connection_status_changed(state, activity)

    @Slot(str)
    def _on_edfa_observations_changed(self, observation: str) -> None:
        self._chrome.on_edfa_observations_changed(observation)

    def _update_edfa_action(self) -> None:
        self._chrome.update_edfa_action()

    def _alignment_hardware_transition_blocked(self) -> bool:
        return self._piezo_alignment.is_alignment_hardware_transition_blocked()

    def _sync_alignment_hardware(self) -> None:
        self._piezo_alignment.sync_alignment_hardware()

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
        return self._piezo_alignment.is_alignment_operation_authorized()

    @Slot(str)
    def _on_piezo_connection_success(self, side: str) -> None:
        self._piezo_alignment.on_piezo_connection_success(side)

    @Slot(str)
    def _on_piezo_disconnection_success(self, side: str) -> None:
        self._piezo_alignment.on_piezo_disconnection_success(side)

    @Slot(str, str)
    def _on_piezo_connection_failed(self, side: str, error_message: str) -> None:
        self._piezo_alignment.on_piezo_connection_failed(side, error_message)

    def _complete_piezo_operation(self, side: str) -> bool:
        return self._piezo_alignment.complete_piezo_operation(side)

    def _resume_close_after_piezo_operation(self) -> None:
        self._piezo_alignment.resume_close_after_piezo_operation()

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

    def _init_piezos_lazy(self) -> None:
        """Initializes the Piezo controllers on a background thread."""
        self._piezo_alignment.init_piezos_lazy()

    def _track_init_task(self, task: TaskRunner) -> None:
        """Own an initialization task until its thread reaches its final boundary."""
        self.services.init_tasks.add(task)
        self._tracked_init_thread_tasks[id(task.worker_thread)] = task
        task.worker_thread.finished.connect(self._on_tracked_init_worker_thread_finished)

    @Slot()
    def _on_tracked_init_worker_thread_finished(self) -> None:
        sender = self.sender()
        task = self._tracked_init_thread_tasks.pop(id(sender), None) if sender is not None else None
        if task is not None:
            self._init_task_thread_finished.emit(task)

    @Slot(object)
    def _on_init_task_thread_finished(self, task) -> None:
        """Release exactly the initialization task whose thread finished."""
        if not self.services.init_tasks.contains(task):
            return
        self.services.init_tasks.remove(task)
        if self.shutdown_coordinator.notify_work_finished(
            PendingCloseFlag.INIT,
            still_busy=self.services.init_tasks.has_active,
        ):
            logger.info("All initialization tasks finished; resuming deferred application close.")
            QTimer.singleShot(0, self, self.close)

    @Slot(object)
    def _on_piezo_init_task_finished(self, task: object) -> None:
        """Clear only the piezo task whose thread just finished."""
        self._piezo_alignment.on_piezo_init_task_finished(task)

    def _start_vimbasystem(self):
        """Start the proprietary Vimba SDK off the GUI thread.

        A Vimba context is published to MainWindow only at the final QThread
        boundary, never while native startup/discovery is still in progress.
        """
        if not self.services.factories.enable_vimba_startup:
            return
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

    def _init_ui(self, factories: UiWidgetFactories | None = None) -> None:
        """Constructs the main user interface of the application."""
        logger.debug("Initializing UI...")
        resolved_factories = factories if factories is not None else UiWidgetFactories()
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
        control_layout = QVBoxLayout(self.control_container)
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
        hist_ctrl_cls = resolved_factories.histogram_control_cls or HistogramControlPanel
        hist_widget_cls = resolved_factories.histogram_widget_cls or HistogramWidget
        self.histogram_control = hist_ctrl_cls(None, self.config)
        hist_detector_keys = [cb.text() for cb in self.histogram_control.detector_cbs]
        self.histogram_widget = hist_widget_cls(self.histogram_control, hist_detector_keys)
        self.histogram_plot_container = QWidget()
        self.histogram_plot_layout = QVBoxLayout(self.histogram_plot_container)
        self.histogram_plot_layout.setContentsMargins(0, 0, 0, 0)
        self.histogram_plot_layout.setSpacing(4)
        self.histogram_plot_layout.addWidget(self.histogram_widget, stretch=1)
        second_tab_layout.addWidget(self.histogram_control, stretch=0)
        second_tab_layout.addWidget(self.histogram_plot_container, stretch=1)
        self.tab_widget.addTab(self.second_tab, "Power Monitor")

        # Keep real Power Monitor usable without constructing inactive views.
        for label in DEFERRED_TAB_LABELS:
            index = self.tab_widget.count()
            placeholder = QWidget(self.tab_widget)
            placeholder.setObjectName(f"DeferredTab{index}")
            placeholder_layout = QVBoxLayout(placeholder)
            loading = QLabel(f"Select {label} to initialize this view", placeholder)
            loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
            placeholder_layout.addWidget(loading)
            self._initial_tab_placeholders[index] = placeholder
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
        self._lazy_tabs.on_tab_selected(index)

    def _ensure_lazy_tab(self, index: int) -> None:
        self._lazy_tabs.ensure_tab(index)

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
    def _on_piezos_initialized(self, piezo_left: AbstractPiezo | None, piezo_right: AbstractPiezo | None) -> None:
        self._piezo_alignment.on_piezos_initialized(piezo_left, piezo_right)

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
        self._chrome.toggle_log_console(visible)

    @Slot(str)
    def _on_piezo_init_failed(self, error_message: str) -> None:
        self._piezo_alignment.on_piezo_init_failed(error_message)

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

        self._piezo_alignment.refresh_alignment_control_availability()

        if state == CT400Status.ERROR:
            self._ct400_error_reset_timer.start(3000)
        elif self._ct400_error_reset_timer.isActive():
            self._ct400_error_reset_timer.stop()

        self.is_ct400_connected_state = state == CT400Status.CONNECTED
        self._refresh_global_status()
        self._update_ct400_retry_action()

    @staticmethod
    def _render_status_label(label: QLabel, status) -> None:
        render_status_label(label, status)

    def _refresh_global_status(self) -> None:
        """Render compact status from existing lifecycle owners without device reads."""
        chrome = getattr(self, "_chrome", None)
        if chrome is not None:
            chrome.refresh_global_status()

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
        self._piezo_alignment.show_piezo_configuration()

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
        self._scan_io.open_scan_file()

    @Slot()
    def _add_scan_to_plot(self) -> None:
        """Add a saved scan without replacing the current measurement or reference."""
        self._scan_io.add_scan_to_plot()

    def _import_scan(self, *, add_overlay: bool) -> None:
        self._scan_io.import_scan(add_overlay=add_overlay)

    def _apply_imported_scan(self, scan: Any, *, add_overlay: bool) -> None:
        self._scan_io.apply_imported_scan(scan, add_overlay=add_overlay)

    def _scan_import_is_blocked(self) -> bool:
        return self._scan_io.is_scan_import_blocked()

    def _update_scan_import_actions(self) -> None:
        self._scan_io.update_scan_import_actions()

    def _scan_import_shutdown_in_progress(self) -> bool:
        scan_io = getattr(self, "_scan_io", None)
        if scan_io is not None:
            return scan_io.is_shutdown_in_progress()
        return is_scan_import_shutdown_in_progress(self)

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
            self._scan_io.increment_import_generation()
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
    def _handle_ct400_scan_safety_uncertain(self, issue: CT400SafetyIssue):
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

    def _build_third_party_notices_dialog(self) -> QDialog:
        from ui.notices_dialog import ThirdPartyNoticesDialog

        return ThirdPartyNoticesDialog(self)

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

    def _show_about_dialog(self) -> None:
        """Displays the 'About' message box with application info."""
        from ui.notices_dialog import show_about_dialog

        show_about_dialog(self, app_name=self.config.app_name, app_version=QApplication.applicationVersion())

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
    def _handle_scan_data(self, measurement) -> None:
        self._scan_io.handle_scan_data(measurement)

    @Slot(dict)
    def handle_power_data(self, power_data: dict) -> None:
        self._scan_io.handle_power_data(power_data)

    @Slot(object)
    def _handle_power_monitor_recording_started(self, settings: PowerMonitorAcquisitionSettings) -> None:
        self._scan_io.handle_power_monitor_recording_started(settings)

    @Slot(object)
    def _handle_power_monitor_recording_sample(self, sample: PowerMonitorRecordingSample) -> None:
        self._scan_io.handle_power_monitor_recording_sample(sample)

    @Slot(object)
    def _handle_power_monitor_recording_completed(self, recording: PowerMonitorRecording) -> None:
        scan_io = getattr(self, "_scan_io", None)
        if scan_io is not None:
            scan_io.handle_power_monitor_recording_completed(recording)
            return
        finalize_power_monitor_trace_recording(self.power_monitor_trace_widget, recording)

    def set_unsaved_prompts_suppressed(self, suppressed: bool) -> None:
        """Enable or disable unsaved-acquisition confirmation dialogs for this window."""
        self._suppress_unsaved_prompts = bool(suppressed)

    def _has_unsaved_scan_acquisition(self) -> bool:
        return self._scan_io.has_unsaved_scan_acquisition()

    def _has_unsaved_power_monitor_recording(self) -> bool:
        return self._scan_io.has_unsaved_power_monitor_recording()

    def _has_unsaved_pm5020_traces(self) -> bool:
        return self._scan_io.has_unsaved_pm5020_traces()

    def unsaved_acquisition_descriptions(self) -> list[str]:
        """Return human-readable labels for every unsaved acquisition currently in memory."""
        return self._scan_io.unsaved_acquisition_descriptions()

    def has_unsaved_acquisition(self) -> bool:
        """Whether any active or completed acquisition in memory has not yet been saved."""
        return self._scan_io.has_unsaved_acquisition()

    @Slot()
    def _handle_power_monitor_recording_discarded(self) -> None:
        self._scan_io.handle_power_monitor_recording_discarded()

    @Slot(str)
    def _handle_power_monitor_recording_finalization_failed(self, message: str) -> None:
        self._scan_io.handle_power_monitor_recording_finalization_failed(message)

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

        Delegates strictly to the plain non-QObject ``CT400SafeStateHandle`` on
        ``AppServices`` so ``sys.excepthook``, ``threading.excepthook``, and
        ``aboutToQuit`` never touch Qt widgets or QObject wrappers.
        """
        return self.services.ct400_safe_state.emergency_disable_laser()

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
            scan_import_active=self.scan_import_busy,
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
        self._piezo_alignment.disconnect_piezos_for_shutdown()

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
        self._lazy_init_timer.stop()
        self._ct400_error_reset_timer.stop()
        self._active_camera_discovery_dialogs.clear()
        self._retired_camera_discovery_dialogs.clear()
        self._ct400_init_worker_attempts.clear()
        self._ct400_init_thread_contexts.clear()
        self._tracked_init_thread_tasks.clear()
        self._vimba_init_thread_contexts.clear()
        self._camera_recovery_thread_contexts.clear()
        self._piezo_alignment.finish_shutdown_ui()
        try:
            self.matlab_engine_manager.state_changed.disconnect(self._refresh_global_status)
        except (AttributeError, RuntimeError, TypeError):
            pass
        self._chrome.finish_shutdown_ui()

    def _save_ui_preferences(self) -> None:
        """Save only presentation state and the selected scan detector IDs."""
        chrome = getattr(self, "_chrome", None)
        if chrome is not None:
            chrome.save_ui_preferences()
            return
        if not self.isFullScreen():
            self.settings.set_geometry(self.saveGeometry())
        if self.control_container.isVisible():
            self.settings.set_splitter_sizes(self.main_splitter.sizes())
        console = getattr(self, "log_console", None)
        dock = getattr(self, "log_console_dock", None)
        if console is None or dock is None:
            self.settings.set_log_console_visible(False)
        else:
            self.settings.set_log_console_visible(dock.isVisible())
            self.settings.set_log_console_state(self.saveState())
            self.settings.set_log_console_layout_version(2)
            if dock.isFloating():
                self.settings.set_log_console_geometry(dock.saveGeometry())
            self.settings.set_log_console_level(console.level_filter.currentText())
        if self._control_panel is not None:
            self.settings.set_scan_detectors(
                [detector.value for detector in self._control_panel.selected_scan_detectors()]
            )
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


_LAZY_EXPORTS: dict[str, str] = {
    "CT400ControlPanel": "ui.ct400_scan_panel",
    "PiezoConnectionSignals": "hardware.piezo_connection_worker",
    "PiezoConnectionWorker": "hardware.piezo_connection_worker",
    "PlotWidget": "ui.plots.scan_plot_widget",
    "PowerMonitorTraceWidget": "ui.plots.power_monitor_trace",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is not None:
        return getattr(__import__(module_name, fromlist=(name,)), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

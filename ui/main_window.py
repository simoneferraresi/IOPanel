"""Thin MainWindow composition shell delegating domain lifecycles to ``ui/shell/`` controllers (Layer 4)."""

from __future__ import annotations

import logging
import sys
import warnings
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

from PySide6 import QtGui
from PySide6.QtCore import (
    QSignalBlocker,
    Qt,
    QThreadPool,  # noqa: F401 - compatibility re-export.
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,  # noqa: F401 - compatibility re-export for test/caller lookups.
    QWidget,
)

from app_settings import AppSettings
from config_model import AppConfig, CameraConfig
from hardware.ct400_types import LaserInput
from hardware.edfa_types import EDFAState
from hardware.interfaces import AbstractCT400, AbstractPiezo, is_simulated_ct400
from logic.ct400_state_machine import CT400ConnectionSnapshot, CT400OperationState, CT400Status
from logic.device_lease_registry import DeviceLease, DeviceLeaseRegistry
from logic.matlab_engine_manager import (
    MATLAB_ENGINE_AVAILABLE,
    MatlabEngineManager,
    MatlabEngineState,  # noqa: F401 - compatibility re-export.
)
from logic.power_monitor_recording import PowerMonitorRecording
from logic.scan_settings import ScanSettings
from logic.shutdown_coordinator import PendingCloseFlag, ShutdownCoordinator
from logic.synchronized_owner_leases import SynchronizedOwnerLeases
from logic.task_runner import TaskRunner
from ui.application_icons import application_icon
from ui.ct400_monitor_panel import HistogramControlPanel
from ui.plots.histogram_widget import HistogramWidget
from ui.shell import camera_controller, piezo_alignment_controller
from ui.shell.app_services import (
    AppServices,
    Ct400FsmAttr,
    ForwardAttr,
    ForwardMethod,
    LazyTabAttr,
    PendingFlagAttr,
    UiWidgetFactories,
)
from ui.shell.chrome_controller import (
    ChromeHooks,
    ChromeWidgets,
    WindowChromeController,
    keep_dock_on_available_screen,
    place_dock_on_primary_screen,
    render_status_label,
    restore_dock_preferences,
    save_window_preferences,
)
from ui.shell.ct400_controller import CT400Controller, CT400Hooks, CT400Widgets
from ui.shell.lazy_tab_registry import DEFERRED_TAB_LABELS, LazyTabBindings, LazyTabHooks, LazyTabRegistry
from ui.shell.scan_io_controller import (
    ScanIOController,
    ScanIOHooks,
    ScanIOWidgets,
    finalize_power_monitor_trace_recording,
    is_scan_import_shutdown_in_progress,
)
from ui.shell.shutdown_orchestrator import ShutdownHooks, WindowShutdownOrchestrator

if TYPE_CHECKING:
    from PySide6.QtWidgets import QDockWidget

    from hardware.camera import BaseQtCamera
    from ui.alignment_panel import AlignmentPanel
    from ui.camera_widgets import CameraPanel
    from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog
    from ui.ct400_scan_panel import CT400ControlPanel
    from ui.discovery_dialog import CameraDiscoveryDialog
    from ui.edfa_panel import EDFAReadOnlyPanel
    from ui.plots.power_monitor_trace import PowerMonitorTraceWidget
    from ui.plots.scan_plot_widget import PlotWidget
    from ui.pm5020_panel import PM5020Panel
    from ui.shg_synchronized_panel import SimulatedSHGPanel

logger = logging.getLogger("LabApp.main_window")


def _disconnect_quietly(signal: Any, slot: Any) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            signal.disconnect(slot)
    except (AttributeError, RuntimeError, TypeError):
        pass


class MainWindow(QMainWindow):
    """Main application window composing core widgets and ``ui/shell/`` lifecycle controllers."""

    _ct400_attempt_status = Signal(int, str, str)
    piezo_connection_succeeded = Signal(str)
    piezo_connection_failed = Signal(str, str)
    shutdown_complete = Signal()

    def __init__(
        self,
        config: AppConfig,
        parent: QWidget | None = None,
        settings: AppSettings | None = None,
        *,
        suppress_unsaved_prompts: bool = False,
        services: AppServices | None = None,
    ) -> None:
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
        self.unsaved_prompts_suppressed: bool = bool(suppress_unsaved_prompts)
        self._application_icon_id = self._settings.application_icon()
        self._set_application_icon(self._application_icon_id)
        logger.info("Initializing MainWindow...")

        self.shared_scan_settings = ScanSettings()
        self._lazy_init_started = False
        self._cinema_mode = False
        self._initial_tab_placeholders: dict[int, QWidget] = {}
        self.cameras_menu: QMenu | None = None
        self.open_scan_action: QAction | None = None
        self.add_scan_action: QAction | None = None

        # Construct core widgets strictly BEFORE AppServices and QObject controllers (S-VETO-5).
        self._init_ui(factories)
        self._init_shell_controllers(services, factories)
        self._restore_log_console_preferences()
        self._restore_ui_preferences()
        self._load_defaults_from_config()
        self._connect_signals()

        self._lazy_init_timer = QTimer(self)
        self._lazy_init_timer.setSingleShot(True)
        self._lazy_init_timer.timeout.connect(self._begin_lazy_init)
        if factories.enable_lazy_init_timer:
            self._lazy_init_timer.start(100)
        logger.info("MainWindow __init__ complete. Hardware initialization deferred.")

    def _init_ui(self, factories: UiWidgetFactories | None = None) -> None:
        from ui.main_window_layout import MainWindowMenuCallbacks, build_main_window_ui

        resolved = factories if factories is not None else UiWidgetFactories()
        parts = build_main_window_ui(
            self,
            self.config,
            hist_control_cls=resolved.histogram_control_cls or HistogramControlPanel,
            hist_widget_cls=resolved.histogram_widget_cls or HistogramWidget,
            deferred_tab_labels=DEFERRED_TAB_LABELS,
            callbacks=MainWindowMenuCallbacks(
                exit_cinema_mode=self.exit_cinema_mode,
                open_scan_file=lambda: self._open_scan_file(),
                add_scan_to_plot=lambda: self._add_scan_to_plot(),
                close_window=self.close,
                show_camera_discovery=lambda: self._show_camera_discovery_dialog(),
                show_third_party_notices=self._show_third_party_notices_dialog,
                show_about=self._show_about_dialog,
                refresh_instruments=self._on_refresh_instruments_triggered,
                retry_ct400=lambda: self._retry_ct400_initialization(),
                ct400_connect=self._handle_ct400_connect_action_triggered,
                pm5020_connect=lambda: self._handle_pm5020_connect_action_triggered(),
                edfa_connect=lambda: self._handle_edfa_connect_action_triggered(),
                piezo_connect_left=lambda: self.connect_piezo("left"),
                piezo_connect_right=lambda: self.connect_piezo("right"),
                show_piezo_config=lambda: self._piezo_alignment.show_piezo_configuration(),
                show_ct400_calibration=lambda: self._show_ct400_calibration(),
                show_ct400_campaign=lambda: self._show_ct400_supervised_campaign(),
                show_appearance=self._show_appearance_dialog,
                toggle_log_console=lambda visible: self._chrome.toggle_log_console(visible),
                set_cinema_mode=self.set_cinema_mode,
            ),
        )
        self.cinema_mode_banner = parts.cinema_mode_banner
        self.cinema_mode_banner_label = parts.cinema_mode_banner_label
        self.exit_cinema_mode_btn = parts.exit_cinema_mode_btn
        self._cinema_mode_escape_shortcut = parts.cinema_mode_escape_shortcut
        self.main_splitter = parts.main_splitter
        self.camera_container = parts.camera_container
        self.camera_layout = parts.camera_layout
        self.control_container = parts.control_container
        self.tab_widget = parts.tab_widget
        self.second_tab = parts.second_tab
        self.histogram_control = parts.histogram_control
        self.histogram_widget = parts.histogram_widget
        self.histogram_plot_container = parts.histogram_plot_container
        self.histogram_plot_layout = parts.histogram_plot_layout
        self._initial_tab_placeholders = parts.initial_tab_placeholders
        self.edfa_observations_status_label = parts.edfa_observations_status_label
        self.ct400_status_label = parts.ct400_status_label
        self.cameras_status_label = parts.cameras_status_label
        self.pm5020_status_label = parts.pm5020_status_label
        self.matlab_status_label = parts.matlab_status_label
        self.activity_status_label = parts.activity_status_label
        self.file_menu = parts.file_menu
        self.view_menu = parts.view_menu
        self.instrument_menu = parts.instrument_menu
        self.cameras_menu = parts.cameras_menu
        self.help_menu = parts.help_menu
        self.open_scan_action = parts.open_scan_action
        self.add_scan_action = parts.add_scan_action
        self.third_party_notices_action = parts.third_party_notices_action
        self.about_action = parts.about_action
        self.ct400_retry_action = parts.ct400_retry_action
        self.ct400_connect_action = parts.ct400_connect_action
        self.pm5020_connect_action = parts.pm5020_connect_action
        self.edfa_connect_action = parts.edfa_connect_action
        self.piezo_connect_left_action = parts.piezo_connect_left_action
        self.piezo_connect_right_action = parts.piezo_connect_right_action
        self.piezo_config_action = parts.piezo_config_action
        self.application_icon_action = parts.application_icon_action
        self.log_console_action = parts.log_console_action
        self.cinema_mode_action = parts.cinema_mode_action

    def _create_matlab_engine_manager(self) -> MatlabEngineManager:
        if "ui.plot_widgets" in sys.modules or "ui.plots.matlab_fig_export" in sys.modules:
            from ui.plots.matlab_fig_export import create_matlab_engine_manager

            return create_matlab_engine_manager(self)

        def _start_deferred(**kwargs: Any) -> Any:
            from ui.plots.matlab_fig_export import start_matlab_for_plot

            return start_matlab_for_plot(**kwargs)

        return MatlabEngineManager(
            available=MATLAB_ENGINE_AVAILABLE,
            start_engine=_start_deferred if MATLAB_ENGINE_AVAILABLE else None,
            parent=self,
        )

    def _init_shell_controllers(self, services: AppServices | None, factories: UiWidgetFactories) -> None:
        self._services = services or AppServices.create(
            self._config, settings=self._settings, factories=factories, shutdown_coordinator=self._shutdown_coordinator
        )
        self.matlab_engine_manager = self._create_matlab_engine_manager()
        self.matlab_engine_manager.state_changed.connect(self._refresh_global_status)
        self._init_view_controllers()
        self._init_device_and_shutdown_controllers()
        self.matlab_engine_manager.shutdown_failed.connect(self._shutdown.report_matlab_shutdown_failure)

        self._ct400.init_coordinator.update_retry_action()
        self._piezo_alignment.update_piezo_action("left")
        self._piezo_alignment.update_piezo_action("right")
        self._scan_io.update_scan_import_actions()
        self._chrome.update_pm5020_action()
        self._chrome.update_edfa_action()
        self._ct400.update_visuals(CT400Status.UNKNOWN, "Initializing...")
        self._refresh_global_status()
        self.tab_widget.currentChanged.connect(self._lazy_tabs.on_tab_selected)

    def _init_view_controllers(self) -> None:
        assert self._services is not None
        self._lazy_tabs = LazyTabRegistry(
            self,
            self._services,
            LazyTabBindings(
                self.tab_widget,
                self.shared_scan_settings,
                lambda: self.matlab_engine_manager,
                self._initial_tab_placeholders,
            ),
            LazyTabHooks(
                self._on_scan_tab_initialized,
                self._on_alignment_tab_ready,
                self._connect_pm5020_signals,
                self._on_pm5020_tab_ready,
                self._connect_edfa_signals,
                self._on_edfa_tab_ready,
            ),
        )
        self._chrome = WindowChromeController(
            self,
            self._services,
            ChromeWidgets(
                self.main_splitter,
                self.control_container,
                self.log_console_action,
                self.pm5020_connect_action,
                self.edfa_connect_action,
                self.edfa_observations_status_label,
                self.ct400_status_label,
                self.cameras_status_label,
                self.pm5020_status_label,
                self.matlab_status_label,
                self.activity_status_label,
            ),
            ChromeHooks(
                lambda: self._lazy_tabs.control_panel,
                lambda: self._lazy_tabs.pm5020_panel,
                lambda: self.pm5020_panel,
                lambda: self._lazy_tabs.edfa_panel,
                lambda: self.edfa_panel,
                lambda: self._ct400.status_bar_inputs(),
                lambda: self._camera.camera_panels,
                lambda: self._camera.camera_recovery_tasks,
                lambda: self.matlab_engine_manager.state,
            ),
        )
        self._scan_io = ScanIOController(
            self,
            self._services,
            ScanIOWidgets(
                self.histogram_control,
                self.histogram_widget,
                self.histogram_plot_container,
                self.histogram_plot_layout,
                self.open_scan_action,
                self.add_scan_action,
            ),
            ScanIOHooks(
                lambda: self.tab_widget.setCurrentIndex(1),
                lambda: self._lazy_tabs.plot_widget,
                lambda: self.plot_widget,
                lambda: self._lazy_tabs.control_panel,
                lambda: self._lazy_tabs.pm5020_panel,
                lambda: self._ct400.fsm.device,
                lambda: self._ct400.fsm.operation_state,
                lambda: self._shutdown.notify_work_finished(PendingCloseFlag.POWER_MONITOR_EXPORT),
            ),
        )

    def _init_device_and_shutdown_controllers(self) -> None:
        assert self._services is not None
        self._piezo_alignment = piezo_alignment_controller.PiezoAlignmentController(
            self,
            self._services,
            piezo_alignment_controller.PiezoWidgets(self.piezo_connect_left_action, self.piezo_connect_right_action),
            piezo_alignment_controller.PiezoAlignmentHooks(
                lambda: self._lazy_tabs.alignment_tab,
                lambda: self.alignment_tab,
                lambda: self._ct400.fsm.device,
                lambda: self._ct400.fsm.operation_state,
                lambda: self._ct400.is_configured_simulation(),
                lambda: self._ct400.init_coordinator.is_campaign_active(),
                lambda: self._ct400.is_lease_available_for_new_operation(),
                lambda: self._ct400.alignment_auth_state(),
                lambda task: self._track_init_task(task),
            ),
        )
        self._piezo_alignment.piezo_connection_succeeded.connect(self.piezo_connection_succeeded)
        self._piezo_alignment.piezo_connection_failed.connect(self.piezo_connection_failed)

        self._ct400 = CT400Controller(
            self,
            self._services,
            CT400Widgets(
                self.ct400_connect_action, self.ct400_retry_action, self.ct400_status_label, self.histogram_control
            ),
            CT400Hooks(
                self._lazy_tabs.initialized_panel,
                lambda: self.control_panel,
                self._piezo_alignment.is_alignment_hardware_transition_blocked,
                self._piezo_alignment.is_alignment_operation_authorized,
                self._piezo_alignment.sync_alignment_hardware,
                self._piezo_alignment.refresh_alignment_control_availability,
                self._scan_io.increment_import_generation,
                self._scan_io.update_scan_import_actions,
                self._refresh_global_status,
                lambda task: self._track_init_task(task),
                lambda busy: self._shutdown.notify_work_finished(PendingCloseFlag.CT400_OPERATION, still_busy=busy),
            ),
        )
        self._ct400.attempt_status.connect(self._ct400_attempt_status)

        self._camera = camera_controller.CameraLifecycleController(
            self,
            self._services,
            camera_controller.CameraWidgets(self.camera_container, self.camera_layout, self.cameras_menu),
            camera_controller.CameraHooks(
                self.toggle_cinema_mode,
                self._refresh_global_status,
                lambda task: self._track_init_task(task),
                lambda cam, panel: self._connect_camera_signals(cam, panel),
                lambda: self._init_cameras_lazy(),
                lambda: self._cleanup_cameras(),
                lambda flag, busy: self._shutdown.notify_work_finished(flag, still_busy=busy),
                lambda: self._shutdown.notify_retirement_progress(),
            ),
        )

        self._shutdown = WindowShutdownOrchestrator(
            self,
            self._services,
            ShutdownHooks(
                self.stop_lazy_init_timer,
                self._lazy_tabs.initialized_panel,
                lambda: self.alignment_tab,
                lambda: self.histogram_control,
                lambda: self._scan_io.power_monitor_trace_widget,
                lambda: self.matlab_engine_manager,
                lambda: self._ct400.init_coordinator.campaign_dialog,
                lambda: self._ct400.fsm.operation_state,
                self._camera.all_camera_discovery_dialogs,
                self._camera.active_camera_discovery_dialogs_running,
                self._camera.cancel_active_camera_recoveries,
                self._camera.is_camera_lifecycle_busy,
                lambda: self._scan_io.is_import_busy,
                self._scan_io.update_scan_import_actions,
                lambda: self._piezo_alignment.piezo_operations_in_flight,
                self._scan_io.unsaved_acquisition_descriptions,
                lambda: (
                    self.ct400_connect_action,
                    self.ct400_retry_action,
                    self.pm5020_connect_action,
                    self.edfa_connect_action,
                    self.piezo_connect_left_action,
                    self.piezo_connect_right_action,
                    self.open_scan_action,
                    self.add_scan_action,
                ),
                lambda ev: self._handle_close_event(ev),
                lambda ev: self._defer_close_for_active_work(ev),
                lambda: self._save_ui_preferences(),
                lambda: self._cleanup_shutdown_panel_workers(),
                lambda: self._cleanup_cameras(),
                self._piezo_alignment.disconnect_piezos_for_shutdown,
                self._ct400.release_for_shutdown,
                lambda: self._cleanup_vimbasystem(),
                lambda: self._finish_shutdown_ui(),
                self.shutdown_complete.emit,
                self._finish_controllers_ui,
                self._disconnect_window_signals,
            ),
        )

    def _finish_controllers_ui(self) -> None:
        for controller in (self._ct400, self._camera, self._piezo_alignment, self._chrome):
            controller.finish_shutdown_ui()

    def _disconnect_window_signals(self) -> None:
        for sig, slot in (
            (self.matlab_engine_manager.state_changed, self._refresh_global_status),
            (self.matlab_engine_manager.shutdown_failed, self._shutdown.report_matlab_shutdown_failure),
            (self.tab_widget.currentChanged, self._lazy_tabs.on_tab_selected),
            (self._piezo_alignment.piezo_connection_succeeded, self.piezo_connection_succeeded),
            (self._piezo_alignment.piezo_connection_failed, self.piezo_connection_failed),
            (self._ct400.attempt_status, self._ct400_attempt_status),
        ):
            _disconnect_quietly(sig, slot)

    # ------------------------------------------------------------------
    # Public AppServices, MainWindowHostProtocol, and reuse facades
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
        ct400 = getattr(self, "_ct400", None)
        if ct400 is not None:
            ct400.rebind_lease_registry(value)

    @property
    def synchronized_owner_leases(self) -> SynchronizedOwnerLeases:
        return self.services.synchronized_owner_leases

    @synchronized_owner_leases.setter
    def synchronized_owner_leases(self, value: SynchronizedOwnerLeases) -> None:
        self.services.synchronized_owner_leases = value

    @property
    def _init_tasks(self) -> set[TaskRunner]:
        return self.services.init_tasks.backing_set

    has_log_console: ForwardAttr[bool] = ForwardAttr("_chrome", "has_log_console", read_only=True)
    log_console: ForwardAttr[Any] = ForwardAttr("_chrome", "log_console", read_only=True)
    log_console_dock: ForwardAttr[QDockWidget] = ForwardAttr("_chrome", "log_console_dock", read_only=True)
    scan_import_busy: ForwardAttr[bool] = ForwardAttr("_scan_io", "is_import_busy", read_only=True)

    def configure_log_paths(self, *, log_file: Path | None = None, config_path: Path | None = None) -> None:
        self._chrome.configure_log_paths(log_file=log_file, config_path=config_path)

    def initialized_panel(self, tab_key: str) -> Any | None:
        return self._lazy_tabs.initialized_panel(tab_key)

    def stop_lazy_init_timer(self) -> None:
        self._lazy_init_timer.stop()

    def reset_shell_controllers_for_reuse(self) -> None:
        """Reset all extracted shell controllers and services for module-scoped test reuse."""
        self._lazy_init_timer.stop()
        self.shutdown_coordinator.reset()
        self.services.init_tasks.clear()
        self.services.ct400_safe_state.reset(scan_defaults=self.config.scan_defaults)
        for controller in (
            self._lazy_tabs,
            self._scan_io,
            self._piezo_alignment,
            self._camera,
            self._shutdown,
            self._ct400,
            self._chrome,
        ):
            controller.reset_for_test_reuse()

    def is_shutdown_requested(self) -> bool:
        return self.shutdown_coordinator.shutdown_requested

    def is_shutdown_complete(self) -> bool:
        return self.shutdown_coordinator.shutdown_complete

    def is_lazy_init_complete(self) -> bool:
        return self._lazy_init_started and not self.services.init_tasks.has_active

    def is_shutdown_in_progress(self) -> bool:
        return self.shutdown_coordinator.is_shutdown_in_progress

    def request_deferred_close(self) -> None:
        self._shutdown.schedule_deferred_close()

    def ct400_connection_snapshot(self) -> CT400ConnectionSnapshot:
        return self._ct400.connection_snapshot()

    def is_ct400_available_for_new_operation(self) -> bool:
        return self._ct400.is_lease_available_for_new_operation()

    def is_ct400_campaign_active(self) -> bool:
        return self._ct400.init_coordinator.is_campaign_active()

    def initialized_pm5020_panel(self) -> PM5020Panel | None:
        return self._lazy_tabs.pm5020_panel

    def is_edfa_disconnected(self) -> bool:
        edfa = self._lazy_tabs.edfa_panel
        return edfa is None or edfa.backend_state is EDFAState.DISCONNECTED

    def begin_synchronized_acquisition_ui(self) -> None:
        self._ct400.begin_synchronized_ui()

    def restore_synchronized_ct400_ui(self) -> None:
        self._ct400.restore_synchronized_ui()

    def refresh_synchronized_status_ui(self, *, refresh_ct400_visuals: bool = False) -> None:
        if refresh_ct400_visuals:
            self._ct400.update_visuals(self._ct400.fsm.visual_state)
        self._chrome.update_pm5020_action()
        self._refresh_global_status()

    def effective_ct400_next_connect_speed_nm_s(self) -> int:
        return self._ct400.effective_next_connect_speed_nm_s()

    def set_ct400_next_connect_speed_override(self, speed_nm_s: int | None) -> None:
        self._ct400.set_next_connect_speed_override(speed_nm_s)

    def emergency_hardware_safe_state(self) -> bool:
        """Cross-thread, widget-free laser disable delegating purely to ``CT400SafeStateHandle`` (S-VETO-5)."""
        return self.services.ct400_safe_state.emergency_disable_laser()

    def set_unsaved_prompts_suppressed(self, suppressed: bool) -> None:
        self.unsaved_prompts_suppressed = bool(suppressed)

    def unsaved_acquisition_descriptions(self) -> list[str]:
        return self._scan_io.unsaved_acquisition_descriptions()

    def has_unsaved_acquisition(self) -> bool:
        return self._scan_io.has_unsaved_acquisition()

    # ------------------------------------------------------------------
    # Controller-backed lazy tab & compatibility descriptors (zero dup state)
    # ------------------------------------------------------------------

    first_tab: LazyTabAttr[QWidget] = LazyTabAttr("_lazy_tabs", 1, "first_tab")
    control_panel: LazyTabAttr[CT400ControlPanel] = LazyTabAttr("_lazy_tabs", 1, "control_panel")
    plot_widget: LazyTabAttr[PlotWidget] = LazyTabAttr("_lazy_tabs", 1, "plot_widget")
    alignment_tab: LazyTabAttr[AlignmentPanel] = LazyTabAttr("_lazy_tabs", 2, "alignment_tab")
    pm5020_panel: LazyTabAttr[PM5020Panel] = LazyTabAttr("_lazy_tabs", 3, "pm5020_panel")
    edfa_panel: LazyTabAttr[EDFAReadOnlyPanel] = LazyTabAttr("_lazy_tabs", 4, "edfa_panel")
    shg_tab: LazyTabAttr[SimulatedSHGPanel] = LazyTabAttr("_lazy_tabs", 5, "shg_tab")

    _first_tab: ForwardAttr[QWidget | None] = ForwardAttr("_lazy_tabs", "first_tab")
    _control_panel: ForwardAttr[CT400ControlPanel | None] = ForwardAttr("_lazy_tabs", "control_panel")
    _plot_widget: ForwardAttr[PlotWidget | None] = ForwardAttr("_lazy_tabs", "plot_widget")
    _alignment_tab: ForwardAttr[AlignmentPanel | None] = ForwardAttr("_lazy_tabs", "alignment_tab")
    _pm5020_panel: ForwardAttr[PM5020Panel | None] = ForwardAttr("_lazy_tabs", "pm5020_panel")
    _edfa_panel: ForwardAttr[EDFAReadOnlyPanel | None] = ForwardAttr("_lazy_tabs", "edfa_panel")
    _shg_tab: ForwardAttr[SimulatedSHGPanel | None] = ForwardAttr("_lazy_tabs", "shg_tab")
    _lazy_tab_placeholders: ForwardAttr[dict[int, QWidget]] = ForwardAttr("_lazy_tabs", "placeholders", read_only=True)
    _constructing_lazy_tab: ForwardAttr[bool] = ForwardAttr("_lazy_tabs", "is_constructing")

    piezo_left: ForwardAttr[AbstractPiezo | None] = ForwardAttr("_piezo_alignment", "piezo_left")
    piezo_right: ForwardAttr[AbstractPiezo | None] = ForwardAttr("_piezo_alignment", "piezo_right")
    piezo_task: ForwardAttr[TaskRunner | None] = ForwardAttr("_piezo_alignment", "piezo_task")
    _piezo_discovery_pending: ForwardAttr[bool] = ForwardAttr("_piezo_alignment", "piezo_discovery_pending")
    _piezo_operations_in_flight: ForwardAttr[set[str]] = ForwardAttr("_piezo_alignment", "piezo_operations_in_flight")

    power_monitor_trace_widget: ForwardAttr[PowerMonitorTraceWidget | None] = ForwardAttr(
        "_scan_io", "power_monitor_trace_widget"
    )
    _scan_import_task: ForwardAttr[TaskRunner | None] = ForwardAttr("_scan_io", "active_import_task", read_only=True)
    _owned_scan_import_tasks: ForwardAttr[dict[int, TaskRunner]] = ForwardAttr(
        "_scan_io", "owned_import_tasks", read_only=True
    )
    _scan_import_context: ForwardAttr[Any] = ForwardAttr("_scan_io", "import_context")
    _scan_import_generation: ForwardAttr[int] = ForwardAttr("_scan_io", "import_generation")

    ct400_device: Ct400FsmAttr[AbstractCT400 | None] = Ct400FsmAttr("_ct400", "device")
    ct400_task: ForwardAttr[TaskRunner | None] = ForwardAttr("_ct400.init_coordinator", "ct400_task")
    is_ct400_connected_state: ForwardAttr[bool] = ForwardAttr("_ct400", "is_connected_state")
    _ct400_visual_state: Ct400FsmAttr[CT400Status] = Ct400FsmAttr("_ct400", "visual_state")
    _ct400_operation_state: Ct400FsmAttr[CT400OperationState] = Ct400FsmAttr("_ct400", "operation_state")
    _ct400_operation_lease: Ct400FsmAttr[DeviceLease | None] = Ct400FsmAttr("_ct400", "operation_lease")
    _ct400_connection_configured: Ct400FsmAttr[bool] = Ct400FsmAttr("_ct400", "connection_configured")
    _ct400_scan_state_uncertain: Ct400FsmAttr[bool] = Ct400FsmAttr("_ct400", "scan_state_uncertain")
    _ct400_uncertain_reason: Ct400FsmAttr[str] = Ct400FsmAttr("_ct400", "uncertain_reason")
    _ct400_recovery_input_matches: Ct400FsmAttr[bool] = Ct400FsmAttr("_ct400", "recovery_input_matches")
    _ct400_recovery_disconnect_completed: Ct400FsmAttr[bool] = Ct400FsmAttr("_ct400", "recovery_disconnect_completed")
    _ct400_connected_laser_input: Ct400FsmAttr[LaserInput | None] = Ct400FsmAttr("_ct400", "connected_laser_input")
    _ct400_cleanup_laser_input: Ct400FsmAttr[LaserInput | None] = Ct400FsmAttr("_ct400", "cleanup_laser_input")
    _ct400_connection_operation_token: Ct400FsmAttr[int] = Ct400FsmAttr("_ct400", "operation_token")
    _ct400_pending_connect_speed: Ct400FsmAttr[tuple[int, int] | None] = Ct400FsmAttr("_ct400", "pending_connect_speed")
    _ct400_connected_speed_nm_s: Ct400FsmAttr[int | None] = Ct400FsmAttr("_ct400", "connected_speed_nm_s")
    _ct400_next_connect_speed_override_nm_s: Ct400FsmAttr[int | None] = Ct400FsmAttr(
        "_ct400", "next_connect_speed_override_nm_s"
    )
    _active_ct400_init_attempt_id: ForwardAttr[int | None] = ForwardAttr(
        "_ct400.init_tracker", "active_init_attempt_id"
    )
    _ct400_latest_finished_attempt_id: ForwardAttr[int] = ForwardAttr(
        "_ct400.init_tracker", "latest_finished_attempt_id"
    )
    _ct400_disposed_candidates: ForwardAttr[weakref.WeakSet[AbstractCT400]] = ForwardAttr(
        "_ct400.init_tracker", "disposed_candidates", read_only=True
    )
    _pending_ct400_device_replacement: ForwardAttr[AbstractCT400 | None] = ForwardAttr(
        "_ct400.init_tracker", "pending_device_replacement"
    )
    _ct400_campaign_dialog: ForwardAttr[CT400SupervisedCampaignDialog | None] = ForwardAttr(
        "_ct400.init_coordinator", "campaign_dialog"
    )
    _ct400_error_reset_timer: ForwardAttr[QTimer] = ForwardAttr("_ct400", "error_reset_timer", read_only=True)

    cameras: ForwardAttr[list[BaseQtCamera]] = ForwardAttr("_camera", "cameras")
    camera_panels: ForwardAttr[dict[str, CameraPanel]] = ForwardAttr("_camera", "camera_panels")
    _camera_shutdown_panels: ForwardAttr[list[CameraPanel]] = ForwardAttr("_camera", "shutdown_panels")
    vmb_instance: ForwardAttr[Any | None] = ForwardAttr("_camera", "vmb_instance")
    _vimba_init_task: ForwardAttr[TaskRunner | None] = ForwardAttr("_camera", "vimba_init_task")
    _camera_recovery_tasks: ForwardAttr[dict[str, TaskRunner]] = ForwardAttr("_camera", "camera_recovery_tasks")
    _active_camera_discovery_dialogs: ForwardAttr[set[CameraDiscoveryDialog]] = ForwardAttr(
        "_camera", "active_discovery_dialogs"
    )
    _retired_camera_discovery_dialogs: ForwardAttr[set[CameraDiscoveryDialog]] = ForwardAttr(
        "_camera", "retired_discovery_dialogs"
    )
    _alignment_shutdown_signal_connected: ForwardAttr[bool] = ForwardAttr(
        "_shutdown", "alignment_shutdown_signal_connected"
    )

    _shutdown_requested: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "shutdown_requested")
    _shutdown_complete: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "shutdown_complete")
    _hardware_cleanup_complete: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "hardware_cleanup_complete")
    _in_close_event: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "in_close_event")
    _deferred_close_needed: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "deferred_close_needed")
    _prompting_unsaved_on_close: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "prompting_unsaved_on_close")
    _unsaved_close_confirmed: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "unsaved_close_confirmed")
    _shutdown_panels_requested: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "shutdown_panels_requested")
    _close_resume_connected: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "close_resume_connected")
    _camera_cleanup_requested: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "camera_cleanup_requested")
    _camera_cleanup_complete: ForwardAttr[bool] = ForwardAttr("shutdown_coordinator", "camera_cleanup_complete")

    _pending_ct400_operation_close = PendingFlagAttr(PendingCloseFlag.CT400_OPERATION)
    _pending_scan_close = PendingFlagAttr(PendingCloseFlag.SCAN)
    _pending_init_close = PendingFlagAttr(PendingCloseFlag.INIT)
    _pending_camera_lifecycle_close = PendingFlagAttr(PendingCloseFlag.CAMERA_LIFECYCLE)
    _pending_camera_discovery_close = PendingFlagAttr(PendingCloseFlag.CAMERA_DISCOVERY)
    _pending_piezo_operation_close = PendingFlagAttr(PendingCloseFlag.PIEZO_OPERATION)
    _pending_edfa_close = PendingFlagAttr(PendingCloseFlag.EDFA)
    _pending_pm5020_close = PendingFlagAttr(PendingCloseFlag.PM5020)
    _pending_scan_import_close = PendingFlagAttr(PendingCloseFlag.SCAN_IMPORT)
    _pending_scan_export_close = PendingFlagAttr(PendingCloseFlag.SCAN_EXPORT)
    _pending_power_monitor_export_close = PendingFlagAttr(PendingCloseFlag.POWER_MONITOR_EXPORT)

    # ------------------------------------------------------------------
    # Tab wiring, defaults, cinema mode, icon, and dialogs
    # ------------------------------------------------------------------

    def _on_scan_tab_initialized(self, _scan_panel: Any, _scan_plot: Any) -> None:
        self._load_scan_defaults_from_config()
        self._connect_scan_signals()
        self._synchronize_new_scan_panel()
        self._scan_io.update_scan_import_actions()

    def _on_alignment_tab_ready(self, alignment_panel: AlignmentPanel) -> None:
        alignment_panel.alignment_safety_uncertain.connect(self._ct400.handle_scan_safety_uncertain)
        alignment_panel.operation_started.connect(self._ct400.handle_alignment_started)
        alignment_panel.operation_finished.connect(self._ct400.handle_alignment_finished)
        alignment_panel.set_ct400_operation_state(self._ct400.current_display_operation())
        self._piezo_alignment.sync_alignment_hardware()

    def _connect_pm5020_signals(self, panel: PM5020Panel) -> None:
        panel.connection_status_changed.connect(self._chrome.on_pm5020_connection_status_changed)
        panel.shutdown_complete.connect(lambda: self._shutdown.notify_work_finished(PendingCloseFlag.PM5020))
        panel.shutdown_timeout.connect(self._shutdown.on_pm5020_shutdown_timeout)

    def _on_pm5020_tab_ready(self, _panel: PM5020Panel) -> None:
        self._chrome.update_pm5020_action()
        self._refresh_global_status()

    def _connect_edfa_signals(self, panel: EDFAReadOnlyPanel) -> None:
        panel.shutdown_complete.connect(lambda: self._shutdown.notify_work_finished(PendingCloseFlag.EDFA))
        panel.shutdown_timeout.connect(self._shutdown.on_edfa_shutdown_timeout)
        panel.connection_status_changed.connect(self._chrome.on_edfa_connection_status_changed)
        panel.observations_changed.connect(self._chrome.on_edfa_observations_changed)

    def _on_edfa_tab_ready(self, _panel: EDFAReadOnlyPanel) -> None:
        self._chrome.update_edfa_action()

    def _load_defaults_from_config(self) -> None:
        try:
            if self._control_panel is not None:
                self._load_scan_defaults_from_config()
            if getattr(self, "histogram_control", None) is not None:
                self.histogram_control.load_defaults_from_config(self.config)
        except Exception:
            logger.exception("Error loading defaults from config")
            self.statusBar().showMessage("Error loading defaults from config", 5000)

    def _load_scan_defaults_from_config(self) -> None:
        panel = self._control_panel
        if panel is None:
            return
        panel.load_defaults_from_config(self.config)
        enabled = set(self.settings.scan_detectors())
        for detector, checkbox in panel.scan_detector_cbs.items():
            checkbox.setChecked(detector.value in enabled)

    def _connect_scan_signals(self) -> None:
        plot, panel = self._plot_widget, self._control_panel
        if plot is None or panel is None:
            return
        plot.open_scan_requested.connect(self._scan_io.open_scan_file)
        plot.add_scan_requested.connect(self._scan_io.add_scan_to_plot)
        plot.scan_export_idle.connect(lambda: self._shutdown.notify_work_finished(PendingCloseFlag.SCAN_EXPORT))
        panel.set_lease_start_authorizer(self._ct400.is_lease_available_for_new_operation)
        panel.set_unsaved_acquisition_checker(self._scan_io.has_unsaved_scan_acquisition)
        panel.scan_data_ready.connect(self._scan_io.handle_scan_data)
        panel.operation_started.connect(self._ct400.handle_scan_started)
        panel.operation_finished.connect(self._ct400.handle_scan_finished)
        panel.scan_safety_uncertain.connect(self._ct400.handle_scan_safety_uncertain)
        panel.scan_warning.connect(lambda message: self.statusBar().showMessage(message, 10000))

    def _connect_signals(self) -> None:
        hc = getattr(self, "histogram_control", None)
        if hc is not None:
            hc.set_lease_start_authorizer(self._ct400.is_lease_available_for_new_operation)
            hc.set_unsaved_recording_checker(self._scan_io.has_unsaved_power_monitor_recording)
            hc.power_data_ready.connect(self._scan_io.handle_power_data)
            hc.recording_started.connect(self._scan_io.handle_power_monitor_recording_started)
            hc.recording_sample_captured.connect(self._scan_io.handle_power_monitor_recording_sample)
            hc.recording_completed.connect(self._scan_io.handle_power_monitor_recording_completed)
            hc.recording_discarded.connect(self._scan_io.handle_power_monitor_recording_discarded)
            hc.recording_finalization_failed.connect(self._scan_io.handle_power_monitor_recording_finalization_failed)
            hc.monitor_safety_uncertain.connect(self._ct400.handle_scan_safety_uncertain)
            hc.operation_started.connect(self._ct400.handle_monitor_started)
            hc.operation_finished.connect(self._ct400.handle_monitor_finished)
        if self._alignment_tab is not None:
            self._alignment_tab.alignment_safety_uncertain.connect(self._ct400.handle_scan_safety_uncertain)
            self._alignment_tab.operation_started.connect(self._ct400.handle_alignment_started)
            self._alignment_tab.operation_finished.connect(self._ct400.handle_alignment_finished)

    def _set_application_icon(self, icon_id: str) -> None:
        icon = application_icon(icon_id)
        self._application_icon_id = icon_id
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.setWindowIcon(icon)
        self.setWindowIcon(icon)

    @Slot(str)
    def _select_application_icon(self, icon_id: str) -> None:
        if icon_id in self.settings.APPLICATION_ICON_IDS and icon_id != self._application_icon_id:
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

    @Slot(bool)
    def set_cinema_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self._cinema_mode = enabled
        self.control_container.setVisible(not enabled)
        self.statusBar().setVisible(not enabled)
        self.cinema_mode_banner.setVisible(enabled)
        self._cinema_mode_escape_shortcut.setEnabled(enabled)
        if hasattr(self, "cinema_mode_action"):
            with QSignalBlocker(self.cinema_mode_action):
                self.cinema_mode_action.setChecked(enabled)

    @Slot()
    def toggle_cinema_mode(self) -> None:
        self.set_cinema_mode(not self._cinema_mode)

    @Slot()
    def exit_cinema_mode(self) -> None:
        if self._cinema_mode:
            self.set_cinema_mode(False)

    @override
    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._cinema_mode:
            self.exit_cinema_mode()
            event.accept()
            return
        super().keyPressEvent(event)

    @override
    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        self._shutdown.close_event(event)

    # ------------------------------------------------------------------
    # Deferred startup & manual instrument refresh entrypoints
    # ------------------------------------------------------------------

    def _begin_lazy_init(self) -> None:
        if self._shutdown_requested or self._lazy_init_started:
            return
        self._lazy_init_started = True
        logger.info("Starting lazy initialization of hardware...")
        if (
            piezo.has_configured_piezo_bindings()
            if (piezo := getattr(self, "_piezo_alignment", None)) is not None
            else piezo_alignment_controller.has_configured_piezo_bindings(self.config)
        ):
            self._init_piezos_lazy()
        self._init_ct400_lazy()
        if (
            camera.needs_vimba_startup()
            if (camera := getattr(self, "_camera", None)) is not None
            else camera_controller.needs_vimba_startup(self.config)
        ):
            self._start_vimbasystem()
        else:
            self._init_cameras_lazy()

    @Slot()
    def _on_refresh_instruments_triggered(self) -> None:
        logger.info("Manual Instrument Refresh requested.")
        if self._shutdown_requested or self._pending_init_close or self._pending_piezo_operation_close:
            return
        if self._piezo_alignment.is_alignment_hardware_transition_blocked():
            self.statusBar().showMessage("Stop alignment before refreshing instruments.", 5000)
            return
        self.statusBar().showMessage("Scanning for instruments...", 3000)
        if not self._piezo_operations_in_flight and not (self.piezo_task and self.piezo_task.worker_thread.isRunning()):
            self._init_piezos_lazy()
        if self.ct400_device is None or is_simulated_ct400(self.ct400_device):
            if not (self.ct400_task and self.ct400_task.worker_thread.isRunning()):
                self._update_ct400_visuals(CT400Status.UNKNOWN, "Searching for CT400...")
                self._init_ct400_lazy()
        else:
            self.statusBar().showMessage("CT400 connected. Scanning Piezos only...", 3000)

    # ------------------------------------------------------------------
    # Compatibility shims (unbound-call safe + monkeypatch-friendly descriptors)
    # ------------------------------------------------------------------

    def _restore_ui_preferences(self) -> None:
        if (chrome := getattr(self, "_chrome", None)) is not None:
            chrome.restore_ui_preferences()
            return
        if (saved_geometry := self.settings.geometry()) is not None:
            self.restoreGeometry(saved_geometry)
        if (saved_sizes := self.settings.splitter_sizes(self.main_splitter.count())) is not None:
            self.main_splitter.setSizes(saved_sizes)

    def _restore_log_console_preferences(self) -> None:
        if (chrome := getattr(self, "_chrome", None)) is not None:
            chrome.restore_log_console_preferences()
            return
        visible = restore_dock_preferences(
            self,
            self.settings,
            self.log_console_dock,
            self.log_console,
            place_on_primary=lambda: self._place_log_console_on_primary_screen(),
            keep_on_screen=lambda: self._keep_log_console_on_available_screen(),
        )
        self.log_console_dock.setVisible(visible)
        self.log_console_action.setChecked(visible)

    def _place_log_console_on_primary_screen(self) -> None:
        chrome = getattr(self, "_chrome", None)
        chrome.place_log_console_on_primary_screen() if chrome is not None else place_dock_on_primary_screen(
            self.log_console_dock
        )

    def _keep_log_console_on_available_screen(self) -> None:
        if (chrome := getattr(self, "_chrome", None)) is not None:
            chrome.keep_log_console_on_available_screen()
            return
        keep_dock_on_available_screen(self.log_console_dock, place_on_primary=self._place_log_console_on_primary_screen)

    def _save_ui_preferences(self) -> None:
        if (chrome := getattr(self, "_chrome", None)) is not None:
            chrome.save_ui_preferences()
            return
        save_window_preferences(
            self,
            self.settings,
            widgets=(
                self.control_container,
                self.main_splitter,
                getattr(self, "log_console", None),
                getattr(self, "log_console_dock", None),
            ),
            panels=(self._control_panel, self._pm5020_panel, self.camera_panels),
        )

    @staticmethod
    def _render_status_label(label: QLabel, status: Any) -> None:
        render_status_label(label, status)

    def _refresh_global_status(self) -> None:
        if (chrome := getattr(self, "_chrome", None)) is not None:
            chrome.refresh_global_status()

    def _scan_import_shutdown_in_progress(self) -> bool:
        scan_io = getattr(self, "_scan_io", None)
        return scan_io.is_shutdown_in_progress() if scan_io is not None else is_scan_import_shutdown_in_progress(self)

    def _handle_power_monitor_recording_completed(self, recording: PowerMonitorRecording) -> None:
        if (scan_io := getattr(self, "_scan_io", None)) is not None:
            scan_io.handle_power_monitor_recording_completed(recording)
            return
        finalize_power_monitor_trace_recording(self.power_monitor_trace_widget, recording)

    def _handle_ct400_connect_action_triggered(self, checked: bool) -> None:
        sender = self.sender()
        self._ct400.handle_connect_action_triggered(
            checked, sender_action=sender if isinstance(sender, QAction) else None
        )

    def _create_camera_panel(self, cam_instance: Any | None, cam_config: CameraConfig) -> Any:
        if (cam_ctrl := getattr(self, "_camera", None)) is not None:
            return cam_ctrl.create_camera_panel(cam_instance, cam_config)
        return camera_controller.create_camera_panel(
            cam_instance,
            cam_config,
            parent=self.camera_container,
            settings=self.settings,
            on_maximize=self.toggle_cinema_mode,
        )

    def _build_third_party_notices_dialog(self) -> QDialog:
        from ui.notices_dialog import ThirdPartyNoticesDialog

        return ThirdPartyNoticesDialog(self)

    def _show_third_party_notices_dialog(self) -> None:
        if self._shutdown_requested:
            return
        dialog = self._build_third_party_notices_dialog()
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _show_about_dialog(self) -> None:
        from ui.notices_dialog import show_about_dialog

        show_about_dialog(self, app_name=self.config.app_name, app_version=QApplication.applicationVersion())

    _on_lazy_tab_selected = ForwardMethod("_lazy_tabs", "on_tab_selected")
    _ensure_lazy_tab = ForwardMethod("_lazy_tabs", "ensure_tab")
    _handle_pm5020_connect_action_triggered = ForwardMethod("_chrome", "handle_pm5020_connect_action_triggered")
    _handle_edfa_connect_action_triggered = ForwardMethod("_chrome", "handle_edfa_connect_action_triggered")

    connect_piezo = ForwardMethod("_piezo_alignment", "connect_piezo")
    _update_piezo_action = ForwardMethod("_piezo_alignment", "update_piezo_action")
    _init_piezos_lazy = ForwardMethod("_piezo_alignment", "init_piezos_lazy")
    _on_piezos_initialized = ForwardMethod("_piezo_alignment", "on_piezos_initialized")
    _on_piezo_init_failed = ForwardMethod("_piezo_alignment", "on_piezo_init_failed")
    _on_piezo_init_task_finished = ForwardMethod("_piezo_alignment", "on_piezo_init_task_finished")
    _on_piezo_connection_success = ForwardMethod("_piezo_alignment", "on_piezo_connection_success")
    _on_piezo_disconnection_success = ForwardMethod("_piezo_alignment", "on_piezo_disconnection_success")
    _on_piezo_connection_failed = ForwardMethod("_piezo_alignment", "on_piezo_connection_failed")
    _complete_piezo_operation = ForwardMethod("_piezo_alignment", "complete_piezo_operation")
    _sync_alignment_hardware = ForwardMethod("_piezo_alignment", "sync_alignment_hardware")
    _is_alignment_operation_authorized = ForwardMethod("_piezo_alignment", "is_alignment_operation_authorized")

    _open_scan_file = ForwardMethod("_scan_io", "open_scan_file")
    _add_scan_to_plot = ForwardMethod("_scan_io", "add_scan_to_plot")
    _apply_imported_scan = ForwardMethod("_scan_io", "apply_imported_scan")
    _update_scan_import_actions = ForwardMethod("_scan_io", "update_scan_import_actions")
    _handle_scan_data = ForwardMethod("_scan_io", "handle_scan_data")
    handle_power_data = ForwardMethod("_scan_io", "handle_power_data")
    _handle_power_monitor_recording_started = ForwardMethod("_scan_io", "handle_power_monitor_recording_started")
    _handle_power_monitor_recording_discarded = ForwardMethod("_scan_io", "handle_power_monitor_recording_discarded")

    _init_ct400_lazy = ForwardMethod("_ct400.init_coordinator", "init_ct400_lazy")
    _on_ct400_status_updated = ForwardMethod("_ct400.init_coordinator", "on_status_updated")
    _on_ct400_attempt_status_updated = ForwardMethod("_ct400.init_coordinator", "on_attempt_status_updated")
    _on_ct400_init_task_finished = ForwardMethod("_ct400.init_coordinator", "on_init_task_finished")
    _on_ct400_initialized = ForwardMethod("_ct400.init_coordinator", "on_ct400_initialized")
    _apply_pending_ct400_device_replacement = ForwardMethod(
        "_ct400.init_coordinator", "apply_pending_device_replacement"
    )
    _update_ct400_visuals = ForwardMethod("_ct400", "update_visuals")
    _update_ct400_retry_action = ForwardMethod("_ct400.init_coordinator", "update_retry_action")
    _retry_ct400_initialization = ForwardMethod("_ct400.init_coordinator", "retry_initialization")
    _ct400_lease_snapshot = ForwardMethod("_ct400", "ct400_lease_snapshot")
    _ct400_lease_available_for_new_operation = ForwardMethod("_ct400", "is_lease_available_for_new_operation")
    _set_ct400_operation_state = ForwardMethod("_ct400", "set_operation_state")
    _handle_ct400_scan_started = ForwardMethod("_ct400", "handle_scan_started")
    _handle_ct400_scan_finished = ForwardMethod("_ct400", "handle_scan_finished")
    _handle_ct400_connection_operation_finished = ForwardMethod("_ct400", "handle_connection_operation_finished")
    _handle_ct400_connection_success = ForwardMethod("_ct400", "handle_connection_success")
    _handle_ct400_connection_failure = ForwardMethod("_ct400", "handle_connection_failure")
    _handle_ct400_disconnection_failure = ForwardMethod("_ct400", "handle_disconnection_failure")
    _handle_ct400_disconnection_success = ForwardMethod("_ct400", "handle_disconnection_success")
    _handle_ct400_scan_safety_uncertain = ForwardMethod("_ct400", "handle_scan_safety_uncertain")
    _disable_configured_ct400_input_for_shutdown = ForwardMethod("_ct400", "disable_configured_input_for_shutdown")
    _synchronize_new_scan_panel = ForwardMethod("_ct400", "synchronize_new_scan_panel")
    _show_ct400_calibration = ForwardMethod("_ct400.init_coordinator", "show_calibration_dialog")
    _show_ct400_supervised_campaign = ForwardMethod("_ct400.init_coordinator", "show_supervised_campaign_dialog")

    _start_vimbasystem = ForwardMethod("_camera", "start_vimbasystem")
    _init_cameras_lazy = ForwardMethod("_camera", "init_cameras_lazy")
    _on_camera_initialized = ForwardMethod("_camera", "on_camera_initialized")
    _connect_camera_signals = ForwardMethod("_camera", "connect_camera_signals")
    _request_camera_recovery = ForwardMethod("_camera", "request_camera_recovery")
    _on_camera_recovery_result = ForwardMethod("_camera", "on_camera_recovery_result")
    _on_camera_recovery_thread_finished = ForwardMethod("_camera", "on_camera_recovery_thread_finished")
    _show_camera_discovery_dialog = ForwardMethod("_camera", "show_camera_discovery_dialog")
    _cleanup_cameras = ForwardMethod("_camera", "cleanup_cameras")
    _cleanup_vimbasystem = ForwardMethod("_camera", "cleanup_vimbasystem")

    _track_init_task = ForwardMethod("_shutdown", "track_init_task")
    _on_init_task_thread_finished = ForwardMethod("_shutdown", "on_init_task_thread_finished")
    _broadcast_shutdown_guards = ForwardMethod("_shutdown", "broadcast_shutdown_guards")
    _handle_close_event = ForwardMethod("_shutdown", "handle_close_event")
    _defer_close_for_active_work = ForwardMethod("_shutdown", "defer_close_for_active_work")
    _cleanup_shutdown_panel_workers = ForwardMethod("_shutdown", "cleanup_shutdown_panel_workers")
    _finish_shutdown_ui = ForwardMethod("_shutdown", "finish_shutdown_ui")
    _on_pm5020_shutdown_timeout = ForwardMethod("_shutdown", "on_pm5020_shutdown_timeout")
    _on_edfa_shutdown_timeout = ForwardMethod("_shutdown", "on_edfa_shutdown_timeout")
    _report_matlab_shutdown_failure = ForwardMethod("_shutdown", "report_matlab_shutdown_failure")


_LAZY_EXPORTS: dict[str, str] = {
    "CT400": "hardware.ct400",
    "CT400ConnectionWorker": "logic.ct400_workers",
    "CT400ControlPanel": "ui.ct400_scan_panel",
    "CT400InitOutcome": "hardware.ct400_init_worker",
    "CT400InitWorker": "hardware.ct400_init_worker",
    "CameraInitWorker": "hardware.camera_init_worker",
    "CameraPanel": "ui.camera_widgets",
    "CameraRecoveryWorker": "hardware.camera_recovery_worker",
    "DummyCT400": "hardware.dummy_ct400",
    "PiezoConnectionSignals": "hardware.piezo_connection_worker",
    "PiezoConnectionWorker": "hardware.piezo_connection_worker",
    "PlotWidget": "ui.plots.scan_plot_widget",
    "PowerMonitorTraceWidget": "ui.plots.power_monitor_trace",
    "SimulatedCamera": "hardware.simulated_camera",
    "VIMBA_AVAILABLE": "hardware.camera",
    "VimbaCam": "hardware.camera",
    "VimbaSystemInitOutcome": "hardware.vimba_system_init_worker",
    "VimbaSystemInitWorker": "hardware.vimba_system_init_worker",
    "VmbSystem": "hardware.camera",
    "VmbSystemError": "hardware.camera",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is not None:
        return getattr(__import__(module_name, fromlist=(name,)), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

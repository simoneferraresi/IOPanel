"""Thin MainWindow composition shell delegating domain lifecycles to ``ui/shell/`` controllers (Layer 4)."""

from __future__ import annotations

import logging
import sys
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

from PySide6 import QtGui
from PySide6.QtCore import (
    QSignalBlocker,
    Qt,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QMainWindow,
    QMenu,
    QWidget,
)

from hardware.edfa_types import EDFAState
from hardware.interfaces import AbstractCT400, AbstractPiezo, is_simulated_ct400
from logic.config_model import AppConfig
from logic.ct400_state_machine import CT400ConnectionSnapshot, CT400Status
from logic.device_lease_registry import DeviceLeaseRegistry
from logic.matlab_engine_manager import MATLAB_ENGINE_AVAILABLE, MatlabEngineManager
from logic.scan_settings import ScanSettings
from logic.shutdown_coordinator import PendingCloseFlag, ShutdownCoordinator
from logic.synchronized_owner_leases import SynchronizedOwnerLeases
from logic.task_runner import TaskRunner
from ui.app_settings import AppSettings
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
    UiWidgetFactories,
)
from ui.shell.chrome_controller import ChromeHooks, ChromeWidgets, WindowChromeController
from ui.shell.ct400_controller import CT400Controller, CT400Hooks, CT400Widgets
from ui.shell.lazy_tab_registry import DEFERRED_TAB_LABELS, LazyTabBindings, LazyTabHooks, LazyTabRegistry
from ui.shell.scan_io_controller import ScanIOController, ScanIOHooks, ScanIOWidgets
from ui.shell.shutdown_orchestrator import ShutdownHooks, WindowShutdownOrchestrator

if TYPE_CHECKING:
    from PySide6.QtWidgets import QDockWidget

    from hardware.camera import BaseQtCamera
    from ui.alignment_panel import AlignmentPanel
    from ui.camera_widgets import CameraPanel
    from ui.ct400_scan_panel import CT400ControlPanel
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
        self.chrome_controller.restore_log_console_preferences()
        self.chrome_controller.restore_ui_preferences()
        self._load_defaults_from_config()
        self._connect_signals()

        self._lazy_init_timer = QTimer(self)
        self._lazy_init_timer.setSingleShot(True)
        self._lazy_init_timer.timeout.connect(self.begin_lazy_init)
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
                open_scan_file=lambda: self.scan_io_controller.open_scan_file(),
                add_scan_to_plot=lambda: self.scan_io_controller.add_scan_to_plot(),
                close_window=self.close,
                show_camera_discovery=lambda: self.camera_controller.show_camera_discovery_dialog(),
                show_third_party_notices=self._show_third_party_notices_dialog,
                show_about=self._show_about_dialog,
                refresh_instruments=self.refresh_instruments,
                retry_ct400=lambda: self.ct400_controller.init_coordinator.retry_initialization(),
                ct400_connect=self._handle_ct400_connect_action_triggered,
                pm5020_connect=lambda: self.chrome_controller.handle_pm5020_connect_action_triggered(),
                edfa_connect=lambda: self.chrome_controller.handle_edfa_connect_action_triggered(),
                piezo_connect_left=lambda: self.connect_piezo("left"),
                piezo_connect_right=lambda: self.connect_piezo("right"),
                show_piezo_config=lambda: self.piezo_alignment_controller.show_piezo_configuration(),
                show_ct400_calibration=lambda: self.ct400_controller.init_coordinator.show_calibration_dialog(),
                show_ct400_campaign=lambda: self.ct400_controller.init_coordinator.show_supervised_campaign_dialog(),
                show_appearance=self._show_appearance_dialog,
                toggle_log_console=lambda visible: self.chrome_controller.toggle_log_console(visible),
                set_cinema_mode=self.set_cinema_mode,
            ),
        )
        self.cinema_mode_banner = parts.cinema_mode_banner
        self.cinema_mode_banner_label = parts.cinema_mode_banner_label
        self.exit_cinema_mode_btn = parts.exit_cinema_mode_btn
        self.cinema_mode_escape_shortcut = parts.cinema_mode_escape_shortcut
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
        self.discover_cameras_action = parts.discover_cameras_action
        self.application_icon_action = parts.application_icon_action
        self.log_console_action = parts.log_console_action
        self.cinema_mode_action = parts.cinema_mode_action

    def _create_matlab_engine_manager(self) -> MatlabEngineManager:
        if "ui.plots.matlab_fig_export" in sys.modules:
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
        self._init_view_controllers()
        self._init_device_and_shutdown_controllers()
        self.matlab_engine_manager.state_changed.connect(self.chrome_controller.refresh_global_status)
        self.matlab_engine_manager.shutdown_failed.connect(self.shutdown_orchestrator.report_matlab_shutdown_failure)

        self.ct400_controller.init_coordinator.update_retry_action()
        self.piezo_alignment_controller.update_piezo_action("left")
        self.piezo_alignment_controller.update_piezo_action("right")
        self.scan_io_controller.update_scan_import_actions()
        self.chrome_controller.update_pm5020_action()
        self.chrome_controller.update_edfa_action()
        self.ct400_controller.update_visuals(CT400Status.UNKNOWN, "Initializing...")
        self.chrome_controller.refresh_global_status()
        self.tab_widget.currentChanged.connect(self.lazy_tabs.on_tab_selected)

    def _init_view_controllers(self) -> None:
        assert self._services is not None
        self.lazy_tabs = LazyTabRegistry(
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
        self.chrome_controller = WindowChromeController(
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
                lambda: self.lazy_tabs.control_panel,
                lambda: self.lazy_tabs.pm5020_panel,
                lambda: self.pm5020_panel,
                lambda: self.lazy_tabs.edfa_panel,
                lambda: self.edfa_panel,
                lambda: self.ct400_controller.status_bar_inputs(),
                lambda: self.camera_controller.camera_panels,
                lambda: self.camera_controller.camera_recovery_tasks,
                lambda: self.matlab_engine_manager.state,
            ),
        )
        self.scan_io_controller = ScanIOController(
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
                lambda: self.lazy_tabs.plot_widget,
                lambda: self.plot_widget,
                lambda: self.lazy_tabs.control_panel,
                lambda: self.lazy_tabs.pm5020_panel,
                lambda: self.ct400_controller.fsm.device,
                lambda: self.ct400_controller.fsm.operation_state,
                lambda: self.shutdown_orchestrator.notify_work_finished(PendingCloseFlag.POWER_MONITOR_EXPORT),
            ),
        )

    def _init_device_and_shutdown_controllers(self) -> None:
        assert self._services is not None
        self.piezo_alignment_controller = piezo_alignment_controller.PiezoAlignmentController(
            self,
            self._services,
            piezo_alignment_controller.PiezoWidgets(self.piezo_connect_left_action, self.piezo_connect_right_action),
            piezo_alignment_controller.PiezoAlignmentHooks(
                lambda: self.lazy_tabs.alignment_tab,
                lambda: self.alignment_tab,
                lambda: self.ct400_controller.fsm.device,
                lambda: self.ct400_controller.fsm.operation_state,
                lambda: self.ct400_controller.is_configured_simulation(),
                lambda: self.ct400_controller.init_coordinator.is_campaign_active(),
                lambda: self.ct400_controller.is_lease_available_for_new_operation(),
                lambda: self.ct400_controller.alignment_auth_state(),
                lambda task: self.shutdown_orchestrator.track_init_task(task),
            ),
        )
        self.piezo_alignment_controller.piezo_connection_succeeded.connect(self.piezo_connection_succeeded)
        self.piezo_alignment_controller.piezo_connection_failed.connect(self.piezo_connection_failed)

        self.ct400_controller = CT400Controller(
            self,
            self._services,
            CT400Widgets(
                self.ct400_connect_action, self.ct400_retry_action, self.ct400_status_label, self.histogram_control
            ),
            CT400Hooks(
                self.lazy_tabs.initialized_panel,
                lambda: self.control_panel,
                self.piezo_alignment_controller.is_alignment_hardware_transition_blocked,
                self.piezo_alignment_controller.is_alignment_operation_authorized,
                lambda: self.piezo_alignment_controller.sync_alignment_hardware(),
                self.piezo_alignment_controller.refresh_alignment_control_availability,
                self.scan_io_controller.increment_import_generation,
                self.scan_io_controller.update_scan_import_actions,
                lambda: self.chrome_controller.refresh_global_status(),
                lambda task: self.shutdown_orchestrator.track_init_task(task),
                lambda busy: self.shutdown_orchestrator.notify_work_finished(
                    PendingCloseFlag.CT400_OPERATION, still_busy=busy
                ),
            ),
        )
        self.ct400_controller.attempt_status.connect(self._ct400_attempt_status)

        self.camera_controller = camera_controller.CameraLifecycleController(
            self,
            self._services,
            camera_controller.CameraWidgets(self.camera_container, self.camera_layout, self.cameras_menu),
            camera_controller.CameraHooks(
                self.toggle_cinema_mode,
                lambda: self.chrome_controller.refresh_global_status(),
                lambda task: self.shutdown_orchestrator.track_init_task(task),
                lambda cam, panel: self.camera_controller.connect_camera_signals(cam, panel),
                lambda: self.camera_controller.init_cameras_lazy(),
                lambda: self.camera_controller.cleanup_cameras(),
                lambda flag, busy: self.shutdown_orchestrator.notify_work_finished(flag, still_busy=busy),
                lambda: self.shutdown_orchestrator.notify_retirement_progress(),
            ),
        )

        self.shutdown_orchestrator = WindowShutdownOrchestrator(
            self,
            self._services,
            ShutdownHooks(
                self.stop_lazy_init_timer,
                self.lazy_tabs.initialized_panel,
                lambda: self.alignment_tab,
                lambda: self.histogram_control,
                lambda: self.scan_io_controller.power_monitor_trace_widget,
                lambda: self.matlab_engine_manager,
                lambda: self.ct400_controller.init_coordinator.campaign_dialog,
                lambda: self.ct400_controller.fsm.operation_state,
                self.camera_controller.all_camera_discovery_dialogs,
                self.camera_controller.active_camera_discovery_dialogs_running,
                self.camera_controller.cancel_active_camera_recoveries,
                self.camera_controller.is_camera_lifecycle_busy,
                lambda: self.scan_io_controller.is_import_busy,
                self.scan_io_controller.update_scan_import_actions,
                lambda: self.piezo_alignment_controller.piezo_operations_in_flight,
                self.scan_io_controller.unsaved_acquisition_descriptions,
                lambda: (
                    self.ct400_connect_action,
                    self.ct400_retry_action,
                    self.pm5020_connect_action,
                    self.edfa_connect_action,
                    self.piezo_connect_left_action,
                    self.piezo_connect_right_action,
                    self.discover_cameras_action,
                    self.open_scan_action,
                    self.add_scan_action,
                ),
                lambda ev: self.shutdown_orchestrator.handle_close_event(ev),
                lambda ev: self.shutdown_orchestrator.defer_close_for_active_work(ev),
                lambda: self.chrome_controller.save_ui_preferences(),
                lambda: self.shutdown_orchestrator.cleanup_shutdown_panel_workers(),
                lambda: self.camera_controller.cleanup_cameras(),
                lambda: self.piezo_alignment_controller.disconnect_piezos_for_shutdown(),
                lambda: self.ct400_controller.release_for_shutdown(),
                lambda: self.camera_controller.cleanup_vimbasystem(),
                lambda: self.shutdown_orchestrator.finish_shutdown_ui(),
                self.shutdown_complete.emit,
                self._finish_controllers_ui,
                self._disconnect_window_signals,
            ),
        )

    def _finish_controllers_ui(self) -> None:
        for controller in (
            self.ct400_controller,
            self.camera_controller,
            self.piezo_alignment_controller,
            self.chrome_controller,
        ):
            controller.finish_shutdown_ui()

    def _disconnect_window_signals(self) -> None:
        for sig, slot in (
            (self.matlab_engine_manager.state_changed, self.chrome_controller.refresh_global_status),
            (self.matlab_engine_manager.shutdown_failed, self.shutdown_orchestrator.report_matlab_shutdown_failure),
            (self.tab_widget.currentChanged, self.lazy_tabs.on_tab_selected),
            (self.piezo_alignment_controller.piezo_connection_succeeded, self.piezo_connection_succeeded),
            (self.piezo_alignment_controller.piezo_connection_failed, self.piezo_connection_failed),
            (self.ct400_controller.attempt_status, self._ct400_attempt_status),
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
        ct400 = getattr(self, "ct400_controller", None)
        if ct400 is not None:
            ct400.rebind_lease_registry(value)

    @property
    def synchronized_owner_leases(self) -> SynchronizedOwnerLeases:
        return self.services.synchronized_owner_leases

    @synchronized_owner_leases.setter
    def synchronized_owner_leases(self, value: SynchronizedOwnerLeases) -> None:
        self.services.synchronized_owner_leases = value

    has_log_console: ForwardAttr[bool] = ForwardAttr("chrome_controller", "has_log_console", read_only=True)
    log_console: ForwardAttr[Any] = ForwardAttr("chrome_controller", "log_console", read_only=True)
    log_console_dock: ForwardAttr[QDockWidget] = ForwardAttr("chrome_controller", "log_console_dock", read_only=True)
    scan_import_busy: ForwardAttr[bool] = ForwardAttr("scan_io_controller", "is_import_busy", read_only=True)

    def configure_log_paths(self, *, log_file: Path | None = None, config_path: Path | None = None) -> None:
        self.chrome_controller.configure_log_paths(log_file=log_file, config_path=config_path)

    def initialized_panel(self, tab_key: str) -> Any | None:
        return self.lazy_tabs.initialized_panel(tab_key)

    def stop_lazy_init_timer(self) -> None:
        self._lazy_init_timer.stop()

    def reset_shell_controllers_for_reuse(self) -> None:
        """Reset all extracted shell controllers and services for module-scoped test reuse."""
        self._lazy_init_timer.stop()
        self.shutdown_coordinator.reset()
        self.services.init_tasks.clear()
        self.services.ct400_safe_state.reset(scan_defaults=self.config.scan_defaults)
        for controller in (
            self.lazy_tabs,
            self.scan_io_controller,
            self.piezo_alignment_controller,
            self.camera_controller,
            self.shutdown_orchestrator,
            self.ct400_controller,
            self.chrome_controller,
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
        self.shutdown_orchestrator.schedule_deferred_close()

    def ct400_connection_snapshot(self) -> CT400ConnectionSnapshot:
        return self.ct400_controller.connection_snapshot()

    def is_ct400_available_for_new_operation(self) -> bool:
        return self.ct400_controller.is_lease_available_for_new_operation()

    def is_ct400_campaign_active(self) -> bool:
        return self.ct400_controller.init_coordinator.is_campaign_active()

    def initialized_pm5020_panel(self) -> PM5020Panel | None:
        return self.lazy_tabs.pm5020_panel

    def is_edfa_disconnected(self) -> bool:
        edfa = self.lazy_tabs.edfa_panel
        return edfa is None or edfa.backend_state is EDFAState.DISCONNECTED

    def begin_synchronized_acquisition_ui(self) -> None:
        self.ct400_controller.begin_synchronized_ui()

    def restore_synchronized_ct400_ui(self) -> None:
        self.ct400_controller.restore_synchronized_ui()

    def refresh_synchronized_status_ui(self, *, refresh_ct400_visuals: bool = False) -> None:
        if refresh_ct400_visuals:
            self.ct400_controller.update_visuals(self.ct400_controller.fsm.visual_state)
        self.chrome_controller.update_pm5020_action()
        self.chrome_controller.refresh_global_status()

    def effective_ct400_next_connect_speed_nm_s(self) -> int:
        return self.ct400_controller.effective_next_connect_speed_nm_s()

    def set_ct400_next_connect_speed_override(self, speed_nm_s: int | None) -> None:
        self.ct400_controller.set_next_connect_speed_override(speed_nm_s)

    def emergency_hardware_safe_state(self) -> bool:
        """Cross-thread, widget-free laser disable delegating purely to ``CT400SafeStateHandle`` (S-VETO-5)."""
        return self.services.ct400_safe_state.emergency_disable_laser()

    def set_unsaved_prompts_suppressed(self, suppressed: bool) -> None:
        self.unsaved_prompts_suppressed = bool(suppressed)

    def unsaved_acquisition_descriptions(self) -> list[str]:
        return self.scan_io_controller.unsaved_acquisition_descriptions()

    def has_unsaved_acquisition(self) -> bool:
        return self.scan_io_controller.has_unsaved_acquisition()

    # ------------------------------------------------------------------
    # Controller-backed public lazy tab & domain facades (zero dup state)
    # ------------------------------------------------------------------

    first_tab: LazyTabAttr[QWidget] = LazyTabAttr("lazy_tabs", 1, "first_tab")
    control_panel: LazyTabAttr[CT400ControlPanel] = LazyTabAttr("lazy_tabs", 1, "control_panel")
    plot_widget: LazyTabAttr[PlotWidget] = LazyTabAttr("lazy_tabs", 1, "plot_widget")
    alignment_tab: LazyTabAttr[AlignmentPanel] = LazyTabAttr("lazy_tabs", 2, "alignment_tab")
    pm5020_panel: LazyTabAttr[PM5020Panel] = LazyTabAttr("lazy_tabs", 3, "pm5020_panel")
    edfa_panel: LazyTabAttr[EDFAReadOnlyPanel] = LazyTabAttr("lazy_tabs", 4, "edfa_panel")
    shg_tab: LazyTabAttr[SimulatedSHGPanel] = LazyTabAttr("lazy_tabs", 5, "shg_tab")

    piezo_left: ForwardAttr[AbstractPiezo | None] = ForwardAttr("piezo_alignment_controller", "piezo_left")
    piezo_right: ForwardAttr[AbstractPiezo | None] = ForwardAttr("piezo_alignment_controller", "piezo_right")
    piezo_task: ForwardAttr[TaskRunner | None] = ForwardAttr("piezo_alignment_controller", "piezo_task")
    power_monitor_trace_widget: ForwardAttr[PowerMonitorTraceWidget | None] = ForwardAttr(
        "scan_io_controller", "power_monitor_trace_widget"
    )
    ct400_device: Ct400FsmAttr[AbstractCT400 | None] = Ct400FsmAttr("ct400_controller", "device")
    ct400_task: ForwardAttr[TaskRunner | None] = ForwardAttr("ct400_controller.init_coordinator", "ct400_task")
    is_ct400_connected_state: ForwardAttr[bool] = ForwardAttr("ct400_controller", "is_connected_state")
    cameras: ForwardAttr[list[BaseQtCamera]] = ForwardAttr("camera_controller", "cameras")
    camera_panels: ForwardAttr[dict[str, CameraPanel]] = ForwardAttr("camera_controller", "camera_panels")
    vmb_instance: ForwardAttr[Any | None] = ForwardAttr("camera_controller", "vmb_instance")

    connect_piezo = ForwardMethod("piezo_alignment_controller", "connect_piezo")
    handle_power_data = ForwardMethod("scan_io_controller", "handle_power_data")

    # ------------------------------------------------------------------
    # Tab wiring, defaults, cinema mode, icon, and dialogs
    # ------------------------------------------------------------------

    def _on_scan_tab_initialized(self, _scan_panel: Any, _scan_plot: Any) -> None:
        self._load_scan_defaults_from_config()
        self._connect_scan_signals()
        self.ct400_controller.synchronize_new_scan_panel()
        self.scan_io_controller.update_scan_import_actions()

    def _on_alignment_tab_ready(self, alignment_panel: AlignmentPanel) -> None:
        alignment_panel.alignment_safety_uncertain.connect(self.ct400_controller.handle_scan_safety_uncertain)
        alignment_panel.operation_started.connect(self.ct400_controller.handle_alignment_started)
        alignment_panel.operation_finished.connect(self.ct400_controller.handle_alignment_finished)
        alignment_panel.set_ct400_operation_state(self.ct400_controller.current_display_operation())
        self.piezo_alignment_controller.sync_alignment_hardware()

    def _connect_pm5020_signals(self, panel: PM5020Panel) -> None:
        panel.connection_status_changed.connect(self.chrome_controller.on_pm5020_connection_status_changed)
        panel.shutdown_complete.connect(
            lambda: self.shutdown_orchestrator.notify_work_finished(PendingCloseFlag.PM5020)
        )
        panel.shutdown_timeout.connect(self.shutdown_orchestrator.on_pm5020_shutdown_timeout)

    def _on_pm5020_tab_ready(self, _panel: PM5020Panel) -> None:
        self.chrome_controller.update_pm5020_action()
        self.chrome_controller.refresh_global_status()

    def _connect_edfa_signals(self, panel: EDFAReadOnlyPanel) -> None:
        panel.shutdown_complete.connect(lambda: self.shutdown_orchestrator.notify_work_finished(PendingCloseFlag.EDFA))
        panel.shutdown_timeout.connect(self.shutdown_orchestrator.on_edfa_shutdown_timeout)
        panel.connection_status_changed.connect(self.chrome_controller.on_edfa_connection_status_changed)
        panel.observations_changed.connect(self.chrome_controller.on_edfa_observations_changed)

    def _on_edfa_tab_ready(self, _panel: EDFAReadOnlyPanel) -> None:
        self.chrome_controller.update_edfa_action()

    def _load_defaults_from_config(self) -> None:
        try:
            if self.lazy_tabs.control_panel is not None:
                self._load_scan_defaults_from_config()
            if getattr(self, "histogram_control", None) is not None:
                self.histogram_control.load_defaults_from_config(self.config)
        except Exception:
            logger.exception("Error loading defaults from config")
            self.statusBar().showMessage("Error loading defaults from config", 5000)

    def _load_scan_defaults_from_config(self) -> None:
        panel = self.lazy_tabs.control_panel
        if panel is None:
            return
        panel.load_defaults_from_config(self.config)
        enabled = set(self.settings.scan_detectors())
        for detector, checkbox in panel.scan_detector_cbs.items():
            checkbox.setChecked(detector.value in enabled)

    def _connect_scan_signals(self) -> None:
        plot, panel = self.lazy_tabs.plot_widget, self.lazy_tabs.control_panel
        if plot is None or panel is None:
            return
        plot.open_scan_requested.connect(self.scan_io_controller.open_scan_file)
        plot.add_scan_requested.connect(self.scan_io_controller.add_scan_to_plot)
        plot.scan_export_idle.connect(
            lambda: self.shutdown_orchestrator.notify_work_finished(PendingCloseFlag.SCAN_EXPORT)
        )
        panel.set_lease_start_authorizer(self.ct400_controller.is_lease_available_for_new_operation)
        panel.set_unsaved_acquisition_checker(self.scan_io_controller.has_unsaved_scan_acquisition)
        panel.scan_data_ready.connect(self.scan_io_controller.handle_scan_data)
        panel.operation_started.connect(self.ct400_controller.handle_scan_started)
        panel.operation_finished.connect(self.ct400_controller.handle_scan_finished)
        panel.scan_safety_uncertain.connect(self.ct400_controller.handle_scan_safety_uncertain)
        panel.scan_warning.connect(lambda message: self.statusBar().showMessage(message, 10000))

    def _connect_signals(self) -> None:
        hc = getattr(self, "histogram_control", None)
        if hc is not None:
            hc.set_lease_start_authorizer(self.ct400_controller.is_lease_available_for_new_operation)
            hc.set_unsaved_recording_checker(self.scan_io_controller.has_unsaved_power_monitor_recording)
            hc.power_data_ready.connect(self.scan_io_controller.handle_power_data)
            hc.recording_started.connect(self.scan_io_controller.handle_power_monitor_recording_started)
            hc.recording_sample_captured.connect(self.scan_io_controller.handle_power_monitor_recording_sample)
            hc.recording_completed.connect(self.scan_io_controller.handle_power_monitor_recording_completed)
            hc.recording_discarded.connect(self.scan_io_controller.handle_power_monitor_recording_discarded)
            hc.recording_finalization_failed.connect(
                self.scan_io_controller.handle_power_monitor_recording_finalization_failed
            )
            hc.monitor_safety_uncertain.connect(self.ct400_controller.handle_scan_safety_uncertain)
            hc.operation_started.connect(self.ct400_controller.handle_monitor_started)
            hc.operation_finished.connect(self.ct400_controller.handle_monitor_finished)
        alignment_tab = self.lazy_tabs.alignment_tab
        if alignment_tab is not None:
            alignment_tab.alignment_safety_uncertain.connect(self.ct400_controller.handle_scan_safety_uncertain)
            alignment_tab.operation_started.connect(self.ct400_controller.handle_alignment_started)
            alignment_tab.operation_finished.connect(self.ct400_controller.handle_alignment_finished)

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
        if self.is_shutdown_requested():
            return
        from ui.appearance_dialog import AppearanceDialog

        dialog = AppearanceDialog(self._application_icon_id, self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and not self.is_shutdown_requested():
                self._select_application_icon(dialog.selected_icon_id)
        finally:
            dialog.deleteLater()

    @property
    def cinema_mode(self) -> bool:
        return self._cinema_mode

    @property
    def lazy_init_started(self) -> bool:
        return self._lazy_init_started

    @property
    def application_icon_id(self) -> str:
        return self._application_icon_id

    @Slot(bool)
    def set_cinema_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self._cinema_mode = enabled
        self.control_container.setVisible(not enabled)
        self.statusBar().setVisible(not enabled)
        self.cinema_mode_banner.setVisible(enabled)
        self.cinema_mode_escape_shortcut.setEnabled(enabled)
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
        self.shutdown_orchestrator.close_event(event)

    # ------------------------------------------------------------------
    # Deferred startup, instrument refresh, and menu/dialog handlers
    # ------------------------------------------------------------------

    def begin_lazy_init(self) -> None:
        if self.is_shutdown_requested() or self._lazy_init_started:
            return
        self._lazy_init_started = True
        logger.info("Starting lazy initialization of hardware...")
        if self.piezo_alignment_controller.has_configured_piezo_bindings():
            self.piezo_alignment_controller.init_piezos_lazy()
        self.ct400_controller.init_coordinator.init_ct400_lazy()
        if self.camera_controller.needs_vimba_startup():
            self.camera_controller.start_vimbasystem()
        else:
            self.camera_controller.init_cameras_lazy()

    @Slot()
    def refresh_instruments(self) -> None:
        logger.info("Manual Instrument Refresh requested.")
        if (
            self.is_shutdown_requested()
            or self.shutdown_coordinator.is_pending(PendingCloseFlag.INIT)
            or self.shutdown_coordinator.is_pending(PendingCloseFlag.PIEZO_OPERATION)
        ):
            return
        if self.piezo_alignment_controller.is_alignment_hardware_transition_blocked():
            self.statusBar().showMessage("Stop alignment before refreshing instruments.", 5000)
            return
        self.statusBar().showMessage("Scanning for instruments...", 3000)
        if not self.piezo_alignment_controller.piezo_operations_in_flight and not (
            self.piezo_task and self.piezo_task.worker_thread.isRunning()
        ):
            self.piezo_alignment_controller.init_piezos_lazy()
        if self.ct400_device is None or is_simulated_ct400(self.ct400_device):
            if not (self.ct400_task and self.ct400_task.worker_thread.isRunning()):
                self.ct400_controller.update_visuals(CT400Status.UNKNOWN, "Searching for CT400...")
                self.ct400_controller.init_coordinator.init_ct400_lazy()
        else:
            self.statusBar().showMessage("CT400 connected. Scanning Piezos only...", 3000)

    def _handle_ct400_connect_action_triggered(self, checked: bool) -> None:
        sender = self.sender()
        self.ct400_controller.handle_connect_action_triggered(
            checked, sender_action=sender if isinstance(sender, QAction) else None
        )

    def _build_third_party_notices_dialog(self) -> QDialog:
        from ui.notices_dialog import ThirdPartyNoticesDialog

        return ThirdPartyNoticesDialog(self)

    def _show_third_party_notices_dialog(self) -> None:
        if self.is_shutdown_requested():
            return
        dialog = self._build_third_party_notices_dialog()
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _show_about_dialog(self) -> None:
        from ui.notices_dialog import show_about_dialog

        show_about_dialog(self, app_name=self.config.app_name, app_version=QApplication.applicationVersion())

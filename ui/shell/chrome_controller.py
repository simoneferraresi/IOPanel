"""Window chrome, auxiliary instrument menus, global status bar, and lazy LogConsole (Layer 4)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QDockWidget, QLabel, QMainWindow, QSplitter, QWidget

from hardware.edfa_types import EDFAState
from hardware.pm5020_types import PM5020State
from logic.ct400_state_machine import CT400OperationState, CT400Status
from logic.device_lease_registry import DeviceResource, LeaseState, ResourceSnapshot
from logic.global_status import (
    CameraStatus,
    StatusText,
    format_activity_status,
    format_cameras_status,
    format_ct400_status,
    format_matlab_status,
    format_pm5020_status,
)
from logic.matlab_engine_manager import MatlabEngineState
from ui.app_settings import AppSettings
from ui.assets import ui_icon
from ui.constants import PROP_STATUS
from ui.shell.app_services import AppServices

logger = logging.getLogger("LabApp.shell.chrome_controller")

__all__ = [
    "ChromeHooks",
    "ChromeWidgets",
    "WindowChromeController",
    "keep_dock_on_available_screen",
    "place_dock_on_primary_screen",
    "render_status_label",
    "restore_dock_preferences",
    "restore_window_preferences",
    "save_window_preferences",
]


@dataclass(frozen=True, slots=True)
class ChromeWidgets:
    """Core window widgets owned by ``MainWindow`` and managed by ``WindowChromeController``."""

    main_splitter: QSplitter
    control_container: QWidget
    log_console_action: QAction
    pm5020_connect_action: QAction
    edfa_connect_action: QAction
    edfa_observations_status_label: QLabel
    ct400_status_label: QLabel
    cameras_status_label: QLabel
    pm5020_status_label: QLabel
    matlab_status_label: QLabel
    activity_status_label: QLabel


@dataclass(frozen=True, slots=True)
class ChromeHooks:
    """Read-only host queries used by ``WindowChromeController`` without importing ``ui.main_window``."""

    get_control_panel_if_created: Callable[[], Any | None]
    get_pm5020_panel_if_created: Callable[[], Any | None]
    ensure_pm5020_panel: Callable[[], Any | None]
    get_edfa_panel_if_created: Callable[[], Any | None]
    ensure_edfa_panel: Callable[[], Any | None]
    get_ct400_status_inputs: Callable[[], tuple[CT400Status, bool, CT400OperationState]]
    get_camera_panels: Callable[[], Mapping[str, Any]]
    get_camera_recovery_ids: Callable[[], Collection[str]]
    get_matlab_state: Callable[[], MatlabEngineState]


def render_status_label(label: QLabel, status: StatusText) -> None:
    """Update a semantic status-bar indicator only when its presentation actually changes."""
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


def place_dock_on_primary_screen(dock: Any) -> None:
    """Center a floating dock widget within the primary screen's available geometry."""
    screen = QApplication.primaryScreen()
    if screen is None:
        dock.resize(900, 380)
        return
    available = screen.availableGeometry()
    width = min(920, max(1, available.width() - 32))
    height = min(380, max(1, available.height() - 64))
    dock.resize(width, height)
    dock.move(
        available.x() + max(0, (available.width() - width) // 2),
        available.y() + max(0, (available.height() - height) // 2),
    )


def keep_dock_on_available_screen(dock: Any, *, place_on_primary: Callable[[], None]) -> None:
    """Clamp a restored floating dock into an intersecting available display, or re-center."""
    frame = dock.frameGeometry()
    screens = QApplication.screens()
    intersecting = [screen for screen in screens if screen.availableGeometry().intersects(frame)]
    if not intersecting:
        place_on_primary()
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
    dock.resize(width, height)
    dock.move(x, y)


def restore_dock_preferences(
    window: Any,
    settings: AppSettings,
    dock: Any,
    console: Any,
    *,
    place_on_primary: Callable[[], None],
    keep_on_screen: Callable[[], None],
) -> bool:
    """Restore persisted floating-first dock geometry/state and log level; return saved visibility."""
    layout_version = settings.log_console_layout_version()
    if layout_version != 2:
        # Version 1 stored a bottom-docked state. Give existing users the
        # floating-first layout once, while retaining their visibility.
        dock.setFloating(True)
        place_on_primary()
    else:
        state = settings.log_console_state()
        if state is not None:
            window.restoreState(state)
        if dock.isFloating():
            geometry = settings.log_console_geometry()
            if geometry is None or not dock.restoreGeometry(geometry):
                place_on_primary()
            else:
                keep_on_screen()
    console.level_filter.setCurrentText(settings.log_console_level())
    return bool(settings.log_console_visible(False))


def _resolve_pm5020_action_presentation(
    snapshot: Any | None,
    *,
    sync_quarantined: bool,
) -> tuple[str, str, bool, bool]:
    """Return ``(text, icon_name, enabled, checked)`` for the Instruments PM5020 action."""
    if snapshot is None:
        if sync_quarantined:
            return ("PM5020 Quarantined (SHG Recovery)", "disconnect.svg", False, False)
        return ("Connect PM5020", "connect.svg", True, False)

    state = snapshot.state
    activity = snapshot.activity
    checked = state is not PM5020State.DISCONNECTED or snapshot.quarantined
    if snapshot.shutdown_requested or activity == "Shutting down":
        return ("PM5020 Shutting Down…", "spinner.svg", False, checked)
    if snapshot.sync_active:
        return ("PM5020 Reserved (SHG)", "spinner.svg", False, checked)
    if sync_quarantined:
        return ("PM5020 Quarantined (SHG Recovery)", "disconnect.svg", False, checked)
    if activity in {"Connecting", "Disconnecting"} or snapshot.connection_request_pending:
        text = "Disconnecting PM5020…" if activity == "Disconnecting" else "Connecting PM5020…"
        return (text, "spinner.svg", False, checked)
    if snapshot.can_confirm_recovery:
        return ("Confirm PM5020 Recovery", "disconnect.svg", True, checked)
    if snapshot.quarantined:
        return ("PM5020 Quarantined (SHG Recovery)", "disconnect.svg", False, checked)
    if state is PM5020State.DISCONNECTED:
        return ("Connect PM5020", "connect.svg", True, checked)
    if state is PM5020State.ERROR:
        return ("Disconnect PM5020 (Recovery)", "disconnect.svg", True, checked)
    return ("Disconnect PM5020", "disconnect.svg", True, checked)


def _resolve_edfa_action_presentation(snapshot: Any | None) -> tuple[str, str, bool, bool]:
    """Return ``(text, icon_name, enabled, checked)`` for the Instruments EDFA action."""
    if snapshot is None:
        return ("Connect EDFA", "connect.svg", True, False)
    state = snapshot.state
    activity = snapshot.activity
    checked = state is not EDFAState.DISCONNECTED
    if snapshot.shutdown_requested:
        return ("EDFA Shutting Down…", "spinner.svg", False, checked)
    if snapshot.operation_pending or activity in {"Connecting", "Disconnecting"}:
        text = "Disconnecting EDFA…" if activity == "Disconnecting" else "Connecting EDFA…"
        return (text, "spinner.svg", False, checked)
    if state is EDFAState.DISCONNECTED:
        return ("Connect EDFA", "connect.svg", True, checked)
    if state is EDFAState.ERROR:
        return ("Disconnect EDFA (Recovery)", "disconnect.svg", True, checked)
    return ("Disconnect EDFA", "disconnect.svg", True, checked)


def restore_window_preferences(window: Any, settings: Any, *, main_splitter: Any) -> None:
    """Apply stored window geometry and splitter sizes after core widgets exist."""
    saved_geometry = settings.geometry()
    if saved_geometry is not None:
        window.restoreGeometry(saved_geometry)
    saved_sizes = settings.splitter_sizes(main_splitter.count())
    if saved_sizes is not None:
        main_splitter.setSizes(saved_sizes)


def save_window_preferences(window: Any, settings: Any, *, widgets: tuple[Any, ...], panels: tuple[Any, ...]) -> None:
    """Persist window layout, scan detector choices, and LogConsole preferences (Gate Q7-C)."""
    control_container, main_splitter, log_console, log_console_dock = widgets
    control_panel, pm5020_panel, camera_panels = panels
    if not window.isFullScreen():
        settings.set_geometry(window.saveGeometry())
    if control_container.isVisible():
        settings.set_splitter_sizes(main_splitter.sizes())
    # Gate Q7-C: never overwrite stored LogConsole level/geometry/state/layout_version
    # when LogConsole remained lazily unconstructed during this session.
    if log_console is None or log_console_dock is None:
        settings.set_log_console_visible(False)
    else:
        settings.set_log_console_visible(log_console_dock.isVisible())
        settings.set_log_console_state(window.saveState())
        settings.set_log_console_layout_version(2)
        if log_console_dock.isFloating():
            settings.set_log_console_geometry(log_console_dock.saveGeometry())
        settings.set_log_console_level(log_console.level_filter.currentText())
    if control_panel is not None:
        settings.set_scan_detectors([detector.value for detector in control_panel.selected_scan_detectors()])
    if pm5020_panel is not None:
        pm5020_panel.save_preferences(settings)
    for camera_id, panel in camera_panels.items():
        settings.set_camera_controls_visible(camera_id, panel.get_controls_visible())
    settings.sync()


class WindowChromeController(QObject):
    """Coordinate PM5020/EDFA menus, global status bar, UI preferences, and lazy ``LogConsole``."""

    def __init__(
        self,
        window: QMainWindow,
        services: AppServices,
        widgets: ChromeWidgets,
        hooks: ChromeHooks,
    ) -> None:
        super().__init__(window)
        self._window = window
        self._services = services
        self._widgets = widgets
        self._hooks = hooks
        self._log_file_path: Path | None = None
        self._config_path: Path | None = None
        self._log_console: Any | None = None
        self._log_console_dock: QDockWidget | None = None

    @property
    def has_log_console(self) -> bool:
        return self._log_console is not None

    @property
    def log_console_if_created(self) -> Any | None:
        return self._log_console

    @property
    def log_console_dock_if_created(self) -> QDockWidget | None:
        return self._log_console_dock

    @property
    def log_console(self) -> Any:
        return self.ensure_log_console()[0]

    @property
    def log_console_dock(self) -> QDockWidget:
        return self.ensure_log_console()[1]

    def configure_log_paths(
        self,
        *,
        log_file: Path | None = None,
        config_path: Path | None = None,
    ) -> None:
        """Record active log and config paths without triggering eager ``LogConsole`` construction."""
        if log_file is not None:
            self._log_file_path = log_file
        if config_path is not None:
            self._config_path = config_path
        console = self._log_console
        if console is not None:
            if self._log_file_path is not None:
                console.log_file = self._log_file_path
            if self._config_path is not None:
                console.config_path = self._config_path

    def ensure_log_console(self) -> tuple[Any, QDockWidget]:
        """Lazily construct the ``LogConsole`` widget and floating dock on first explicit demand."""
        if self._log_console is not None and self._log_console_dock is not None:
            return (self._log_console, self._log_console_dock)
        console_cls = self._services.factories.log_console_cls
        if console_cls is None:
            from ui.log_console import LogConsole as default_log_console_cls

            console_cls = default_log_console_cls
        console = console_cls(parent=self._window)
        if self._log_file_path is not None:
            console.log_file = self._log_file_path
        if self._config_path is not None:
            console.config_path = self._config_path
        dock = QDockWidget("Log Console", self._window)
        dock.setObjectName("LogConsoleDock")
        dock.setWidget(console)
        dock.setMinimumHeight(100)
        self._window.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)
        dock.setFloating(True)
        self._log_console = console
        self._log_console_dock = dock
        restore_dock_preferences(
            self._window,
            self._services.settings,
            dock,
            console,
            place_on_primary=self.place_log_console_on_primary_screen,
            keep_on_screen=self.keep_log_console_on_available_screen,
        )
        dock.hide()
        dock.visibilityChanged.connect(self._widgets.log_console_action.setChecked)
        if self._services.shutdown_coordinator.shutdown_requested:
            console.stop_updates()
        return (console, dock)

    def place_log_console_on_primary_screen(self) -> None:
        if self._log_console_dock is not None:
            place_dock_on_primary_screen(self._log_console_dock)

    def keep_log_console_on_available_screen(self) -> None:
        if self._log_console_dock is not None:
            keep_dock_on_available_screen(
                self._log_console_dock,
                place_on_primary=self.place_log_console_on_primary_screen,
            )

    def restore_log_console_preferences(self) -> None:
        """Instantiate and show ``LogConsole`` at startup ONLY when persisted visibility is True."""
        console_visible = bool(self._services.settings.log_console_visible(False))
        if not console_visible:
            self._widgets.log_console_action.setChecked(False)
            return
        _console, dock = self.ensure_log_console()
        dock.setVisible(True)
        self._widgets.log_console_action.setChecked(True)

    @Slot(bool)
    def toggle_log_console(self, visible: bool) -> None:
        if visible:
            _console, dock = self.ensure_log_console()
            dock.setVisible(True)
            dock.raise_()
            dock.activateWindow()
            return
        if self._log_console_dock is not None:
            self._log_console_dock.setVisible(False)
        self._widgets.log_console_action.setChecked(False)

    def restore_ui_preferences(self) -> None:
        """Apply stored window geometry and splitter sizes after core widgets exist."""
        restore_window_preferences(self._window, self._services.settings, main_splitter=self._widgets.main_splitter)

    def save_ui_preferences(self) -> None:
        """Persist window layout, scan detector choices, and LogConsole preferences (Gate Q7-C)."""
        save_window_preferences(
            self._window,
            self._services.settings,
            widgets=(
                self._widgets.control_container,
                self._widgets.main_splitter,
                self._log_console,
                self._log_console_dock,
            ),
            panels=(
                self._hooks.get_control_panel_if_created(),
                self._hooks.get_pm5020_panel_if_created(),
                self._hooks.get_camera_panels(),
            ),
        )

    def finish_shutdown_ui(self) -> None:
        """Stop ``LogConsole`` timer updates only when the lazy console was actually instantiated."""
        if self._log_console is not None:
            self._log_console.stop_updates()
        if self._log_console_dock is not None:
            self._log_console_dock.hide()

    def reset_for_test_reuse(self) -> None:
        """Refresh auxiliary menus and clear transient status messages for reused test windows."""
        self.update_pm5020_action()
        self.update_edfa_action()
        self._window.statusBar().clearMessage()

    def _pm5020_lease_snapshot(self) -> ResourceSnapshot | None:
        return next(
            (
                item
                for item in self._services.device_lease_registry.snapshot()
                if item.resource is DeviceResource.PM5020
            ),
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
    def handle_pm5020_connect_action_triggered(self) -> None:
        if self._services.shutdown_coordinator.shutdown_requested:
            self.update_pm5020_action()
            return
        panel = self._hooks.ensure_pm5020_panel()
        if panel is None:
            return
        snapshot = panel.status_snapshot()
        if snapshot.sync_active:
            self.update_pm5020_action()
            return
        if snapshot.can_confirm_recovery:
            panel.prompt_operator_recovery()
            self.update_pm5020_action()
            return
        if snapshot.quarantined or self._pm5020_is_synchronized_quarantined():
            panel.show_error("PM5020 is quarantined by a synchronized acquisition; confirm recovery on the SHG tab.")
            self.update_pm5020_action()
            return
        if snapshot.state is PM5020State.DISCONNECTED:
            panel.request_connect()
        else:
            panel.request_disconnect()

    @Slot(object, str)
    def on_pm5020_connection_status_changed(self, _state: object, _activity: str) -> None:
        self.update_pm5020_action()
        self.refresh_global_status()

    def update_pm5020_action(self) -> None:
        """Render state-dependent PM5020 menu text, icon, and checkmark via public snapshot."""
        panel = self._hooks.get_pm5020_panel_if_created()
        snapshot = panel.status_snapshot() if panel is not None else None
        text, icon, enabled, checked = _resolve_pm5020_action_presentation(
            snapshot,
            sync_quarantined=self._pm5020_is_synchronized_quarantined(),
        )
        action = self._widgets.pm5020_connect_action
        action.setText(text)
        action.setIcon(ui_icon(icon))
        action.setChecked(checked)
        action.setEnabled(enabled and not self._services.shutdown_coordinator.shutdown_requested)

    @Slot()
    def handle_edfa_connect_action_triggered(self) -> None:
        """Use the Instruments menu as the sole EDFA connection entry point."""
        if self._services.shutdown_coordinator.shutdown_requested:
            self.update_edfa_action()
            return
        panel = self._hooks.ensure_edfa_panel()
        if panel is None:
            return
        snapshot = panel.status_snapshot()
        if snapshot.state is EDFAState.DISCONNECTED:
            panel.request_connect()
        else:
            panel.request_disconnect()
        # A denied physical confirmation must restore the menu checkmark.
        self.update_edfa_action()

    @Slot(object, str)
    def on_edfa_connection_status_changed(self, _state: object, _activity: str) -> None:
        self.update_edfa_action()

    @Slot(str)
    def on_edfa_observations_changed(self, observation: str) -> None:
        """Update persistent left-hand EDFA status widget without stealing temporary messages."""
        label = self._widgets.edfa_observations_status_label
        label.setText(observation)
        panel = self._hooks.get_edfa_panel_if_created()
        snapshot = panel.status_snapshot() if panel is not None else None
        identity = snapshot.identity_text if snapshot is not None else ""
        resource = snapshot.resource_name if snapshot is not None and not snapshot.simulated else ""
        context = [f"Instrument: {identity}" if identity else "", f"GPIB: {resource}" if resource else ""]
        label.setToolTip("\n".join([observation, *(line for line in context if line)]))

    def update_edfa_action(self) -> None:
        """Render state-dependent EDFA menu text, icon, and checkmark via public snapshot."""
        panel = self._hooks.get_edfa_panel_if_created()
        snapshot = panel.status_snapshot() if panel is not None else None
        text, icon, enabled, checked = _resolve_edfa_action_presentation(snapshot)
        action = self._widgets.edfa_connect_action
        action.setText(text)
        action.setIcon(ui_icon(icon))
        action.setChecked(checked)
        action.setEnabled(enabled and not self._services.shutdown_coordinator.shutdown_requested)

    def _collect_camera_statuses(self) -> list[CameraStatus]:
        panels = self._hooks.get_camera_panels()
        recovery_ids = self._hooks.get_camera_recovery_ids()
        statuses: list[CameraStatus] = []
        for identifier, cam_config in self._services.config.cameras.items():
            if not cam_config.enabled:
                continue
            statuses.append(self._classify_camera_status(identifier, cam_config.backend, panels, recovery_ids))
        return statuses

    @staticmethod
    def _classify_camera_status(
        identifier: str,
        backend: str,
        panels: Mapping[str, Any],
        recovery_ids: Collection[str],
    ) -> CameraStatus:
        if not identifier or identifier.startswith("PUT_"):
            return CameraStatus.UNAVAILABLE
        panel = panels.get(identifier)
        if panel is None:
            return CameraStatus.INITIALIZING
        snap = panel.camera_status_snapshot()
        if snap.recovery_active or identifier in recovery_ids:
            return CameraStatus.RECOVERING
        if not snap.has_camera or snap.error_active or snap.recovery_failed:
            return CameraStatus.UNAVAILABLE
        if backend == "simulation":
            return CameraStatus.SIMULATED
        return CameraStatus.STREAMING if snap.is_streaming else CameraStatus.UNAVAILABLE

    def _resolve_pm5020_status(self) -> StatusText:
        panel = self._hooks.get_pm5020_panel_if_created()
        if panel is not None:
            snap = panel.status_snapshot()
            activity = "Recovery required" if snap.quarantined and not snap.shutdown_requested else snap.activity
            return format_pm5020_status(
                snap.state,
                activity=activity,
                simulated=snap.simulated,
                resource=snap.resource_name,
            )
        pm_lease = self._pm5020_lease_snapshot()
        quarantined = pm_lease is not None and pm_lease.state is LeaseState.UNCERTAIN
        instruments = self._services.config.instruments
        return format_pm5020_status(
            PM5020State.DISCONNECTED,
            activity="Recovery required" if quarantined else "",
            simulated=instruments.pm5020_backend == "simulation",
            resource=instruments.pm5020_resource_name,
        )

    def refresh_global_status(self) -> None:
        """Render compact status indicators from lifecycle owners without hardware reads."""
        ct400_state, ct400_sim, ct400_op = self._hooks.get_ct400_status_inputs()
        render_status_label(
            self._widgets.ct400_status_label,
            format_ct400_status(ct400_state, simulated=ct400_sim, operation=ct400_op),
        )
        render_status_label(
            self._widgets.cameras_status_label,
            format_cameras_status(self._collect_camera_statuses()),
        )
        render_status_label(self._widgets.pm5020_status_label, self._resolve_pm5020_status())
        render_status_label(
            self._widgets.matlab_status_label,
            format_matlab_status(self._hooks.get_matlab_state()),
        )
        render_status_label(
            self._widgets.activity_status_label,
            format_activity_status(ct400_op),
        )

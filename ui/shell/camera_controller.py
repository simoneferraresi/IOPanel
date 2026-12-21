"""Camera init, VimbaSystem startup, recovery, discovery dialogs, and producer->consumer teardown (Layer 4)."""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import shiboken6
from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QMenu, QMessageBox, QWidget

from config_model import AppConfig, CameraConfig
from logic.shutdown_coordinator import PendingCloseFlag
from logic.task_runner import TaskRunner
from ui.constants import MSG_CAMERA_CONNECTING, MSG_CAMERA_WAITING
from ui.shell.app_services import AppServices

if TYPE_CHECKING:
    from ui.discovery_dialog import CameraDiscoveryDialog

logger = logging.getLogger("LabApp.shell.camera_controller")

__all__ = ["CameraHooks", "CameraLifecycleController", "CameraWidgets", "create_camera_panel", "needs_vimba_startup"]


def needs_vimba_startup(config: AppConfig) -> bool:
    """Return True when at least one enabled camera uses the Vimba backend."""
    return any(cam.enabled and cam.backend == "vimba" for cam in config.cameras.values())


@dataclass(frozen=True, slots=True)
class CameraWidgets:
    """Core camera layout widgets owned by ``MainWindow``."""

    camera_container: QWidget
    camera_layout: QHBoxLayout
    cameras_menu: QMenu | None


@dataclass(frozen=True, slots=True)
class CameraHooks:
    """Host callbacks keeping ``CameraLifecycleController`` decoupled from ``ui.main_window``."""

    toggle_cinema_mode: Callable[[], None]
    refresh_global_status: Callable[[], None]
    track_init_task: Callable[[TaskRunner], None]
    connect_camera_signals: Callable[[Any, Any], None]
    init_cameras_lazy: Callable[[], None]
    cleanup_cameras: Callable[[], None]
    notify_work_finished: Callable[[PendingCloseFlag, bool], None]
    notify_retirement_progress: Callable[[], None]


def create_camera_panel(
    cam_instance: Any | None,
    cam_config: CameraConfig,
    *,
    parent: QWidget,
    settings: Any,
    on_maximize: Callable[[], None],
    panel_cls: type[Any] | None = None,
) -> Any:
    """Construct a configured ``CameraPanel`` while keeping ``ui.camera_widgets`` lazily imported."""
    resolved_cls = panel_cls
    if resolved_cls is None:
        from ui.camera_widgets import CameraPanel as default_panel_cls

        resolved_cls = default_panel_cls
    title = f"{cam_config.name} [SIMULATED]" if cam_config.backend == "simulation" else cam_config.name
    panel = resolved_cls(cam_instance, title, config=cam_config, parent=parent, settings=settings)
    panel.set_controls_visibility(settings.camera_controls_visible(cam_config.identifier))
    if not cam_instance:
        panel.video_label.setText(MSG_CAMERA_CONNECTING.format(cam_config.name))
    panel.maximize_requested.connect(on_maximize)
    return panel


def _disconnect_quietly(signal: Any, slot: Any) -> None:
    try:
        signal.disconnect(slot)
    except (AttributeError, RuntimeError, TypeError):
        pass


class CameraLifecycleController(QObject):
    """Coordinate Vimba SDK startup, two-phase camera init, recovery, discovery, and teardown."""

    _vimba_init_thread_finished = Signal(object, object)
    _camera_recovery_thread_finished = Signal(str, object)

    def __init__(self, window: QMainWindow, services: AppServices, widgets: CameraWidgets, hooks: CameraHooks) -> None:
        super().__init__(window)
        self._window = window
        self._services = services
        self._widgets = widgets
        self._hooks = hooks
        self.cameras: list[Any] = []
        self.camera_panels: dict[str, Any] = {}
        self.shutdown_panels: list[Any] = []
        self.vmb_instance: Any | None = None
        self.vimba_init_task: TaskRunner | None = None
        self.camera_recovery_tasks: dict[str, TaskRunner] = {}
        self._recovery_cancel_events: dict[int, threading.Event] = {}
        self._vimba_init_thread_contexts: dict[int, tuple[TaskRunner, list[Any]]] = {}
        self._camera_recovery_thread_contexts: dict[int, tuple[str, TaskRunner]] = {}
        self.active_discovery_dialogs: set[CameraDiscoveryDialog] = set()
        self.retired_discovery_dialogs: set[CameraDiscoveryDialog] = set()
        self._signal_connected_panels: set[int] = set()
        self._vimba_init_thread_finished.connect(self.on_vimba_init_thread_finished)
        self._camera_recovery_thread_finished.connect(self.on_camera_recovery_thread_finished)

    # ------------------------------------------------------------------
    # VimbaSystem asynchronous startup & teardown
    # ------------------------------------------------------------------

    def needs_vimba_startup(self) -> bool:
        return needs_vimba_startup(self._services.config)

    def start_vimbasystem(self) -> None:
        """Start the proprietary Vimba SDK off the GUI thread via lazy ``hardware.camera`` imports."""
        coord = self._services.shutdown_coordinator
        if (
            not self._services.factories.enable_vimba_startup
            or coord.shutdown_requested
            or coord.is_pending(PendingCloseFlag.INIT)
        ):
            return
        if self.vmb_instance is not None or self.vimba_init_task is not None:
            logger.info("VmbSystem already active or startup in progress.")
            return
        from hardware import camera as camera_module

        vmb_system_cls = getattr(camera_module, "VmbSystem", None)
        if not bool(getattr(camera_module, "VIMBA_AVAILABLE", False)) or vmb_system_cls is None:
            logger.warning("Vimba camera support is not installed; physical cameras are unavailable.")
            self._hooks.init_cameras_lazy()
            return
        from hardware.vimba_system_init_worker import VimbaSystemInitWorker

        logger.info("Scheduling asynchronous VmbSystem startup...")
        worker = VimbaSystemInitWorker(vmb_system_cls.get_instance)
        outcome_holder: list[Any] = [None]
        worker.initialization_completed.connect(
            lambda outcome: outcome_holder.__setitem__(0, outcome), Qt.ConnectionType.DirectConnection
        )
        task = TaskRunner(worker)
        self.vimba_init_task = task
        self._services.init_tasks.add(task)
        self._vimba_init_thread_contexts[id(task.worker_thread)] = (task, outcome_holder)
        task.worker_thread.finished.connect(self._on_vimba_init_worker_thread_finished)
        task.start()

    @Slot()
    def _on_vimba_init_worker_thread_finished(self) -> None:
        sender = self.sender()
        context = self._vimba_init_thread_contexts.pop(id(sender), None) if sender is not None else None
        if context is not None:
            task, outcome_holder = context
            self._vimba_init_thread_finished.emit(task, outcome_holder[0])

    @Slot(object, object)
    def on_vimba_init_thread_finished(self, task: TaskRunner, outcome: Any) -> None:
        if task is not self.vimba_init_task:
            logger.warning("Ignoring stale VmbSystem initialization result.")
            return
        self.vimba_init_task = None
        if outcome is not None and outcome.instance is not None:
            self.vmb_instance = outcome.instance
            logger.info("VmbSystem startup completed; system context is active.")
        else:
            message = outcome.error if outcome is not None else "Startup worker returned no result"
            logger.error("VmbSystem unavailable: %s", message)
            self._window.statusBar().showMessage("Vimba X startup failed; physical cameras are unavailable.", 10000)
        self._services.init_tasks.discard(task)
        if not self._services.shutdown_coordinator.can_admit_init:
            self._hooks.notify_work_finished(PendingCloseFlag.INIT, self._services.init_tasks.has_active)
            return
        self._hooks.init_cameras_lazy()

    def cleanup_vimbasystem(self) -> None:
        """Exit VimbaSystem in an isolated error boundary and record any error (D18)."""
        if not self.vmb_instance:
            return
        logger.info("Attempting to exit VmbSystem...")
        camera_mod = sys.modules.get("hardware.camera")
        vmb_error_cls = getattr(camera_mod, "VmbSystemError", None) if camera_mod is not None else None
        try:
            self.vmb_instance.__exit__(None, None, None)
            logger.info("VmbSystem exited successfully.")
        except Exception as exc:
            if (
                isinstance(vmb_error_cls, type)
                and issubclass(vmb_error_cls, BaseException)
                and isinstance(exc, vmb_error_cls)
            ):
                logger.exception("Failed to exit VmbSystem")
            else:
                logger.critical("Unexpected error exiting VmbSystem: %s", exc, exc_info=True)
            self._services.shutdown_coordinator.record_hardware_cleanup_error("vimba_system", str(exc))
        finally:
            self.vmb_instance = None

    # ------------------------------------------------------------------
    # Strict two-phase camera initialization & signal wiring (S-VETO-5)
    # ------------------------------------------------------------------

    def _should_initialize_camera(self, identifier: str, cam_config: CameraConfig) -> bool:
        if not cam_config.enabled:
            logger.info("Skipping disabled camera: %s", cam_config.name)
            return False
        if not identifier or identifier.startswith("PUT_"):
            logger.warning("Skipping camera '%s': Invalid or placeholder identifier.", cam_config.name)
            self._widgets.camera_layout.addWidget(
                self.create_camera_error_placeholder(f"{cam_config.name}\n(Config Error: Invalid ID)")
            )
            return False
        return True

    def create_camera_error_placeholder(self, message: str) -> QWidget:
        from ui.camera_widgets import create_camera_error_placeholder as build_placeholder

        return build_placeholder(message, parent=self._window)

    def create_camera_panel(self, cam_instance: Any | None, cam_config: CameraConfig) -> Any:
        return create_camera_panel(
            cam_instance,
            cam_config,
            parent=self._widgets.camera_container,
            settings=self._services.settings,
            on_maximize=self._hooks.toggle_cinema_mode,
        )

    def init_cameras_lazy(self) -> None:
        """Initialize enabled cameras using strict two-phase placeholder-panels-before-workers."""
        if self._services.shutdown_coordinator.shutdown_requested:
            return
        if not all((self._widgets.camera_container, self._widgets.camera_layout, self._widgets.cameras_menu)):
            logger.error("UI components for camera initialization are not ready. Aborting.")
            return
        camera_configs = {
            identifier: cam_cfg
            for identifier, cam_cfg in self._services.config.cameras.items()
            if self._should_initialize_camera(identifier, cam_cfg)
        }
        if not camera_configs:
            no_cameras_action = QAction("No enabled cameras found in config", self._window)
            no_cameras_action.setEnabled(False)
            if self._widgets.cameras_menu is not None:
                self._widgets.cameras_menu.addAction(no_cameras_action)
            return
        # Phase 1: Construct and attach ALL placeholder panels before starting any worker.
        for identifier, cam_cfg in camera_configs.items():
            placeholder_panel = self.create_camera_panel(None, cam_cfg)
            self.camera_panels[identifier] = placeholder_panel
            self._widgets.camera_layout.addWidget(placeholder_panel)
        # Phase 2: Spawn dedicated background workers only after the full GUI graph exists.
        from hardware import camera_init_worker

        for identifier, cam_cfg in camera_configs.items():
            worker = camera_init_worker.CameraInitWorker(identifier=identifier, cam_config=cam_cfg)
            worker.camera_initialized.connect(self.on_camera_initialized)
            task = TaskRunner(worker)
            self._hooks.track_init_task(task)
            task.start()

    @Slot(str, object, CameraConfig)
    def on_camera_initialized(self, identifier: str, camera_instance: Any | None, cam_config: CameraConfig) -> None:
        """Adopt an initialized camera, strictly parented to MainWindow (NEVER to this controller; S-VETO-5)."""
        if camera_instance is not None:
            camera_instance.setParent(self._window)
        if self._services.shutdown_coordinator.shutdown_requested:
            if camera_instance is not None:
                camera_instance.close()
                camera_instance.deleteLater()
            return
        panel = self.camera_panels.get(identifier)
        if panel is None:
            logger.error("Could not find panel for camera config: %s", cam_config.name)
            if camera_instance is not None:
                camera_instance.close()
            return
        sim_mod = sys.modules.get("hardware.simulated_camera")
        sim_cls = getattr(sim_mod, "SimulatedCamera", None) if sim_mod is not None else None
        if (
            camera_instance is not None
            and isinstance(sim_cls, type)
            and isinstance(camera_instance, sim_cls)
            and not camera_instance.open()
        ):
            camera_instance.close()
            camera_instance = None
        if camera_instance is not None:
            logger.info("Camera '%s' is online. Connecting to UI.", cam_config.name)
            self.cameras.append(camera_instance)
            panel.set_camera(camera_instance)
            self._hooks.connect_camera_signals(camera_instance, panel)
            panel.status_changed.connect(self._hooks.refresh_global_status)
            panel.arm_watchdog()
            panel.video_label.setText(MSG_CAMERA_WAITING)
        else:
            logger.error("Failed to initialize camera '%s'.", cam_config.name)
            panel.video_label.setText(f"{cam_config.name}\n(Failed to Open)")
            panel.video_label.setStyleSheet("background-color: #ffebee; color: #c62828;")
        self._hooks.refresh_global_status()

    def connect_camera_signals(self, cam_instance: Any, panel: Any) -> None:
        self._signal_connected_panels.add(id(panel))
        cam_instance.fps_updated.connect(panel.update_fps)
        cam_instance.error.connect(panel.handle_camera_error_message)
        panel.recovery_requested.connect(self.request_camera_recovery)
        panel.auto_operation_finished.connect(self.on_camera_auto_operation_finished)

    # ------------------------------------------------------------------
    # Camera recovery & cancellation (zero _discovery_cancel_event pokes!)
    # ------------------------------------------------------------------

    @Slot(str)
    def request_camera_recovery(self, identifier: str) -> None:
        if (
            not self._services.shutdown_coordinator.can_admit_camera_recovery
            or identifier in self.camera_recovery_tasks
        ):
            return
        camera = next((candidate for candidate in self.cameras if candidate.identifier == identifier), None)
        panel = self.camera_panels.get(identifier)
        if camera is None or panel is None:
            return
        if not panel.camera_status_snapshot().recovery_active:
            panel.recovery_started()
        cancel_event = threading.Event()
        if callable(getattr(camera, "set_discovery_cancel_event", None)):
            camera.set_discovery_cancel_event(cancel_event)
            self._recovery_cancel_events[id(camera)] = cancel_event
        from hardware.camera_recovery_worker import CameraRecoveryWorker

        worker = CameraRecoveryWorker(camera, identifier)
        task = TaskRunner(worker)
        self.camera_recovery_tasks[identifier] = task
        self._hooks.refresh_global_status()
        worker.task = task
        worker.recovery_finished.connect(self.on_camera_recovery_result)
        self._camera_recovery_thread_contexts[id(task.worker_thread)] = (identifier, task)
        task.worker_thread.finished.connect(self._on_camera_recovery_worker_thread_finished)
        task.start()

    @Slot()
    def _on_camera_recovery_worker_thread_finished(self) -> None:
        sender = self.sender()
        context = self._camera_recovery_thread_contexts.pop(id(sender), None) if sender is not None else None
        if context is not None:
            self._camera_recovery_thread_finished.emit(*context)

    @Slot(str, bool, str, object)
    def on_camera_recovery_result(self, identifier: str, success: bool, message: str, task: TaskRunner) -> None:
        current_task = self.camera_recovery_tasks.get(identifier)
        if current_task is not None and current_task is not task:
            return
        panel = self.camera_panels.get(identifier)
        if panel is None:
            return
        panel.recovery_succeeded() if success else panel.recovery_failed(message)
        self._hooks.refresh_global_status()

    @Slot(str, object)
    def on_camera_recovery_thread_finished(self, identifier: str, task: TaskRunner) -> None:
        if self.camera_recovery_tasks.get(identifier) is task:
            del self.camera_recovery_tasks[identifier]
        self._hooks.refresh_global_status()
        self._hooks.notify_work_finished(PendingCloseFlag.CAMERA_LIFECYCLE, self.is_camera_lifecycle_busy())

    @Slot()
    def on_camera_auto_operation_finished(self) -> None:
        self._hooks.notify_work_finished(PendingCloseFlag.CAMERA_LIFECYCLE, self.is_camera_lifecycle_busy())

    def _cancel_camera_discovery_wait(self, camera: Any) -> None:
        if camera is None:
            return
        existing = self._recovery_cancel_events.get(id(camera))
        if existing is not None:
            existing.set()
            return
        if callable(getattr(camera, "set_discovery_cancel_event", None)):
            cancelled = threading.Event()
            cancelled.set()
            camera.set_discovery_cancel_event(cancelled)
            self._recovery_cancel_events[id(camera)] = cancelled

    def cancel_active_camera_recoveries(self) -> None:
        for event in tuple(self._recovery_cancel_events.values()):
            event.set()
        for task in tuple(self.camera_recovery_tasks.values()):
            self._cancel_camera_discovery_wait(getattr(getattr(task, "worker", None), "camera", None))
        for camera in tuple(self.cameras):
            self._cancel_camera_discovery_wait(camera)

    def is_camera_lifecycle_busy(self) -> bool:
        return bool(self.camera_recovery_tasks) or any(
            panel.auto_operation_active or bool(getattr(panel, "mode_change_active", False))
            for panel in self.camera_panels.values()
        )

    # ------------------------------------------------------------------
    # Camera discovery dialogs
    # ------------------------------------------------------------------

    def all_camera_discovery_dialogs(self) -> list[CameraDiscoveryDialog]:
        discovery_mod = sys.modules.get("ui.discovery_dialog")
        if discovery_mod is None and not self.active_discovery_dialogs:
            return []
        dialog_cls = getattr(discovery_mod, "CameraDiscoveryDialog", None)
        discovered = self._window.findChildren(dialog_cls) if isinstance(dialog_cls, type) else ()
        dialogs: list[CameraDiscoveryDialog] = []
        seen: set[int] = set()
        for dialog in (*tuple(self.active_discovery_dialogs), *discovered):
            if shiboken6.isValid(dialog) and id(dialog) not in seen:
                seen.add(id(dialog))
                dialogs.append(dialog)
        return dialogs

    def active_camera_discovery_dialogs_running(self) -> list[CameraDiscoveryDialog]:
        return [dialog for dialog in self.all_camera_discovery_dialogs() if dialog.discovery_active]

    @Slot()
    def _on_camera_discovery_dialog_finished(self) -> None:
        sender = self.sender()
        if sender is not None:
            dialog = cast("CameraDiscoveryDialog", sender)
            self.active_discovery_dialogs.discard(dialog)
            if dialog in self.retired_discovery_dialogs:
                self.retired_discovery_dialogs.discard(dialog)
                if shiboken6.isValid(dialog):
                    dialog.deleteLater()
        self.notify_camera_discovery_progress()

    @Slot()
    def notify_camera_discovery_progress(self) -> None:
        self._hooks.notify_work_finished(
            PendingCloseFlag.CAMERA_DISCOVERY, bool(self.active_camera_discovery_dialogs_running())
        )

    @Slot()
    def show_camera_discovery_dialog(self) -> None:
        if self._services.shutdown_coordinator.shutdown_requested:
            return
        if self.vmb_instance is None:
            QMessageBox.warning(
                self._window,
                "Vimba System Not Ready",
                "The Vimba API has not been initialized. Cannot discover cameras.\n"
                "Please ensure the Vimba SDK is installed correctly.",
            )
            return
        dialog: CameraDiscoveryDialog | None = None
        try:
            from ui.discovery_dialog import CameraDiscoveryDialog

            dialog = CameraDiscoveryDialog(self._window)
            self.active_discovery_dialogs.add(dialog)
            dialog.discovery_finished.connect(self._on_camera_discovery_dialog_finished)
            dialog.exec()
        except Exception as exc:
            logger.exception("Failed to create or show camera discovery dialog")
            if not self._services.shutdown_coordinator.shutdown_requested:
                QMessageBox.critical(self._window, "Dialog Error", f"Could not open the discovery dialog: {exc}")
        finally:
            self._finalize_discovery_dialog(dialog)

    def _finalize_discovery_dialog(self, dialog: CameraDiscoveryDialog | None) -> None:
        if dialog is None or not shiboken6.isValid(dialog):
            return
        if dialog.discovery_active:
            self.retired_discovery_dialogs.add(dialog)
            dialog.request_shutdown()
            return
        self.active_discovery_dialogs.discard(dialog)
        self.retired_discovery_dialogs.discard(dialog)
        dialog.deleteLater()
        self.notify_camera_discovery_progress()

    # ------------------------------------------------------------------
    # Producer -> consumer ordered camera teardown (S-VETO-5 / D18)
    # ------------------------------------------------------------------

    def _collect_camera_panels_for_shutdown(self) -> list[Any]:
        cam_widgets_mod = sys.modules.get("ui.camera_widgets")
        panel_cls = getattr(cam_widgets_mod, "CameraPanel", None) if cam_widgets_mod is not None else None
        children = self._widgets.camera_container.findChildren(panel_cls) if isinstance(panel_cls, type) else ()
        return list(dict.fromkeys([*self.camera_panels.values(), *children]))

    def _detach_camera_panel_signals(self, panels: list[Any]) -> None:
        for panel in panels:
            if id(panel) not in self._signal_connected_panels:
                continue
            self._signal_connected_panels.discard(id(panel))
            camera = getattr(panel, "camera", None)
            if camera is not None:
                _disconnect_quietly(getattr(camera, "fps_updated", None), getattr(panel, "update_fps", None))
                _disconnect_quietly(getattr(camera, "error", None), getattr(panel, "handle_camera_error_message", None))
            _disconnect_quietly(getattr(panel, "status_changed", None), self._hooks.refresh_global_status)
            _disconnect_quietly(getattr(panel, "recovery_requested", None), self.request_camera_recovery)
            _disconnect_quietly(getattr(panel, "auto_operation_finished", None), self.on_camera_auto_operation_finished)

    def _close_camera_producers(self) -> None:
        for camera in tuple(self.cameras):
            cam_id = getattr(camera, "identifier", None) or getattr(camera, "camera_name", "unknown")
            try:
                camera.close()
            except Exception as exc:
                logger.exception("Error closing camera %s", getattr(camera, "camera_name", cam_id))
                self._services.shutdown_coordinator.record_hardware_cleanup_error(f"camera_{cam_id}", str(exc))

    def cleanup_cameras(self) -> None:
        """Stop all camera producers before retiring converters and deleting panels (S-VETO-5 / D18)."""
        coord = self._services.shutdown_coordinator
        if coord.camera_cleanup_complete:
            return
        if coord.mark_camera_cleanup_requested():
            logger.info("Closing %d camera(s)...", len(self.cameras))
            panels = self._collect_camera_panels_for_shutdown()
            self.shutdown_panels = panels
            for panel in panels:
                panel.conversion_shutdown_complete.connect(self._schedule_camera_retirement)
                panel.prepare_camera_shutdown()
            self._close_camera_producers()
            self._detach_camera_panel_signals(panels)
            for panel in panels:
                panel.teardown_conversion_pipeline()
        if any(not panel.is_conversion_shutdown_complete for panel in self.shutdown_panels):
            return
        cam_widgets_mod = sys.modules.get("ui.camera_widgets")
        panel_cls = getattr(cam_widgets_mod, "CameraPanel", None) if cam_widgets_mod is not None else None
        layout = self._widgets.camera_container.layout()
        if layout is not None:
            while layout.count():
                item = layout.takeAt(0)
                if item is None:
                    break
                widget = item.widget()
                if widget is not None and not (isinstance(panel_cls, type) and isinstance(widget, panel_cls)):
                    widget.close()
                    widget.deleteLater()
        for panel in self.shutdown_panels:
            panel.close()
            panel.deleteLater()
        self.shutdown_panels.clear()
        self.cameras.clear()
        self.camera_panels.clear()
        self._recovery_cancel_events.clear()
        coord.mark_camera_cleanup_complete()
        logger.info("Camera cleanup finished.")

    @Slot()
    def _schedule_camera_retirement(self) -> None:
        QTimer.singleShot(0, self, self._finish_camera_retirement)

    @Slot()
    def _finish_camera_retirement(self) -> None:
        if not self._services.shutdown_coordinator.camera_cleanup_complete:
            self._hooks.cleanup_cameras()
        if self._services.shutdown_coordinator.camera_cleanup_complete:
            self._hooks.notify_retirement_progress()

    def finish_shutdown_ui(self) -> None:
        for collection in (
            self.active_discovery_dialogs,
            self.retired_discovery_dialogs,
            self._vimba_init_thread_contexts,
            self._camera_recovery_thread_contexts,
            self._recovery_cancel_events,
            self._signal_connected_panels,
        ):
            collection.clear()

    def reset_for_test_reuse(self) -> None:
        self.vmb_instance = None
        self.vimba_init_task = None
        for collection in (
            self.cameras,
            self.camera_panels,
            self.shutdown_panels,
            self.camera_recovery_tasks,
            self._recovery_cancel_events,
            self._vimba_init_thread_contexts,
            self._camera_recovery_thread_contexts,
            self.active_discovery_dialogs,
            self.retired_discovery_dialogs,
            self._signal_connected_panels,
        ):
            collection.clear()

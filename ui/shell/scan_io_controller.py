"""Async scan import (via AsyncExportRunner), Power Monitor trace, and unsaved checks (Layer 4)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import shiboken6
from PySide6.QtCore import QObject, Qt, QTimer, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QFileDialog, QMainWindow, QMessageBox, QVBoxLayout, QWidget

from hardware.interfaces import is_simulated_ct400
from logic.ct400_state_machine import CT400OperationState
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingSample,
)
from logic.shutdown_coordinator import PendingCloseFlag
from logic.task_runner import TaskRunner
from ui.primitives.lifecycle import AsyncExportRunner
from ui.shell.app_services import AppServices
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

if TYPE_CHECKING:
    from logic.scan_import_worker import ScanImportOutcome
    from ui.plots.power_monitor_trace import PowerMonitorTraceWidget

logger = logging.getLogger("LabApp.shell.scan_io_controller")

__all__ = [
    "LEGACY_SHUTDOWN_FLAG_NAMES",
    "ScanIOController",
    "ScanIOHooks",
    "ScanIOWidgets",
    "finalize_power_monitor_trace_recording",
    "is_scan_import_shutdown_in_progress",
]

LEGACY_SHUTDOWN_FLAG_NAMES: tuple[str, ...] = (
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


def is_scan_import_shutdown_in_progress(owner: Any) -> bool:
    """Return True when ``owner``'s coordinator or any legacy close flag indicates shutdown."""
    coordinator = getattr(owner, "shutdown_coordinator", None)
    if coordinator is not None:
        return bool(coordinator.is_shutdown_in_progress)
    return any(bool(getattr(owner, name, False)) for name in LEGACY_SHUTDOWN_FLAG_NAMES)


def finalize_power_monitor_trace_recording(
    trace_widget: Any | None,
    recording: PowerMonitorRecording,
) -> None:
    """Attach a completed recording to ``trace_widget`` while honoring manual hide state."""
    if trace_widget is None:
        return
    try:
        trace_widget.set_completed_recording(recording)
        if not trace_widget.user_hidden:
            trace_widget.show()
    except Exception:
        logger.exception("Error finalizing Power Monitor recording trace")


@dataclass(frozen=True, slots=True)
class ScanIOWidgets:
    """Core Power Monitor widgets and File-menu scan import actions."""

    histogram_control: Any
    histogram_widget: Any
    histogram_plot_container: QWidget
    histogram_plot_layout: QVBoxLayout
    open_scan_action: QAction | None
    add_scan_action: QAction | None


@dataclass(frozen=True, slots=True)
class ScanIOHooks:
    """Host queries/callbacks keeping ``ScanIOController`` decoupled from ``ui.main_window``."""

    select_scan_tab: Callable[[], None]
    get_plot_widget_if_created: Callable[[], Any | None]
    ensure_plot_widget: Callable[[], Any]
    get_control_panel_if_created: Callable[[], Any | None]
    get_pm5020_panel_if_created: Callable[[], Any | None]
    get_ct400_device: Callable[[], Any | None]
    get_ct400_operation_state: Callable[[], CT400OperationState]
    on_power_monitor_export_idle: Callable[[], None]


@dataclass(frozen=True, slots=True)
class _ScanImportRequestContext:
    add_overlay: bool
    mode: str
    filename: str
    original_measurement: object
    original_generation: int


class ScanIOController(QObject):
    """Coordinate async scan imports, Power Monitor trace lifecycle, and unsaved checks."""

    def __init__(
        self,
        window: QMainWindow,
        services: AppServices,
        widgets: ScanIOWidgets,
        hooks: ScanIOHooks,
    ) -> None:
        super().__init__(window)
        self._window = window
        self._services = services
        self._widgets = widgets
        self._hooks = hooks
        self._import_runner = AsyncExportRunner[Any](window)
        self._import_runner.completed.connect(self._on_scan_import_completed)
        self._import_runner.became_idle.connect(self._on_scan_import_idle)
        self._import_context: _ScanImportRequestContext | None = None
        self._import_generation = 0
        self.power_monitor_trace_widget: PowerMonitorTraceWidget | None = None

    @property
    def active_import_task(self) -> TaskRunner | None:
        return self._import_runner.active_task

    @property
    def owned_import_tasks(self) -> dict[int, TaskRunner]:
        return self._import_runner.owned_tasks

    @property
    def is_import_busy(self) -> bool:
        return self._import_runner.busy

    @property
    def import_generation(self) -> int:
        return self._import_generation

    @import_generation.setter
    def import_generation(self, value: int) -> None:
        self._import_generation = int(value)

    @property
    def import_context(self) -> _ScanImportRequestContext | None:
        return self._import_context

    @import_context.setter
    def import_context(self, value: _ScanImportRequestContext | None) -> None:
        self._import_context = value

    def increment_import_generation(self) -> None:
        self._import_generation += 1

    def reset_for_test_reuse(self) -> None:
        """Reset transient scan-import and Power Monitor trace state for reused windows."""
        self._import_generation = 0
        self._import_context = None
        trace = self.power_monitor_trace_widget
        if trace is not None and shiboken6.isValid(trace):
            trace.reset_for_test_reuse()
        self.update_scan_import_actions()

    def is_shutdown_in_progress(self) -> bool:
        return self._services.shutdown_coordinator.is_shutdown_in_progress

    def is_scan_import_blocked(self) -> bool:
        """Keep imports blocked until the CT400 scan worker lifecycle has fully unwound."""
        panel = self._hooks.get_control_panel_if_created()
        return (
            self._hooks.get_ct400_operation_state() is CT400OperationState.SCANNING
            or bool(getattr(panel, "scanning", False))
            or getattr(panel, "scan_thread", None) is not None
        )

    def update_scan_import_actions(self) -> None:
        enabled = (
            not self._import_runner.busy and not self.is_scan_import_blocked() and not self.is_shutdown_in_progress()
        )
        for action in (self._widgets.open_scan_action, self._widgets.add_scan_action):
            if action is not None:
                action.setEnabled(enabled)
        plot_widget = self._hooks.get_plot_widget_if_created()
        if plot_widget is not None and hasattr(plot_widget, "load_btn"):
            plot_widget.load_btn.setEnabled(enabled)

    @Slot()
    def open_scan_file(self) -> None:
        """Open a saved scan as the current foreground measurement."""
        self._hooks.select_scan_tab()
        self.import_scan(add_overlay=False)

    @Slot()
    def add_scan_to_plot(self) -> None:
        """Add a saved scan without replacing the current measurement or reference."""
        self._hooks.select_scan_tab()
        self.import_scan(add_overlay=True)

    def import_scan(self, *, add_overlay: bool) -> None:
        """Shared schema-v2 file selection, validation, and async parsing path."""
        mode = "Add Scan to Plot" if add_overlay else "Open Scan"
        if self.is_shutdown_in_progress():
            return
        if self._import_runner.busy:
            self._window.statusBar().showMessage("A saved scan is already loading.", 5000)
            return
        if self.is_scan_import_blocked():
            self._window.statusBar().showMessage(
                "Wait for the CT400 scan to finish before importing a saved scan.", 5000
            )
            return
        filename, _selected_filter = QFileDialog.getOpenFileName(
            self._window,
            mode,
            str(self._services.settings.directory("Paths/scan_import")),
            "IOPanel CSV (*.csv);;IOPanel MATLAB Data (*.mat)",
        )
        if not filename or self.is_shutdown_in_progress() or self._import_runner.busy:
            return
        if self.is_scan_import_blocked():
            self._window.statusBar().showMessage(
                "The CT400 scan started while the file dialog was open; import cancelled.", 5000
            )
            return
        from logic import scan_import as scan_import_module
        from logic.scan_import_worker import ScanImportWorker

        plot_widget = self._hooks.ensure_plot_widget()
        self._import_context = _ScanImportRequestContext(
            add_overlay=add_overlay,
            mode=mode,
            filename=filename,
            original_measurement=plot_widget.current_measurement,
            original_generation=self._import_generation,
        )
        worker = ScanImportWorker(filename, loader=scan_import_module.load_scan)
        self._import_runner.start(worker)
        self.update_scan_import_actions()
        self._window.statusBar().showMessage(f"Reading {filename}…", 0)

    @Slot(object)
    def _on_scan_import_completed(self, raw_outcome: object) -> None:
        context = self._import_context
        self._import_context = None
        self.update_scan_import_actions()
        if (
            context is None
            or self._services.shutdown_coordinator.is_pending(PendingCloseFlag.SCAN_IMPORT)
            or self.is_shutdown_in_progress()
        ):
            return
        plot_widget = self._hooks.ensure_plot_widget()
        if (
            self.is_scan_import_blocked()
            or context.original_generation != self._import_generation
            or plot_widget.current_measurement is not context.original_measurement
        ):
            self._window.statusBar().showMessage("A scan changed while the file was loading; import cancelled.", 5000)
            return
        outcome = cast("ScanImportOutcome", raw_outcome)
        if outcome.error is not None:
            self._report_import_error(context, outcome.error, unexpected=outcome.unexpected)
            return
        if outcome.scan is None:
            logger.error("Scan parser returned no result for %s", context.filename)
            QMessageBox.warning(self._window, f"Could Not {context.mode}", "The scan parser returned no result.")
            return
        self.apply_imported_scan(outcome.scan, add_overlay=context.add_overlay)

    def _report_import_error(
        self,
        context: _ScanImportRequestContext,
        error: str,
        *,
        unexpected: bool,
    ) -> None:
        if unexpected:
            logger.error("Unexpected scan import failure for %s: %s", context.filename, error)
            QMessageBox.warning(self._window, f"Could Not {context.mode}", f"The scan could not be read: {error}")
        else:
            logger.warning("Rejected imported scan %s: %s", context.filename, error)
            QMessageBox.warning(self._window, f"Could Not {context.mode}", error)

    @Slot()
    def _on_scan_import_idle(self) -> None:
        self.update_scan_import_actions()
        coordinator = self._services.shutdown_coordinator
        if coordinator.is_pending(PendingCloseFlag.SCAN_IMPORT) and coordinator.notify_work_finished(
            PendingCloseFlag.SCAN_IMPORT
        ):
            QTimer.singleShot(0, self._window, self._window.close)

    def _confirm_replace_unsaved_scan(self, plot_widget: Any) -> bool:
        while plot_widget.has_unsaved_acquisition():
            existing_measurement = plot_widget.current_measurement
            if not confirm_discard_unsaved_acquisition(
                self._window,
                title="Replace Unsaved Scan?",
                message=(
                    "The current acquired scan has not been successfully saved. Replace it with this imported scan?"
                ),
                context="MainWindow._apply_imported_scan",
                message_box_cls=QMessageBox,
            ):
                return False
            if self.is_scan_import_blocked():
                self._window.statusBar().showMessage(
                    "The CT400 scan started during confirmation; import cancelled.", 5000
                )
                return False
            if self.is_shutdown_in_progress():
                return False
            if plot_widget.current_measurement is not existing_measurement:
                continue
            break
        return True

    def apply_imported_scan(self, scan: Any, *, add_overlay: bool) -> None:
        """Apply a parsed scan exclusively on the Qt GUI thread."""
        plot_widget = self._hooks.ensure_plot_widget()
        if add_overlay:
            if not plot_widget.add_imported_overlay(scan):
                self._window.statusBar().showMessage("Overlay already present or the overlay limit was reached.", 5000)
                return
            self._services.settings.set_directory("Paths/scan_import", scan.source_path.parent)
            self._window.statusBar().showMessage(f"Added overlay {scan.source_path.name}", 5000)
            return
        if not self._confirm_replace_unsaved_scan(plot_widget):
            return
        if self.is_scan_import_blocked():
            self._window.statusBar().showMessage("The CT400 scan is still completing; import cancelled.", 5000)
            return
        if self.is_shutdown_in_progress():
            return
        if not plot_widget.set_imported_scan(scan):
            QMessageBox.warning(
                self._window,
                "Could Not Plot Scan",
                "The scan was read but its traces could not be plotted.",
            )
            return
        self._services.settings.set_directory("Paths/scan_import", scan.source_path.parent)
        self._window.statusBar().showMessage(f"Imported {scan.source_path.name}", 5000)

    @Slot(object)
    def handle_scan_data(self, measurement: Any) -> None:
        logger.debug("Received scan measurement. Wavelength points: %d", len(measurement.wavelengths_nm))
        plot_widget = self._hooks.get_plot_widget_if_created()
        if plot_widget is None:
            return
        try:
            plot_widget.set_measurement(measurement)
            if is_simulated_ct400(self._hooks.get_ct400_device()):
                plot_widget.set_plot_title("SIMULATED CT400 DATA", color="darkorange")
        except Exception:
            logger.exception("Error updating plot widget")

    @Slot(dict)
    def handle_power_data(self, power_data: dict[str, Any]) -> None:
        logger.debug("Received power data: %s", power_data)
        histogram_widget = self._widgets.histogram_widget
        if histogram_widget and hasattr(histogram_widget, "schedule_update"):
            try:
                histogram_widget.schedule_update(power_data)
            except Exception:
                logger.exception("Error updating histogram widget")
        else:
            logger.warning("Histogram widget not available or does not have schedule_update method.")

    @Slot(object)
    def handle_power_monitor_recording_started(self, settings: PowerMonitorAcquisitionSettings) -> None:
        try:
            trace_widget = self.power_monitor_trace_widget
            if trace_widget is None:
                from ui.plots.power_monitor_trace import PowerMonitorTraceWidget

                trace_widget = PowerMonitorTraceWidget(
                    settings=self._services.settings,
                    parent=self._widgets.histogram_plot_container,
                )
                trace_widget.export_idle.connect(
                    self._hooks.on_power_monitor_export_idle,
                    Qt.ConnectionType.QueuedConnection,
                )
                self._widgets.histogram_plot_layout.addWidget(trace_widget, stretch=1)
                self.power_monitor_trace_widget = trace_widget
            trace_widget.start_recording(settings)
            trace_widget.show()
        except Exception:
            logger.exception("Error starting Power Monitor recording trace")

    @Slot(object)
    def handle_power_monitor_recording_sample(self, sample: PowerMonitorRecordingSample) -> None:
        trace_widget = self.power_monitor_trace_widget
        if trace_widget is None:
            return
        try:
            trace_widget.append_sample(sample)
        except Exception:
            logger.exception("Error updating Power Monitor recording trace")

    @Slot(object)
    def handle_power_monitor_recording_completed(self, recording: PowerMonitorRecording) -> None:
        finalize_power_monitor_trace_recording(self.power_monitor_trace_widget, recording)

    @Slot()
    def handle_power_monitor_recording_discarded(self) -> None:
        monitor = self._widgets.histogram_control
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
    def handle_power_monitor_recording_finalization_failed(self, message: str) -> None:
        self._window.statusBar().showMessage(message, 0)

    def has_unsaved_scan_acquisition(self) -> bool:
        plot = self._hooks.get_plot_widget_if_created()
        return bool(plot is not None and plot.has_unsaved_acquisition())

    def has_unsaved_power_monitor_recording(self) -> bool:
        trace = self.power_monitor_trace_widget
        if trace is not None and trace.has_unsaved_acquisition():
            return True
        monitor = self._widgets.histogram_control
        if monitor is None:
            return False
        if monitor.has_active_recording_samples():
            return True
        if trace is None:
            recording = getattr(monitor, "last_recording", None)
            if recording is not None and len(recording.elapsed_s) > 0:
                return True
        return False

    def has_unsaved_pm5020_traces(self) -> bool:
        panel = self._hooks.get_pm5020_panel_if_created()
        return bool(panel is not None and panel.has_unsaved_acquisition())

    def unsaved_acquisition_descriptions(self) -> list[str]:
        """Return human-readable labels for every unsaved acquisition currently in memory."""
        items: list[str] = []
        if self.has_unsaved_scan_acquisition():
            items.append("Wavelength Scan measurement")
        if self.has_unsaved_power_monitor_recording():
            items.append("CT400 Power Monitor recording")
        if self.has_unsaved_pm5020_traces():
            items.append("PM5020 channel traces")
        return items

    def has_unsaved_acquisition(self) -> bool:
        return bool(self.unsaved_acquisition_descriptions())

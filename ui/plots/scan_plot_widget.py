"""Wavelength scan PlotWidget composing canvas, output-power axis, overlays, crosshair, MATLAB, and export controllers."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast, override

import numpy as np
import pyqtgraph as pg
from pyqtgraph.GraphicsScene import GraphicsScene
from PySide6 import QtGui, QtWidgets
from PySide6.QtCore import Qt, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget

from hardware.ct400_types import Detector
from logic.matlab_engine_manager import MatlabEngineManager
from logic.plot_geometry import build_wavelength_lookup
from logic.scan_import import ImportedScan
from logic.scan_measurement import ScanMeasurement
from logic.scan_settings import ScanSettings
from ui.app_settings import AppSettings
from ui.plots import canvas as plot_canvas
from ui.plots.canvas import DelegateAttr, DelegateMethod
from ui.plots.matlab_fig_export import (
    MatlabFigExportController,
    MatlabFigHooks,
    MatlabSaveWorker,
    create_matlab_engine_manager,
)
from ui.plots.scan_export import ScanExportCoordinator, ScanExportHooks, measurement_is_exportable
from ui.plots.scan_overlays_and_cursor import ScanCrosshairController, ScanOverlay, ScanOverlayManager
from ui.typography import pyqtgraph_title_style

__all__ = ["PlotWidget"]

logger = logging.getLogger("LabApp.plot_widgets")


@dataclass(slots=True)
class _PlotLifecycleState:
    user_adjusted_view: bool = False
    cleaned_up: bool = False
    cleanup_complete: bool = False
    pending_cleanup_widget_close: bool = False
    matlab_shutdown_requested: bool = False


class PlotWidget(QWidget):
    """Displays wavelength scan results with overlays, crosshair, output-power axis, and async export."""

    _THREAD_WAIT_TIMEOUT_MS = 2000
    _MATLAB_STATUS_TIMEOUT_MS = 2000
    _STATUS_CLEAR_TIMEOUT_MS = 3000
    _DETECTOR_COLORS = plot_canvas.DETECTOR_COLOR_BY_ID
    _measurement_is_exportable = staticmethod(measurement_is_exportable)

    open_scan_requested = Signal()
    add_scan_requested = Signal()
    scan_export_idle = Signal()
    shutdown_complete = Signal()
    shutdown_failed = Signal(str)

    # Read/write descriptors forwarding onto composed controllers (0 prod private pokes).
    output_power_viewbox: Any = DelegateAttr("_output_power", "viewbox")
    output_power_curve: Any = DelegateAttr("_output_power", "curve")
    detector_legend: Any = DelegateAttr("overlays", "detector_legend")
    focused_overlay_id: Any = DelegateAttr("overlays", "focused_overlay_id")

    # Read-only properties & delegating method descriptors (non-data so instance monkeypatch shadows cleanly).
    scan_export_busy: Any = DelegateMethod("export_coordinator", "busy")
    shutdown_finished: Any = DelegateMethod("plot_state", "cleanup_complete")
    export_plot_image: Any = DelegateMethod("export_coordinator", "export_plot_image")
    save_scan_data: Any = DelegateMethod("export_coordinator", "save_scan_data")
    has_unsaved_acquisition: Any = DelegateMethod("export_coordinator", "has_unsaved_acquisition")
    _on_mouse_moved: Any = DelegateMethod("crosshair", "on_mouse_moved")
    set_focused_overlay: Any = DelegateMethod("overlays", "set_focused_overlay")
    set_overlay_visible: Any = DelegateMethod("overlays", "set_overlay_visible")
    remove_overlay: Any = DelegateMethod("overlays", "remove_overlay")
    clear_overlays: Any = DelegateMethod("overlays", "clear_overlays")
    manage_overlays: Any = DelegateMethod("overlays", "manage_overlays")
    _matlab_save_thread_finished: Any = DelegateMethod("matlab_controller", "save_thread_finished")
    notify_matlab_engine_ready: Any = DelegateMethod("matlab_controller", "on_engine_ready")
    _queue_matlab_fig: Any = DelegateMethod("matlab_controller", "queue_fig")

    def __init__(
        self,
        shared_settings: Any,
        parent: QWidget | None = None,
        settings: AppSettings | None = None,
        matlab_engine_manager: MatlabEngineManager | None = None,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        if not isinstance(shared_settings, ScanSettings):
            logger.warning("PlotWidget needs a valid ScanSettings object for metadata.")
            shared_settings = ScanSettings()
        self.shared_settings: ScanSettings = shared_settings

        self.plot_state = _PlotLifecycleState()
        self.current_wavelengths: np.ndarray | None = None
        self.current_powers: np.ndarray | None = None
        self.current_output_power: float | None = None
        self.current_measurement: ScanMeasurement | ImportedScan | None = None
        self.current_imported_scan: ImportedScan | None = None
        self.reference_measurement: ScanMeasurement | ImportedScan | None = None
        self.detector_plot_items: dict[Detector, pg.PlotDataItem] = {}
        self.reference_detector_plot_items: dict[Detector, pg.PlotDataItem] = {}
        self.saved_files_list: list[Path] = []
        self.error_list: list[str] = []
        self.pending_saves = 0
        self.matlab_save_thread: QThread | None = None
        self.matlab_save_worker: MatlabSaveWorker | None = None
        self.matlab_engine_manager = matlab_engine_manager or create_matlab_engine_manager(self)
        self.settings = settings
        self.last_scan_save_dir = settings.scan_export_directory() if settings is not None else Path.cwd()
        self.last_plot_image_dir = settings.plot_image_directory() if settings is not None else Path.cwd()

        self._init_canvas_and_controls()
        self._init_controllers()
        self._connect_signals()
        logger.info("PlotWidget (PyQtGraph) initialized")

    def _init_canvas_and_controls(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)
        self.plot_container = plot_canvas.PlotCanvasHost(self, controls_margins=(4, 4, 4, 4), controls_spacing=2)
        self.plot_widget, self.overlay_controls = self.plot_container.plot_widget, self.plot_container.overlay_controls
        layout.addWidget(self.plot_container, stretch=1)

        self.reference_plot_item = plot_canvas.attach_clipped_curve(
            self.plot_widget, pen=pg.mkPen(color="#A0A0A0", width=1.5), name="Reference"
        )
        self.reference_plot_item.setZValue(0)
        self.plot_data_item = plot_canvas.attach_clipped_curve(
            self.plot_widget, pen=pg.mkPen(color="#1f78b4", width=2.0)
        )
        self.plot_data_item.setZValue(10)

        self.clear_btn, self.freeze_btn, self.output_power_btn, self.load_btn, self.save_btn, self.screenshot_btn = (
            plot_canvas.build_scan_toolbar(self.plot_container)
        )

        self.load_menu = QtWidgets.QMenu(self.load_btn)
        self.load_menu.addAction("Open / Replace Scan...", self.open_scan_requested.emit)
        self.load_menu.addAction("Add Scan to Plot...", self.add_scan_requested.emit)
        self.load_menu.addAction("Manage Overlays...", lambda: self.manage_overlays())
        self.load_btn.setMenu(self.load_menu)
        self.load_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)

        self.matlab_status_label = QLabel("", self.plot_container)
        self.matlab_status_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.matlab_status_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.matlab_status_label.setObjectName("scanPlotStatusLabel")
        self.matlab_status_label.setVisible(False)
        align_tl = Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft
        self.plot_container.add_overlay_widget(self.matlab_status_label, align_tl)
        self._status_clear_timer = QTimer(self)
        self._status_clear_timer.setSingleShot(True)
        self._status_clear_timer.setInterval(self._STATUS_CLEAR_TIMEOUT_MS)

        plot_canvas.configure_scan_axes(self.plot_widget)
        self.set_plot_title("Wavelength Scan")

    def _init_controllers(self) -> None:
        self._output_power = plot_canvas.OutputPowerAxisController(
            self.plot_widget, self.output_power_btn, configure_item=self._configure_detector_display_item
        )
        self.output_power_axis = self._output_power.axis
        self.overlays = ScanOverlayManager(
            self,
            on_legend_sample_clicked=lambda item: self.overlays.handle_legend_sample_clicked(item),
            refresh_legend=lambda: self._refresh_scan_legend(),
            invalidate_crosshair=lambda: self.crosshair.invalidate_text_cache(),
        )
        self.scan_overlays: list[ScanOverlay] = self.overlays.scan_overlays
        self.crosshair = ScanCrosshairController(
            self, self.overlays, dispatch_mouse_moved=lambda pos: self._on_mouse_moved(pos)
        )
        self.v_line, self.h_line = self.crosshair.v_line, self.crosshair.h_line
        self.cursor_label = self.crosshair.cursor_label
        self.matlab_controller = MatlabFigExportController(
            self,
            self.matlab_engine_manager,
            MatlabFigHooks(
                set_status=lambda msg, persistent: self.set_matlab_status(msg, persistent=persistent),
                start_status_clear=self._status_clear_timer.start,
                stop_status_clear=self._status_clear_timer.stop,
                invoke_start_pending=lambda: self.matlab_controller.start_pending(),
                finish_cleanup_if_ready=lambda: self._finish_cleanup_if_ready(),
                check_all_saves_done=lambda: self.export_coordinator.check_all_saves_done(),
            ),
        )
        self.export_coordinator = ScanExportCoordinator(
            self,
            ScanExportHooks(
                set_matlab_status=lambda msg: self.set_matlab_status(msg),
                start_status_clear=lambda: self._status_clear_timer.start(self._STATUS_CLEAR_TIMEOUT_MS),
                queue_matlab_fig=lambda req: self._queue_matlab_fig(req),
                check_all_saves_done=lambda: self.export_coordinator.check_all_saves_done(),
            ),
        )

    def _connect_signals(self) -> None:
        self.clear_btn.clicked.connect(self._on_clear_plot_clicked)
        self.freeze_btn.clicked.connect(self.freeze_current_trace)
        self.output_power_btn.toggled.connect(self.refresh_output_power_display)
        self.load_btn.clicked.connect(self.open_scan_requested.emit)
        self.save_btn.clicked.connect(lambda: self.save_scan_data())
        self.screenshot_btn.clicked.connect(lambda: self.export_plot_image())
        self._status_clear_timer.timeout.connect(self.clear_matlab_status)
        self.crosshair.refresh_timer.timeout.connect(self.crosshair.process_latest_mouse_position)
        cast(GraphicsScene, self.plot_widget.scene()).sigMouseMoved.connect(self._queue_mouse_moved)
        self.plot_widget.getViewBox().sigRangeChangedManually.connect(self._on_manual_view_range_changed)
        self.matlab_engine_manager.shutdown_complete.connect(self._finish_cleanup_if_ready)
        self.matlab_engine_manager.shutdown_failed.connect(self.shutdown_failed)

    status_clear_timer = property(lambda self: self._status_clear_timer)

    def refresh_output_power_display(
        self,
        _checked: bool = False,
        *,
        finite_wavelength_mask: np.ndarray | None = None,
        all_wavelengths_finite: bool | None = None,
        interpolated_x: np.ndarray | None = None,
    ) -> None:
        self._output_power.refresh(
            self.current_measurement,
            finite_wavelength_mask=finite_wavelength_mask,
            all_wavelengths_finite=all_wavelengths_finite,
            interpolated_x=interpolated_x,
        )
        self.crosshair.invalidate_text_cache()

    def set_plot_title(self, text: str, *, color: str = "black") -> None:
        self.plot_widget.setTitle(text, **pyqtgraph_title_style(color))

    def set_matlab_status(self, message: str, *, persistent: bool = False) -> None:
        if persistent:
            self._status_clear_timer.stop()
        self.matlab_status_label.setText(message)
        self.matlab_status_label.setVisible(bool(message))

    @Slot()
    def clear_matlab_status(self) -> None:
        self.set_matlab_status("")

    @Slot(object)
    def _queue_mouse_moved(self, pos: object) -> None:
        self.crosshair.queue_mouse_moved(pos)

    @Slot(object)
    def _on_manual_view_range_changed(self, _axes: object) -> None:
        self.plot_state.user_adjusted_view = True

    def _refresh_scan_legend(self) -> None:
        self.overlays.refresh_scan_legend()

    def add_imported_overlay(self, scan: ImportedScan) -> bool:
        return self.overlays.add_imported_overlay(scan)

    def reset_for_test_reuse(self) -> None:
        """Reset transient plot, crosshair, export, and MATLAB state for test reuse."""
        self._status_clear_timer.stop()
        self.crosshair.reset()
        self.clear_plot(confirm=False)
        plot_canvas.reset_scan_plot_curves(
            self.plot_widget,
            (self.plot_data_item, self.reference_plot_item),
            (self.detector_plot_items, self.reference_detector_plot_items),
        )
        self.clear_matlab_status()
        self.load_btn.setEnabled(True)
        self.plot_state, self.matlab_save_thread, self.matlab_save_worker = _PlotLifecycleState(), None, None
        self.matlab_controller.reset_for_test_reuse()
        self.export_coordinator.reset_for_test_reuse()
        self.pending_saves, self.saved_files_list, self.error_list = 0, [], []
        self.set_plot_title("Wavelength Scan")

    # --- Plot rendering, measurement, freeze & clear ---

    def _should_optimize_display(self) -> bool:
        return self.plot_widget.isVisible() and self.plot_widget.width() > 1

    def _configure_detector_display_item(self, item: pg.PlotDataItem) -> None:
        if self._should_optimize_display():
            item.setClipToView(True)
            item.setDownsampling(auto=True, method="peak")

    @override
    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        items = [self.plot_data_item, self.reference_plot_item, *self.detector_plot_items.values()]
        items.extend(self.reference_detector_plot_items.values())
        items.extend(item for overlay in self.scan_overlays for item in overlay.items.values())
        if self.output_power_curve is not None:
            items.append(self.output_power_curve)
        for item in items:
            self._configure_detector_display_item(item)

    def _ensure_detector_item(
        self, mapping: dict[Detector, pg.PlotDataItem], detector: Detector, color: str, width: float, z_value: float
    ) -> pg.PlotDataItem:
        if (item := mapping.get(detector)) is None:
            item = plot_canvas.attach_clipped_curve(
                self.plot_widget, pen=pg.mkPen(color, width=width), optimize_display=self._should_optimize_display()
            )
            item.setZValue(z_value)
            mapping[detector] = item
        return item

    def _detector_item(self, detector: Detector) -> pg.PlotDataItem:
        return self._ensure_detector_item(self.detector_plot_items, detector, self._DETECTOR_COLORS[detector], 2.0, 10)

    def _reference_detector_item(self, detector: Detector) -> pg.PlotDataItem:
        return self._ensure_detector_item(
            self.reference_detector_plot_items, detector, plot_canvas.DETECTOR_REFERENCE_COLOR_BY_ID[detector], 1.25, 0
        )

    def _clear_items(self, items: dict[Detector, pg.PlotDataItem]) -> None:
        for item in items.values():
            item.setData([], [])
            item.setVisible(False)

    def _reset_left_axis(self, label: str) -> None:
        self.plot_widget.setLabel("left", label, siPrefixEnableRanges=())
        self.plot_widget.getAxis("left").enableAutoSIPrefix(False)
        self.plot_widget.setToolTip("")

    def _prepare_measurement_axes(
        self, wavelengths: np.ndarray, *, warn: bool
    ) -> tuple[np.ndarray, bool, np.ndarray | None]:
        finite_wl_mask = np.isfinite(wavelengths)
        if wavelengths.size == 0 or bool(np.all(finite_wl_mask)):
            return finite_wl_mask, True, None
        if warn:
            logger.warning(
                "PlotWidget: Wavelength array contains %d non-finite value(s); breaking plotted segments.",
                int(np.count_nonzero(~finite_wl_mask)),
            )
        return finite_wl_mask, False, plot_canvas.interpolate_nonfinite_x(wavelengths, finite_wl_mask)

    def _plot_measurement_rows(
        self,
        measurement: ScanMeasurement | ImportedScan,
        item_getter: Any,
        finite_wl_mask: np.ndarray,
        interpolated_x: np.ndarray | None,
    ) -> tuple[list[pg.PlotDataItem], bool]:
        visible_items: list[pg.PlotDataItem] = []
        has_nonfinite = False
        for row_index, detector in enumerate(measurement.detectors):
            item = item_getter(detector)
            visible, row_nonfinite = plot_canvas.apply_detector_row_to_item(
                item, measurement.wavelengths_nm, measurement.detector_data[row_index], finite_wl_mask, interpolated_x
            )
            has_nonfinite = has_nonfinite or row_nonfinite
            if visible:
                visible_items.append(item)
        return visible_items, has_nonfinite

    @Slot(np.ndarray, np.ndarray, float)
    def update_plot(self, x_data: np.ndarray, y_data: np.ndarray, output_power: float | None = None) -> bool:
        self._reset_left_axis(plot_canvas.GENERIC_SCAN_Y_LABEL)
        self.current_measurement = self.current_imported_scan = None
        self.refresh_output_power_display()
        self._clear_items(self.detector_plot_items)
        if self.detector_legend is not None:
            for item in self.detector_plot_items.values():
                self.detector_legend.removeItem(item)
            self.detector_legend.setVisible(bool(self.detector_legend.items))
        try:
            if x_data.ndim != 1 or y_data.ndim != 1 or len(x_data) != len(y_data):
                logger.error("Invalid data shape for plotting. X: %s, Y: %s", x_data.shape, y_data.shape)
                self.plot_data_item.setData([], [])
                self.set_plot_title("Invalid Scan Data", color="red")
                self.save_btn.setEnabled(False)
                return False

            logger.debug("PlotWidget.update_plot: Received %d points.", len(y_data))
            finite_x_mask = np.isfinite(x_data)
            finite_count = int(np.count_nonzero(finite_x_mask & np.isfinite(y_data)))
            filtered_count = len(y_data) - finite_count
            if filtered_count:
                plot_canvas.log_nonfinite_update_diagnostics(y_data, finite_x_mask, finite_count)

            self.current_wavelengths, self.current_powers, self.current_output_power = x_data, y_data, output_power
            self.crosshair.current_wavelength_lookup = build_wavelength_lookup(x_data, finite_mask=finite_x_mask)
            if finite_count > 0:
                plot_x, plot_y = plot_canvas.mask_nonfinite_x_for_plot(x_data, y_data, finite_x_mask)
                self.plot_data_item.setData(plot_x, plot_y, connect="finite", skipFiniteCheck=False)
                self.plot_widget.getViewBox().autoRange(items=[self.plot_data_item])
            else:
                self.plot_data_item.setData([], [])

            self.set_plot_title(
                plot_canvas.format_scan_range_title(
                    self.crosshair.current_wavelength_lookup, has_filtered=bool(filtered_count)
                )
                if len(x_data) > 0
                else "Wavelength Scan"
            )
            self.save_btn.setEnabled(self.current_measurement is not None)
            self.freeze_btn.setEnabled(True)
            return True
        except Exception:
            logger.exception("Error updating plot")
            self.set_plot_title("Error Updating Plot", color="red")
            self.save_btn.setEnabled(False)
            self.freeze_btn.setEnabled(False)
            return False

    def set_measurement(self, measurement: ScanMeasurement | ImportedScan) -> bool:
        self._reset_left_axis(
            f"Transfer function ({measurement.detector_unit or plot_canvas.DEFAULT_MEASUREMENT_DETECTOR_UNIT})"
        )
        wavelengths = measurement.wavelengths_nm
        finite_wl_mask, all_wl_finite, interpolated_x = self._prepare_measurement_axes(wavelengths, warn=True)

        self.current_measurement, self.current_imported_scan = measurement, None
        self.current_wavelengths, self.current_output_power = wavelengths, measurement.final_pout
        self.crosshair.current_wavelength_lookup = build_wavelength_lookup(wavelengths, finite_mask=finite_wl_mask)
        self.current_powers = measurement.detector_data[0] if measurement.detectors else np.array([])
        self.plot_data_item.setData([], [])
        self._clear_items(self.detector_plot_items)
        self.save_btn.setEnabled(False)

        finite_live_items, has_nonfinite_detectors = self._plot_measurement_rows(
            measurement, self._detector_item, finite_wl_mask, interpolated_x
        )
        self._refresh_scan_legend()
        self.refresh_output_power_display(
            finite_wavelength_mask=finite_wl_mask, all_wavelengths_finite=all_wl_finite, interpolated_x=interpolated_x
        )
        if finite_live_items:
            self.plot_widget.getViewBox().autoRange(items=finite_live_items)

        has_filtered = (not all_wl_finite) or has_nonfinite_detectors
        self.set_plot_title(
            plot_canvas.format_scan_range_title(self.crosshair.current_wavelength_lookup, has_filtered=has_filtered)
            if len(wavelengths) > 0
            else "Wavelength Scan"
        )
        self.export_coordinator.update_save_button_state()
        self.freeze_btn.setEnabled(bool(measurement.detectors))
        return True

    def set_imported_scan(self, scan: ImportedScan) -> bool:
        result = self.set_measurement(scan)
        if not result:
            self.current_imported_scan = None
            return False
        self.current_imported_scan = scan
        provenance = "simulated acquisition" if scan.simulated else "saved acquisition"
        self.set_plot_title(f"Imported Scan — {scan.source_path.name} ({provenance})")
        self.plot_widget.setToolTip(
            f"Imported from: {scan.source_path}\nCompleted: {scan.completed_at_utc.isoformat()}\n"
            f"Backend: {scan.backend}; {provenance}\nComment: {scan.comment}"
        )
        self.save_btn.setEnabled(False)
        return True

    @Slot()
    def _on_clear_plot_clicked(self) -> None:
        self.clear_plot(confirm=True)

    @Slot()
    def clear_plot(self, *, confirm: bool = True) -> bool:
        if confirm and not self.export_coordinator.confirm_clear_unsaved():
            return False
        self.crosshair.hide_crosshair()
        self.clear_overlays()
        self._reset_left_axis(plot_canvas.GENERIC_SCAN_Y_LABEL)
        self.plot_data_item.setData([], [])
        self.reference_plot_item.setData([], [])
        self._clear_items(self.detector_plot_items)
        self._clear_items(self.reference_detector_plot_items)
        if self.detector_legend is not None:
            self.detector_legend.clear()
            self.detector_legend.setVisible(False)
        self.current_wavelengths = self.current_powers = self.current_output_power = None
        self.current_measurement = self.current_imported_scan = self.reference_measurement = None
        self.crosshair.current_wavelength_lookup = build_wavelength_lookup(None)
        self.crosshair.reference_wavelength_lookup = build_wavelength_lookup(None)
        self.refresh_output_power_display()
        self.set_plot_title("Wavelength Scan (Cleared)")
        self.save_btn.setEnabled(False)
        self.freeze_btn.setEnabled(False)
        self.freeze_btn.setToolTip("Snapshot the current trace to the background for comparison")
        logger.info("Plot cleared.")
        return True

    @Slot()
    def freeze_current_trace(self) -> None:
        if self.current_wavelengths is None or self.current_powers is None:
            return
        measurement = self.current_measurement
        if measurement is None:
            self.reference_measurement = None
            self.crosshair.reference_wavelength_lookup = build_wavelength_lookup(None)
            self._clear_items(self.reference_detector_plot_items)
            self._configure_detector_display_item(self.reference_plot_item)
            plot_x, plot_y = plot_canvas.mask_nonfinite_x_for_plot(
                self.current_wavelengths, self.current_powers, np.isfinite(self.current_wavelengths)
            )
            self.reference_plot_item.setData(plot_x, plot_y, connect="finite", skipFiniteCheck=False)
        else:
            self.reference_measurement = measurement
            wavelengths = measurement.wavelengths_nm
            finite_wl_mask, _all_wl_finite, interpolated_x = self._prepare_measurement_axes(wavelengths, warn=False)
            self.crosshair.reference_wavelength_lookup = (
                self.crosshair.current_wavelength_lookup
                if self.current_wavelengths is wavelengths
                else build_wavelength_lookup(wavelengths, finite_mask=finite_wl_mask)
            )
            self.reference_plot_item.setData([], [])
            self._clear_items(self.reference_detector_plot_items)
            self._plot_measurement_rows(measurement, self._reference_detector_item, finite_wl_mask, interpolated_x)
        logger.info("Current trace frozen as reference.")
        self.freeze_btn.setToolTip("Update the frozen reference from the current trace")

    def request_scan_export_close(self) -> None:
        self.export_coordinator.closing_for_export = True

    def cleanup(self) -> None:
        if self.plot_state.cleaned_up:
            return
        self.prepare_shutdown()
        self.plot_state.cleaned_up = True
        self.crosshair.stop()
        self._output_power.cleanup()
        logger.debug("PlotWidget cleanup: Cleaning up resources.")
        self._status_clear_timer.stop()
        self.matlab_controller.cleanup_inactive_thread()
        self._finish_cleanup_if_ready()

    def prepare_shutdown(self) -> None:
        if self.matlab_controller.prepare_shutdown():
            self.export_coordinator.closing_for_export = True

    @Slot()
    def _finish_cleanup_if_ready(self) -> None:
        if not self.plot_state.cleaned_up or self.plot_state.cleanup_complete:
            return
        if self.matlab_save_thread is not None or not self.matlab_engine_manager.shutdown_finished:
            return
        self.matlab_controller.thread_contexts.clear()
        self.plot_state.cleanup_complete = True
        self.shutdown_complete.emit()
        if self.plot_state.pending_cleanup_widget_close:
            QTimer.singleShot(0, self, self.close)

    @override
    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        self.prepare_shutdown()
        if self.scan_export_busy:
            self.export_coordinator.pending_export_close = True
            self.export_coordinator.closing_for_export = True
            event.ignore()
            return
        self.plot_state.pending_cleanup_widget_close = True
        self.cleanup()
        if not self.shutdown_finished:
            event.ignore()
            return
        super().closeEvent(event)

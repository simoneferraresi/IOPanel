"""Compatibility facade re-exporting decomposed ``ui.plots.*`` widgets and legacy patch hooks."""

from __future__ import annotations

import logging
from typing import Any

import pyqtgraph as pg
import shiboken6
from PySide6.QtCore import QMetaObject, QThread
from PySide6.QtWidgets import QFileDialog, QMessageBox

from hardware.ct400_types import Detector
from logic.matlab_engine_manager import MatlabEngineState
from logic.power_monitor_export import build_power_monitor_export_v1
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from logic.scan_export import build_scan_export_v2
from logic.scan_settings import ScanSettings
from ui.alignment_colorbar import ColorBarWidget
from ui.plots.canvas import (
    DETECTOR_COLOR_BY_ID,
    DETECTOR_REFERENCE_COLOR_BY_ID,
    SCAN_AUTO_DOWNSAMPLE_FACTOR,
    update_plot_legend_hidden_state,
)
from ui.plots.histogram_widget import HistogramWidget
from ui.plots.matlab_fig_export import (
    MATLAB_ENGINE_AVAILABLE,
    MatlabSaveWorker,
    PreparedMatlabFigPayload,
    PreparedMatlabFigTrace,
    build_matlab_fig_payload,
    build_prepared_matlab_fig_payload,
    matlab,
    start_matlab_for_plot,
)
from ui.plots.power_monitor_trace import PowerMonitorTraceWidget
from ui.plots.scan_export import ORIGINAL_BUILD_SCAN_EXPORT_V2, derive_scan_export_targets
from ui.plots.scan_overlays_and_cursor import (
    MAX_OVERLAY_SCANS,
    OVERLAY_CUSTOM_DASH_PATTERNS,
    OVERLAY_LINE_STYLES,
    ScanOverlay,
    build_wavelength_lookup,
    nearest_wavelength_index,
    overlay_pen,
)
from ui.plots.scan_plot_widget import PlotWidget
from ui.power_monitor_export_dialog import PowerMonitorExportDialog
from ui.scan_export_dialog import ScanExportDialog

logger = logging.getLogger("LabApp.plot_widgets")

# Legacy private compatibility aliases (tests & benchmark hooks patch or read these on ui.plot_widgets).
_ORIGINAL_BUILD_SCAN_EXPORT_V2 = ORIGINAL_BUILD_SCAN_EXPORT_V2
_start_matlab_for_plot = start_matlab_for_plot
_update_plot_legend_hidden_state = update_plot_legend_hidden_state
_build_wavelength_lookup = build_wavelength_lookup
_nearest_wavelength_index = nearest_wavelength_index
_DETECTOR_COLOR_BY_ID = DETECTOR_COLOR_BY_ID
_DETECTOR_REFERENCE_COLOR_BY_ID = DETECTOR_REFERENCE_COLOR_BY_ID
_OVERLAY_LINE_STYLES = OVERLAY_LINE_STYLES
_OVERLAY_CUSTOM_DASH_PATTERNS = OVERLAY_CUSTOM_DASH_PATTERNS
_overlay_pen = overlay_pen
_SCAN_AUTO_DOWNSAMPLE_FACTOR = SCAN_AUTO_DOWNSAMPLE_FACTOR

__all__ = [
    "MATLAB_ENGINE_AVAILABLE",
    "MAX_OVERLAY_SCANS",
    "ColorBarWidget",
    "Detector",
    "HistogramWidget",
    "MatlabEngineState",
    "MatlabSaveWorker",
    "PlotWidget",
    "PowerMonitorExportDialog",
    "PowerMonitorTraceWidget",
    "PreparedMatlabFigPayload",
    "PreparedMatlabFigTrace",
    "QFileDialog",
    "QMessageBox",
    "QMetaObject",
    "QThread",
    "ScanExportDialog",
    "ScanOverlay",
    "ScanSettings",
    "build_matlab_fig_payload",
    "build_power_monitor_export_v1",
    "build_prepared_matlab_fig_payload",
    "build_scan_export_v2",
    "derive_scan_export_targets",
    "matlab",
    "pg",
    "retire_worker_on_thread_finish",
    "shiboken6",
]


def __getattr__(name: str) -> Any:
    """Load the optional 3D renderer only for callers that explicitly request it."""
    if name in {"Plot3DWidget", "gl"}:
        import pyqtgraph.opengl as gl

        if name == "gl":
            return gl
        from ui.plot_3d_widget import Plot3DWidget

        return Plot3DWidget
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

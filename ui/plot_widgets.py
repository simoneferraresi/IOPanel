"""Public facade re-exporting decomposed ``ui.plots.*`` widgets with lazy 3D OpenGL loading."""

from __future__ import annotations

from typing import Any

from hardware.ct400_types import Detector
from logic.matlab_engine_manager import MatlabEngineState
from logic.scan_settings import ScanSettings
from ui.alignment_colorbar import ColorBarWidget
from ui.plots.histogram_widget import HistogramWidget
from ui.plots.matlab_fig_export import (
    MATLAB_ENGINE_AVAILABLE,
    MatlabSaveWorker,
    PreparedMatlabFigPayload,
    PreparedMatlabFigTrace,
    build_matlab_fig_payload,
    build_prepared_matlab_fig_payload,
)
from ui.plots.power_monitor_trace import PowerMonitorTraceWidget
from ui.plots.scan_export import derive_scan_export_targets
from ui.plots.scan_overlays_and_cursor import MAX_OVERLAY_SCANS, ScanOverlay
from ui.plots.scan_plot_widget import PlotWidget

__all__ = [
    "MATLAB_ENGINE_AVAILABLE",
    "MAX_OVERLAY_SCANS",
    "ColorBarWidget",
    "Detector",
    "HistogramWidget",
    "MatlabEngineState",
    "MatlabSaveWorker",
    "PlotWidget",
    "PowerMonitorTraceWidget",
    "PreparedMatlabFigPayload",
    "PreparedMatlabFigTrace",
    "ScanOverlay",
    "ScanSettings",
    "build_matlab_fig_payload",
    "build_prepared_matlab_fig_payload",
    "derive_scan_export_targets",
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

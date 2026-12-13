from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import math
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast, override
from weakref import ReferenceType, ref

import numpy as np
import pyqtgraph as pg
import shiboken6
from pyqtgraph.GraphicsScene import GraphicsScene
from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import (
    Q_ARG,
    QMetaObject,
    QObject,
    Qt,
    QThread,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app_settings import AppSettings
from hardware.ct400_types import Detector
from logic.export_file_io import derive_export_targets
from logic.export_task_lifecycle import ExportTaskLifecycle
from logic.matlab_deferred_start import start_matlab_with_deferred_import
from logic.matlab_engine_manager import MatlabEngineManager, MatlabEngineState
from logic.power_monitor_display import DEFAULT_DISPLAY_POINT_LIMIT, PowerMonitorDisplayHistory
from logic.power_monitor_export import (
    build_power_monitor_export_v1,
    default_power_monitor_export_name,
    derive_power_monitor_export_targets,
)
from logic.power_monitor_export_worker import PowerMonitorExportOutcome, PowerMonitorExportWorker
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingSample,
)
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from logic.scan_export import ScanExportPayload, build_scan_export_v2
from logic.scan_export_worker import ScanExportOutcome, ScanExportWorker
from logic.scan_import import ImportedScan
from logic.scan_measurement import ScanMeasurement
from logic.scan_settings import ScanSettings
from logic.task_runner import TaskRunner
from ui.alignment_colorbar import ColorBarWidget  # noqa: F401 - Public compatibility re-export.
from ui.power_monitor_export_dialog import PowerMonitorExportDialog
from ui.scan_export_dialog import ScanExportDialog
from ui.typography import make_font, pyqtgraph_title_style
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

# Module discovery is cheap compared with importing matlab.engine, which can
# take seconds on the Windows lab PC. find_spec on a child may import the
# lightweight parent 'matlab' package but never executes matlab.engine itself.
# Keep this public compatibility flag for FIG dialogs and existing integrations.
try:
    MATLAB_ENGINE_AVAILABLE = importlib.util.find_spec("matlab.engine") is not None
except (ImportError, AttributeError, ValueError) as error:
    logging.getLogger("LabApp.gui_panels").warning("MATLAB Engine discovery failed: %s", error)
    MATLAB_ENGINE_AVAILABLE = False

# Existing tests inject an in-memory MATLAB module here. Production only loads
# the real package in the dedicated startup worker or an already-ready FIG worker.
matlab: Any | None = None


def _start_matlab_for_plot(**kwargs: Any) -> Any:
    """Never import MATLAB on the Qt thread when running with the real SDK."""
    if matlab is not None:
        # Compatibility with injected test doubles; real production startup
        # uses the deferred implementation, including subsequent retries.
        return matlab.engine.start_matlab(**kwargs)
    return start_matlab_with_deferred_import(**kwargs)


logger = logging.getLogger("LabApp.plot_widgets")
_ORIGINAL_BUILD_SCAN_EXPORT_V2 = build_scan_export_v2

_GENERIC_SCAN_UNIT = "dB"
_GENERIC_SCAN_Y_LABEL = f"Power ({_GENERIC_SCAN_UNIT})"
_DEFAULT_MEASUREMENT_DETECTOR_UNIT = "dB"
_MEASUREMENT_SCAN_Y_LABEL = f"Transfer function ({_DEFAULT_MEASUREMENT_DETECTOR_UNIT})"
_OUTPUT_POWER_TRACE_COLOR = "#b45519"
MAX_OVERLAY_SCANS = 8
_OVERLAY_LINE_STYLES = (Qt.PenStyle.DashLine, Qt.PenStyle.DotLine, Qt.PenStyle.DashDotLine, Qt.PenStyle.DashDotDotLine)
_OVERLAY_CUSTOM_DASH_PATTERNS = ((8, 3), (2, 2, 1, 2), (10, 2, 1, 2, 1, 2), (1, 2, 1, 2, 5, 2, 1, 2))
_SCAN_AUTO_DOWNSAMPLE_FACTOR = 1.0

_POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID = {
    Detector.DE_1: "#1b9e77",
    Detector.DE_2: "#d95f02",
    Detector.DE_3: "#7570b3",
    Detector.DE_4: "#e7298a",
}
_POWER_MONITOR_DETECTOR_FILL_COLOR_BY_ID = {
    Detector.DE_1: "#76C4AD",
    Detector.DE_2: "#e89f67",
    Detector.DE_3: "#ACA9D1",
    Detector.DE_4: "#F07EB8",
}
_DETECTOR_COLOR_BY_ID = {
    **_POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID,
    Detector.DE_5: "#6a3d9a",
}
_DETECTOR_REFERENCE_COLOR_BY_ID = {
    **_POWER_MONITOR_DETECTOR_FILL_COLOR_BY_ID,
    Detector.DE_5: "#A58BBF",
}
_POWER_MONITOR_MAX_TEXT_COLOR = "#E40000"
_POWER_MONITOR_AXIS_LABEL_POINT_SIZE = 12
_POWER_MONITOR_TICK_POINT_SIZE = 11
_POWER_MONITOR_GRID_ALPHA = 0.30
_PLOT_LEGEND_POINT_SIZE = 11
_PLOT_LEGEND_TEXT_COLOR = "#171717"
_PLOT_LEGEND_BACKGROUND = (255, 255, 255, 224)
_PLOT_LEGEND_BORDER = (140, 140, 140, 160)
_POWER_MONITOR_AXIS_LABEL_STYLE = {
    "color": "black",
    "font-size": f"{_POWER_MONITOR_AXIS_LABEL_POINT_SIZE}pt",
    "font-family": "Geist",
    "font-weight": "normal",
}


@dataclass(frozen=True)
class _WavelengthLookup:
    finite_indices: np.ndarray
    finite_wavelengths: np.ndarray
    direction: int
    minimum: float | None
    maximum: float | None
    negated_wavelengths: np.ndarray | None = None


@dataclass
class ScanOverlay:
    """One imported historical scan and its plot-owned presentation state."""

    identity: str
    scan: ImportedScan
    source_path: Path
    label: str
    visible: bool
    style_index: int
    items: dict[Detector, pg.PlotDataItem]
    wavelength_lookup: _WavelengthLookup


class _SafeTextItem(pg.TextItem):
    """TextItem that skips singular parent transforms to avoid pyqtgraph's NumPy 2.5 _pinv_fallback warning."""

    @Slot()
    @override
    def updateTransform(self, force: bool = False) -> None:
        if not self.isVisible():
            return
        parent = self.parentItem()
        if parent is not None and parent.sceneTransform().determinant() == 0.0:
            return
        super().updateTransform(force=force)


def _interpolate_nonfinite_x(x_values: np.ndarray, finite_x_mask: np.ndarray) -> np.ndarray:
    """Build monotonic interpolated X coordinates so clipToView stays valid across non-finite X."""
    finite_indices = np.flatnonzero(finite_x_mask)
    if finite_indices.size == 0:
        return np.empty(0, dtype=float)
    return np.interp(
        np.arange(x_values.size, dtype=float),
        finite_indices.astype(float),
        x_values[finite_indices],
    )


def _mask_nonfinite_x_for_plot(
    x_values: np.ndarray,
    y_values: np.ndarray,
    finite_x_mask: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Preserve connect='finite' gaps and monotonic X for clipToView when X contains non-finite entries."""
    if np.all(finite_x_mask):
        return x_values, y_values
    plot_x = _interpolate_nonfinite_x(x_values, finite_x_mask)
    if plot_x.size == 0:
        return plot_x, np.empty(0, dtype=float)
    return plot_x, np.where(finite_x_mask, y_values, np.nan)


def _build_wavelength_lookup(
    wavelengths: np.ndarray | None,
    *,
    finite_mask: np.ndarray | None = None,
) -> _WavelengthLookup:
    if wavelengths is None or wavelengths.size == 0:
        return _WavelengthLookup(np.array([], dtype=int), np.array([], dtype=float), 0, None, None, None)

    mask = np.isfinite(wavelengths) if finite_mask is None else finite_mask
    if np.all(mask):
        indices = np.arange(wavelengths.size, dtype=int)
        finite = wavelengths if not wavelengths.flags.writeable else wavelengths.copy()
    else:
        indices = np.flatnonzero(mask)
        finite = wavelengths[indices]
    if finite.size < 2:
        direction = 1
    else:
        differences = np.diff(finite)
        if np.all(differences >= 0):
            direction = 1
        elif np.all(differences <= 0):
            direction = -1
        else:
            direction = 0
    if finite.size == 0:
        minimum = maximum = None
        negated: np.ndarray | None = None
    elif direction == 1:
        minimum, maximum = float(finite[0]), float(finite[-1])
        negated = None
    elif direction == -1:
        minimum, maximum = float(finite[-1]), float(finite[0])
        negated = -finite
        negated.setflags(write=False)
    else:
        minimum, maximum = float(np.min(finite)), float(np.max(finite))
        negated = None
    return _WavelengthLookup(indices, finite, direction, minimum, maximum, negated)


def _nearest_wavelength_index(lookup: _WavelengthLookup, wavelength: float) -> int | None:
    """Return the original row index nearest to wavelength."""
    values = lookup.finite_wavelengths
    indices = lookup.finite_indices
    if values.size == 0:
        return None
    if lookup.direction == 0:
        return int(indices[np.abs(values - wavelength).argmin()])

    if lookup.direction > 0:
        ordered = values
        target = wavelength
    else:
        ordered = lookup.negated_wavelengths if lookup.negated_wavelengths is not None else -values
        target = -wavelength
    position = int(np.searchsorted(ordered, target, side="left"))
    candidates: list[int] = []
    for candidate_position in (position - 1, position):
        if 0 <= candidate_position < len(ordered):
            value = ordered[candidate_position]
            first_position = int(np.searchsorted(ordered, value, side="left"))
            candidates.append(first_position)
    best_position = min(candidates, key=lambda i: (abs(float(values[i]) - wavelength), int(indices[i])))
    return int(indices[best_position])


def _configure_power_monitor_axes(
    plot_widget: pg.PlotWidget,
    *,
    bottom_label: str,
    bottom_ticks: list[list[tuple[int, str]]] | None = None,
    show_x_grid: bool,
) -> None:
    """Apply the shared Power Monitor axis typography and grid conventions."""
    tick_font = make_font("sans", _POWER_MONITOR_TICK_POINT_SIZE)
    bottom_axis = plot_widget.getAxis("bottom")
    bottom_axis.setLabel(text=bottom_label, siPrefixEnableRanges=(), **_POWER_MONITOR_AXIS_LABEL_STYLE)
    bottom_axis.setTickFont(tick_font)
    bottom_axis.enableAutoSIPrefix(False)
    if bottom_ticks is not None:
        bottom_axis.setTicks(bottom_ticks)

    left_axis = plot_widget.getAxis("left")
    left_axis.setLabel(text="Power (dBm)", siPrefixEnableRanges=(), **_POWER_MONITOR_AXIS_LABEL_STYLE)
    left_axis.setTickFont(tick_font)
    left_axis.enableAutoSIPrefix(False)

    plot_widget.showGrid(x=show_x_grid, y=True, alpha=_POWER_MONITOR_GRID_ALPHA)


def _configure_plot_legend(legend: pg.LegendItem) -> pg.LegendItem:
    """Apply the shared plot legend style and native sample click behavior."""
    legend.setPen(pg.mkPen(_PLOT_LEGEND_BORDER, width=1))
    legend.setBrush(pg.mkBrush(_PLOT_LEGEND_BACKGROUND))
    legend.opts["labelTextColor"] = _PLOT_LEGEND_TEXT_COLOR
    legend.opts["labelTextSize"] = f"{_PLOT_LEGEND_POINT_SIZE}pt"
    cast(QtWidgets.QGraphicsGridLayout, legend.layout).setVerticalSpacing(2)

    family = make_font("sans", _PLOT_LEGEND_POINT_SIZE).family()
    for sample, label in legend.items:
        _configure_plot_legend_entry(sample, label, family)
    return legend


def _configure_plot_legend_entry(sample, label, family: str | None = None) -> None:
    """Style one new legend row without relaying out all existing rows."""
    if family is None:
        family = make_font("sans", _PLOT_LEGEND_POINT_SIZE).family()
    label_style: dict[str, str] = {
        "color": _PLOT_LEGEND_TEXT_COLOR,
        "size": f"{_PLOT_LEGEND_POINT_SIZE}pt",
    }
    if family:
        label_style["family"] = family
    label.setText(label.text, **label_style)
    label.setToolTip("Click the colored sample to hide or show this trace")
    sample.setCursor(Qt.CursorShape.PointingHandCursor)
    sample.setToolTip("Click to hide or show this trace")
    label.setOpacity(1.0 if sample.item.isVisible() else 0.45)


def _overlay_pen(color: str, style_index: int) -> QtGui.QPen:
    """Keep all eight same-color scan traces visually distinct at one pixel."""
    if style_index < len(_OVERLAY_LINE_STYLES):
        return pg.mkPen(color, width=1.0, style=_OVERLAY_LINE_STYLES[style_index], cosmetic=True)
    pen = pg.mkPen(color, width=1.0, cosmetic=True)
    pen.setStyle(Qt.PenStyle.CustomDashLine)
    pen.setDashPattern(
        list(
            _OVERLAY_CUSTOM_DASH_PATTERNS[
                (style_index - len(_OVERLAY_LINE_STYLES)) % len(_OVERLAY_CUSTOM_DASH_PATTERNS)
            ]
        )
    )
    return pen


def _update_plot_legend_hidden_state(legend: pg.LegendItem, item: pg.PlotDataItem) -> None:
    for sample, label in legend.items:
        if sample.item is item:
            label.setOpacity(1.0 if item.isVisible() else 0.45)
            break


def _power_monitor_detector_for_label(label: str, index: int) -> Detector:
    """Resolve a histogram channel label to its optical detector identity."""
    suffix = label.strip().rsplit(" ", 1)[-1]
    try:
        detector = Detector(int(suffix))
    except ValueError:
        detector = Detector(index + 1)
    return detector if detector in _POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID else Detector(index + 1)


def derive_scan_export_targets(
    selected_path: str | Path,
    *,
    include_csv: bool,
    include_mat: bool,
    include_fig: bool,
) -> dict[str, Path]:
    """Return only explicitly selected targets for a logical base filename."""
    return derive_export_targets(
        selected_path,
        formats={"CSV": include_csv, "MAT": include_mat, "FIG": include_fig},
        recognized_suffixes=frozenset({".csv", ".mat", ".fig"}),
    )


def build_matlab_fig_payload(measurement: ScanMeasurement) -> str:
    """Serialize acquired detector rows with their identity for the MATLAB worker."""
    traces = []
    for row, detector in enumerate(measurement.detectors):
        if detector not in (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4):
            raise ValueError(f"MATLAB FIG export does not support {detector.name}.")
        traces.append(
            {
                "detector_id": int(detector),
                "label": f"Det {int(detector)}",
                "values": measurement.detector_data[row].tolist(),
                "color": _DETECTOR_COLOR_BY_ID[detector],
            }
        )
    return json.dumps({"wavelengths_nm": measurement.wavelengths_nm.tolist(), "traces": traces})


def _is_numeric_list(values: list[object]) -> bool:
    return all(isinstance(value, int | float) and not isinstance(value, bool) for value in values)


@dataclass(frozen=True)
class PreparedMatlabFigTrace:
    label: str
    values: np.ndarray
    rgb: tuple[float, float, float]


@dataclass(frozen=True)
class PreparedMatlabFigPayload:
    """References only the existing read-only, owned ScanMeasurement arrays."""

    wavelengths_nm: np.ndarray
    traces: tuple[PreparedMatlabFigTrace, ...]
    comment: str = ""
    simulated: bool = False
    laser_output_power_dbm: np.ndarray | None = None


def build_prepared_matlab_fig_payload(measurement: ScanMeasurement, *, comment: str = "") -> PreparedMatlabFigPayload:
    """Prepare FIG metadata on the GUI thread without materializing JSON/lists."""
    if measurement.wavelengths_nm.size == 0 or not measurement.detectors:
        raise ValueError("FIG export requires wavelength data and at least one detector.")
    traces = []
    for row, detector in enumerate(measurement.detectors):
        if detector not in (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4):
            raise ValueError(f"MATLAB FIG export does not support {detector.name}.")
        color = _DETECTOR_COLOR_BY_ID[detector]
        rgb = (int(color[1:3], 16) / 255, int(color[3:5], 16) / 255, int(color[5:7], 16) / 255)
        traces.append(PreparedMatlabFigTrace(f"Det {int(detector)}", measurement.detector_data[row], rgb))
    normalized_comment = comment.replace("\r\n", "\n").replace("\r", "\n")
    # ScanMeasurement.__post_init__ already copied both arrays and made them
    # read-only, so retaining references is safe and avoids an extra 4 MiB copy.
    return PreparedMatlabFigPayload(
        measurement.wavelengths_nm,
        tuple(traces),
        comment=normalized_comment,
        simulated=measurement.simulated,
        laser_output_power_dbm=measurement.laser_output_power_dbm,
    )


class PowerMonitorTraceWidget(QWidget):
    """Live selected-detector trace driven only by accepted M1 recording samples."""

    export_idle = Signal()

    def __init__(self, settings: AppSettings | None = None, parent: QWidget | None = None):
        super().__init__(parent)
        # The trace must never dictate the minimum height of the camera splitter.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.app_settings = settings
        self.settings: PowerMonitorAcquisitionSettings | None = None
        self.current_recording: PowerMonitorRecording | None = None
        self._saved_recording_ref: ReferenceType[PowerMonitorRecording] | None = None
        self._export_recording: PowerMonitorRecording | None = None
        self.recording_active = False
        self._user_hidden = False
        self._power_monitor_export_lifecycle = ExportTaskLifecycle[PowerMonitorExportOutcome](self)
        self._pending_power_monitor_export_close = False
        self._closing_for_power_monitor_export = False
        self._elapsed_source: list[float] | np.ndarray = []
        self._detector_sources: dict[Detector, list[float] | np.ndarray] = {}
        self.display_history: PowerMonitorDisplayHistory | None = None
        self.curve_items: dict[Detector, pg.PlotDataItem] = {}
        self.legend: pg.LegendItem | None = None
        self._legend_signal_connected_to: pg.LegendItem | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.status_label = QLabel()
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.save_recording_button = QToolButton()
        self.save_recording_button.setIcon(QIcon(":/icons/save.svg"))
        self.save_recording_button.setToolTip("Save Power Monitor recording")
        self.save_recording_button.setAccessibleName("Save Power Monitor recording")
        self.save_recording_button.setObjectName("powerMonitorTraceSaveButton")
        self.save_recording_button.setAutoRaise(True)
        self.save_recording_button.setFixedSize(28, 28)
        self.save_recording_button.setEnabled(False)
        self.save_recording_button.clicked.connect(self.save_recording)
        self.close_trace_button = QToolButton()
        self.close_trace_button.setText("×")
        self.close_trace_button.setToolTip("Close Power Monitor trace")
        self.close_trace_button.setAccessibleName("Close Power Monitor trace")
        self.close_trace_button.setObjectName("powerMonitorTraceCloseButton")
        self.close_trace_button.setAutoRaise(True)
        self.close_trace_button.setFixedSize(28, 28)
        self.close_trace_button.clicked.connect(self._hide_by_user)
        self.plot_container = QWidget(self)
        plot_layout = QtWidgets.QGridLayout(self.plot_container)
        plot_layout.setContentsMargins(0, 0, 0, 0)
        plot_layout.setRowStretch(0, 1)
        plot_layout.setColumnStretch(0, 1)
        self.plot_widget = pg.PlotWidget(background="w", parent=self.plot_container)
        self.plot_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        _configure_power_monitor_axes(self.plot_widget, bottom_label="Elapsed time (s)", show_x_grid=True)
        self.plot_widget.setTitle("Power Monitor Recording", **pyqtgraph_title_style())
        plot_layout.addWidget(self.plot_widget, 0, 0)
        self.overlay_controls = QWidget(self.plot_container)
        self.overlay_controls.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        controls_layout = QHBoxLayout(self.overlay_controls)
        controls_layout.setContentsMargins(4, 4, 4, 4)
        controls_layout.setSpacing(2)
        controls_layout.addWidget(self.save_recording_button)
        controls_layout.addWidget(self.close_trace_button)
        plot_layout.addWidget(
            self.overlay_controls,
            0,
            0,
            1,
            1,
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight,
        )
        plot_layout.addWidget(
            self.status_label,
            0,
            0,
            Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft,
        )
        self.overlay_controls.raise_()
        layout.addWidget(self.plot_container, stretch=1)
        self._set_status("")

    @property
    def elapsed_values(self) -> list[float]:
        """Full-resolution sample timestamps (live list or lazy copy of completed array)."""
        if isinstance(self._elapsed_source, np.ndarray):
            return self._elapsed_source.tolist()
        return self._elapsed_source

    @elapsed_values.setter
    def elapsed_values(self, values: list[float] | np.ndarray) -> None:
        self._elapsed_source = values

    @property
    def detector_values(self) -> dict[Detector, list[float]]:
        """Full-resolution detector samples (live lists or lazy copies of completed arrays)."""
        if any(isinstance(values, np.ndarray) for values in self._detector_sources.values()):
            return {
                detector: values.tolist() if isinstance(values, np.ndarray) else values
                for detector, values in self._detector_sources.items()
            }
        return cast(dict[Detector, list[float]], self._detector_sources)

    @detector_values.setter
    def detector_values(self, values: dict[Detector, list[float] | np.ndarray]) -> None:
        self._detector_sources = values

    @property
    def raw_elapsed_values(self) -> list[float]:
        """Full-resolution sample timestamps mirrored from the recorder."""
        return self.elapsed_values

    @property
    def raw_detector_values(self) -> dict[Detector, list[float]]:
        """Full-resolution detector samples mirrored from the recorder."""
        return self.detector_values

    def has_unsaved_acquisition(self) -> bool:
        """Whether the completed non-empty recording lacks a successful export."""
        recording = self.current_recording
        if recording is None or len(recording.elapsed_s) == 0:
            return False
        saved = self._saved_recording_ref() if self._saved_recording_ref is not None else None
        return saved is not recording

    def _mark_recording_saved(self, recording: PowerMonitorRecording) -> None:
        self._saved_recording_ref = ref(recording)

    def start_recording(self, settings: PowerMonitorAcquisitionSettings) -> None:
        self._user_hidden = False
        self._reset_trace(settings)
        self.show()

    @Slot(object)
    def _on_legend_sample_clicked(self, item: pg.PlotDataItem) -> None:
        if self.legend is not None:
            _update_plot_legend_hidden_state(self.legend, item)

    def _reset_trace(self, settings: PowerMonitorAcquisitionSettings) -> None:
        self.current_recording = None
        self._saved_recording_ref = None
        self.save_recording_button.setEnabled(False)
        self.settings = settings
        self.recording_active = True
        self._elapsed_source = []
        self._detector_sources = {detector: [] for detector in settings.detectors}
        self.display_history = PowerMonitorDisplayHistory(len(settings.detectors), DEFAULT_DISPLAY_POINT_LIMIT)
        self.display_history.bind_raw_values([self._detector_sources[detector] for detector in settings.detectors])
        self.plot_widget.clear()
        self.legend = self.plot_widget.addLegend(
            pen=pg.mkPen(_PLOT_LEGEND_BORDER, width=1),
            brush=pg.mkBrush(_PLOT_LEGEND_BACKGROUND),
            labelTextColor=_PLOT_LEGEND_TEXT_COLOR,
            labelTextSize=f"{_PLOT_LEGEND_POINT_SIZE}pt",
            verSpacing=2,
        )
        if self.legend is None:
            raise RuntimeError("Unable to create Power Monitor legend")
        if self._legend_signal_connected_to is not self.legend:
            self.legend.sigSampleClicked.connect(self._on_legend_sample_clicked)
            self._legend_signal_connected_to = self.legend
        self.curve_items = {}
        for detector in settings.detectors:
            curve = self.plot_widget.plot(
                [],
                [],
                pen=pg.mkPen(_POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID[detector], width=2),
                name=f"Det {detector.value}",
                connect="finite",
            )
            self.curve_items[detector] = curve
        _configure_plot_legend(self.legend)
        self._set_status("No detector channels selected" if not settings.detectors else "Waiting for recorded samples")

    def append_sample(self, sample: PowerMonitorRecordingSample) -> None:
        if self.settings is None:
            return
        if sample.detectors != self.settings.detectors:
            raise ValueError("recording sample detector identities must match the active trace settings")
        elapsed_source = self._elapsed_source
        if isinstance(elapsed_source, np.ndarray):
            elapsed_source = elapsed_source.tolist()
            self._elapsed_source = elapsed_source
        elapsed_source.append(sample.elapsed_s)
        rebind_raw = False
        for detector, value in zip(sample.detectors, sample.detector_values, strict=True):
            channel_source = self._detector_sources[detector]
            if isinstance(channel_source, np.ndarray):
                channel_source = channel_source.tolist()
                self._detector_sources[detector] = channel_source
                rebind_raw = True
            channel_source.append(value)
        if self.display_history is not None:
            if rebind_raw:
                self.display_history.bind_raw_values(
                    [self._detector_sources[detector] for detector in self.settings.detectors]
                )
            self.display_history.append(sample.detector_values)
        if self.isVisible():
            self._render_display_history()
        self._set_status("No detector channels selected" if not sample.detectors else "")

    def _render_display_history(self) -> None:
        display = self.display_history
        if display is None:
            return
        elapsed_source = self._elapsed_source
        elapsed_is_array = isinstance(elapsed_source, np.ndarray)
        for channel, (detector, curve) in enumerate(self.curve_items.items()):
            indices = display.indices(channel)
            detector_source = self._detector_sources[detector]
            x_data = elapsed_source[indices] if elapsed_is_array else [elapsed_source[int(index)] for index in indices]
            y_data = (
                detector_source[indices]
                if isinstance(detector_source, np.ndarray)
                else [detector_source[int(index)] for index in indices]
            )
            curve.setData(x_data, y_data, connect="finite")

    def set_completed_recording(self, recording: PowerMonitorRecording) -> None:
        self._reset_trace(recording.settings)
        self.recording_active = False
        self.current_recording = recording
        self.save_recording_button.setEnabled(len(recording.elapsed_s) > 0 and not self.power_monitor_export_busy)
        # Retain direct read-only NumPy views without duplicating Python lists via .tolist().
        self._elapsed_source = recording.elapsed_s
        self._detector_sources = {
            detector: recording.detector_data[row] for row, detector in enumerate(recording.detectors)
        }
        self.display_history = PowerMonitorDisplayHistory(len(recording.detectors), DEFAULT_DISPLAY_POINT_LIMIT)
        self.display_history.bind_raw_values([self._detector_sources[detector] for detector in recording.detectors])
        self.display_history.rebuild_from_raw()
        if self.isVisible():
            self._render_display_history()
        if not recording.detectors:
            self._set_status("No detector channels selected")
        elif not len(recording.elapsed_s):
            self._set_status("No samples captured")
        elif recording.wall_clock_step_detected:
            self._set_status("Note: System wall clock stepped backward; monotonic elapsed time preserved")
        else:
            self._set_status("")

    def discard_recording(self) -> None:
        self.settings = None
        self.current_recording = None
        self._saved_recording_ref = None
        self._export_recording = None
        self.save_recording_button.setEnabled(False)
        self.recording_active = False
        self._elapsed_source = []
        self._detector_sources = {}
        self.display_history = None
        self.curve_items = {}
        self.legend = None
        self.plot_widget.clear()
        self._set_status("")
        self.hide()

    @override
    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        self._render_display_history()

    def _hide_by_user(self) -> None:
        self._user_hidden = True
        self.hide()

    def _is_power_monitor_export_shutting_down(self) -> bool:
        if self._closing_for_power_monitor_export or self._pending_power_monitor_export_close:
            return True
        top_window = self.window()
        return bool(
            top_window is not None and top_window is not self and getattr(top_window, "_shutdown_requested", False)
        )

    def save_recording(self) -> None:
        if self.power_monitor_export_busy or self._is_power_monitor_export_shutting_down():
            return
        recording = self.current_recording
        if recording is None:
            QMessageBox.warning(self, "No Recording", "There is no completed recording to save.")
            return
        if len(recording.elapsed_s) == 0:
            QMessageBox.warning(
                self,
                "No Samples",
                "This recording contains no captured samples and cannot be exported.",
            )
            return
        if self.app_settings is None:
            QMessageBox.warning(self, "Save Recording", "Power Monitor export preferences are unavailable.")
            return

        directory = self.app_settings.power_monitor_export_directory()
        formats = self.app_settings.power_monitor_export_formats()
        default_name = default_power_monitor_export_name(recording)
        dialog = PowerMonitorExportDialog(directory, default_name, formats, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        if self._is_power_monitor_export_shutting_down() or self.power_monitor_export_busy:
            logger.info(
                "Aborting Power Monitor recording export after dialog because shutdown or another export is active."
            )
            return
        request = dialog.export_request
        if request is None or not (request.csv or request.mat):
            return

        self.app_settings.set_power_monitor_export_directory(request.directory)
        self.app_settings.set_power_monitor_export_formats(csv=request.csv, mat=request.mat)
        self.app_settings.sync()

        targets = derive_power_monitor_export_targets(
            request.directory / request.base_name,
            include_csv=request.csv,
            include_mat=request.mat,
        )
        conflicts = [path for path in targets.values() if path.exists()]
        if conflicts:
            conflict_list = "\n".join(str(path) for path in conflicts)
            answer = QMessageBox.question(
                self,
                "Overwrite Existing Files?",
                f"The following export targets already exist:\n{conflict_list}\n\nOverwrite all listed files?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            if self._is_power_monitor_export_shutting_down() or self.power_monitor_export_busy:
                logger.info(
                    "Aborting Power Monitor recording export after overwrite prompt because shutdown or another export is active."
                )
                return

        try:
            payload = build_power_monitor_export_v1(recording, comment=request.comment)
        except (TypeError, ValueError) as error:
            if not self._is_power_monitor_export_shutting_down():
                QMessageBox.warning(self, "Power Monitor Export Not Supported", str(error))
            return

        worker = PowerMonitorExportWorker(payload, targets, frozenset(conflicts))
        self._export_recording = recording
        self.save_recording_button.setEnabled(False)
        self._set_status("Saving Power Monitor recording…")
        self._power_monitor_export_lifecycle.start(
            worker,
            on_outcome=self._on_power_monitor_export_outcome,
            on_thread_finished=self._on_power_monitor_export_thread_finished,
            on_destroyed=self._on_power_monitor_export_task_destroyed,
        )

    @property
    def _power_monitor_export_task(self) -> TaskRunner | None:
        return self._power_monitor_export_lifecycle.active_task

    @property
    def _owned_power_monitor_export_tasks(self) -> dict[int, TaskRunner]:
        return self._power_monitor_export_lifecycle.owned_tasks

    @property
    def power_monitor_export_busy(self) -> bool:
        return self._power_monitor_export_lifecycle.busy

    def request_power_monitor_export_close(self) -> None:
        """Suppress completion dialogs and new exports while MainWindow defers shutdown."""
        self._closing_for_power_monitor_export = True
        self.save_recording_button.setEnabled(False)

    @Slot(object)
    def _on_power_monitor_export_outcome(self, result: PowerMonitorExportOutcome) -> None:
        self._power_monitor_export_lifecycle.set_outcome(result)
        self._finish_power_monitor_export_if_ready()

    @Slot()
    def _on_power_monitor_export_thread_finished(self) -> None:
        self._power_monitor_export_lifecycle.set_thread_finished()
        self._finish_power_monitor_export_if_ready()

    def _finish_power_monitor_export_if_ready(self) -> None:
        result = self._power_monitor_export_lifecycle.take_ready_result()
        if result is None:
            return
        exported_recording = self._export_recording
        self._export_recording = None
        if result.saved and exported_recording is not None:
            self._mark_recording_saved(exported_recording)
        self._notify_power_monitor_export_idle_if_ready()
        if self._closing_for_power_monitor_export:
            return
        saved_paths = "\n".join(str(path) for path in result.saved)
        if result.errors:
            self._set_status("Power Monitor save encountered errors")
            QMessageBox.warning(
                self,
                "Save Issues",
                "Some files may have saved:\n" + saved_paths + "\n\nErrors occurred:\n" + "\n".join(result.errors),
            )
        elif result.saved:
            self._set_status("Power Monitor recording saved")
            QMessageBox.information(
                self, "Save Successful", "Power Monitor data saved successfully to:\n" + saved_paths
            )

    def _on_power_monitor_export_task_destroyed(self, task_id: int) -> None:
        self._power_monitor_export_lifecycle.release_destroyed(task_id)
        self._notify_power_monitor_export_idle_if_ready()

    def _notify_power_monitor_export_idle_if_ready(self) -> None:
        if not self._power_monitor_export_lifecycle.take_idle_notification():
            return
        self.save_recording_button.setEnabled(
            not self._is_power_monitor_export_shutting_down()
            and self.current_recording is not None
            and bool(len(self.current_recording.elapsed_s))
            and not self.recording_active
        )
        self.export_idle.emit()
        if self._pending_power_monitor_export_close:
            self._pending_power_monitor_export_close = False
            QTimer.singleShot(0, self, self.close)

    @override
    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        self._closing_for_power_monitor_export = True
        self.save_recording_button.setEnabled(False)
        if self.power_monitor_export_busy:
            self._pending_power_monitor_export_close = True
            event.ignore()
            return
        super().closeEvent(event)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.status_label.setVisible(bool(message))


###############################################################################
# MatlabSaveWorker
###############################################################################
class MatlabSaveWorker(QObject):
    """
    Worker QObject to save scan data to a .fig file using MATLAB Engine
    in a separate thread.
    """

    finished_saving = Signal(str, bool, str)  # Emits: filetype, success, message_or_filename
    engine_unhealthy = Signal(str)

    def __init__(
        self,
        shared_engine: object | None = None,
        parent: QObject | None = None,
        *,
        prepared_payload: PreparedMatlabFigPayload | None = None,
    ):
        super().__init__(parent)
        # Both objects are captured on the GUI thread before moveToThread.
        # The worker never dereferences a QWidget or GUI-owned Engine manager.
        self._shared_engine = shared_engine
        self._prepared_payload = prepared_payload
        self._is_running = True

    @Slot(str, str, str, str, str)
    def save_matlab_fig(
        self,
        payload_json_str: str,
        fig_filename: str,
        title_str: str,
        xlabel_str: str,
        ylabel_str: str,
    ):
        if not self._is_running:
            logger.info("MatlabSaveWorker: Save FIG cancelled (worker not running).")
            self.finished_saving.emit("fig", False, "Save cancelled by user.")
            return

        if not MATLAB_ENGINE_AVAILABLE:
            logger.warning("MatlabSaveWorker: MATLAB Engine not available. Cannot save .fig.")
            self.finished_saving.emit("fig", False, "MATLAB Engine not available.")
            return

        wavelengths_list: list[int | float] = []
        traces: list[tuple[str, list[int | float], list[float]]] = []
        try:
            payload = json.loads(payload_json_str)
            if not isinstance(payload, dict):
                raise ValueError("Payload must be an object.")  # noqa: TRY004 — invalid JSON payload keeps ValueError API
            wavelengths = payload.get("wavelengths_nm")
            raw_traces = payload.get("traces")
            if not isinstance(wavelengths, list) or not wavelengths or not _is_numeric_list(wavelengths):
                raise ValueError("wavelengths_nm must be a non-empty numeric list.")
            if not isinstance(raw_traces, list) or not raw_traces:
                raise ValueError("traces must be a non-empty list.")
            detector_ids: set[int] = set()
            for index, raw_trace in enumerate(raw_traces):
                if not isinstance(raw_trace, dict):
                    raise ValueError(f"Trace {index} must be an object.")  # noqa: TRY004 — invalid JSON payload keeps ValueError API
                detector_id = raw_trace.get("detector_id")
                label = raw_trace.get("label")
                values = raw_trace.get("values")
                color = raw_trace.get("color")
                if isinstance(detector_id, bool) or not isinstance(detector_id, int) or detector_id not in range(1, 5):
                    raise ValueError(f"Trace {index} detector_id must identify DE1-DE4.")
                if detector_id in detector_ids:
                    raise ValueError(f"Duplicate detector_id {detector_id}.")
                detector_ids.add(detector_id)
                if not isinstance(label, str) or not label:
                    raise ValueError(f"Trace {index} label must be a non-empty string.")
                if not isinstance(values, list) or not _is_numeric_list(values):
                    raise ValueError(f"Trace {index} values must be a numeric list.")
                if len(values) != len(wavelengths):
                    raise ValueError(f"Trace {index} values length must match wavelengths_nm.")
                if not isinstance(color, str) or len(color) != 7 or not color.startswith("#"):
                    raise ValueError(f"Trace {index} color must be a #RRGGBB value.")
                try:
                    rgb = [int(color[offset : offset + 2], 16) / 255 for offset in (1, 3, 5)]
                except ValueError as error:
                    raise ValueError(f"Trace {index} color must be a #RRGGBB value.") from error
                traces.append((label, values, rgb))
            wavelengths_list = wavelengths
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            error_msg = f"FIG: Error decoding or validating JSON data: {e}"
            logger.error(error_msg)
            self.finished_saving.emit("fig", False, error_msg)
            return

        self._render_matlab_figure(wavelengths_list, traces, fig_filename, title_str, xlabel_str, ylabel_str)

    @Slot(str, str, str, str)
    def save_prepared_matlab_fig(
        self,
        fig_filename: str,
        title_str: str,
        xlabel_str: str,
        ylabel_str: str,
    ) -> None:
        """Render a detached scan snapshot, converting to MATLAB lists on this worker thread."""
        if not self._is_running:
            self.finished_saving.emit("fig", False, "Save cancelled by user.")
            return
        if not MATLAB_ENGINE_AVAILABLE:
            self.finished_saving.emit("fig", False, "MATLAB Engine not available.")
            return
        payload = self._prepared_payload
        if payload is None:
            self.finished_saving.emit("fig", False, "FIG: Prepared scan data missing.")
            return
        wavelengths_list = payload.wavelengths_nm.tolist()
        traces = [(trace.label, trace.values.tolist(), list(trace.rgb)) for trace in payload.traces]
        pout_list = payload.laser_output_power_dbm.tolist() if payload.laser_output_power_dbm is not None else None
        self._render_matlab_figure(
            wavelengths_list,
            traces,
            fig_filename,
            title_str,
            xlabel_str,
            ylabel_str,
            comment=payload.comment,
            simulated=payload.simulated,
            laser_output_power_dbm=pout_list,
        )

    def _render_matlab_figure(
        self,
        wavelengths_list: list[float],
        traces: list[tuple[str, list[float], list[float]]],
        fig_filename: str,
        title_str: str,
        xlabel_str: str,
        ylabel_str: str,
        *,
        comment: str = "",
        simulated: bool = False,
        laser_output_power_dbm: list[float] | None = None,
    ) -> None:
        # The Engine reference was obtained by the GUI before this QThread began.
        # In particular, do not access PlotWidget or Qt manager methods here.
        eng_to_use: Any | None = cast(Any, self._shared_engine)

        try:
            if eng_to_use is None:
                raise RuntimeError("Shared MATLAB Engine is not ready; refusing to start a second Engine.")

            if not self._is_running:
                logger.info("MatlabSaveWorker: Save FIG cancelled before MATLAB operation.")
                self.finished_saving.emit("fig", False, "Save cancelled by user.")
                return

            try:
                eng_to_use.eval("1;", nargout=0)
            except Exception as error:  # noqa: BLE001 - MATLAB Engine reports health failures through varied exceptions.
                self.engine_unhealthy.emit(str(error))
                return

            matlab_package = matlab if matlab is not None else importlib.import_module("matlab")
            wavelengths_mat = matlab_package.double(wavelengths_list)
            effective_title = (
                f"[SIMULATED] {title_str}" if simulated and not title_str.startswith("[SIMULATED]") else title_str
            )

            destination = Path(fig_filename)
            stage_dir = destination.parent if str(destination.parent) else Path.cwd()
            fd, staged_name = tempfile.mkstemp(prefix=".iopanel-fig-", suffix=".fig", dir=stage_dir)
            os.close(fd)
            stage = Path(staged_name)
            h_fig = None
            try:
                try:
                    h_fig = eng_to_use.figure(nargout=1)
                    if not self._is_running:
                        self.finished_saving.emit("fig", False, "Save cancelled by user.")
                        return
                    eng_to_use.hold("on", nargout=0)
                    for label, values, rgb in traces:
                        rgb_mat = matlab_package.double(rgb)
                        eng_to_use.plot(
                            wavelengths_mat,
                            matlab_package.double(values),
                            "Color",
                            rgb_mat,
                            "DisplayName",
                            label,
                            nargout=0,
                        )
                    eng_to_use.hold("off", nargout=0)
                    eng_to_use.xlabel(xlabel_str, nargout=0)
                    eng_to_use.ylabel(ylabel_str, nargout=0)
                    eng_to_use.title(effective_title, nargout=0)
                    if comment.strip():
                        if hasattr(eng_to_use, "subtitle"):
                            eng_to_use.subtitle(comment, "Interpreter", "none", nargout=0)
                        if hasattr(eng_to_use, "set"):
                            eng_to_use.set(h_fig, "UserData", comment, nargout=0)
                    if laser_output_power_dbm is not None and hasattr(eng_to_use, "yyaxis"):
                        pout_rgb = [180 / 255, 85 / 255, 25 / 255]
                        eng_to_use.yyaxis("right", nargout=0)
                        eng_to_use.plot(
                            wavelengths_mat,
                            matlab_package.double(laser_output_power_dbm),
                            "--",
                            "Color",
                            matlab_package.double(pout_rgb),
                            "DisplayName",
                            "Laser output (dBm, provisional)",
                            nargout=0,
                        )
                        eng_to_use.ylabel("Laser output power (dBm, provisional)", nargout=0)
                        eng_to_use.yyaxis("left", nargout=0)
                    eng_to_use.grid("on", nargout=0)
                    eng_to_use.legend(nargout=0)
                    eng_to_use.savefig(h_fig, str(stage), nargout=0)
                finally:
                    if h_fig is not None:
                        try:
                            eng_to_use.close(h_fig, nargout=0)
                            logger.info("MatlabSaveWorker: MATLAB figure closed.")
                        except Exception as e_close:  # noqa: BLE001  # Preserve optional MATLAB and export fallbacks.
                            logger.warning(f"MatlabSaveWorker: Could not close MATLAB figure: {e_close}")

                if not stage.is_file() or stage.stat().st_size == 0:
                    raise OSError(f"MATLAB savefig did not write figure data for '{destination.name}'.")
                with stage.open("r+b") as handle:
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(stage, destination)
            finally:
                stage.unlink(missing_ok=True)

            logger.info(f"MatlabSaveWorker: Saved plot to FIG: {fig_filename}")
            self.finished_saving.emit("fig", True, fig_filename)

        except ImportError:
            error_msg = "FIG: MATLAB Engine for Python not installed or found (runtime check)."
            logger.error(error_msg)
            self.finished_saving.emit("fig", False, error_msg)
        except Exception as e:
            error_msg = f"FIG: MATLAB export failed: {e}"
            logger.exception(error_msg)
            self.finished_saving.emit("fig", False, error_msg)

    @Slot()
    def stop_worker(self):
        logger.debug("MatlabSaveWorker: Stop requested.")
        self._is_running = False


# =============================================================================
# Histogram Widget (using PyQtGraph)
# =============================================================================
class HistogramWidget(QtWidgets.QWidget):
    """
    Displays real-time power monitoring data as a histogram using PyQtGraph.
    Updates are throttled for smooth performance. Expects power data as a dictionary.
    """

    _UPDATE_INTERVAL_MS = 50
    _DEFAULT_Y_RANGE = (-70, 10)
    _LOW_SIGNAL_FLOOR = -100.0
    _HIGH_SIGNAL_CEILING = 10.0
    _VALUE_LABEL_GAP_PX = 0
    _VALUE_LABEL_EDGE_MARGIN_PX = 4

    def __init__(self, control_panel, detector_keys: list[str], parent: QWidget | None = None):
        super().__init__(parent)
        # Let the controls beside the histogram determine the tab minimum.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        if not detector_keys:
            logger.warning("HistogramWidget initialized with no detector keys.")
        logger.info(f"Initializing HistogramWidget for detectors: {detector_keys}")

        # Store control_panel if needed for future interactions, though not used in current example
        # self.control_panel = control_panel

        self.detector_keys = detector_keys
        self.num_bars = len(self.detector_keys)

        # Data storage (NaN denotes an inactive/reset detector rather than 0.00 dBm)
        self.current_values = np.full(self.num_bars, np.nan, dtype=float)
        self.max_values = np.full(self.num_bars, -np.inf, dtype=float)  # Initialize max to -infinity

        # Plot configuration (colors, fonts, etc.)
        self.bar_width = 0.6
        self.font_size = 12  # Base font size for labels
        self.value_text_font_size = 15  # Specific size for value annotations on bars

        self.max_pen = pg.mkPen("#e41a1c", width=1.5, style=QtCore.Qt.PenStyle.DashLine)
        self.detector_ids = tuple(_power_monitor_detector_for_label(key, i) for i, key in enumerate(self.detector_keys))
        self.bar_brushes = [
            pg.mkBrush(_POWER_MONITOR_DETECTOR_FILL_COLOR_BY_ID[detector]) for detector in self.detector_ids
        ]
        self.bar_pens = [
            pg.mkPen(_POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID[detector]) for detector in self.detector_ids
        ]
        self.current_text_color = pg.mkColor("#555555")  # Dark grey for current values
        self.text_font = make_font("mono", self.value_text_font_size)  # Numeric Power Monitor readouts.

        # UI Elements
        self._main_layout = QtWidgets.QVBoxLayout(self)
        self._main_layout.setContentsMargins(0, 0, 0, 0)
        self._main_layout.setSpacing(0)
        self.plot_container = QWidget(self)
        plot_layout = QtWidgets.QGridLayout(self.plot_container)
        plot_layout.setContentsMargins(0, 0, 0, 0)
        plot_layout.setRowStretch(0, 1)
        plot_layout.setColumnStretch(0, 1)
        self.plot_widget = pg.PlotWidget(background="w", parent=self.plot_container)
        self.plot_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        plot_layout.addWidget(self.plot_widget, 0, 0)
        self.overlay_controls = QWidget(self.plot_container)
        self.overlay_controls.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        controls_layout = QHBoxLayout(self.overlay_controls)
        controls_layout.setContentsMargins(4, 4, 4, 4)
        self.reset_btn = QToolButton()
        self.reset_btn.setIcon(QIcon(":/icons/eraser.svg"))
        self.reset_btn.setToolTip("Reset current and maximum values")
        self.reset_btn.setAccessibleName("Reset Power Monitor values")
        self.reset_btn.setObjectName("powerMonitorResetButton")
        self.reset_btn.setAutoRaise(True)
        self.reset_btn.setFixedSize(28, 28)
        controls_layout.addWidget(self.reset_btn)
        plot_layout.addWidget(
            self.overlay_controls,
            0,
            0,
            1,
            1,
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight,
        )
        self.overlay_controls.raise_()
        self._main_layout.addWidget(self.plot_container, stretch=1)

        # Plot items
        self.bars: pg.BarGraphItem | None = None
        self.max_lines: list[pg.PlotCurveItem] = []
        # Initialize text item lists (filled in _create_plot_items)
        self.max_texts: list[pg.TextItem | None] = []
        self.current_texts: list[pg.TextItem | None] = []

        self._configure_plot()  # Sets up axes, title, grid
        self._create_plot_items()  # Creates bars, lines, and text items

        view_box = self.plot_widget.getViewBox()
        view_box.sigResized.connect(self._handle_view_box_resized)
        view_box.sigYRangeChanged.connect(self._reposition_value_texts)

        self.reset_btn.clicked.connect(self.reset_maxima)

        # Throttling for updates
        self._pending_power_data: dict | None = None
        self._update_timer = QTimer(self)
        self._update_timer.setInterval(self._UPDATE_INTERVAL_MS)
        self._update_timer.timeout.connect(self._process_pending_update)
        self._is_visible = False  # To control timer activity

        # Pre-calculate bar x-positions for max lines
        self._bar_positions = [(i - self.bar_width / 2, i + self.bar_width / 2) for i in range(self.num_bars)]

        self.plot_widget.setYRange(*self._DEFAULT_Y_RANGE)

        logger.info("HistogramWidget initialized successfully.")

    def _configure_plot(self):
        ticks = [[(i, key) for i, key in enumerate(self.detector_keys)]]
        _configure_power_monitor_axes(
            self.plot_widget,
            bottom_label="Detector",
            bottom_ticks=ticks,
            show_x_grid=False,
        )

        self.plot_widget.setTitle("Real-time Power Monitoring", **pyqtgraph_title_style())
        self.plot_widget.setYRange(-70, 10)  # Initial Y range
        self.plot_widget.getViewBox().setXRange(-0.5, self.num_bars - 0.5, padding=0)

    def _create_plot_items(self):
        # Create BarGraphItem with empty geometry initially so no fake 0.00 dBm bars appear,
        # while retaining the per-detector brush/pen palette metadata.
        bar_kwargs: dict[str, Any] = {
            "x": np.array([], dtype=float),
            "height": np.array([], dtype=float),
            "width": self.bar_width,
        }
        if self.num_bars > 0:
            bar_kwargs["brushes"] = self.bar_brushes
            bar_kwargs["pens"] = self.bar_pens
        self.bars = pg.BarGraphItem(**bar_kwargs)
        self.plot_widget.addItem(self.bars)

        # Create PlotCurveItems for max lines and TextItems for annotations
        self.max_lines = []
        self.max_texts = []
        self.current_texts = []

        for i in range(self.num_bars):
            # Max lines
            line = pg.PlotCurveItem(pen=self.max_pen)
            self.plot_widget.addItem(line)
            self.max_lines.append(line)

            # Max texts (initially invisible)
            max_text = _SafeTextItem(text="", color=_POWER_MONITOR_MAX_TEXT_COLOR)
            max_text.setFont(self.text_font)
            max_text.setVisible(False)
            self.plot_widget.addItem(max_text)
            self.max_texts.append(max_text)

            # Current texts (initially invisible)
            curr_text = _SafeTextItem(text="", color=self.current_text_color)
            curr_text.setFont(self.text_font)
            curr_text.setVisible(False)
            self.plot_widget.addItem(curr_text)
            self.current_texts.append(curr_text)

    @override
    def showEvent(self, event: QtGui.QShowEvent):
        super().showEvent(event)
        self._is_visible = True
        if not self._update_timer.isActive():
            logger.debug("HistogramWidget visible, starting update timer.")
            self._update_timer.start()

    @override
    def hideEvent(self, event: QtGui.QHideEvent):
        super().hideEvent(event)
        self._is_visible = False
        if self._update_timer.isActive():
            logger.debug("HistogramWidget hidden, stopping update timer.")
            self._update_timer.stop()

    @Slot()
    def reset_maxima(self):
        t_start = time.perf_counter()
        logger.info("Resetting histogram: current values to NaN, max_values to -infinity.")

        self.current_values.fill(np.nan)
        self.max_values.fill(-np.inf)

        self._update_visual_elements()
        t_end = time.perf_counter()
        logger.debug(f"Reset Axes execution took: {(t_end - t_start) * 1000:.3f} ms")

    @Slot(dict)
    def schedule_update(self, power_data: dict):
        if self._is_visible:
            self._pending_power_data = power_data

    @Slot()
    def _process_pending_update(self):
        if self._pending_power_data is None:
            return

        data_to_process = self._pending_power_data
        self._pending_power_data = None

        if not isinstance(data_to_process, dict):
            logger.warning(f"HistogramWidget: Invalid power data type: {type(data_to_process)}")
            return

        try:
            detector_values_from_signal = data_to_process.get("detectors", {})
            if not isinstance(detector_values_from_signal, dict):
                logger.warning(f"HistogramWidget: Invalid detectors payload type: {type(detector_values_from_signal)}")
                return

            parsed_values: list[float] = []
            for key in self.detector_keys:
                raw_value = detector_values_from_signal.get(key, np.nan)
                if raw_value is None or isinstance(raw_value, (bool, np.bool_)):
                    parsed_values.append(np.nan)
                    continue
                try:
                    numeric_value = float(raw_value)
                except (TypeError, ValueError):
                    parsed_values.append(np.nan)
                    continue
                parsed_values.append(numeric_value if math.isfinite(numeric_value) else np.nan)

            new_values_processed = np.asarray(parsed_values, dtype=float)
            self._update_values(new_values_processed)
            self._update_visual_elements()

        except Exception:
            logger.exception("HistogramWidget: Error processing histogram update")

    def _update_values(self, new_values_from_processing: np.ndarray):
        self.current_values = np.array(new_values_from_processing, dtype=float, copy=True)
        valid_to_update_max_mask = np.isfinite(self.current_values)
        if np.any(valid_to_update_max_mask):
            self.max_values[valid_to_update_max_mask] = np.maximum(
                self.max_values[valid_to_update_max_mask],
                self.current_values[valid_to_update_max_mask],
            )

    def _update_visual_elements(self):
        if not self.bars:
            logger.warning("HistogramWidget: Bars not initialized in _update_visual_elements.")
            return
        active_indices = np.flatnonzero(np.isfinite(self.current_values))
        if active_indices.size > 0:
            self.bars.setOpts(
                x=active_indices.astype(float),
                height=self.current_values[active_indices],
                brushes=[self.bar_brushes[int(index)] for index in active_indices],
                pens=[self.bar_pens[int(index)] for index in active_indices],
            )
        else:
            # Omit brushes/pens on empty data to avoid PyQtGraph BarGraphItem._updateColors UnboundLocalError.
            self.bars.setOpts(
                x=np.array([], dtype=float),
                height=np.array([], dtype=float),
            )
        for i in range(self.num_bars):
            current_val = self.current_values[i]
            max_val = self.max_values[i]
            x_center = i
            x_start_line, x_end_line = self._bar_positions[i]
            self._update_max_line(i, x_start_line, x_end_line, max_val)
            self._update_max_text(i, x_center, max_val)  # Max text should be OVER
            self._update_current_text(i, x_center, current_val)  # Current text should be UNDER
        self._update_y_axis_scale()

    def _update_max_line(self, i: int, x_start: float, x_end: float, max_val: float):
        if i < len(self.max_lines) and self.max_lines[i] is not None:
            if np.isfinite(max_val):
                self.max_lines[i].setData(x=[x_start, x_end], y=[max_val, max_val])
            else:
                self.max_lines[i].clear()
        else:
            logger.warning(f"Max line for index {i} not properly initialized.")

    def _update_max_text(self, i: int, x_center: float, max_val: float):
        # Max text: To appear ABOVE the line
        if i >= len(self.max_texts):
            return
        text_item = self.max_texts[i]
        if text_item is None:
            return
        show_text = np.isfinite(max_val) and max_val > -90
        if show_text:
            text_item.setText(f"{max_val:.2f}")
            text_item.setAnchor((0.5, 1.0))  # Anchor bottom-center
            text_y_position = max_val + self._value_label_gap_y()
            text_item.setPos(x_center, text_y_position)
            text_item.setVisible(True)
        else:
            text_item.setText("")
            text_item.setVisible(False)

    def _update_current_text(self, i: int, x_center: float, current_val: float):
        # Current text: To appear BELOW the line
        if i >= len(self.current_texts):
            return
        text_item = self.current_texts[i]
        if text_item is None:
            return
        show_text = np.isfinite(current_val) and current_val > -90
        if show_text:
            text_item.setText(f"{current_val:.2f}")
            text_item.setAnchor((0.5, 0.0))  # Anchor top-center
            text_y_position = current_val - self._value_label_gap_y()
            text_item.setPos(x_center, text_y_position)
            text_item.setVisible(True)
        else:
            text_item.setText("")
            text_item.setVisible(False)

    def _value_label_gap_y(self) -> float:
        if self._VALUE_LABEL_GAP_PX == 0:
            return 0.0
        view_box = self.plot_widget.getViewBox()
        if view_box.childTransform().determinant() == 0.0:
            return 0.0
        _pixel_width, pixel_height = view_box.viewPixelSize()
        if not np.isfinite(pixel_height) or pixel_height == 0:
            return 0.0
        return self._VALUE_LABEL_GAP_PX * abs(pixel_height)

    def _reposition_value_texts(self, *_args) -> None:
        gap_y = self._value_label_gap_y()
        for i, (max_text, current_text) in enumerate(zip(self.max_texts, self.current_texts, strict=True)):
            if max_text is not None and max_text.isVisible() and np.isfinite(self.max_values[i]):
                max_text.setPos(i, self.max_values[i] + gap_y)
            if current_text is not None and current_text.isVisible() and np.isfinite(self.current_values[i]):
                current_text.setPos(i, self.current_values[i] - gap_y)

    def _handle_view_box_resized(self, *_args) -> None:
        self._update_y_axis_scale()
        self._reposition_value_texts()

    def _update_y_axis_scale(self):
        try:
            viewable_current = self.current_values[np.isfinite(self.current_values)]
            viewable_max = self.max_values[np.isfinite(self.max_values)]

            if viewable_current.size == 0 and viewable_max.size == 0:
                self.plot_widget.getViewBox().setYRange(-70, 10, padding=0)
                return

            combined_finite_vals = np.array([])
            if viewable_current.size > 0:
                combined_finite_vals = np.concatenate((combined_finite_vals, viewable_current))
            if viewable_max.size > 0:
                combined_finite_vals = np.concatenate((combined_finite_vals, viewable_max))

            if combined_finite_vals.size == 0:
                self.plot_widget.getViewBox().setYRange(-70, 10, padding=0)
                return

            y_min_data = np.min(combined_finite_vals)
            y_max_data = np.max(combined_finite_vals)

            data_range = y_max_data - y_min_data
            padding = max(2.0, data_range * 0.2) if data_range > 1e-6 else 2.0
            y_min_view = y_min_data - padding
            y_max_view = y_max_data + padding
            y_min_view = max(y_min_view, self._LOW_SIGNAL_FLOOR)
            y_max_view = min(y_max_view, self._HIGH_SIGNAL_CEILING)

            if y_max_view - y_min_view < 10.0:
                mid_point = (y_max_view + y_min_view) / 2.0
                y_min_view = mid_point - 5.0
                y_max_view = mid_point + 5.0
                y_min_view = max(y_min_view, self._LOW_SIGNAL_FLOOR)
                y_max_view = min(y_max_view, self._HIGH_SIGNAL_CEILING)

            # Reserve the annotation's rendered height at both plot edges. The
            # initial range is data-driven and constrained above; expanding it
            # here preserves that scaling while making the pixel clearance stable
            # as the ViewBox becomes shorter during recording.
            view_height_px = self.plot_widget.getViewBox().sceneBoundingRect().height()
            rendered_label_height = max(
                (item.boundingRect().height() for item in (*self.max_texts, *self.current_texts) if item is not None),
                default=0.0,
            )
            label_height_px = max(QtGui.QFontMetricsF(self.text_font).height(), rendered_label_height)
            label_reserve_px = label_height_px + self._VALUE_LABEL_EDGE_MARGIN_PX
            if np.isfinite(view_height_px) and view_height_px > 2 * label_reserve_px:
                base_span = y_max_view - y_min_view
                final_span = base_span / (1.0 - 2.0 * label_reserve_px / view_height_px)
                extra_span = final_span - base_span
                y_min_view -= extra_span / 2.0
                y_max_view += extra_span / 2.0

            self.plot_widget.getViewBox().setYRange(y_min_view, y_max_view, padding=0)

        except Exception:
            logger.exception("Error updating y-axis scale")


# =============================================================================
# Plot Widget (using PyQtGraph - MATLAB fig saving restored)
# =============================================================================
class PlotWidget(QWidget):
    """
    Displays scan results using PyQtGraph. Saves data as CSV, MAT, PNG, SVG, and FIG (if MATLAB Engine is available).
    """

    _THREAD_WAIT_TIMEOUT_MS = 2000
    _MATLAB_STATUS_TIMEOUT_MS = 2000
    _STATUS_CLEAR_TIMEOUT_MS = 3000
    _DETECTOR_COLORS = _DETECTOR_COLOR_BY_ID

    _matlab_save_thread_finished = Signal(object, object)
    open_scan_requested = Signal()
    add_scan_requested = Signal()
    scan_export_idle = Signal()
    shutdown_complete = Signal()
    shutdown_failed = Signal(str)

    def __init__(
        self,
        shared_settings,
        parent: QWidget | None = None,
        settings: AppSettings | None = None,
        matlab_engine_manager: MatlabEngineManager | None = None,
    ):
        super().__init__(parent)
        # The scan controls, not the plot size hint, limit vertical shrinking.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        if not isinstance(shared_settings, ScanSettings):
            logger.warning("PlotWidget needs a valid ScanSettings object for metadata.")
            self.shared_settings = ScanSettings()  # Dummy settings
        else:
            self.shared_settings = shared_settings

        # Data Storage
        self.current_wavelengths: np.ndarray | None = None
        self.current_powers: np.ndarray | None = None
        self.current_output_power: float | None = None
        self.current_measurement: ScanMeasurement | ImportedScan | None = None
        self.current_imported_scan: ImportedScan | None = None
        self.reference_measurement: ScanMeasurement | ImportedScan | None = None
        self._current_wavelength_lookup = _build_wavelength_lookup(None)
        self._reference_wavelength_lookup = _build_wavelength_lookup(None)
        self.detector_plot_items: dict[Detector, pg.PlotDataItem] = {}
        self.reference_detector_plot_items: dict[Detector, pg.PlotDataItem] = {}
        self.scan_overlays: list[ScanOverlay] = []
        self.focused_overlay_id: str | None = None
        self._latest_mouse_position: QtCore.QPointF | None = None
        self._last_crosshair_text: str | None = None
        self._user_adjusted_view = False
        self.detector_legend: pg.LegendItem | None = None
        self._saved_measurement_ref: ReferenceType[ScanMeasurement] | None = None
        self._export_measurement: ScanMeasurement | None = None
        self.saved_files_list: list[Path] = []
        self.error_list: list[str] = []
        self.pending_saves = 0
        self._scan_export_lifecycle = ExportTaskLifecycle[ScanExportOutcome](self)
        self._pending_export_widget_close = False
        self._closing_for_export = False

        # --- Worker Thread Setup for MATLAB Saving ---
        # We'll create the thread and worker on-demand when saving to .fig
        self.matlab_save_thread: QThread | None = None
        self.matlab_save_worker: MatlabSaveWorker | None = None
        self._fig_engine_lease: QThread | None = None
        self._matlab_save_thread_contexts: dict[int, tuple[QThread, MatlabSaveWorker]] = {}
        # --- End Worker Thread Setup ---

        # Standalone instances own MATLAB as before; MainWindow injects a
        # persistent manager that survives an unvisited Wavelength Scan tab.
        self.matlab_engine_manager = (
            matlab_engine_manager
            if matlab_engine_manager is not None
            else MatlabEngineManager(
                available=MATLAB_ENGINE_AVAILABLE,
                start_engine=_start_matlab_for_plot if MATLAB_ENGINE_AVAILABLE else None,
                parent=self,
            )
        )
        self.matlab_engine_manager.ready.connect(self._on_matlab_engine_ready)
        self.matlab_engine_manager.startup_failed.connect(self._on_matlab_engine_startup_failed)
        self.matlab_engine_manager.state_changed.connect(self._on_matlab_engine_state_changed)
        self.matlab_engine_manager.shutdown_complete.connect(self._finish_cleanup_if_ready)
        self.matlab_engine_manager.shutdown_failed.connect(self.shutdown_failed)
        self._pending_matlab_fig: tuple[PreparedMatlabFigPayload | str, str, str, str, str] | None = None
        self._matlab_fig_retry_count = 0
        self._cleaned_up = False
        self._matlab_shutdown_requested = False
        self._cleanup_complete = False
        self._pending_cleanup_widget_close = False
        self._matlab_save_thread_finished.connect(
            self._handle_matlab_save_thread_finished, Qt.ConnectionType.QueuedConnection
        )

        # --- NEW: Remember last save directory ---
        # Start with the current working directory
        self.settings = settings
        self.last_scan_save_dir = settings.scan_export_directory() if settings is not None else Path.cwd()
        self.last_plot_image_dir = settings.plot_image_directory() if settings is not None else Path.cwd()

        # --- UI Setup ---
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        self.plot_container = QWidget(self)
        plot_layout = QtWidgets.QGridLayout(self.plot_container)
        plot_layout.setContentsMargins(0, 0, 0, 0)
        plot_layout.setRowStretch(0, 1)
        plot_layout.setColumnStretch(0, 1)
        self.plot_widget = pg.PlotWidget(background="w", parent=self.plot_container)
        self.plot_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        plot_layout.addWidget(self.plot_widget, 0, 0)
        layout.addWidget(self.plot_container, stretch=1)

        # Keep the right axis inert until the user requests the trace.
        # Baseline MainWindow creation therefore adds no secondary ViewBox.
        plot_item = self.plot_widget.getPlotItem()
        if plot_item is None:
            raise RuntimeError("Scan plot is unavailable during output-power axis initialization")
        self._scan_plot_item = plot_item
        self.output_power_viewbox: pg.ViewBox | None = None
        self.output_power_curve: pg.PlotDataItem | None = None
        self.output_power_axis = plot_item.getAxis("right")
        self.output_power_axis.setLabel(
            "Laser output power",
            units="dBm",
            color=_OUTPUT_POWER_TRACE_COLOR,
            siPrefixEnableRanges=(),
        )
        self.output_power_axis.enableAutoSIPrefix(False)
        self.output_power_axis.setTextPen(pg.mkPen(_OUTPUT_POWER_TRACE_COLOR))
        plot_item.hideAxis("right")

        # --- NEW: Reference Plot Item (The "Frozen" Trace) ---
        # We add this BEFORE the live item so it renders behind it implicitly,
        # but we will also set ZValue to be sure.
        self.reference_plot_item = self.plot_widget.plot(
            pen=pg.mkPen(color="#A0A0A0", width=1.5),
            name="Reference",
            autoDownsampleFactor=_SCAN_AUTO_DOWNSAMPLE_FACTOR,
            connect="finite",
            skipFiniteCheck=False,
        )
        self.reference_plot_item.setZValue(0)  # Send to back
        # -----------------------------------------------------

        # PlotDataItem for the main scan data
        self.plot_data_item = self.plot_widget.plot(
            pen=pg.mkPen(color="#1f78b4", width=2.0),
            autoDownsampleFactor=_SCAN_AUTO_DOWNSAMPLE_FACTOR,
            connect="finite",
            skipFiniteCheck=False,
            # symbol="o",
            # symbolPen=None,  # No outline for symbol
            # symbolBrush=pg.mkBrush("#1f78b4"),
            # symbolSize=4,  # Adjust size as needed
        )
        self.plot_data_item.setZValue(10)  # Ensure live data is always on top

        self.clear_btn = QToolButton()
        self.clear_btn.setIcon(QIcon(":/icons/eraser.svg"))
        self.clear_btn.setToolTip("Clear all live and frozen traces")
        self.clear_btn.setAccessibleName("Clear wavelength scan plot")
        self.clear_btn.setObjectName("scanPlotClearButton")
        self.clear_btn.setAutoRaise(True)
        self.clear_btn.setFixedSize(28, 28)
        self.clear_btn.clicked.connect(self._on_clear_plot_clicked)

        self.freeze_btn = QToolButton()
        self.freeze_btn.setIcon(QIcon(":/icons/snowflake.svg"))
        self.freeze_btn.setToolTip("Snapshot the current trace to the background for comparison")
        self.freeze_btn.setAccessibleName("Freeze wavelength scan trace")
        self.freeze_btn.setObjectName("scanPlotFreezeButton")
        self.freeze_btn.setAutoRaise(True)
        self.freeze_btn.setFixedSize(28, 28)
        self.freeze_btn.clicked.connect(self.freeze_current_trace)
        self.freeze_btn.setEnabled(False)

        self.output_power_btn = QToolButton()
        self.output_power_btn.setIcon(QIcon(":/icons/laser.svg"))
        self.output_power_btn.setToolTip("Show CT400 laser output power (dBm) on the right axis")
        self.output_power_btn.setAccessibleName("Show CT400 laser output power trace")
        self.output_power_btn.setObjectName("scanPlotOutputPowerButton")
        self.output_power_btn.setAutoRaise(True)
        self.output_power_btn.setFixedSize(28, 28)
        self.output_power_btn.setCheckable(True)
        self.output_power_btn.setEnabled(False)
        self.output_power_btn.toggled.connect(self._refresh_output_power_display)

        self.load_btn = QToolButton()
        self.load_btn.setIcon(QIcon(":/icons/folder-open.svg"))
        self.load_btn.setToolTip("Open saved scan (CSV/MAT)")
        self.load_btn.setAccessibleName("Open wavelength scan data")
        self.load_btn.setObjectName("scanPlotLoadButton")
        self.load_btn.setAutoRaise(True)
        self.load_btn.setFixedSize(28, 28)
        self.load_btn.clicked.connect(lambda: self.open_scan_requested.emit())
        self.load_menu = QtWidgets.QMenu(self.load_btn)
        self.load_menu.addAction("Open / Replace Scan...", self.open_scan_requested.emit)
        self.load_menu.addAction("Add Scan to Plot...", self.add_scan_requested.emit)
        self.load_menu.addAction("Manage Overlays...", self.manage_overlays)
        self.load_btn.setMenu(self.load_menu)
        self.load_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)

        # Configure axes, title, grid
        tick_font = make_font("sans", 11)
        label_style = {"color": "black", "font-size": "12pt"}

        self.plot_widget.setLabel("left", _GENERIC_SCAN_Y_LABEL, siPrefixEnableRanges=(), **label_style)
        self.plot_widget.getAxis("left").setTickFont(tick_font)
        self.plot_widget.getAxis("left").enableAutoSIPrefix(False)
        self.output_power_axis.setTickFont(tick_font)
        self.plot_widget.setLabel("bottom", "Wavelength (nm)", siPrefixEnableRanges=(), **label_style)
        self.plot_widget.getAxis("bottom").setTickFont(tick_font)
        self.plot_widget.getAxis("bottom").enableAutoSIPrefix(False)
        self.set_plot_title("Wavelength Scan")
        self.plot_widget.showGrid(x=True, y=True, alpha=0.3)
        # PyQtGraph auto-ranges by default, which is often sufficient.

        # --- NEW: Crosshair Setup ---
        self.v_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#aaa", style=Qt.PenStyle.DashLine))
        self.h_line = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen("#aaa", style=Qt.PenStyle.DashLine))
        self.v_line.setVisible(False)
        self.h_line.setVisible(False)
        plot_item = self.plot_widget.plotItem
        if plot_item is None:
            raise RuntimeError("Scan plot is unavailable during crosshair initialization")
        plot_item.addItem(self.v_line, ignoreBounds=True)
        plot_item.addItem(self.h_line, ignoreBounds=True)

        # Label to display coordinates
        self.cursor_label = _SafeTextItem(anchor=(0, 1), color="k")  # 'k' is black, use 'w' for dark mode
        self.cursor_label.setVisible(False)
        self.plot_widget.addItem(self.cursor_label)

        # Connect mouse move event
        self._crosshair_refresh_timer = QTimer(self)
        self._crosshair_refresh_timer.setSingleShot(True)
        self._crosshair_refresh_timer.setInterval(40)
        self._crosshair_refresh_timer.timeout.connect(self._process_latest_mouse_position)
        cast(GraphicsScene, self.plot_widget.scene()).sigMouseMoved.connect(self._queue_mouse_moved)
        self.plot_widget.getViewBox().sigRangeChangedManually.connect(self._on_manual_view_range_changed)
        # ----------------------------

        self.save_btn = QToolButton()
        self.save_btn.setIcon(QtGui.QIcon(":/icons/save.svg"))
        self.save_btn.setToolTip("Save scan data")
        self.save_btn.setAccessibleName("Save wavelength scan data")
        self.save_btn.setObjectName("scanPlotSaveButton")
        self.save_btn.setAutoRaise(True)
        self.save_btn.setFixedSize(28, 28)
        self.save_btn.setEnabled(False)
        self.save_btn.clicked.connect(self.save_scan_data)

        self.matlab_status_label = QLabel("", self.plot_container)
        self.matlab_status_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.matlab_status_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.matlab_status_label.setObjectName("scanPlotStatusLabel")
        self.matlab_status_label.setVisible(False)
        self._status_clear_timer = QTimer(self)
        self._status_clear_timer.setSingleShot(True)
        self._status_clear_timer.setInterval(self._STATUS_CLEAR_TIMEOUT_MS)
        self._status_clear_timer.timeout.connect(self._clear_matlab_status)

        self.screenshot_btn = QToolButton()
        self.screenshot_btn.setIcon(QIcon(":/icons/camera.svg"))
        self.screenshot_btn.setToolTip("Export plot image")
        self.screenshot_btn.setAccessibleName("Export wavelength scan plot image")
        self.screenshot_btn.setObjectName("scanPlotExportImageButton")
        self.screenshot_btn.setAutoRaise(True)
        self.screenshot_btn.setFixedSize(28, 28)
        self.screenshot_btn.clicked.connect(self.export_plot_image)

        self.overlay_controls = QWidget(self.plot_container)
        self.overlay_controls.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        controls_layout = QHBoxLayout(self.overlay_controls)
        controls_layout.setContentsMargins(4, 4, 4, 4)
        controls_layout.setSpacing(2)
        controls_layout.addWidget(self.clear_btn)
        controls_layout.addWidget(self.freeze_btn)
        controls_layout.addWidget(self.output_power_btn)
        controls_layout.addWidget(self.load_btn)
        controls_layout.addWidget(self.save_btn)
        controls_layout.addWidget(self.screenshot_btn)
        plot_layout.addWidget(
            self.overlay_controls,
            0,
            0,
            1,
            1,
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight,
        )
        plot_layout.addWidget(
            self.matlab_status_label,
            0,
            0,
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft,
        )
        self.overlay_controls.raise_()
        self.matlab_status_label.raise_()

        logger.info("PlotWidget (PyQtGraph) initialized")

    def _ensure_output_power_viewbox(self) -> tuple[pg.ViewBox, pg.PlotDataItem]:
        """Allocate the second graphics view only when the operator enables it."""
        view = self.output_power_viewbox
        curve = self.output_power_curve
        if view is None:
            view = pg.ViewBox(enableMenu=False)
            self.plot_widget.scene().addItem(view)
            view.setXLink(self.plot_widget.getViewBox())
            view.setMouseEnabled(x=False, y=False)
            view.enableAutoRange(x=False, y=False)
            curve = pg.PlotDataItem(
                pen=pg.mkPen(_OUTPUT_POWER_TRACE_COLOR, width=1.75),
                autoDownsampleFactor=_SCAN_AUTO_DOWNSAMPLE_FACTOR,
                connect="finite",
                skipFiniteCheck=False,
            )
            view.addItem(curve)
            self.output_power_axis.linkToView(view)
            self.output_power_viewbox = view
            self.output_power_curve = curve
            self.plot_widget.getViewBox().sigResized.connect(self._sync_output_power_viewbox_geometry)
            view.hide()
            self._sync_output_power_viewbox_geometry()
            self._configure_detector_display_item(curve)
        assert curve is not None
        return view, curve

    def _sync_output_power_viewbox_geometry(self) -> None:
        """Align the optional secondary view with the detector plot."""
        view = self.output_power_viewbox
        if view is None:
            return
        main_view = self.plot_widget.getViewBox()
        view.setGeometry(main_view.sceneBoundingRect())
        view.linkedViewChanged(main_view, view.XAxis)

    def _refresh_output_power_display(
        self,
        _checked: bool = False,
        *,
        finite_wavelength_mask: np.ndarray | None = None,
        all_wavelengths_finite: bool | None = None,
        interpolated_x: np.ndarray | None = None,
    ) -> None:
        """Toggle only the current scan's laser reference, never its detector data."""
        measurement = self.current_measurement
        values = measurement.laser_output_power_dbm if measurement is not None else None
        wavelengths = measurement.wavelengths_nm if measurement is not None else None
        wl_finite: np.ndarray | None = None
        finite: np.ndarray | None = None
        if values is not None and wavelengths is not None:
            wl_finite = np.isfinite(wavelengths) if finite_wavelength_mask is None else finite_wavelength_mask
            all_wl_finite = bool(np.all(wl_finite)) if all_wavelengths_finite is None else all_wavelengths_finite
            values_finite = np.isfinite(values)
            finite = values_finite if all_wl_finite else (wl_finite & values_finite)
        else:
            all_wl_finite = True
        available = finite is not None and bool(np.any(finite))
        self.output_power_btn.setEnabled(available)
        if not available:
            with QtCore.QSignalBlocker(self.output_power_btn):
                self.output_power_btn.setChecked(False)

        show = available and self.output_power_btn.isChecked()
        if show and values is not None and wavelengths is not None and finite is not None and wl_finite is not None:
            view, curve = self._ensure_output_power_viewbox()
            self._configure_detector_display_item(curve)
            if all_wl_finite:
                plot_x, plot_y = wavelengths, values
            else:
                plot_x = _interpolate_nonfinite_x(wavelengths, wl_finite) if interpolated_x is None else interpolated_x
                plot_y = np.where(wl_finite, values, np.nan) if plot_x.size > 0 else np.empty(0, dtype=float)
            curve.setData(plot_x, plot_y, connect="finite", skipFiniteCheck=False)
            visible_values = values[finite]
            view.setYRange(float(np.min(visible_values)), float(np.max(visible_values)), padding=0.05)
            curve.show()
            self._scan_plot_item.showAxis("right")
            view.show()
            self._sync_output_power_viewbox_geometry()
        else:
            if self.output_power_curve is not None:
                self.output_power_curve.setData([], [])
                self.output_power_curve.hide()
            if self.output_power_viewbox is not None:
                self.output_power_viewbox.hide()
            self._scan_plot_item.hideAxis("right")
        self._last_crosshair_text = None

    def set_plot_title(self, text: str, *, color: str = "black") -> None:
        """Set a scan title using the shared 12 pt bold Geist policy."""
        self.plot_widget.setTitle(text, **pyqtgraph_title_style(color))

    def _set_matlab_status(self, message: str, *, persistent: bool = False) -> None:
        if persistent:
            self._status_clear_timer.stop()
        self.matlab_status_label.setText(message)
        self.matlab_status_label.setVisible(bool(message))

    @Slot()
    def export_plot_image(self):
        if self._is_export_shutting_down():
            return
        # 1. Define filename
        # Use last_save_dir logic
        is_simulated = (self.current_measurement is not None and bool(self.current_measurement.simulated)) or (
            self.current_imported_scan is not None and bool(self.current_imported_scan.simulated)
        )
        default_stem = "[SIMULATED]_plot_capture.png" if is_simulated else "plot_capture.png"
        default_name = self.last_plot_image_dir / default_stem

        file_path, _ = QFileDialog.getSaveFileName(
            self, "Save Plot Image", str(default_name), "PNG Image (*.png);;JPG Image (*.jpg)"
        )
        if not shiboken6.isValid(self) or self._is_export_shutting_down():
            return

        if file_path:
            if not shiboken6.isValid(self.plot_widget):
                return
            dest = Path(file_path)
            suffix = dest.suffix or ".png"
            stage: Path | None = None
            original_title: str | None = None
            try:
                # 2. Export atomically through a sibling temp file, tagging simulated plots.
                from pyqtgraph.exporters import ImageExporter

                plot_item = self.plot_widget.getPlotItem()
                current_title = plot_item.titleLabel.text if plot_item is not None else ""
                if is_simulated and "SIMULATED" not in current_title.upper():
                    original_title = current_title
                    tagged_title = f"[SIMULATED] {current_title}" if current_title else "[SIMULATED]"
                    self.set_plot_title(tagged_title)

                fd, staged_name = tempfile.mkstemp(prefix=".iopanel-plot-", suffix=suffix, dir=dest.parent)
                os.close(fd)
                stage = Path(staged_name)
                exporter = ImageExporter(self.plot_widget.plotItem)
                exporter.export(str(stage))
                if not stage.is_file() or stage.stat().st_size == 0:
                    raise OSError(f"ImageExporter did not write image data for '{dest.name}'.")
                with stage.open("r+b") as handle:
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(stage, dest)
                self.last_plot_image_dir = dest.parent
                if self.settings is not None:
                    self.settings.set_plot_image_directory(self.last_plot_image_dir)
                logger.info(f"Plot image saved to: {file_path}")
            except Exception as e:  # noqa: BLE001  # Preserve optional MATLAB and export fallbacks.
                logger.error(f"Failed to export image: {e}")
                if shiboken6.isValid(self) and not self._is_export_shutting_down():
                    QMessageBox.warning(self, "Export Error", f"Could not save image:\n{e}")
            finally:
                if original_title is not None and shiboken6.isValid(self) and shiboken6.isValid(self.plot_widget):
                    self.set_plot_title(original_title)
                if stage is not None:
                    stage.unlink(missing_ok=True)

    @Slot(object)
    def _queue_mouse_moved(self, pos) -> None:
        """Coalesce a burst of scene mouse events into at most 25 cursor refreshes/s."""
        self._latest_mouse_position = QtCore.QPointF(pos)
        if not self._crosshair_refresh_timer.isActive():
            self._crosshair_refresh_timer.start()

    @Slot()
    def _process_latest_mouse_position(self) -> None:
        pos = self._latest_mouse_position
        if pos is not None and not self._cleaned_up:
            self._on_mouse_moved(pos)

    @Slot(object)
    def _on_manual_view_range_changed(self, _axes) -> None:
        self._user_adjusted_view = True

    def set_focused_overlay(self, identity: str | None) -> None:
        """Choose which one imported overlay contributes to cursor inspection."""
        if identity is None or any(overlay.identity == identity for overlay in self.scan_overlays):
            self.focused_overlay_id = identity
            self._last_crosshair_text = None

    def _overlay_readout_lines(self, wavelength: float) -> list[str]:
        overlay = next(
            (entry for entry in self.scan_overlays if entry.identity == self.focused_overlay_id and entry.visible), None
        )
        if overlay is None:
            return []
        lookup = overlay.wavelength_lookup
        if (
            lookup.minimum is None
            or lookup.maximum is None
            or wavelength < lookup.minimum
            or wavelength > lookup.maximum
        ):
            return [f"{overlay.label}: out of range"]
        index = _nearest_wavelength_index(lookup, wavelength)
        if index is None:
            return [f"{overlay.label}: n/a"]
        lines = [f"{overlay.label} @ {overlay.scan.wavelengths_nm[index]:.3f} nm:"]
        overlay_unit = overlay.scan.detector_unit or _DEFAULT_MEASUREMENT_DETECTOR_UNIT
        for detector, value in zip(overlay.scan.detectors, overlay.scan.detector_data[:, index], strict=True):
            lines.append(
                f"Det {detector.value}: {float(value):.2f} {overlay_unit}"
                if np.isfinite(value)
                else f"Det {detector.value}: n/a"
            )
        return lines

    def _set_cursor_text(self, text: str) -> None:
        if text != self._last_crosshair_text:
            self.cursor_label.setText(text)
            self._last_crosshair_text = text

    def _on_mouse_moved(self, pos):
        """Updates the crosshair position and label text."""
        if self.plot_widget.sceneBoundingRect().contains(pos):
            view_box = self.plot_widget.getViewBox()
            if view_box.childTransform().determinant() == 0.0:
                self._hide_crosshair()
                return
            mouse_point = view_box.mapSceneToView(pos)
            mouse_x, mouse_y = mouse_point.x(), mouse_point.y()
            wavelengths = self.current_wavelengths
            if wavelengths is not None and len(wavelengths) > 0:
                idx = _nearest_wavelength_index(self._current_wavelength_lookup, mouse_x)
                if idx is None:
                    self._hide_crosshair()
                    return
                x = float(wavelengths[idx])
            else:
                idx = None
                x = mouse_x

            measurement = self.current_measurement
            if measurement is not None:
                if wavelengths is None or len(wavelengths) == 0 or idx is None or not measurement.detectors:
                    self._hide_crosshair()
                    return

                values = measurement.detector_data[:, idx]
                label_lines = [f"λ: {x:.3f} nm"]
                reference = self.reference_measurement
                if reference is not None:
                    label_lines.append("Imported:" if isinstance(measurement, ImportedScan) else "Live:")
                measurement_unit = measurement.detector_unit or _DEFAULT_MEASUREMENT_DETECTOR_UNIT
                finite_values = []
                for detector, value in zip(measurement.detectors, values, strict=True):
                    if np.isfinite(value):
                        value = float(value)
                        finite_values.append(value)
                        label_lines.append(f"Det {detector.value}: {value:.2f} {measurement_unit}")
                    else:
                        label_lines.append(f"Det {detector.value}: n/a")

                if self.output_power_btn.isChecked() and measurement.laser_output_power_dbm is not None:
                    output = measurement.laser_output_power_dbm[idx]
                    label_lines.append(
                        f"Laser output: {float(output):.2f} dBm" if np.isfinite(output) else "Laser output: n/a"
                    )

                if reference is not None:
                    reference_lookup = self._reference_wavelength_lookup
                    if reference_lookup.finite_indices.size == 0:
                        label_lines.append("Reference: n/a")
                    else:
                        if (
                            reference_lookup.minimum is None
                            or reference_lookup.maximum is None
                            or x < reference_lookup.minimum
                            or x > reference_lookup.maximum
                        ):
                            label_lines.append("Reference: out of range")
                        else:
                            reference_idx = _nearest_wavelength_index(reference_lookup, x)
                            assert reference_idx is not None
                            reference_x = float(reference.wavelengths_nm[reference_idx])
                            reference_unit = reference.detector_unit or _DEFAULT_MEASUREMENT_DETECTOR_UNIT
                            label_lines.append(f"Reference @ {reference_x:.3f} nm:")
                            for detector, value in zip(
                                reference.detectors,
                                reference.detector_data[:, reference_idx],
                                strict=True,
                            ):
                                if np.isfinite(value):
                                    label_lines.append(f"Det {detector.value}: {float(value):.2f} {reference_unit}")
                                else:
                                    label_lines.append(f"Det {detector.value}: n/a")

                label_lines.extend(self._overlay_readout_lines(x))

                self.v_line.setPos(x)
                self.v_line.setVisible(True)
                if len(measurement.detectors) == 1 and finite_values:
                    y = finite_values[0]
                    self.h_line.setPos(y)
                    self.h_line.setVisible(True)
                    label_y = y
                else:
                    self.h_line.setVisible(False)
                    label_y = mouse_y
                self._set_cursor_text("\n".join(label_lines))
                self.cursor_label.setPos(x, label_y)
                self.cursor_label.setVisible(True)
                return

            y = mouse_y
            if idx is not None and self.current_powers is not None:
                y = float(self.current_powers[idx])

            self.v_line.setPos(x)
            self.v_line.setVisible(True)
            self.h_line.setVisible(bool(np.isfinite(y)))
            if np.isfinite(y):
                self.h_line.setPos(y)
            y_text = f"P: {y:.2f} {_GENERIC_SCAN_UNIT}" if np.isfinite(y) else "P: n/a"
            cursor_lines = [f"\u03bb: {x:.3f} nm", y_text]
            cursor_lines.extend(self._overlay_readout_lines(x))
            self._set_cursor_text("\n".join(cursor_lines))
            self.cursor_label.setPos(x, y if np.isfinite(y) else mouse_y)
            self.cursor_label.setVisible(True)
        else:
            self._hide_crosshair()

    def _hide_crosshair(self) -> None:
        self.v_line.setVisible(False)
        self.h_line.setVisible(False)
        self.cursor_label.setVisible(False)

    def schedule_matlab_prewarm(self) -> None:
        if self._matlab_shutdown_requested:
            return
        self.matlab_engine_manager.schedule_prewarm()

    @Slot(object)
    def _on_matlab_engine_state_changed(self, state: MatlabEngineState) -> None:
        if self._matlab_shutdown_requested:
            return
        if state is MatlabEngineState.STARTING and self._pending_matlab_fig is None:
            self._set_matlab_status("MATLAB Starting…", persistent=True)

    @Slot()
    def _on_matlab_engine_ready(self) -> None:
        if self._matlab_shutdown_requested:
            return
        self._set_matlab_status("MATLAB Ready")
        self._status_clear_timer.start(self._MATLAB_STATUS_TIMEOUT_MS)
        if self._pending_matlab_fig is not None:
            self._start_pending_matlab_fig()

    @Slot(str)
    def _on_matlab_engine_startup_failed(self, error: str) -> None:
        logger.warning("MATLAB background startup failed: %s", error)
        if self._matlab_shutdown_requested:
            return
        if self._pending_matlab_fig is None:
            self._set_matlab_status("MATLAB Start Failed")
            self._status_clear_timer.start(self._MATLAB_STATUS_TIMEOUT_MS)
            return
        self._finish_pending_matlab_fig_failure(f"FIG: Could not start MATLAB Engine: {error}")

    def _start_pending_matlab_fig(self) -> None:
        request = self._pending_matlab_fig
        if (
            self._matlab_shutdown_requested
            or request is None
            or self.matlab_engine_manager.state is not MatlabEngineState.READY
        ):
            return

        payload, fig_path, title, xlabel, ylabel = request
        previous_thread = self.matlab_save_thread
        if previous_thread is not None and shiboken6.isValid(previous_thread) and previous_thread.isRunning():
            return

        engine = self.matlab_engine_manager.acquire_engine()
        if engine is None:
            return

        self._set_matlab_status(f"Saving {Path(fig_path).name}…")
        thread = QThread(self)
        worker = MatlabSaveWorker(
            shared_engine=engine,
            prepared_payload=payload if isinstance(payload, PreparedMatlabFigPayload) else None,
        )
        self.matlab_save_thread = thread
        self.matlab_save_worker = worker
        self._fig_engine_lease = thread
        worker.moveToThread(thread)
        worker.finished_saving.connect(self._handle_matlab_save_finished)
        worker.engine_unhealthy.connect(self._handle_matlab_engine_unhealthy)
        retire_worker_on_thread_finish(thread, worker)
        worker.finished_saving.connect(thread.quit)
        worker.engine_unhealthy.connect(thread.quit)
        thread.started.connect(lambda: logger.info("MATLAB save worker thread started for FIG."))
        self._matlab_save_thread_contexts[id(thread)] = (thread, worker)
        thread.finished.connect(self._on_matlab_save_worker_thread_finished)
        thread.finished.connect(thread.deleteLater)
        thread.start()
        if isinstance(payload, PreparedMatlabFigPayload):
            QMetaObject.invokeMethod(
                worker,
                "save_prepared_matlab_fig",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(str, fig_path),
                Q_ARG(str, title),
                Q_ARG(str, xlabel),
                Q_ARG(str, ylabel),
            )
        else:
            # Backward-compatible JSON path for callers/tests of the old API.
            QMetaObject.invokeMethod(
                worker,
                "save_matlab_fig",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(str, payload),
                Q_ARG(str, fig_path),
                Q_ARG(str, title),
                Q_ARG(str, xlabel),
                Q_ARG(str, ylabel),
            )

    @Slot()
    def _on_matlab_save_worker_thread_finished(self) -> None:
        sender = self.sender()
        context = self._matlab_save_thread_contexts.pop(id(sender), None) if sender is not None else None
        if context is None:
            return
        completed_thread, completed_worker = context
        self._matlab_save_thread_finished.emit(completed_thread, completed_worker)

    @Slot(object, object)
    def _handle_matlab_save_thread_finished(self, thread: QThread, worker: MatlabSaveWorker) -> None:
        if self.matlab_save_thread is thread:
            self.matlab_save_thread = None
        if self.matlab_save_worker is worker:
            self.matlab_save_worker = None
        if self._fig_engine_lease is thread:
            self._fig_engine_lease = None
            self.matlab_engine_manager.release_engine()
        if self._cleaned_up:
            if self._pending_matlab_fig is not None:
                self._pending_matlab_fig = None
                self.pending_saves = max(0, self.pending_saves - 1)
            self._finish_cleanup_if_ready()
            return
        if (
            not self._cleaned_up
            and self._pending_matlab_fig is not None
            and self.matlab_engine_manager.state is MatlabEngineState.READY
        ):
            self._start_pending_matlab_fig()

    @Slot(str)
    def _handle_matlab_engine_unhealthy(self, error: str) -> None:
        if self._matlab_shutdown_requested:
            logger.error("MATLAB Engine health check failed during shutdown: %s", error)
            return
        self.matlab_engine_manager.engine_unresponsive(RuntimeError(error))
        if self._matlab_fig_retry_count >= 1:
            self._finish_pending_matlab_fig_failure(f"FIG: MATLAB Engine remained unresponsive: {error}")
            return
        self._matlab_fig_retry_count += 1
        logger.warning("Retrying FIG save after MATLAB Engine health check failed: %s", error)
        self._set_matlab_status("Restarting MATLAB…", persistent=True)
        self.matlab_engine_manager.request_engine()

    def _finish_pending_matlab_fig_failure(self, error: str) -> None:
        if self._pending_matlab_fig is None:
            return
        self._pending_matlab_fig = None
        self.error_list.append(error)
        self.pending_saves = max(0, self.pending_saves - 1)
        self._set_matlab_status("Error saving FIG")
        self._check_all_saves_done()

    def _queue_matlab_fig(self, request: tuple[PreparedMatlabFigPayload | str, str, str, str, str]) -> None:
        if self._matlab_shutdown_requested:
            return
        if not self.matlab_engine_manager.available:
            self.error_list.append("FIG: MATLAB Engine support is not available.")
            return
        if self._pending_matlab_fig is not None:
            self.error_list.append("FIG: Another figure save is already pending.")
            return

        self._pending_matlab_fig = request
        self._matlab_fig_retry_count = int(self.matlab_engine_manager.state is MatlabEngineState.FAILED)
        self.pending_saves += 1
        state = self.matlab_engine_manager.request_engine()
        if state is MatlabEngineState.READY:
            self._start_pending_matlab_fig()
        elif state is MatlabEngineState.STARTING and self._pending_matlab_fig is not None:
            self._set_matlab_status("Waiting for MATLAB…", persistent=True)
        elif state is MatlabEngineState.UNAVAILABLE:
            self._finish_pending_matlab_fig_failure("FIG: MATLAB Engine support is not available.")

    @Slot(np.ndarray, np.ndarray, float)
    def update_plot(self, x_data: np.ndarray, y_data: np.ndarray, output_power: float | None = None) -> bool:
        # Array-only updates are useful for previews and older callers, but are
        # not exportable as a completed acquisition without its snapshot.
        self.plot_widget.setLabel("left", _GENERIC_SCAN_Y_LABEL, siPrefixEnableRanges=())
        self.plot_widget.getAxis("left").enableAutoSIPrefix(False)
        self.plot_widget.setToolTip("")
        self.current_measurement = None
        self.current_imported_scan = None
        self._refresh_output_power_display()
        self._clear_detector_live_items()
        if self.detector_legend is not None:
            for item in self.detector_plot_items.values():
                self.detector_legend.removeItem(item)
            self.detector_legend.setVisible(bool(self.detector_legend.items))
        try:
            x_data_np = x_data
            y_data_np = y_data

            if x_data_np.ndim != 1 or y_data_np.ndim != 1 or len(x_data_np) != len(y_data_np):
                logger.error("Invalid data shape for plotting. X: %s, Y: %s", x_data_np.shape, y_data_np.shape)
                self.plot_data_item.setData([], [])
                self.set_plot_title("Invalid Scan Data", color="red")
                self.save_btn.setEnabled(False)
                return False

            logger.debug("PlotWidget.update_plot: Received %d points.", len(y_data_np))
            if logger.isEnabledFor(logging.DEBUG) and len(y_data_np):
                logger.debug("PlotWidget y_data first 10: %s", y_data_np[:10])
                logger.debug("PlotWidget y_data last 100: %s", y_data_np[-100:])

            # One finite mask is shared by the plot, diagnostics and title.
            finite_x_mask = np.isfinite(x_data_np)
            finite_mask = finite_x_mask & np.isfinite(y_data_np)
            finite_count = int(np.count_nonzero(finite_mask))
            filtered_count = len(y_data_np) - finite_count
            if filtered_count:
                # Full-array NaN/Inf diagnostics are needed only for exceptional
                # measurements, not for every normal plot refresh.
                nonfinite_x_count = int(np.count_nonzero(~finite_x_mask))
                if nonfinite_x_count:
                    logger.warning("PlotWidget: Wavelength array contains %d non-finite value(s)!", nonfinite_x_count)
                nan_mask = np.isnan(y_data_np)
                inf_mask = np.isinf(y_data_np)
                nan_count = int(np.count_nonzero(nan_mask))
                inf_count = int(np.count_nonzero(inf_mask))
                if nan_count:
                    logger.warning("PlotWidget: Full y_data array contains %d NaN values!", nan_count)
                    logger.warning("  NaN indices (first 5): %s", np.flatnonzero(nan_mask)[:5])
                if inf_count:
                    logger.warning("PlotWidget: Full y_data array contains %d Inf values!", inf_count)
                    logger.warning("  Inf indices (first 5): %s", np.flatnonzero(inf_mask)[:5])
                logger.info(
                    "PlotWidget: Plotting %d finite points out of %d original y_data points.",
                    finite_count,
                    len(y_data_np),
                )

            logger.debug(f"Updating plot. Points: {len(x_data_np)}. Pout: {output_power}")
            self.current_wavelengths = x_data_np
            self._current_wavelength_lookup = _build_wavelength_lookup(x_data_np, finite_mask=finite_x_mask)
            self.current_powers = y_data_np
            self.current_output_power = output_power

            # Preserve NaN/Inf positions using connect="finite" so optical dropouts render as visible gaps
            # instead of straight line bridges across missing regions.
            if finite_count > 0:
                plot_x, plot_y = _mask_nonfinite_x_for_plot(x_data_np, y_data_np, finite_x_mask)
                self.plot_data_item.setData(plot_x, plot_y, connect="finite", skipFiniteCheck=False)
                # Fit the new live trace once. Passing the live item explicitly keeps
                # a frozen reference trace from changing the scan's visible range.
                # Unlike enableAutoRange(), autoRange() does not stay active, so users
                # can zoom and pan normally after each scan update.
                self.plot_widget.getViewBox().autoRange(items=[self.plot_data_item])
            else:
                self.plot_data_item.setData([], [])

            if len(x_data_np) > 0:
                finite_wl = self._current_wavelength_lookup.finite_wavelengths
                if finite_wl.size > 0:
                    title_text = f"Wavelength Scan ({finite_wl[0]:.1f} - {finite_wl[-1]:.1f} nm)"
                else:
                    title_text = "Wavelength Scan"
                if filtered_count:  # If any points were filtered
                    title_text += " (Non-finite data filtered for display)"
                self.set_plot_title(title_text)
            else:
                self.set_plot_title("Wavelength Scan")

            self.save_btn.setEnabled(self.current_measurement is not None)
            self.freeze_btn.setEnabled(True)
            return True
        except Exception:
            logger.exception("Error updating plot")
            self.set_plot_title("Error Updating Plot", color="red")
            self.save_btn.setEnabled(False)
            self.freeze_btn.setEnabled(False)
            return False

    def _clear_detector_live_items(self) -> None:
        for item in self.detector_plot_items.values():
            item.setData([], [])
            item.setVisible(False)

    @override
    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        self._enable_detector_display_optimizations()

    def _configure_detector_display_item(self, item: pg.PlotDataItem) -> None:
        if self.plot_widget.isVisible() and self.plot_widget.width() > 1:
            item.setClipToView(True)
            item.setDownsampling(auto=True, method="peak")

    def _enable_detector_display_optimizations(self) -> None:
        overlay_items = [item for overlay in self.scan_overlays for item in overlay.items.values()]
        for item in (
            self.plot_data_item,
            self.reference_plot_item,
            *([self.output_power_curve] if self.output_power_curve is not None else []),
            *self.detector_plot_items.values(),
            *self.reference_detector_plot_items.values(),
            *overlay_items,
        ):
            self._configure_detector_display_item(item)

    def _detector_item(self, detector: Detector) -> pg.PlotDataItem:
        item = self.detector_plot_items.get(detector)
        if item is None:
            item = self.plot_widget.plot(
                pen=pg.mkPen(self._DETECTOR_COLORS[detector], width=2.0),
                autoDownsampleFactor=_SCAN_AUTO_DOWNSAMPLE_FACTOR,
                connect="finite",
                skipFiniteCheck=False,
            )
            self._configure_detector_display_item(item)
            item.setZValue(10)
            self.detector_plot_items[detector] = item
        return item

    def _reference_detector_item(self, detector: Detector) -> pg.PlotDataItem:
        item = self.reference_detector_plot_items.get(detector)
        if item is None:
            item = self.plot_widget.plot(
                pen=pg.mkPen(_DETECTOR_REFERENCE_COLOR_BY_ID[detector], width=1.25),
                autoDownsampleFactor=_SCAN_AUTO_DOWNSAMPLE_FACTOR,
                connect="finite",
                skipFiniteCheck=False,
            )
            self._configure_detector_display_item(item)
            item.setZValue(0)
            self.reference_detector_plot_items[detector] = item
        return item

    @Slot(object)
    def _on_detector_legend_sample_clicked(self, item: pg.PlotDataItem) -> None:
        if self.detector_legend is not None:
            _update_plot_legend_hidden_state(self.detector_legend, item)

    def _ensure_detector_legend(self) -> pg.LegendItem:
        legend = self.detector_legend
        if legend is None:
            legend = self.plot_widget.addLegend(
                pen=pg.mkPen(_PLOT_LEGEND_BORDER, width=1),
                brush=pg.mkBrush(_PLOT_LEGEND_BACKGROUND),
                labelTextColor=_PLOT_LEGEND_TEXT_COLOR,
                labelTextSize=f"{_PLOT_LEGEND_POINT_SIZE}pt",
                verSpacing=2,
            )
            if legend is None:
                raise RuntimeError("Unable to create detector legend")
            self.detector_legend = legend
            legend.sigSampleClicked.connect(self._on_detector_legend_sample_clicked)
        legend.setVisible(True)
        return legend

    def _refresh_scan_legend(self) -> None:
        legend = self._ensure_detector_legend()
        legend.clear()
        measurement = self.current_measurement
        if measurement is not None:
            prefix = "Imported · " if isinstance(measurement, ImportedScan) else ""
            for detector in measurement.detectors:
                item = self.detector_plot_items.get(detector)
                if item is not None and item.isVisible():
                    legend.addItem(item, f"{prefix}Det {detector.value}")
        for overlay in self.scan_overlays:
            for detector, item in overlay.items.items():
                legend.addItem(item, f"{overlay.label} · Det {detector.value}")
        _configure_plot_legend(legend)
        legend.setVisible(bool(legend.items))

    def add_imported_overlay(self, scan: ImportedScan) -> bool:
        """Add an imported scan as a bounded, independently managed overlay."""
        canonical = scan.source_path.resolve()
        for overlay in self.scan_overlays:
            if overlay.source_path == canonical:
                self.set_overlay_visible(overlay.identity, True)
                return False
        if len(self.scan_overlays) >= MAX_OVERLAY_SCANS:
            answer = QMessageBox.question(
                self,
                "Overlay Limit Reached",
                f"The plot supports up to {MAX_OVERLAY_SCANS} imported overlays. Manage existing overlays now?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.manage_overlays()
            return False
        style_index = len(self.scan_overlays)
        items: dict[Detector, pg.PlotDataItem] = {}
        label = scan.source_path.name
        duplicate_label = any(overlay.label == label for overlay in self.scan_overlays)
        if duplicate_label:
            label = f"{scan.source_path.parent.name}/{label}"
            for overlay in self.scan_overlays:
                if overlay.label == scan.source_path.name:
                    overlay.label = f"{overlay.source_path.parent.name}/{overlay.label}"
        finite_overlay_wl_mask = np.isfinite(scan.wavelengths_nm)
        if scan.wavelengths_nm.size > 0 and not np.all(finite_overlay_wl_mask):
            nonfinite_overlay_wl = int(np.count_nonzero(~finite_overlay_wl_mask))
            logger.warning(
                "PlotWidget: Imported overlay '%s' contains %d non-finite wavelength value(s).",
                label,
                nonfinite_overlay_wl,
            )
        for row_index, detector in enumerate(scan.detectors):
            color = self._DETECTOR_COLORS[detector]
            plot_x, plot_y = _mask_nonfinite_x_for_plot(
                scan.wavelengths_nm,
                scan.detector_data[row_index],
                finite_overlay_wl_mask,
            )
            item = self.plot_widget.plot(
                plot_x,
                plot_y,
                pen=_overlay_pen(color, style_index),
                autoDownsampleFactor=_SCAN_AUTO_DOWNSAMPLE_FACTOR,
                connect="finite",
                skipFiniteCheck=False,
            )
            item.setClipToView(True)
            item.setDownsampling(auto=True, method="peak")
            item.setZValue(2 + style_index)
            item.setToolTip(f"{label} · Det {detector.value}")
            items[detector] = item
        overlay = ScanOverlay(
            uuid.uuid4().hex,
            scan,
            canonical,
            label,
            True,
            style_index,
            items,
            _build_wavelength_lookup(scan.wavelengths_nm),
        )
        self.scan_overlays.append(overlay)
        self.focused_overlay_id = overlay.identity
        legend = self._ensure_detector_legend()
        if duplicate_label:
            self._refresh_scan_legend()
        else:
            for detector, item in items.items():
                legend.addItem(item, f"{label} · Det {detector.value}")
                _configure_plot_legend_entry(*legend.items[-1])
            legend.setVisible(bool(legend.items))
        visible_items = [item for entry in self.scan_overlays if entry.visible for item in entry.items.values()]
        visible_items.extend(item for item in self.detector_plot_items.values() if item.isVisible())
        if self.current_measurement is None and self.plot_data_item.isVisible():
            visible_items.append(self.plot_data_item)
        if visible_items and not self._user_adjusted_view:
            self.plot_widget.getViewBox().autoRange(items=visible_items)
        return True

    def set_overlay_visible(self, identity: str, visible: bool) -> None:
        for overlay in self.scan_overlays:
            if overlay.identity == identity:
                overlay.visible = visible
                for item in overlay.items.values():
                    item.setVisible(visible)
                    if self.detector_legend is not None:
                        _update_plot_legend_hidden_state(self.detector_legend, item)
                if not visible and self.focused_overlay_id == identity:
                    self.focused_overlay_id = next(
                        (entry.identity for entry in reversed(self.scan_overlays) if entry.visible), None
                    )
                self._last_crosshair_text = None
                return

    def remove_overlay(self, identity: str) -> None:
        for index, overlay in enumerate(self.scan_overlays):
            if overlay.identity == identity:
                for item in overlay.items.values():
                    if self.detector_legend is not None:
                        self.detector_legend.removeItem(item)
                    self.plot_widget.removeItem(item)
                del self.scan_overlays[index]
                if self.focused_overlay_id == identity:
                    self.focused_overlay_id = next(
                        (entry.identity for entry in reversed(self.scan_overlays) if entry.visible), None
                    )
                if self.detector_legend is not None:
                    self.detector_legend.setVisible(bool(self.detector_legend.items))
                return

    def clear_overlays(self) -> None:
        for overlay in self.scan_overlays:
            for item in overlay.items.values():
                self.plot_widget.removeItem(item)
        self.scan_overlays.clear()
        self.focused_overlay_id = None
        self._refresh_scan_legend()

    def manage_overlays(self) -> None:
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Manage Scan Overlays")
        dialog.setMinimumWidth(440)
        layout = QVBoxLayout(dialog)
        table = QtWidgets.QTableWidget(len(self.scan_overlays), 4, dialog)
        table.setHorizontalHeaderLabels(["Show", "Inspect", "Saved scan", "Provenance"])
        table.horizontalHeader().setStretchLastSection(True)
        table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        focus_group = QtWidgets.QButtonGroup(table)
        focus_group.setExclusive(True)
        for row, overlay in enumerate(self.scan_overlays):
            checkbox = QtWidgets.QCheckBox(table)
            checkbox.setChecked(overlay.visible)
            checkbox.toggled.connect(lambda shown, identity=overlay.identity: self.set_overlay_visible(identity, shown))
            table.setCellWidget(row, 0, checkbox)
            focus_button = QtWidgets.QRadioButton(table)
            focus_button.setChecked(overlay.identity == self.focused_overlay_id)
            focus_button.toggled.connect(
                lambda focused, identity=overlay.identity: self.set_focused_overlay(identity) if focused else None
            )
            focus_group.addButton(focus_button)
            table.setCellWidget(row, 1, focus_button)
            label_item = QtWidgets.QTableWidgetItem(overlay.label)
            label_item.setData(Qt.ItemDataRole.UserRole, overlay.identity)
            label_item.setToolTip(str(overlay.source_path))
            table.setItem(row, 2, label_item)
            provenance = "Simulated" if overlay.scan.simulated else "Saved acquisition"
            table.setItem(row, 3, QtWidgets.QTableWidgetItem(provenance))
        layout.addWidget(table)
        buttons = QHBoxLayout()
        remove = QtWidgets.QPushButton("Remove Selected", dialog)
        clear = QtWidgets.QPushButton("Clear Overlays", dialog)
        close = QtWidgets.QPushButton("Close", dialog)
        buttons.addWidget(remove)
        buttons.addWidget(clear)
        buttons.addStretch(1)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        def remove_selected() -> None:
            row = table.currentRow()
            item = table.item(row, 2) if row >= 0 else None
            if item is None:
                return
            self.remove_overlay(item.data(Qt.ItemDataRole.UserRole))
            table.removeRow(row)

        def clear_all_overlays() -> None:
            self.clear_overlays()
            table.setRowCount(0)

        remove.clicked.connect(remove_selected)
        clear.clicked.connect(clear_all_overlays)
        close.clicked.connect(dialog.accept)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def set_measurement(self, measurement: ScanMeasurement | ImportedScan) -> bool:
        """Display every detector row and retain the completed acquisition."""
        unit = measurement.detector_unit or _DEFAULT_MEASUREMENT_DETECTOR_UNIT
        self.plot_widget.setLabel("left", f"Transfer function ({unit})", siPrefixEnableRanges=())
        self.plot_widget.getAxis("left").enableAutoSIPrefix(False)
        self.plot_widget.setToolTip("")
        wavelengths = measurement.wavelengths_nm
        finite_wavelength_mask = np.isfinite(wavelengths)
        all_wavelengths_finite = bool(wavelengths.size == 0 or np.all(finite_wavelength_mask))
        has_nonfinite_wavelengths = not all_wavelengths_finite
        self.current_measurement = measurement
        self.current_imported_scan = None
        self.current_wavelengths = wavelengths
        self._current_wavelength_lookup = _build_wavelength_lookup(wavelengths, finite_mask=finite_wavelength_mask)
        self.current_powers = measurement.detector_data[0] if measurement.detectors else np.array([])
        self.current_output_power = measurement.final_pout
        self.plot_data_item.setData([], [])
        self._clear_detector_live_items()
        self.save_btn.setEnabled(False)

        finite_live_items: list[pg.PlotDataItem] = []
        has_nonfinite_detectors = False
        interpolated_x: np.ndarray | None = None
        if has_nonfinite_wavelengths:
            nonfinite_wl_count = int(np.count_nonzero(~finite_wavelength_mask))
            logger.warning(
                "PlotWidget: Wavelength array contains %d non-finite value(s); breaking plotted segments.",
                nonfinite_wl_count,
            )
            interpolated_x = _interpolate_nonfinite_x(wavelengths, finite_wavelength_mask)
        for row_index, detector in enumerate(measurement.detectors):
            row = measurement.detector_data[row_index]
            finite_row_mask = np.isfinite(row)
            item = self._detector_item(detector)
            if all_wavelengths_finite:
                finite_count = int(np.count_nonzero(finite_row_mask))
                if finite_count < row.size:
                    has_nonfinite_detectors = True
                if finite_count > 0:
                    item.setData(wavelengths, row, connect="finite", skipFiniteCheck=False)
                    item.setVisible(True)
                    finite_live_items.append(item)
                else:
                    item.setData([], [])
                    item.setVisible(False)
            else:
                if row.size > 0 and not np.all(finite_row_mask):
                    has_nonfinite_detectors = True
                if (
                    interpolated_x is not None
                    and interpolated_x.size > 0
                    and np.any(finite_wavelength_mask & finite_row_mask)
                ):
                    plot_y = np.where(finite_wavelength_mask, row, np.nan)
                    item.setData(interpolated_x, plot_y, connect="finite", skipFiniteCheck=False)
                    item.setVisible(True)
                    finite_live_items.append(item)
                else:
                    item.setData([], [])
                    item.setVisible(False)

        self._refresh_scan_legend()
        self._refresh_output_power_display(
            finite_wavelength_mask=finite_wavelength_mask,
            all_wavelengths_finite=all_wavelengths_finite,
            interpolated_x=interpolated_x,
        )

        if finite_live_items:
            self.plot_widget.getViewBox().autoRange(items=finite_live_items)

        if len(wavelengths) > 0:
            finite_wl = self._current_wavelength_lookup.finite_wavelengths
            if finite_wl.size > 0:
                title_text = f"Wavelength Scan ({finite_wl[0]:.1f} - {finite_wl[-1]:.1f} nm)"
            else:
                title_text = "Wavelength Scan"
            if has_nonfinite_wavelengths or has_nonfinite_detectors:
                title_text += " (Non-finite data filtered for display)"
            self.set_plot_title(title_text)
        else:
            self.set_plot_title("Wavelength Scan")

        self.save_btn.setEnabled(
            self._measurement_is_exportable(measurement) and self.pending_saves == 0 and not self.scan_export_busy
        )
        self.freeze_btn.setEnabled(bool(measurement.detectors))
        return True

    @staticmethod
    def _measurement_is_exportable(measurement: ScanMeasurement | ImportedScan | None) -> bool:
        return (
            isinstance(measurement, ScanMeasurement)
            and measurement.wavelengths_nm.size > 0
            and bool(measurement.detectors)
            and Detector.DE_5 not in measurement.detectors
        )

    def has_unsaved_acquisition(self) -> bool:
        """Whether the displayed acquisition is exportable and lacks a successful export."""
        measurement = self.current_measurement
        if not self._measurement_is_exportable(measurement):
            return False
        saved = self._saved_measurement_ref() if self._saved_measurement_ref is not None else None
        return saved is not measurement

    def _mark_measurement_saved(self, measurement: ScanMeasurement) -> None:
        self._saved_measurement_ref = ref(measurement)

    def _update_save_button_state(self) -> None:
        self.save_btn.setEnabled(
            self._measurement_is_exportable(self.current_measurement)
            and self.pending_saves == 0
            and not self.scan_export_busy
        )

    def set_imported_scan(self, scan: ImportedScan) -> bool:
        """Display an offline scan through the shared detector plotting path."""
        result = self.set_measurement(scan)
        if result:
            self.current_imported_scan = scan
            provenance = "simulated acquisition" if scan.simulated else "saved acquisition"
            title = f"Imported Scan — {scan.source_path.name} ({provenance})"
            self.set_plot_title(title)
            self.plot_widget.setToolTip(
                f"Imported from: {scan.source_path}\n"
                f"Completed: {scan.completed_at_utc.isoformat()}\n"
                f"Backend: {scan.backend}; {provenance}\n"
                f"Comment: {scan.comment}"
            )
            self.save_btn.setEnabled(False)
        else:
            self.current_imported_scan = None
        return result

    @Slot()
    def _on_clear_plot_clicked(self) -> None:
        self.clear_plot(confirm=True)

    @Slot()
    def clear_plot(self, *, confirm: bool = True) -> bool:
        """Clears all traces and resets internal data after confirming unsaved scans."""
        if confirm and self.has_unsaved_acquisition():
            if not confirm_discard_unsaved_acquisition(
                self,
                title="Clear Unsaved Scan?",
                message=(
                    "The current acquired wavelength scan has not been saved.\n\n"
                    "Clear the plot and discard the unsaved scan?"
                ),
                context="PlotWidget.clear_plot",
                message_box_cls=QMessageBox,
            ):
                return False
            if self._cleaned_up:
                return False
        self._hide_crosshair()
        self.clear_overlays()
        self.plot_widget.setLabel("left", _GENERIC_SCAN_Y_LABEL, siPrefixEnableRanges=())
        self.plot_widget.getAxis("left").enableAutoSIPrefix(False)
        self.plot_widget.setToolTip("")
        # 1. Clear the visual plot items
        self.plot_data_item.setData([], [])
        self.reference_plot_item.setData([], [])
        for item in self.detector_plot_items.values():
            item.setData([], [])
            item.setVisible(False)
        for item in self.reference_detector_plot_items.values():
            item.setData([], [])
            item.setVisible(False)
        if self.detector_legend is not None:
            self.detector_legend.clear()
            self.detector_legend.setVisible(False)

        # 2. Clear internal data storage
        self.current_wavelengths = None
        self.current_powers = None
        self.current_output_power = None
        self.current_measurement = None
        self.current_imported_scan = None
        self.reference_measurement = None
        self._current_wavelength_lookup = _build_wavelength_lookup(None)
        self._reference_wavelength_lookup = _build_wavelength_lookup(None)
        self._refresh_output_power_display()

        # 3. Reset UI state
        self.set_plot_title("Wavelength Scan (Cleared)")
        self.save_btn.setEnabled(False)
        self.freeze_btn.setEnabled(False)
        self.freeze_btn.setToolTip("Snapshot the current trace to the background for comparison")

        logger.info("Plot cleared.")
        return True

    @Slot()
    def freeze_current_trace(self):
        """Copies the current live preview or detector set as one reference snapshot."""
        if self.current_wavelengths is None or self.current_powers is None:
            return

        measurement = self.current_measurement
        if measurement is None:
            self.reference_measurement = None
            self._reference_wavelength_lookup = _build_wavelength_lookup(None)
            self._clear_detector_reference_items()
            self._configure_detector_display_item(self.reference_plot_item)
            plot_x, plot_y = _mask_nonfinite_x_for_plot(
                self.current_wavelengths,
                self.current_powers,
                np.isfinite(self.current_wavelengths),
            )
            self.reference_plot_item.setData(
                plot_x,
                plot_y,
                connect="finite",
                skipFiniteCheck=False,
            )
        else:
            self.reference_measurement = measurement
            wavelengths = measurement.wavelengths_nm
            finite_wavelength_mask = np.isfinite(wavelengths)
            all_wavelengths_finite = bool(wavelengths.size == 0 or np.all(finite_wavelength_mask))
            if self.current_wavelengths is wavelengths:
                self._reference_wavelength_lookup = self._current_wavelength_lookup
            else:
                self._reference_wavelength_lookup = _build_wavelength_lookup(
                    wavelengths, finite_mask=finite_wavelength_mask
                )
            self.reference_plot_item.setData([], [])
            self._clear_detector_reference_items()
            interpolated_x = (
                None if all_wavelengths_finite else _interpolate_nonfinite_x(wavelengths, finite_wavelength_mask)
            )
            for row_index, detector in enumerate(measurement.detectors):
                row = measurement.detector_data[row_index]
                finite_row_mask = np.isfinite(row)
                item = self._reference_detector_item(detector)
                if all_wavelengths_finite:
                    if np.any(finite_row_mask):
                        item.setData(wavelengths, row, connect="finite", skipFiniteCheck=False)
                        item.setVisible(True)
                    else:
                        item.setData([], [])
                        item.setVisible(False)
                else:
                    if (
                        interpolated_x is not None
                        and interpolated_x.size > 0
                        and np.any(finite_wavelength_mask & finite_row_mask)
                    ):
                        plot_y = np.where(finite_wavelength_mask, row, np.nan)
                        item.setData(interpolated_x, plot_y, connect="finite", skipFiniteCheck=False)
                        item.setVisible(True)
                    else:
                        item.setData([], [])
                        item.setVisible(False)

        # Visual feedback (Optional but nice)
        logger.info("Current trace frozen as reference.")

        # Optional: Change button text to indicate a reference is set?
        self.freeze_btn.setToolTip("Update the frozen reference from the current trace")

    def _clear_detector_reference_items(self) -> None:
        for item in self.reference_detector_plot_items.values():
            item.setData([], [])
            item.setVisible(False)

    def _is_export_shutting_down(self) -> bool:
        if self._cleaned_up or self._closing_for_export or self._matlab_shutdown_requested:
            return True
        top_window = self.window()
        return bool(
            top_window is not None and top_window is not self and getattr(top_window, "_shutdown_requested", False)
        )

    @Slot()
    def save_scan_data(self):
        measurement = self.current_measurement
        if self.pending_saves or self.scan_export_busy or self._is_export_shutting_down():
            return
        if isinstance(measurement, ImportedScan):
            QMessageBox.information(
                self,
                "Imported Scan",
                "Imported files do not contain all acquisition fields needed to export a scan measurement.",
            )
            return
        if measurement is None or self.current_wavelengths is None or self.current_powers is None:
            QMessageBox.warning(self, "No Data", "No scan data available to save.")
            return
        if Detector.DE_5 in measurement.detectors:
            QMessageBox.warning(
                self,
                "External Detector Export Not Supported",
                "Exporting external/BNC detector data is not yet supported because its unit and SetBNC "
                "configuration are not preserved in the measurement snapshot.",
            )
            return
        if not measurement.detectors:
            QMessageBox.warning(
                self, "No Detector Data", "Cannot export a scan with no wavelength-resolved detector data."
            )
            return
        if measurement.wavelengths_nm.size == 0:
            QMessageBox.warning(self, "No Data", "Cannot export a scan with no wavelength samples.")
            return

        self.save_btn.setEnabled(False)
        self._set_matlab_status("")
        wavelengths = measurement.wavelengths_nm
        pout = measurement.final_pout
        logger.info(f"Saving scan data. Points: {len(wavelengths)}. Pout: {pout}")
        default_filename = f"scan_{wavelengths[0]:.0f}nm_{wavelengths[-1]:.0f}nm"
        formats = self.settings.scan_export_formats() if self.settings is not None else (True, True, False)
        # FIG is checked on every new dialog only after asynchronous MATLAB startup finishes.
        # Keep CSV/MAT preferences, and allow manual FIG selection while MATLAB is still starting.
        formats = (formats[0], formats[1], self.matlab_engine_manager.state is MatlabEngineState.READY)
        dialog = ScanExportDialog(self.last_scan_save_dir, default_filename, formats, MATLAB_ENGINE_AVAILABLE, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            logger.info("Save Scan dialog cancelled by user.")
            self._update_save_button_state()
            return
        if self._is_export_shutting_down() or self.pending_saves or self.scan_export_busy:
            logger.info("Aborting scan export after dialog because shutdown or another export is active.")
            self._update_save_button_state()
            return
        request = dialog.export_request
        if request is None or not (request.csv or request.mat or request.fig):
            self._update_save_button_state()
            return

        targets = derive_scan_export_targets(
            request.directory / request.base_name,
            include_csv=request.csv,
            include_mat=request.mat,
            include_fig=request.fig,
        )
        if not targets:
            self._update_save_button_state()
            return

        # Accepted valid requests become the next preferences, even if the
        # operator later declines an overwrite prompt.
        self.last_scan_save_dir = request.directory
        if self.settings is not None:
            self.settings.set_scan_export_directory(request.directory)
            self.settings.set_scan_export_formats(csv=request.csv, mat=request.mat, fig=request.fig_preference)
            self.settings.sync()

        conflicts = [path for path in targets.values() if path.exists()]
        if conflicts:
            conflict_list = "\n".join(str(path) for path in conflicts)
            answer = QMessageBox.question(
                self,
                "Overwrite Existing Files?",
                f"The following export targets already exist:\n{conflict_list}\n\nOverwrite all listed files?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                logger.info("Scan export cancelled because overwrite was declined.")
                self._update_save_button_state()
                return
            if self._is_export_shutting_down() or self.pending_saves or self.scan_export_busy:
                logger.info("Aborting scan export after overwrite prompt because shutdown or another export is active.")
                self._update_save_button_state()
                return

        self.saved_files_list: list[Path] = []
        self.error_list: list[str] = []
        self.pending_saves = 0
        self._export_measurement = measurement
        self._completion_reported = False

        if request.csv or request.mat:
            # Offload build_scan_export_v2() off the GUI thread and skip unused CSV
            # column stacking on MAT-only exports (PERF-004).
            data_targets = {name: path for name, path in targets.items() if name in ("CSV", "MAT")}
            include_csv = "CSV" in data_targets
            include_mat = "MAT" in data_targets
            builder = build_scan_export_v2
            export_comment = request.comment

            def _build_export_payload() -> ScanExportPayload:
                if builder is _ORIGINAL_BUILD_SCAN_EXPORT_V2:
                    return builder(
                        measurement,
                        comment=export_comment,
                        include_csv=include_csv,
                        include_mat=include_mat,
                    )
                return builder(measurement, comment=export_comment)

            worker = ScanExportWorker(
                None,
                data_targets,
                frozenset(conflicts),
                payload_builder=_build_export_payload,
            )
            self.pending_saves += 1
            self._scan_export_lifecycle.start(
                worker,
                on_outcome=self._on_scan_export_outcome,
                on_thread_finished=self._on_scan_export_thread_finished,
                on_destroyed=self._on_scan_export_task_destroyed,
            )

        if request.fig:
            fig_path = targets["FIG"]
            title_str_matlab = f"Scan {wavelengths[0]:.1f} - {wavelengths[-1]:.1f} nm"
            if measurement.simulated:
                title_str_matlab = f"[SIMULATED] {title_str_matlab}"
            if pout is not None and math.isfinite(pout):
                title_str_matlab += f" (Pout: {pout:.2f} dBm)"
            fig_unit = measurement.detector_unit or _DEFAULT_MEASUREMENT_DETECTOR_UNIT
            self._queue_matlab_fig(
                (
                    build_prepared_matlab_fig_payload(measurement, comment=request.comment),
                    str(fig_path.resolve()),
                    title_str_matlab,
                    "Wavelength (nm)",
                    f"Transfer function ({fig_unit})",
                )
            )

        if self.pending_saves == 0:
            self._check_all_saves_done()

    @property
    def _scan_export_task(self) -> TaskRunner | None:
        return self._scan_export_lifecycle.active_task

    @property
    def _owned_scan_export_tasks(self) -> dict[int, TaskRunner]:
        return self._scan_export_lifecycle.owned_tasks

    @property
    def scan_export_busy(self) -> bool:
        return self._scan_export_lifecycle.busy

    def request_scan_export_close(self) -> None:
        """Suppress completion dialogs while MainWindow defers its own close."""
        self._closing_for_export = True

    @Slot(object)
    def _on_scan_export_outcome(self, outcome: ScanExportOutcome) -> None:
        self._scan_export_lifecycle.set_outcome(outcome)
        self._finish_scan_export_if_ready()

    @Slot()
    def _on_scan_export_thread_finished(self) -> None:
        self._scan_export_lifecycle.set_thread_finished()
        self._finish_scan_export_if_ready()

    def _finish_scan_export_if_ready(self) -> None:
        outcome = self._scan_export_lifecycle.take_ready_result()
        if outcome is None:
            return
        self.saved_files_list.extend(outcome.saved)
        self.error_list.extend(outcome.errors)
        if outcome.saved and self._export_measurement is not None:
            self._mark_measurement_saved(self._export_measurement)
        self.pending_saves -= 1
        self._check_all_saves_done()
        self._notify_scan_export_idle_if_ready()

    def _on_scan_export_task_destroyed(self, task_id: int) -> None:
        self._scan_export_lifecycle.release_destroyed(task_id)
        self._notify_scan_export_idle_if_ready()

    def _notify_scan_export_idle_if_ready(self) -> None:
        if not self._scan_export_lifecycle.take_idle_notification():
            return
        self._update_save_button_state()
        self.scan_export_idle.emit()
        if self._pending_export_widget_close:
            self._pending_export_widget_close = False
            QTimer.singleShot(0, self, self.close)

    @Slot(str, bool, str)
    def _handle_matlab_save_finished(self, filetype: str, success: bool, message_or_filename: str):
        self._pending_matlab_fig = None
        self.pending_saves -= 1
        if success:
            # ... (append to saved_files_list, update status_label) ...
            logger.info(f"Successfully saved {filetype}: {message_or_filename}")
            self.saved_files_list.append(Path(message_or_filename))
            # FIG is a useful MATLAB plot, but it does not preserve the
            # schema-v2 measurement needed to count the acquisition as saved.
            self._set_matlab_status(f"{Path(message_or_filename).name} saved.")
        else:
            # ... (append to error_list, update status_label) ...
            logger.error(f"Failed to save {filetype}: {message_or_filename}")
            self.error_list.append(f"{filetype.upper()}: {message_or_filename}")
            self._set_matlab_status(f"Error saving {filetype}.")

        # QThread.finished clears the Python references before the thread wrapper is deleted.

        self._check_all_saves_done()

    def _check_all_saves_done(self):
        if self.pending_saves != 0:
            return
        self._update_save_button_state()
        self._export_measurement = None
        if not self._matlab_shutdown_requested and (
            not self.matlab_status_label.text() or "Saving" not in self.matlab_status_label.text()
        ):
            self._status_clear_timer.start(self._STATUS_CLEAR_TIMEOUT_MS)
        if getattr(self, "_completion_reported", False):
            return
        self._completion_reported = True
        if self._closing_for_export or self._cleaned_up:
            self.saved_files_list = []
            self.error_list = []
            return

        saved_files_str_list = [str(path) for path in self.saved_files_list]
        if not self.error_list and saved_files_str_list:
            QMessageBox.information(
                self,
                "Save Successful",
                "Scan data saved successfully to:\n" + "\n".join(saved_files_str_list),
            )
        elif self.error_list:
            QMessageBox.warning(
                self,
                "Save Issues",
                "Some files may have saved:\n"
                + "\n".join(saved_files_str_list)
                + "\n\nErrors occurred:\n"
                + "\n".join(self.error_list),
            )
        self.saved_files_list = []
        self.error_list = []

    @Slot()
    def _clear_matlab_status(self) -> None:
        self._set_matlab_status("")

    def get_matlab_engine(self) -> Any | None:
        return self.matlab_engine_manager.engine

    def cleanup(self):
        if self._cleaned_up:
            return
        self.prepare_shutdown()
        self._cleaned_up = True
        self._crosshair_refresh_timer.stop()
        self._latest_mouse_position = None
        if self.output_power_viewbox is not None and self.output_power_curve is not None:
            self.plot_widget.getViewBox().sigResized.disconnect(self._sync_output_power_viewbox_geometry)
            self.output_power_curve.setData([], [])
            self.output_power_viewbox.hide()
        logger.debug("PlotWidget cleanup: Cleaning up resources.")
        self._status_clear_timer.stop()
        thread = self.matlab_save_thread
        if thread is None or not shiboken6.isValid(thread):
            if thread is not None:
                self._matlab_save_thread_contexts.pop(id(thread), None)
            self.matlab_save_thread = None
            self.matlab_save_worker = None
            if self._fig_engine_lease is not None:
                self._fig_engine_lease = None
                self.matlab_engine_manager.release_engine()
            if self._pending_matlab_fig is not None:
                self._pending_matlab_fig = None
                self.pending_saves = max(0, self.pending_saves - 1)
        # An active FIG operation finishes naturally. Its lease blocks engine
        # disposal until the native thread retirement callback releases it.
        self._finish_cleanup_if_ready()

    def prepare_shutdown(self) -> None:
        """Latch close even while other instrument owners delay final cleanup."""
        if self._matlab_shutdown_requested:
            return
        self._matlab_shutdown_requested = True
        self._closing_for_export = True
        self._status_clear_timer.stop()
        self.matlab_engine_manager.shutdown()

    @property
    def shutdown_finished(self) -> bool:
        return self._cleanup_complete

    @Slot()
    def _finish_cleanup_if_ready(self) -> None:
        if not self._cleaned_up or self._cleanup_complete:
            return
        if self.matlab_save_thread is not None or not self.matlab_engine_manager.shutdown_finished:
            return
        self._matlab_save_thread_contexts.clear()
        self._cleanup_complete = True
        self.shutdown_complete.emit()
        if self._pending_cleanup_widget_close:
            QTimer.singleShot(0, self, self.close)

    @override
    def closeEvent(self, event: QtGui.QCloseEvent):
        self.prepare_shutdown()
        if self.scan_export_busy:
            self._pending_export_widget_close = True
            self._closing_for_export = True
            event.ignore()
            return
        self._pending_cleanup_widget_close = True
        self.cleanup()
        if not self.shutdown_finished:
            event.ignore()
            return
        super().closeEvent(event)


def __getattr__(name: str):
    """Load the optional 3D renderer only for callers that explicitly request it."""
    if name in {"Plot3DWidget", "gl"}:
        import pyqtgraph.opengl as gl

        if name == "gl":
            return gl
        from ui.plot_3d_widget import Plot3DWidget

        return Plot3DWidget
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

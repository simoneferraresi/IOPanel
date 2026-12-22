"""Shared PyQtGraph canvas host, safe curve/legend helpers, output-power axis, and scene export."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, cast, override

import numpy as np
import pyqtgraph as pg
import shiboken6
from PySide6 import QtCore, QtWidgets
from PySide6.QtCore import Qt, Slot
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QToolButton, QWidget

from hardware.ct400_types import Detector
from logic.io.atomic_io import staged_external_file
from logic.plot_geometry import (
    WavelengthLookup,
    interpolate_nonfinite_x,
    mask_nonfinite_x_for_plot,  # noqa: F401 - shared canvas geometry re-export.
)
from ui.assets import ui_icon
from ui.typography import make_font

_scan_logger = logging.getLogger("LabApp.plot_widgets")

GENERIC_SCAN_UNIT = "dB"
GENERIC_SCAN_Y_LABEL = f"Power ({GENERIC_SCAN_UNIT})"
DEFAULT_MEASUREMENT_DETECTOR_UNIT = "dB"
OUTPUT_POWER_TRACE_COLOR = "#b45519"
SCAN_AUTO_DOWNSAMPLE_FACTOR = 1.0

POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID: dict[Detector, str] = {
    Detector.DE_1: "#1b9e77",
    Detector.DE_2: "#d95f02",
    Detector.DE_3: "#7570b3",
    Detector.DE_4: "#e7298a",
}
POWER_MONITOR_DETECTOR_FILL_COLOR_BY_ID: dict[Detector, str] = {
    Detector.DE_1: "#76C4AD",
    Detector.DE_2: "#e89f67",
    Detector.DE_3: "#ACA9D1",
    Detector.DE_4: "#F07EB8",
}
DETECTOR_COLOR_BY_ID: dict[Detector, str] = {**POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID, Detector.DE_5: "#6a3d9a"}
DETECTOR_REFERENCE_COLOR_BY_ID: dict[Detector, str] = {
    **POWER_MONITOR_DETECTOR_FILL_COLOR_BY_ID,
    Detector.DE_5: "#A58BBF",
}
POWER_MONITOR_MAX_TEXT_COLOR = "#E40000"
POWER_MONITOR_AXIS_LABEL_POINT_SIZE = 12
POWER_MONITOR_TICK_POINT_SIZE = 11
POWER_MONITOR_GRID_ALPHA = 0.30
PLOT_LEGEND_POINT_SIZE = 11
PLOT_LEGEND_TEXT_COLOR = "#171717"
PLOT_LEGEND_BACKGROUND = (255, 255, 255, 224)
PLOT_LEGEND_BORDER = (140, 140, 140, 160)
POWER_MONITOR_AXIS_LABEL_STYLE: dict[str, str] = {
    "color": "black",
    "font-size": f"{POWER_MONITOR_AXIS_LABEL_POINT_SIZE}pt",
    "font-family": "Geist",
    "font-weight": "normal",
}


class SafeTextItem(pg.TextItem):
    """TextItem that skips singular parent transforms to avoid pyqtgraph's NumPy 2.5 _pinv_fallback warning."""

    @Slot()
    @override
    def updateTransform(self, force: bool = False) -> None:
        if not self.isVisible():
            return
        parent = self.parentItem()
        if parent is not None:
            transform = parent.sceneTransform()
            if not transform.isInvertible() or transform.determinant() == 0.0:
                return
        super().updateTransform(force=force)


class PlotCanvasHost(QWidget):
    """Zero-margin PyQtGraph container with top-right overlay controls and vertical Ignored policy."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        controls_margins: tuple[int, int, int, int] = (4, 4, 4, 4),
        controls_spacing: int = 2,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.setMinimumHeight(0)

        self.grid_layout = QtWidgets.QGridLayout(self)
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setRowStretch(0, 1)
        self.grid_layout.setColumnStretch(0, 1)

        self.plot_widget = pg.PlotWidget(background="w", parent=self)
        self.plot_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.plot_widget.setMinimumHeight(0)
        self.grid_layout.addWidget(self.plot_widget, 0, 0)

        self.overlay_controls = QWidget(self)
        self.overlay_controls.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.controls_layout = QHBoxLayout(self.overlay_controls)
        self.controls_layout.setContentsMargins(*controls_margins)
        self.controls_layout.setSpacing(controls_spacing)
        align_top_right = Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight
        self.grid_layout.addWidget(self.overlay_controls, 0, 0, 1, 1, align_top_right)
        self.overlay_controls.raise_()

    def add_overlay_control(self, widget: QWidget, *, index: int | None = None) -> None:
        """Add or insert an action control into the top-right overlay bar."""
        if index is None:
            self.controls_layout.addWidget(widget)
        else:
            self.controls_layout.insertWidget(index, widget)
        self.overlay_controls.raise_()

    def add_overlay_widget(self, widget: QWidget, alignment: Qt.AlignmentFlag) -> None:
        """Attach an overlaid status widget (e.g. top-left or bottom-left) above the plot canvas."""
        self.grid_layout.addWidget(widget, 0, 0, alignment)
        widget.raise_()
        self.overlay_controls.raise_()


def configure_plot_axes(
    plot_widget: pg.PlotWidget,
    *,
    bottom_label: str,
    left_label: str = "Power (dBm)",
    bottom_ticks: list[list[tuple[int, str]]] | None = None,
    show_x_grid: bool = True,
    grid_alpha: float = POWER_MONITOR_GRID_ALPHA,
) -> None:
    """Apply the shared Power Monitor axis typography, SI-prefix lock, and grid conventions."""
    tick_font = make_font("sans", POWER_MONITOR_TICK_POINT_SIZE)
    bottom_axis = plot_widget.getAxis("bottom")
    bottom_axis.setLabel(text=bottom_label, siPrefixEnableRanges=(), **POWER_MONITOR_AXIS_LABEL_STYLE)
    bottom_axis.setTickFont(tick_font)
    bottom_axis.enableAutoSIPrefix(False)
    if bottom_ticks is not None:
        bottom_axis.setTicks(bottom_ticks)

    left_axis = plot_widget.getAxis("left")
    left_axis.setLabel(text=left_label, siPrefixEnableRanges=(), **POWER_MONITOR_AXIS_LABEL_STYLE)
    left_axis.setTickFont(tick_font)
    left_axis.enableAutoSIPrefix(False)

    plot_widget.showGrid(x=show_x_grid, y=True, alpha=grid_alpha)


def attach_clipped_curve(
    target: pg.PlotWidget | pg.ViewBox,
    *,
    pen: Any = None,
    name: str | None = None,
    optimize_display: bool = False,
    auto_downsample_factor: float = SCAN_AUTO_DOWNSAMPLE_FACTOR,
    data: tuple[Any, Any] | None = None,
) -> pg.PlotDataItem:
    """Attach a ``PlotDataItem`` before configuring clip/downsampling and submitting data (D15)."""
    item_kwargs: dict[str, Any] = {
        "autoDownsampleFactor": auto_downsample_factor,
        "connect": "finite",
        "skipFiniteCheck": False,
    }
    if pen is not None:
        item_kwargs["pen"] = pen
    if name is not None:
        item_kwargs["name"] = name
    item = pg.PlotDataItem(**item_kwargs)
    target.addItem(item)
    if optimize_display:
        item.setClipToView(True)
        item.setDownsampling(auto=True, method="peak")
    if data is not None:
        x_values, y_values = data
        item.setData(x_values, y_values, connect="finite", skipFiniteCheck=False)
    return item


def create_plot_legend(plot_widget: pg.PlotWidget) -> pg.LegendItem:
    """Create a styled plot legend item on ``plot_widget``."""
    legend = plot_widget.addLegend(
        pen=pg.mkPen(PLOT_LEGEND_BORDER, width=1),
        brush=pg.mkBrush(PLOT_LEGEND_BACKGROUND),
        labelTextColor=PLOT_LEGEND_TEXT_COLOR,
        labelTextSize=f"{PLOT_LEGEND_POINT_SIZE}pt",
        verSpacing=2,
    )
    if legend is None:
        raise RuntimeError("Unable to create plot legend")
    return legend


def configure_plot_legend(legend: pg.LegendItem) -> pg.LegendItem:
    """Apply the shared plot legend style and native sample click behavior."""
    legend.setPen(pg.mkPen(PLOT_LEGEND_BORDER, width=1))
    legend.setBrush(pg.mkBrush(PLOT_LEGEND_BACKGROUND))
    legend.opts["labelTextColor"] = PLOT_LEGEND_TEXT_COLOR
    legend.opts["labelTextSize"] = f"{PLOT_LEGEND_POINT_SIZE}pt"
    cast(QtWidgets.QGraphicsGridLayout, legend.layout).setVerticalSpacing(2)

    family = make_font("sans", PLOT_LEGEND_POINT_SIZE).family()
    for sample, label in legend.items:
        configure_plot_legend_entry(sample, label, family)
    return legend


def configure_plot_legend_entry(sample: Any, label: Any, family: str | None = None) -> None:
    """Style one new legend row without relaying out all existing rows."""
    if family is None:
        family = make_font("sans", PLOT_LEGEND_POINT_SIZE).family()
    label_style: dict[str, str] = {
        "color": PLOT_LEGEND_TEXT_COLOR,
        "size": f"{PLOT_LEGEND_POINT_SIZE}pt",
    }
    if family:
        label_style["family"] = family
    label.setText(label.text, **label_style)
    label.setToolTip("Click the colored sample to hide or show this trace")
    sample.setCursor(Qt.CursorShape.PointingHandCursor)
    sample.setToolTip("Click to hide or show this trace")
    label.setOpacity(1.0 if sample.item.isVisible() else 0.45)


def update_plot_legend_hidden_state(legend: pg.LegendItem, item: pg.PlotDataItem) -> None:
    """Sync legend text opacity to the visibility state of ``item``."""
    for sample, label in legend.items:
        if sample.item is item:
            label.setOpacity(1.0 if item.isVisible() else 0.45)
            break


def power_monitor_detector_for_label(label: str, index: int) -> Detector:
    """Resolve a histogram channel label to its optical detector identity."""
    suffix = label.strip().rsplit(" ", 1)[-1]
    try:
        detector = Detector(int(suffix))
    except ValueError:
        detector = Detector(index + 1)
    return detector if detector in POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID else Detector(index + 1)


def _resolve_output_power_series(
    measurement: Any | None,
    *,
    finite_wavelength_mask: np.ndarray | None,
    all_wavelengths_finite: bool | None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, bool] | None:
    if measurement is None:
        return None
    values = measurement.laser_output_power_dbm
    wavelengths = measurement.wavelengths_nm
    if values is None or wavelengths is None:
        return None
    wl_finite = np.isfinite(wavelengths) if finite_wavelength_mask is None else finite_wavelength_mask
    all_wl_finite = bool(np.all(wl_finite)) if all_wavelengths_finite is None else all_wavelengths_finite
    values_finite = np.isfinite(values)
    finite = values_finite if all_wl_finite else (wl_finite & values_finite)
    if not bool(np.any(finite)):
        return None
    return wavelengths, values, wl_finite, finite, all_wl_finite


class OutputPowerAxisController:
    """Lazy secondary right-axis controller for optional CT400 laser output-power overlays."""

    def __init__(
        self,
        plot_widget: pg.PlotWidget,
        toggle_button: QToolButton,
        *,
        configure_item: Callable[[pg.PlotDataItem], None],
    ) -> None:
        plot_item = plot_widget.getPlotItem()
        if plot_item is None:
            raise RuntimeError("Scan plot is unavailable during output-power axis initialization")
        self._plot_widget = plot_widget
        self._plot_item = plot_item
        self._toggle_button = toggle_button
        self._configure_item = configure_item
        self.viewbox: pg.ViewBox | None = None
        self.curve: pg.PlotDataItem | None = None
        self.axis = plot_item.getAxis("right")
        self.axis.setLabel("Laser output power", units="dBm", color=OUTPUT_POWER_TRACE_COLOR, siPrefixEnableRanges=())
        self.axis.enableAutoSIPrefix(False)
        self.axis.setTextPen(pg.mkPen(OUTPUT_POWER_TRACE_COLOR))
        self.axis.setTickFont(make_font("sans", 11))
        plot_item.hideAxis("right")

    def ensure_viewbox(self) -> tuple[pg.ViewBox, pg.PlotDataItem]:
        """Allocate the second graphics view only when the operator enables it."""
        if self.viewbox is None:
            view = pg.ViewBox(enableMenu=False)
            self._plot_widget.scene().addItem(view)
            view.setXLink(self._plot_widget.getViewBox())
            view.setMouseEnabled(x=False, y=False)
            view.enableAutoRange(x=False, y=False)
            curve = attach_clipped_curve(view, pen=pg.mkPen(OUTPUT_POWER_TRACE_COLOR, width=1.75))
            self.axis.linkToView(view)
            self.viewbox, self.curve = view, curve
            self._plot_widget.getViewBox().sigResized.connect(self.sync_geometry)
            view.hide()
            self.sync_geometry()
            self._configure_item(curve)
        assert self.curve is not None
        return self.viewbox, self.curve

    def sync_geometry(self) -> None:
        """Align the optional secondary view with the detector plot."""
        view = self.viewbox
        if view is None or not shiboken6.isValid(self._plot_widget):
            return
        main_view = self._plot_widget.getViewBox()
        view.setGeometry(main_view.sceneBoundingRect())
        view.linkedViewChanged(main_view, view.XAxis)

    def refresh(
        self,
        measurement: Any | None,
        *,
        finite_wavelength_mask: np.ndarray | None = None,
        all_wavelengths_finite: bool | None = None,
        interpolated_x: np.ndarray | None = None,
    ) -> None:
        """Toggle only the current scan's laser reference without modifying detector traces."""
        resolved = _resolve_output_power_series(
            measurement,
            finite_wavelength_mask=finite_wavelength_mask,
            all_wavelengths_finite=all_wavelengths_finite,
        )
        available = resolved is not None
        self._toggle_button.setEnabled(available)
        if not available:
            with QtCore.QSignalBlocker(self._toggle_button):
                self._toggle_button.setChecked(False)
            self._hide_curve()
            return

        if not self._toggle_button.isChecked():
            self._hide_curve()
            return

        wavelengths, values, wl_finite, finite, all_wl_finite = resolved
        view, curve = self.ensure_viewbox()
        self._configure_item(curve)
        if all_wl_finite:
            plot_x, plot_y = wavelengths, values
        else:
            plot_x = interpolate_nonfinite_x(wavelengths, wl_finite) if interpolated_x is None else interpolated_x
            plot_y = np.where(wl_finite, values, np.nan) if plot_x.size > 0 else np.empty(0, dtype=float)
        curve.setData(plot_x, plot_y, connect="finite", skipFiniteCheck=False)
        visible_values = values[finite]
        view.setYRange(float(np.min(visible_values)), float(np.max(visible_values)), padding=0.05)
        curve.show()
        self._plot_item.showAxis("right")
        view.show()
        self.sync_geometry()

    def _hide_curve(self) -> None:
        if self.curve is not None:
            self.curve.setData([], [])
            self.curve.hide()
        if self.viewbox is not None:
            self.viewbox.hide()
        self._plot_item.hideAxis("right")

    def cleanup(self) -> None:
        """Disconnect view resize tracking and clear any allocated secondary curve."""
        if self.viewbox is None or self.curve is None:
            return
        if shiboken6.isValid(self._plot_widget):
            with suppress(RuntimeError, TypeError):
                self._plot_widget.getViewBox().sigResized.disconnect(self.sync_geometry)
        self.curve.setData([], [])
        self.viewbox.hide()


def export_plot_scene_image(
    plot_widget: pg.PlotWidget,
    destination: Path,
    *,
    is_simulated: bool,
    set_title: Callable[[str], None],
    shiboken_module: Any = shiboken6,
) -> None:
    """Export a PyQtGraph scene image atomically via ``staged_external_file``, tagging simulated plots."""
    from pyqtgraph.exporters import ImageExporter

    plot_item = plot_widget.getPlotItem()
    current_title = plot_item.titleLabel.text if plot_item is not None else ""
    original_title: str | None = None
    try:
        if is_simulated and "SIMULATED" not in current_title.upper():
            original_title = current_title
            tagged_title = f"[SIMULATED] {current_title}" if current_title else "[SIMULATED]"
            set_title(tagged_title)
        with staged_external_file(
            destination,
            prefix=".iopanel-plot-",
            suffix=destination.suffix or ".png",
            overwrite_confirmed=True,
        ) as stage:
            exporter = ImageExporter(plot_widget.plotItem)
            exporter.export(str(stage))
    finally:
        if original_title is not None and shiboken_module.isValid(plot_widget):
            set_title(original_title)


class DelegateMethod:
    """Non-data descriptor forwarding a read-only attribute, signal, or method lookup onto a composed controller."""

    __slots__ = ("_attr", "_target")

    def __init__(self, target: str, attr: str) -> None:
        self._target = target
        self._attr = attr

    def __get__(self, obj: Any, _owner: Any = None) -> Any:
        return self if obj is None else getattr(getattr(obj, self._target), self._attr)


class DelegateAttr(DelegateMethod):
    """Data descriptor forwarding read/write attribute access onto a composed controller or state object."""

    __slots__ = ()

    def __set__(self, obj: Any, value: Any) -> None:
        setattr(getattr(obj, self._target), self._attr, value)


def _make_overlay_button(host: PlotCanvasHost, spec: tuple[str, str, str, str, bool, bool]) -> QToolButton:
    icon_name, tooltip, accessible_name, object_name, checkable, enabled = spec
    button = QToolButton()
    button.setIcon(ui_icon(icon_name))
    button.setToolTip(tooltip)
    button.setAccessibleName(accessible_name)
    button.setObjectName(object_name)
    button.setAutoRaise(True)
    button.setFixedSize(28, 28)
    button.setCheckable(checkable)
    button.setEnabled(enabled)
    host.add_overlay_control(button)
    return button


def build_scan_toolbar(host: PlotCanvasHost) -> tuple[QToolButton, ...]:
    """Create and attach the 6 scan-plot overlay toolbar buttons in display order."""
    specs = (
        (
            "eraser.svg",
            "Clear all live and frozen traces",
            "Clear wavelength scan plot",
            "scanPlotClearButton",
            False,
            True,
        ),
        (
            "snowflake.svg",
            "Snapshot the current trace to the background for comparison",
            "Freeze wavelength scan trace",
            "scanPlotFreezeButton",
            False,
            False,
        ),
        (
            "laser.svg",
            "Show CT400 laser output power (dBm) on the right axis",
            "Show CT400 laser output power trace",
            "scanPlotOutputPowerButton",
            True,
            False,
        ),
        (
            "folder-open.svg",
            "Open saved scan (CSV/MAT)",
            "Open wavelength scan data",
            "scanPlotLoadButton",
            False,
            True,
        ),
        ("save.svg", "Save scan data", "Save wavelength scan data", "scanPlotSaveButton", False, False),
        (
            "camera.svg",
            "Export plot image",
            "Export wavelength scan plot image",
            "scanPlotExportImageButton",
            False,
            True,
        ),
    )
    return tuple(_make_overlay_button(host, spec) for spec in specs)


def configure_scan_axes(plot_widget: pg.PlotWidget) -> None:
    """Apply the standard wavelength-scan axis labels, fonts, SI-prefix lock, and grid."""
    tick_font = make_font("sans", 11)
    label_style = {"color": "black", "font-size": "12pt"}
    for side, label in (("left", GENERIC_SCAN_Y_LABEL), ("bottom", "Wavelength (nm)")):
        plot_widget.setLabel(side, label, siPrefixEnableRanges=(), **label_style)
        axis = plot_widget.getAxis(side)
        axis.setTickFont(tick_font)
        axis.enableAutoSIPrefix(False)
    plot_widget.showGrid(x=True, y=True, alpha=0.3)


def log_nonfinite_update_diagnostics(y_data: np.ndarray, finite_x_mask: np.ndarray, finite_count: int) -> None:
    """Emit structured warnings for non-finite scan wavelengths or detector samples."""
    nonfinite_x_count = int(np.count_nonzero(~finite_x_mask))
    if nonfinite_x_count:
        _scan_logger.warning("PlotWidget: Wavelength array contains %d non-finite value(s)!", nonfinite_x_count)
    nan_mask = np.isnan(y_data)
    inf_mask = np.isinf(y_data)
    if nan_count := int(np.count_nonzero(nan_mask)):
        _scan_logger.warning("PlotWidget: Full y_data array contains %d NaN values!", nan_count)
        _scan_logger.warning("  NaN indices (first 5): %s", np.flatnonzero(nan_mask)[:5])
    if inf_count := int(np.count_nonzero(inf_mask)):
        _scan_logger.warning("PlotWidget: Full y_data array contains %d Inf values!", inf_count)
        _scan_logger.warning("  Inf indices (first 5): %s", np.flatnonzero(inf_mask)[:5])
    _scan_logger.info(
        "PlotWidget: Plotting %d finite points out of %d original y_data points.", finite_count, len(y_data)
    )


def format_scan_range_title(lookup: WavelengthLookup, *, has_filtered: bool) -> str:
    """Format the wavelength-scan range title, appending the non-finite suffix when filtered."""
    finite_wl = lookup.finite_wavelengths
    title = (
        f"Wavelength Scan ({finite_wl[0]:.1f} - {finite_wl[-1]:.1f} nm)" if finite_wl.size > 0 else "Wavelength Scan"
    )
    return f"{title} (Non-finite data filtered for display)" if has_filtered else title


def apply_detector_row_to_item(
    item: pg.PlotDataItem,
    wavelengths: np.ndarray,
    row: np.ndarray,
    finite_wl_mask: np.ndarray,
    interpolated_x: np.ndarray | None,
) -> tuple[bool, bool]:
    """Update one detector curve item preserving ``connect='finite'`` gaps; return ``(visible, has_nonfinite)``."""
    finite_row_mask = np.isfinite(row)
    has_nonfinite = bool(row.size > 0 and not np.all(finite_row_mask))
    if interpolated_x is None:
        if np.any(finite_row_mask):
            item.setData(wavelengths, row, connect="finite", skipFiniteCheck=False)
            item.setVisible(True)
            return True, has_nonfinite
    elif interpolated_x.size > 0 and np.any(finite_wl_mask & finite_row_mask):
        item.setData(interpolated_x, np.where(finite_wl_mask, row, np.nan), connect="finite", skipFiniteCheck=False)
        item.setVisible(True)
        return True, has_nonfinite
    item.setData([], [])
    item.setVisible(False)
    return False, has_nonfinite


def reset_scan_plot_curves(
    plot_widget: pg.PlotWidget,
    primary_curves: tuple[pg.PlotDataItem, ...],
    detector_maps: tuple[dict[Detector, pg.PlotDataItem], ...],
) -> None:
    """Remove dynamic detector items and reset primary curve view-clipping for fixture reuse."""
    for mapping in detector_maps:
        for item in mapping.values():
            plot_widget.removeItem(item)
        mapping.clear()
    for curve in primary_curves:
        curve.setClipToView(False)
        curve.setDownsampling(auto=False)
    plot_widget.setToolTip("")
    plot_widget.getViewBox().enableAutoRange()

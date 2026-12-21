"""Scan overlay management, overlay manager dialog, and coalesced scan crosshair controller."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QMessageBox, QVBoxLayout, QWidget

from hardware.ct400_types import Detector
from logic.plot_geometry import WavelengthLookup, build_wavelength_lookup, nearest_wavelength_index
from logic.scan_import import ImportedScan
from logic.scan_measurement import ScanMeasurement
from ui.plots.canvas import (
    DEFAULT_MEASUREMENT_DETECTOR_UNIT,
    DETECTOR_COLOR_BY_ID,
    GENERIC_SCAN_UNIT,
    SafeTextItem,
    attach_clipped_curve,
    configure_plot_legend,
    configure_plot_legend_entry,
    create_plot_legend,
    mask_nonfinite_x_for_plot,
    resolve_plot_compat,
    update_plot_legend_hidden_state,
)

__all__ = [
    "MAX_OVERLAY_SCANS",
    "OVERLAY_CUSTOM_DASH_PATTERNS",
    "OVERLAY_LINE_STYLES",
    "OverlayManagerDialog",
    "ScanCrosshairController",
    "ScanOverlay",
    "ScanOverlayManager",
    "WavelengthLookup",
    "build_wavelength_lookup",
    "nearest_wavelength_index",
    "overlay_pen",
]

logger = logging.getLogger("LabApp.plot_widgets")

MAX_OVERLAY_SCANS = 8
OVERLAY_LINE_STYLES: tuple[Qt.PenStyle, ...] = (
    Qt.PenStyle.DashLine,
    Qt.PenStyle.DotLine,
    Qt.PenStyle.DashDotLine,
    Qt.PenStyle.DashDotDotLine,
)
OVERLAY_CUSTOM_DASH_PATTERNS: tuple[tuple[int, ...], ...] = (
    (8, 3),
    (2, 2, 1, 2),
    (10, 2, 1, 2, 1, 2),
    (1, 2, 1, 2, 5, 2, 1, 2),
)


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
    wavelength_lookup: WavelengthLookup


def overlay_pen(color: str, style_index: int) -> QtGui.QPen:
    """Keep all eight same-color scan traces visually distinct at one pixel."""
    if style_index < len(OVERLAY_LINE_STYLES):
        return pg.mkPen(color, width=1.0, style=OVERLAY_LINE_STYLES[style_index], cosmetic=True)
    pen = pg.mkPen(color, width=1.0, cosmetic=True)
    pen.setStyle(Qt.PenStyle.CustomDashLine)
    pen.setDashPattern(
        list(OVERLAY_CUSTOM_DASH_PATTERNS[(style_index - len(OVERLAY_LINE_STYLES)) % len(OVERLAY_CUSTOM_DASH_PATTERNS)])
    )
    return pen


class OverlayManagerDialog(QtWidgets.QDialog):
    """Modal table dialog for toggling visibility, cursor focus, and removal of imported overlays."""

    def __init__(self, manager: ScanOverlayManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._manager = manager
        self.setWindowTitle("Manage Scan Overlays")
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        self.table = QtWidgets.QTableWidget(len(manager.scan_overlays), 4, self)
        self.table.setHorizontalHeaderLabels(["Show", "Inspect", "Saved scan", "Provenance"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self._focus_group = QtWidgets.QButtonGroup(self.table)
        self._focus_group.setExclusive(True)
        self._populate_rows()
        layout.addWidget(self.table)

        buttons = QHBoxLayout()
        remove_btn = QtWidgets.QPushButton("Remove Selected", self)
        clear_btn = QtWidgets.QPushButton("Clear Overlays", self)
        close_btn = QtWidgets.QPushButton("Close", self)
        buttons.addWidget(remove_btn)
        buttons.addWidget(clear_btn)
        buttons.addStretch(1)
        buttons.addWidget(close_btn)
        layout.addLayout(buttons)

        remove_btn.clicked.connect(self._remove_selected)
        clear_btn.clicked.connect(self._clear_all)
        close_btn.clicked.connect(self.accept)

    def _populate_rows(self) -> None:
        for row, overlay in enumerate(self._manager.scan_overlays):
            checkbox = QtWidgets.QCheckBox(self.table)
            checkbox.setChecked(overlay.visible)
            checkbox.toggled.connect(
                lambda shown, identity=overlay.identity: self._manager.set_overlay_visible(identity, shown)
            )
            self.table.setCellWidget(row, 0, checkbox)

            focus_button = QtWidgets.QRadioButton(self.table)
            focus_button.setChecked(overlay.identity == self._manager.focused_overlay_id)
            focus_button.toggled.connect(
                lambda focused, identity=overlay.identity: (
                    self._manager.set_focused_overlay(identity) if focused else None
                )
            )
            self._focus_group.addButton(focus_button)
            self.table.setCellWidget(row, 1, focus_button)

            label_item = QtWidgets.QTableWidgetItem(overlay.label)
            label_item.setData(Qt.ItemDataRole.UserRole, overlay.identity)
            label_item.setToolTip(str(overlay.source_path))
            self.table.setItem(row, 2, label_item)
            provenance = "Simulated" if overlay.scan.simulated else "Saved acquisition"
            self.table.setItem(row, 3, QtWidgets.QTableWidgetItem(provenance))

    def _remove_selected(self) -> None:
        row = self.table.currentRow()
        item = self.table.item(row, 2) if row >= 0 else None
        if item is None:
            return
        self._manager.remove_overlay(item.data(Qt.ItemDataRole.UserRole))
        self.table.removeRow(row)

    def _clear_all(self) -> None:
        self._manager.clear_overlays()
        self.table.setRowCount(0)


class ScanOverlayManager:
    """Manage imported historical scan overlays and the shared detector legend."""

    def __init__(
        self,
        owner: Any,
        *,
        on_legend_sample_clicked: Callable[[pg.PlotDataItem], None],
        refresh_legend: Callable[[], None],
        invalidate_crosshair: Callable[[], None],
    ) -> None:
        self._owner = owner
        self._plot_widget: pg.PlotWidget = owner.plot_widget
        self._on_legend_sample_clicked = on_legend_sample_clicked
        self._refresh_legend = refresh_legend
        self._invalidate_crosshair = invalidate_crosshair
        self.scan_overlays: list[ScanOverlay] = []
        self.detector_legend: pg.LegendItem | None = None
        self.focused_overlay_id: str | None = None

    def focused_overlay(self) -> ScanOverlay | None:
        return next(
            (entry for entry in self.scan_overlays if entry.identity == self.focused_overlay_id and entry.visible),
            None,
        )

    def ensure_detector_legend(self) -> pg.LegendItem:
        legend = self.detector_legend
        if legend is None:
            legend = create_plot_legend(self._plot_widget)
            self.detector_legend = legend
            legend.sigSampleClicked.connect(self._on_legend_sample_clicked)
        legend.setVisible(True)
        return legend

    def handle_legend_sample_clicked(self, item: pg.PlotDataItem) -> None:
        if self.detector_legend is not None:
            updater = resolve_plot_compat("_update_plot_legend_hidden_state", update_plot_legend_hidden_state)
            updater(self.detector_legend, item)

    def refresh_scan_legend(self) -> None:
        legend = self.ensure_detector_legend()
        legend.clear()
        measurement = self._owner.current_measurement
        if measurement is not None:
            prefix = "Imported · " if isinstance(measurement, ImportedScan) else ""
            detector_items = self._owner.detector_plot_items
            for detector in measurement.detectors:
                item = detector_items.get(detector)
                if item is not None and item.isVisible():
                    legend.addItem(item, f"{prefix}Det {detector.value}")
        for overlay in self.scan_overlays:
            for detector, item in overlay.items.items():
                legend.addItem(item, f"{overlay.label} · Det {detector.value}")
        configure_plot_legend(legend)
        legend.setVisible(bool(legend.items))

    def _resolve_overlay_label(self, scan: ImportedScan) -> tuple[str, bool]:
        label = scan.source_path.name
        duplicate_label = any(overlay.label == label for overlay in self.scan_overlays)
        if duplicate_label:
            label = f"{scan.source_path.parent.name}/{label}"
            for overlay in self.scan_overlays:
                if overlay.label == scan.source_path.name:
                    overlay.label = f"{overlay.source_path.parent.name}/{overlay.label}"
        return label, duplicate_label

    def _build_overlay_items(self, scan: ImportedScan, label: str, style_index: int) -> dict[Detector, pg.PlotDataItem]:
        finite_wl_mask = np.isfinite(scan.wavelengths_nm)
        if scan.wavelengths_nm.size > 0 and not np.all(finite_wl_mask):
            logger.warning(
                "PlotWidget: Imported overlay '%s' contains %d non-finite wavelength value(s).",
                label,
                int(np.count_nonzero(~finite_wl_mask)),
            )
        items: dict[Detector, pg.PlotDataItem] = {}
        for row_index, detector in enumerate(scan.detectors):
            plot_x, plot_y = mask_nonfinite_x_for_plot(
                scan.wavelengths_nm,
                scan.detector_data[row_index],
                finite_wl_mask,
            )
            item = attach_clipped_curve(
                self._plot_widget,
                pen=overlay_pen(DETECTOR_COLOR_BY_ID[detector], style_index),
                optimize_display=True,
                data=(plot_x, plot_y),
            )
            item.setZValue(2 + style_index)
            item.setToolTip(f"{label} · Det {detector.value}")
            items[detector] = item
        return items

    def _autorange_after_overlay_add(self) -> None:
        if self._owner.plot_state.user_adjusted_view:
            return
        visible_items = [item for entry in self.scan_overlays if entry.visible for item in entry.items.values()]
        visible_items.extend(item for item in self._owner.detector_plot_items.values() if item.isVisible())
        plot_data_item = self._owner.plot_data_item
        if self._owner.current_measurement is None and plot_data_item.isVisible():
            visible_items.append(plot_data_item)
        if visible_items:
            self._plot_widget.getViewBox().autoRange(items=visible_items)

    def add_imported_overlay(self, scan: ImportedScan) -> bool:
        """Add an imported scan as a bounded, independently managed overlay."""
        canonical = scan.source_path.resolve()
        for overlay in self.scan_overlays:
            if overlay.source_path == canonical:
                self.set_overlay_visible(overlay.identity, True)
                return False
        if len(self.scan_overlays) >= MAX_OVERLAY_SCANS:
            message_box_cls = resolve_plot_compat("QMessageBox", QMessageBox)
            answer = message_box_cls.question(
                self._owner,
                "Overlay Limit Reached",
                f"The plot supports up to {MAX_OVERLAY_SCANS} imported overlays. Manage existing overlays now?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self._owner.manage_overlays()
            return False

        style_index = len(self.scan_overlays)
        label, duplicate_label = self._resolve_overlay_label(scan)
        items = self._build_overlay_items(scan, label, style_index)
        overlay = ScanOverlay(
            uuid.uuid4().hex,
            scan,
            canonical,
            label,
            True,
            style_index,
            items,
            build_wavelength_lookup(scan.wavelengths_nm),
        )
        self.scan_overlays.append(overlay)
        self.focused_overlay_id = overlay.identity
        legend = self.ensure_detector_legend()
        if duplicate_label:
            self._refresh_legend()
        else:
            for detector, item in items.items():
                legend.addItem(item, f"{label} · Det {detector.value}")
                configure_plot_legend_entry(*legend.items[-1])
            legend.setVisible(bool(legend.items))
        self._autorange_after_overlay_add()
        return True

    def set_focused_overlay(self, identity: str | None) -> None:
        if identity is None or any(overlay.identity == identity for overlay in self.scan_overlays):
            self.focused_overlay_id = identity
            self._invalidate_crosshair()

    def set_overlay_visible(self, identity: str, visible: bool) -> None:
        updater = resolve_plot_compat("_update_plot_legend_hidden_state", update_plot_legend_hidden_state)
        for overlay in self.scan_overlays:
            if overlay.identity != identity:
                continue
            overlay.visible = visible
            for item in overlay.items.values():
                item.setVisible(visible)
                if self.detector_legend is not None:
                    updater(self.detector_legend, item)
            if not visible and self.focused_overlay_id == identity:
                self.focused_overlay_id = next(
                    (entry.identity for entry in reversed(self.scan_overlays) if entry.visible), None
                )
            self._invalidate_crosshair()
            return

    def remove_overlay(self, identity: str) -> None:
        for index, overlay in enumerate(self.scan_overlays):
            if overlay.identity != identity:
                continue
            for item in overlay.items.values():
                if self.detector_legend is not None:
                    self.detector_legend.removeItem(item)
                self._plot_widget.removeItem(item)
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
                self._plot_widget.removeItem(item)
        self.scan_overlays.clear()
        self.focused_overlay_id = None
        self._refresh_legend()

    def manage_overlays(self) -> None:
        dialog = OverlayManagerDialog(self, parent=self._owner)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()


class ScanCrosshairController:
    """Coalesced 25 Hz crosshair, wavelength lookup cache, and readout formatter."""

    def __init__(
        self,
        owner: Any,
        overlays: ScanOverlayManager,
        *,
        dispatch_mouse_moved: Callable[[QtCore.QPointF], None],
    ) -> None:
        self._owner = owner
        self._plot_widget: pg.PlotWidget = owner.plot_widget
        self._overlays = overlays
        self._dispatch_mouse_moved = dispatch_mouse_moved
        self.current_wavelength_lookup = build_wavelength_lookup(None)
        self.reference_wavelength_lookup = build_wavelength_lookup(None)
        self.latest_mouse_position: QtCore.QPointF | None = None
        self.last_crosshair_text: str | None = None

        self.v_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#aaa", style=Qt.PenStyle.DashLine))
        self.h_line = pg.InfiniteLine(angle=0, movable=False, pen=pg.mkPen("#aaa", style=Qt.PenStyle.DashLine))
        self.v_line.setVisible(False)
        self.h_line.setVisible(False)
        plot_item = self._plot_widget.plotItem
        if plot_item is None:
            raise RuntimeError("Scan plot is unavailable during crosshair initialization")
        plot_item.addItem(self.v_line, ignoreBounds=True)
        plot_item.addItem(self.h_line, ignoreBounds=True)

        self.cursor_label = SafeTextItem(anchor=(0, 1), color="k")
        self.cursor_label.setVisible(False)
        self._plot_widget.addItem(self.cursor_label)

        self.refresh_timer = QTimer(owner)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.setInterval(40)

    def invalidate_text_cache(self) -> None:
        self.last_crosshair_text = None

    def queue_mouse_moved(self, pos: object) -> None:
        """Coalesce a burst of scene mouse events into at most 25 cursor refreshes/s."""
        self.latest_mouse_position = QtCore.QPointF(pos)  # type: ignore[arg-type]
        if not self.refresh_timer.isActive():
            self.refresh_timer.start()

    def process_latest_mouse_position(self) -> None:
        pos = self.latest_mouse_position
        if pos is not None and not self._owner.plot_state.cleaned_up:
            self._dispatch_mouse_moved(pos)

    def hide_crosshair(self) -> None:
        self.v_line.setVisible(False)
        self.h_line.setVisible(False)
        self.cursor_label.setVisible(False)

    def stop(self) -> None:
        self.refresh_timer.stop()
        self.latest_mouse_position = None

    def _set_cursor_text(self, text: str) -> None:
        if text != self.last_crosshair_text:
            self.cursor_label.setText(text)
            self.last_crosshair_text = text

    def _resolve_scene_point(self, pos: QtCore.QPointF) -> tuple[float, float] | None:
        if not self._plot_widget.sceneBoundingRect().contains(pos):
            return None
        view_box = self._plot_widget.getViewBox()
        if view_box.childTransform().determinant() == 0.0:
            return None
        mouse_point = view_box.mapSceneToView(pos)
        return float(mouse_point.x()), float(mouse_point.y())

    def _resolve_wavelength_sample(self, mouse_x: float) -> tuple[int | None, float] | None:
        wavelengths = self._owner.current_wavelengths
        if wavelengths is None or len(wavelengths) == 0:
            return None, mouse_x
        idx = nearest_wavelength_index(self.current_wavelength_lookup, mouse_x)
        if idx is None:
            return None
        return idx, float(wavelengths[idx])

    def _format_live_readout(
        self,
        measurement: ScanMeasurement | ImportedScan,
        idx: int,
        x: float,
        has_reference: bool,
    ) -> tuple[list[str], list[float]]:
        label_lines = [f"λ: {x:.3f} nm"]
        if has_reference:
            label_lines.append("Imported:" if isinstance(measurement, ImportedScan) else "Live:")
        unit = measurement.detector_unit or DEFAULT_MEASUREMENT_DETECTOR_UNIT
        finite_values: list[float] = []
        for detector, value in zip(measurement.detectors, measurement.detector_data[:, idx], strict=True):
            if np.isfinite(value):
                numeric = float(value)
                finite_values.append(numeric)
                label_lines.append(f"Det {detector.value}: {numeric:.2f} {unit}")
            else:
                label_lines.append(f"Det {detector.value}: n/a")
        if self._owner.output_power_btn.isChecked() and measurement.laser_output_power_dbm is not None:
            output = measurement.laser_output_power_dbm[idx]
            label_lines.append(f"Laser output: {float(output):.2f} dBm" if np.isfinite(output) else "Laser output: n/a")
        return label_lines, finite_values

    def _format_reference_readout(self, reference: ScanMeasurement | ImportedScan, x: float) -> list[str]:
        lookup = self.reference_wavelength_lookup
        if lookup.finite_indices.size == 0:
            return ["Reference: n/a"]
        if lookup.minimum is None or lookup.maximum is None or x < lookup.minimum or x > lookup.maximum:
            return ["Reference: out of range"]
        ref_idx = nearest_wavelength_index(lookup, x)
        assert ref_idx is not None
        ref_x = float(reference.wavelengths_nm[ref_idx])
        ref_unit = reference.detector_unit or DEFAULT_MEASUREMENT_DETECTOR_UNIT
        lines = [f"Reference @ {ref_x:.3f} nm:"]
        for detector, value in zip(reference.detectors, reference.detector_data[:, ref_idx], strict=True):
            lines.append(
                f"Det {detector.value}: {float(value):.2f} {ref_unit}"
                if np.isfinite(value)
                else f"Det {detector.value}: n/a"
            )
        return lines

    def _format_overlay_readout(self, wavelength: float) -> list[str]:
        overlay = self._overlays.focused_overlay()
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
        index = nearest_wavelength_index(lookup, wavelength)
        if index is None:
            return [f"{overlay.label}: n/a"]
        lines = [f"{overlay.label} @ {overlay.scan.wavelengths_nm[index]:.3f} nm:"]
        overlay_unit = overlay.scan.detector_unit or DEFAULT_MEASUREMENT_DETECTOR_UNIT
        for detector, value in zip(overlay.scan.detectors, overlay.scan.detector_data[:, index], strict=True):
            lines.append(
                f"Det {detector.value}: {float(value):.2f} {overlay_unit}"
                if np.isfinite(value)
                else f"Det {detector.value}: n/a"
            )
        return lines

    def _position_cursor_label(self, x: float, label_y: float, lines: list[str], h_line_y: float | None) -> None:
        self.v_line.setPos(x)
        self.v_line.setVisible(True)
        if h_line_y is not None and np.isfinite(h_line_y):
            self.h_line.setPos(h_line_y)
            self.h_line.setVisible(True)
        else:
            self.h_line.setVisible(False)
        self._set_cursor_text("\n".join(lines))
        self.cursor_label.setPos(x, label_y)
        self.cursor_label.setVisible(True)

    def _render_measurement_crosshair(
        self,
        measurement: ScanMeasurement | ImportedScan,
        idx: int | None,
        x: float,
        mouse_y: float,
    ) -> None:
        wavelengths = self._owner.current_wavelengths
        if wavelengths is None or len(wavelengths) == 0 or idx is None or not measurement.detectors:
            self.hide_crosshair()
            return
        reference = self._owner.reference_measurement
        lines, finite_values = self._format_live_readout(measurement, idx, x, reference is not None)
        if reference is not None:
            lines.extend(self._format_reference_readout(reference, x))
        lines.extend(self._format_overlay_readout(x))
        single_y = finite_values[0] if len(measurement.detectors) == 1 and finite_values else None
        self._position_cursor_label(x, single_y if single_y is not None else mouse_y, lines, single_y)

    def _render_generic_crosshair(self, idx: int | None, x: float, mouse_y: float) -> None:
        powers = self._owner.current_powers
        y = float(powers[idx]) if idx is not None and powers is not None else mouse_y
        y_text = f"P: {y:.2f} {GENERIC_SCAN_UNIT}" if np.isfinite(y) else "P: n/a"
        cursor_lines = [f"\u03bb: {x:.3f} nm", y_text, *self._format_overlay_readout(x)]
        is_finite_y = bool(np.isfinite(y))
        self._position_cursor_label(x, y if is_finite_y else mouse_y, cursor_lines, y if is_finite_y else None)

    def on_mouse_moved(self, pos: QtCore.QPointF) -> None:
        """Update the crosshair position and formatted readout label."""
        resolved = self._resolve_scene_point(pos)
        if resolved is None:
            self.hide_crosshair()
            return
        mouse_x, mouse_y = resolved
        sample = self._resolve_wavelength_sample(mouse_x)
        if sample is None:
            self.hide_crosshair()
            return
        idx, x = sample
        measurement = self._owner.current_measurement
        if measurement is not None:
            self._render_measurement_crosshair(measurement, idx, x, mouse_y)
        else:
            self._render_generic_crosshair(idx, x, mouse_y)

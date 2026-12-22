"""Real-time Power Monitor histogram widget with demand-driven single-shot redraws (D10 / PERF-A5)."""

from __future__ import annotations

import logging
import math
import time
from typing import Any, override

import numpy as np
import pyqtgraph as pg
import shiboken6
from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import QTimer, Slot
from PySide6.QtWidgets import QSizePolicy, QToolButton, QWidget

from ui.assets import ui_icon
from ui.plots.canvas import (
    POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID,
    POWER_MONITOR_DETECTOR_FILL_COLOR_BY_ID,
    POWER_MONITOR_MAX_TEXT_COLOR,
    PlotCanvasHost,
    SafeTextItem,
    configure_plot_axes,
    power_monitor_detector_for_label,
)
from ui.typography import make_font, pyqtgraph_title_style

logger = logging.getLogger("LabApp.plot_widgets")


class HistogramWidget(QtWidgets.QWidget):
    """Displays real-time power monitoring data as a histogram using PyQtGraph.

    Updates are coalesced by a single-shot timer that remains completely stopped
    when idle (0.0 Hz idle wakeups, closing D10 / PERF-A5).
    """

    _UPDATE_INTERVAL_MS = 50
    DEFAULT_Y_RANGE: tuple[int, int] = (-70, 10)
    _LOW_SIGNAL_FLOOR = -100.0
    _HIGH_SIGNAL_CEILING = 10.0
    VALUE_LABEL_GAP_PX = 0
    _VALUE_LABEL_EDGE_MARGIN_PX = 4

    def __init__(self, control_panel: Any, detector_keys: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # Let the controls beside the histogram determine the tab minimum.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        if not detector_keys:
            logger.warning("HistogramWidget initialized with no detector keys.")
        logger.info("Initializing HistogramWidget for detectors: %s", detector_keys)

        self.detector_keys = detector_keys
        self.num_bars = len(self.detector_keys)

        # Data storage (NaN denotes an inactive/reset detector rather than 0.00 dBm)
        self.current_values = np.full(self.num_bars, np.nan, dtype=float)
        self.max_values = np.full(self.num_bars, -np.inf, dtype=float)
        self._last_rendered_snapshot: tuple[np.ndarray, np.ndarray] | None = None
        self._font_metrics_cache_key: tuple[str, float] | None = None
        self._cached_font_metrics: QtGui.QFontMetricsF | None = None

        self.bar_width = 0.6
        self.font_size = 12
        self.value_text_font_size = 15

        self.max_pen = pg.mkPen("#e41a1c", width=1.5, style=QtCore.Qt.PenStyle.DashLine)
        self.detector_ids = tuple(power_monitor_detector_for_label(key, i) for i, key in enumerate(self.detector_keys))
        self.bar_brushes = [
            pg.mkBrush(POWER_MONITOR_DETECTOR_FILL_COLOR_BY_ID[detector]) for detector in self.detector_ids
        ]
        self.bar_pens = [
            pg.mkPen(POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID[detector]) for detector in self.detector_ids
        ]
        self.current_text_color = pg.mkColor("#555555")
        self.text_font = make_font("mono", self.value_text_font_size)

        self._main_layout = QtWidgets.QVBoxLayout(self)
        self._main_layout.setContentsMargins(0, 0, 0, 0)
        self._main_layout.setSpacing(0)

        self.plot_container = PlotCanvasHost(self, controls_margins=(4, 4, 4, 4), controls_spacing=2)
        self.plot_widget = self.plot_container.plot_widget
        self.overlay_controls = self.plot_container.overlay_controls

        self.reset_btn = QToolButton()
        self.reset_btn.setIcon(ui_icon("eraser.svg"))
        self.reset_btn.setToolTip("Reset current and maximum values")
        self.reset_btn.setAccessibleName("Reset Power Monitor values")
        self.reset_btn.setObjectName("powerMonitorResetButton")
        self.reset_btn.setAutoRaise(True)
        self.reset_btn.setFixedSize(28, 28)
        self.plot_container.add_overlay_control(self.reset_btn)
        self._main_layout.addWidget(self.plot_container, stretch=1)

        self.bars: pg.BarGraphItem | None = None
        self.max_lines: list[pg.PlotCurveItem] = []
        self.max_texts: list[pg.TextItem | None] = []
        self.current_texts: list[pg.TextItem | None] = []

        self._configure_plot()
        self._create_plot_items()

        view_box = self.plot_widget.getViewBox()
        view_box.sigResized.connect(self._handle_view_box_resized)
        view_box.sigYRangeChanged.connect(self._reposition_value_texts)
        self.reset_btn.clicked.connect(self.reset_maxima)

        # Demand-driven single-shot throttle: never ticks when idle (0.0 Hz idle wakeups).
        self._pending_power_data: dict[str, Any] | None = None
        self._update_timer = QTimer(self)
        self._update_timer.setSingleShot(True)
        self._update_timer.setInterval(self._UPDATE_INTERVAL_MS)
        self._update_timer.timeout.connect(self._process_pending_update)
        self._is_visible = False

        self._bar_positions = [(i - self.bar_width / 2, i + self.bar_width / 2) for i in range(self.num_bars)]
        self.plot_widget.setYRange(*self.DEFAULT_Y_RANGE)

        logger.info("HistogramWidget initialized successfully.")

    @property
    def update_timer_active(self) -> bool:
        """Return whether the demand-driven single-shot redraw timer is currently armed."""
        return self._update_timer.isActive()

    def process_pending_update(self) -> None:
        """Synchronously flush any queued power update."""
        self._process_pending_update()

    def reset_for_test_reuse(self) -> None:
        """Reset pending updates, visibility cache, bars, labels, and axis range for test reuse."""
        self._update_timer.stop()
        self.hide()
        self._pending_power_data = None
        self._is_visible = False
        self.reset_maxima()
        for text in self.current_texts:
            if text is not None:
                text.setText("")
                text.setVisible(False)
        y_min, y_max = self.DEFAULT_Y_RANGE
        self.plot_widget.getViewBox().setYRange(y_min, y_max, padding=0)

    def _configure_plot(self) -> None:
        ticks = [[(i, key) for i, key in enumerate(self.detector_keys)]]
        configure_plot_axes(
            self.plot_widget,
            bottom_label="Detector",
            bottom_ticks=ticks,
            show_x_grid=False,
        )
        self.plot_widget.setTitle("Real-time Power Monitoring", **pyqtgraph_title_style())
        self.plot_widget.setYRange(-70, 10)
        self.plot_widget.getViewBox().setXRange(-0.5, self.num_bars - 0.5, padding=0)

    def _create_plot_items(self) -> None:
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

        self.max_lines = []
        self.max_texts = []
        self.current_texts = []

        for _ in range(self.num_bars):
            line = pg.PlotCurveItem(pen=self.max_pen)
            self.plot_widget.addItem(line)
            self.max_lines.append(line)

            max_text = SafeTextItem(text="", color=POWER_MONITOR_MAX_TEXT_COLOR)
            max_text.setFont(self.text_font)
            max_text.setVisible(False)
            self.plot_widget.addItem(max_text)
            self.max_texts.append(max_text)

            curr_text = SafeTextItem(text="", color=self.current_text_color)
            curr_text.setFont(self.text_font)
            curr_text.setVisible(False)
            self.plot_widget.addItem(curr_text)
            self.current_texts.append(curr_text)

    @override
    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        self._is_visible = True
        if self._pending_power_data is not None and not self._update_timer.isActive():
            logger.debug("HistogramWidget visible with pending data, arming single-shot update timer.")
            self._update_timer.start()

    @override
    def hideEvent(self, event: QtGui.QHideEvent) -> None:
        super().hideEvent(event)
        self._is_visible = False
        if self._update_timer.isActive():
            logger.debug("HistogramWidget hidden, stopping update timer.")
            self._update_timer.stop()

    @Slot()
    def reset_maxima(self) -> None:
        t_start = time.perf_counter()
        logger.info("Resetting histogram: current values to NaN, max_values to -infinity.")

        self.current_values.fill(np.nan)
        self.max_values.fill(-np.inf)
        self._last_rendered_snapshot = None

        self._update_visual_elements()
        t_end = time.perf_counter()
        logger.debug("Reset Axes execution took: %.3f ms", (t_end - t_start) * 1000)

    @Slot(dict)
    def schedule_update(self, power_data: dict[str, Any]) -> None:
        if not self._is_visible:
            return
        self._pending_power_data = power_data
        if not self._update_timer.isActive():
            self._update_timer.start()

    def _parse_detector_values(self, detector_values: dict[str, Any]) -> np.ndarray:
        parsed_values: list[float] = []
        for key in self.detector_keys:
            raw_value = detector_values.get(key, np.nan)
            if raw_value is None or isinstance(raw_value, (bool, np.bool_)):
                parsed_values.append(np.nan)
                continue
            try:
                numeric_value = float(raw_value)
            except (TypeError, ValueError):
                parsed_values.append(np.nan)
                continue
            parsed_values.append(numeric_value if math.isfinite(numeric_value) else np.nan)
        return np.asarray(parsed_values, dtype=float)

    def _is_snapshot_dirty(self) -> bool:
        snapshot = self._last_rendered_snapshot
        if snapshot is None:
            return True
        prev_current, prev_max = snapshot
        return not (
            np.array_equal(self.current_values, prev_current, equal_nan=True)
            and np.array_equal(self.max_values, prev_max, equal_nan=True)
        )

    @Slot()
    def _process_pending_update(self) -> None:
        if self._update_timer.isActive():
            self._update_timer.stop()
        if self._pending_power_data is None:
            return

        data_to_process = self._pending_power_data
        self._pending_power_data = None

        if not isinstance(data_to_process, dict):
            logger.warning("HistogramWidget: Invalid power data type: %s", type(data_to_process))
            return

        try:
            detector_values_from_signal = data_to_process.get("detectors", {})
            if not isinstance(detector_values_from_signal, dict):
                logger.warning("HistogramWidget: Invalid detectors payload type: %s", type(detector_values_from_signal))
                return

            new_values_processed = self._parse_detector_values(detector_values_from_signal)
            self._update_values(new_values_processed)
            if self._is_snapshot_dirty():
                self._update_visual_elements()
        except Exception:
            logger.exception("HistogramWidget: Error processing histogram update")

    def _update_values(self, new_values_from_processing: np.ndarray) -> None:
        self.current_values = np.array(new_values_from_processing, dtype=float, copy=True)
        valid_to_update_max_mask = np.isfinite(self.current_values)
        if np.any(valid_to_update_max_mask):
            self.max_values[valid_to_update_max_mask] = np.maximum(
                self.max_values[valid_to_update_max_mask],
                self.current_values[valid_to_update_max_mask],
            )

    def _update_visual_elements(self) -> None:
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
            x_start_line, x_end_line = self._bar_positions[i]
            self._update_max_line(i, x_start_line, x_end_line, max_val)
            self._update_max_text(i, i, max_val)
            self._update_current_text(i, i, current_val)
        self._last_rendered_snapshot = (self.current_values.copy(), self.max_values.copy())
        self._update_y_axis_scale()

    def _update_max_line(self, i: int, x_start: float, x_end: float, max_val: float) -> None:
        if i < len(self.max_lines) and self.max_lines[i] is not None:
            if np.isfinite(max_val):
                self.max_lines[i].setData(x=[x_start, x_end], y=[max_val, max_val])
            else:
                self.max_lines[i].clear()
        else:
            logger.warning("Max line for index %d not properly initialized.", i)

    def _update_max_text(self, i: int, x_center: float, max_val: float) -> None:
        if i >= len(self.max_texts):
            return
        text_item = self.max_texts[i]
        if text_item is None:
            return
        if np.isfinite(max_val) and max_val > -90:
            text_item.setText(f"{max_val:.2f}")
            text_item.setAnchor((0.5, 1.0))
            text_item.setPos(x_center, max_val + self._value_label_gap_y())
            text_item.setVisible(True)
        else:
            text_item.setText("")
            text_item.setVisible(False)

    def _update_current_text(self, i: int, x_center: float, current_val: float) -> None:
        if i >= len(self.current_texts):
            return
        text_item = self.current_texts[i]
        if text_item is None:
            return
        if np.isfinite(current_val) and current_val > -90:
            text_item.setText(f"{current_val:.2f}")
            text_item.setAnchor((0.5, 0.0))
            text_item.setPos(x_center, current_val - self._value_label_gap_y())
            text_item.setVisible(True)
        else:
            text_item.setText("")
            text_item.setVisible(False)

    def _value_label_gap_y(self) -> float:
        if self.VALUE_LABEL_GAP_PX == 0:
            return 0.0
        view_box = self.plot_widget.getViewBox()
        if view_box.childTransform().determinant() == 0.0:
            return 0.0
        _pixel_width, pixel_height = view_box.viewPixelSize()
        if not np.isfinite(pixel_height) or pixel_height == 0:
            return 0.0
        return self.VALUE_LABEL_GAP_PX * abs(pixel_height)

    def _cached_text_font_height(self) -> float:
        dpr = float(self.devicePixelRatioF()) if shiboken6.isValid(self) else 1.0
        cache_key = (self.text_font.key(), dpr)
        if self._font_metrics_cache_key != cache_key or self._cached_font_metrics is None:
            self._font_metrics_cache_key = cache_key
            self._cached_font_metrics = QtGui.QFontMetricsF(self.text_font)
        return float(self._cached_font_metrics.height())

    def _reposition_value_texts(self, *_args: Any) -> None:
        gap_y = self._value_label_gap_y()
        for i, (max_text, current_text) in enumerate(zip(self.max_texts, self.current_texts, strict=True)):
            if max_text is not None and max_text.isVisible() and np.isfinite(self.max_values[i]):
                max_text.setPos(i, self.max_values[i] + gap_y)
            if current_text is not None and current_text.isVisible() and np.isfinite(self.current_values[i]):
                current_text.setPos(i, self.current_values[i] - gap_y)

    def _handle_view_box_resized(self, *_args: Any) -> None:
        self._update_y_axis_scale()
        self._reposition_value_texts()

    def _compute_y_axis_bounds(self, combined_finite_vals: np.ndarray) -> tuple[float, float]:
        y_min_data = float(np.min(combined_finite_vals))
        y_max_data = float(np.max(combined_finite_vals))
        data_range = y_max_data - y_min_data
        padding = max(2.0, data_range * 0.2) if data_range > 1e-6 else 2.0
        y_min_view = max(y_min_data - padding, self._LOW_SIGNAL_FLOOR)
        y_max_view = min(y_max_data + padding, self._HIGH_SIGNAL_CEILING)

        if y_max_view - y_min_view < 10.0:
            mid_point = (y_max_view + y_min_view) / 2.0
            y_min_view = max(mid_point - 5.0, self._LOW_SIGNAL_FLOOR)
            y_max_view = min(mid_point + 5.0, self._HIGH_SIGNAL_CEILING)

        view_height_px = self.plot_widget.getViewBox().sceneBoundingRect().height()
        rendered_label_height = max(
            (item.boundingRect().height() for item in (*self.max_texts, *self.current_texts) if item is not None),
            default=0.0,
        )
        label_height_px = max(self._cached_text_font_height(), rendered_label_height)
        label_reserve_px = label_height_px + self._VALUE_LABEL_EDGE_MARGIN_PX
        if np.isfinite(view_height_px) and view_height_px > 2 * label_reserve_px:
            base_span = y_max_view - y_min_view
            final_span = base_span / (1.0 - 2.0 * label_reserve_px / view_height_px)
            extra_span = final_span - base_span
            y_min_view -= extra_span / 2.0
            y_max_view += extra_span / 2.0
        return y_min_view, y_max_view

    def _update_y_axis_scale(self) -> None:
        try:
            finite_parts = [
                arr[np.isfinite(arr)] for arr in (self.current_values, self.max_values) if np.any(np.isfinite(arr))
            ]
            if not finite_parts:
                self.plot_widget.getViewBox().setYRange(-70, 10, padding=0)
                return
            combined_finite_vals = np.concatenate(finite_parts)
            y_min_view, y_max_view = self._compute_y_axis_bounds(combined_finite_vals)
            self.plot_widget.getViewBox().setYRange(y_min_view, y_max_view, padding=0)
        except Exception:
            logger.exception("Error updating y-axis scale")

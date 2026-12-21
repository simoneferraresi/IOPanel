"""Reusable PM5020 single-channel trace canvas with bounded NumPy ring storage and NaN-safe unit conversion."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pyqtgraph as pg
from PySide6.QtWidgets import QSizePolicy, QToolButton, QVBoxLayout, QWidget

from hardware.pm5020_types import PowerChannel
from logic.pm5020_units import convert_power_array
from ui.assets import ui_icon
from ui.plots.canvas import PlotCanvasHost, attach_clipped_curve
from ui.typography import pyqtgraph_title_style

_DEFAULT_SAVE_TRACES_TOOLTIP = "Save complete PM5020 recording (CH1 and CH2), not only this plot"


class PM5020ChannelTraceWidget(QWidget):
    """Single PM5020 channel power-vs-time plot with bounded contiguous history and dirty tracking."""

    def __init__(
        self,
        channel: PowerChannel,
        *,
        default_unit: str,
        color: str,
        max_points: int = 2400,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.setMinimumHeight(0)

        self.channel = channel
        self._max_points = max(1, int(max_points))
        self._times = np.empty(self._max_points, dtype=np.float64)
        self._powers_w = np.empty(self._max_points, dtype=np.float64)
        self._head = 0
        self._count = 0
        self._unit = default_unit
        self._rendered_unit = default_unit
        self._dirty = False
        self._last_window: tuple[float, float] | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.plot_host = PlotCanvasHost(self, controls_margins=(0, 0, 0, 0), controls_spacing=2)
        self.plot = self.plot_host.plot_widget
        self.plot_actions = self.plot_host.overlay_controls

        self.plot.setLabel("bottom", "Elapsed time", units="s", siPrefixEnableRanges=())
        self.plot.getAxis("bottom").enableAutoSIPrefix(False)
        self.plot.setLabel("left", "Optical power", units=default_unit, siPrefixEnableRanges=())
        self.plot.getAxis("left").enableAutoSIPrefix(False)
        self.plot.showGrid(x=True, y=True, alpha=0.2)
        self.plot.setTitle(f"CH{channel.value} Power vs Time", **pyqtgraph_title_style())
        self.curve = attach_clipped_curve(
            self.plot,
            pen=pg.mkPen(color, width=2),
            optimize_display=False,
        )

        self.clear_button = QToolButton(self.plot_host)
        self.clear_button.setObjectName(f"pm5020Ch{channel.value}ClearPlotButton")
        self.clear_button.setIcon(ui_icon("eraser.svg"))
        self.clear_button.setToolTip(
            f"Clear CH{channel.value} plot history, latest reading, and captured CH{channel.value} trace samples"
        )
        self.clear_button.setAccessibleName(f"Clear PM5020 channel {channel.value} plot")
        self.clear_button.setAutoRaise(True)
        self.clear_button.setFixedSize(28, 28)

        self.save_traces_button = QToolButton(self.plot_host)
        self.save_traces_button.setObjectName(f"pm5020Ch{channel.value}SaveTracesButton")
        self.save_traces_button.setIcon(ui_icon("save.svg"))
        self.save_traces_button.setToolTip(_DEFAULT_SAVE_TRACES_TOOLTIP)
        self.save_traces_button.setAccessibleName(f"Save PM5020 CH1 and CH2 traces from channel {channel.value} plot")
        self.save_traces_button.setAutoRaise(True)
        self.save_traces_button.setFixedSize(28, 28)
        self.save_traces_button.setEnabled(False)

        self.plot_host.add_overlay_control(self.clear_button)
        self.plot_host.add_overlay_control(self.save_traces_button)
        layout.addWidget(self.plot_host, stretch=1)

    @property
    def rendered_unit(self) -> str:
        """Unit currently rendered on the left optical-power axis."""
        return self._rendered_unit

    @rendered_unit.setter
    def rendered_unit(self, value: str) -> None:
        self._rendered_unit = value

    @property
    def point_count(self) -> int:
        """Number of raw watt samples retained in the bounded ring buffer."""
        return self._count

    @property
    def dirty(self) -> bool:
        """Whether buffered samples or unit state require a redraw."""
        return self._dirty

    def mark_dirty(self) -> None:
        """Mark this trace as needing redraw on the next coalesce tick."""
        self._dirty = True

    def add_action_widget(self, widget: QWidget, *, index: int | None = None) -> None:
        """Add or insert an auxiliary overlay control (such as the input filter button)."""
        self.plot_host.add_overlay_control(widget, index=index)

    def append_point(self, elapsed_s: float, power_w: float) -> None:
        """Append one ``(elapsed_s, power_w)`` sample into the bounded ring buffer."""
        if self._count < self._max_points:
            write_index = (self._head + self._count) % self._max_points
            self._count += 1
        else:
            write_index = self._head
            self._head = (self._head + 1) % self._max_points
        self._times[write_index] = float(elapsed_s)
        self._powers_w[write_index] = float(power_w)
        self._dirty = True

    def clear(self) -> None:
        """Discard all retained trace points and clear the rendered curve."""
        self._head = 0
        self._count = 0
        self._dirty = True
        self.curve.setData([], [])

    def set_unit(self, unit: str) -> None:
        """Update the target display unit and refresh the left axis label when changed."""
        self._unit = unit
        if unit != self._rendered_unit:
            self.plot.setLabel("left", "Optical power", units=unit, siPrefixEnableRanges=())
            self.plot.getAxis("left").enableAutoSIPrefix(False)
            self._rendered_unit = unit
            self._dirty = True

    def replace_rows(self, rows: Sequence[tuple[float, float]]) -> None:
        """Replace retained history with up to ``max_points`` trailing ``(elapsed_s, power_w)`` pairs."""
        trimmed = rows[-self._max_points :] if len(rows) > self._max_points else rows
        self._head = 0
        self._count = len(trimmed)
        for index, (elapsed_s, power_w) in enumerate(trimmed):
            self._times[index] = float(elapsed_s)
            self._powers_w[index] = float(power_w)
        self._dirty = True

    def _ordered_arrays(self) -> tuple[np.ndarray, np.ndarray]:
        if self._count == 0:
            empty = np.empty(0, dtype=np.float64)
            return empty, empty
        end = self._head + self._count
        if end <= self._max_points:
            return self._times[self._head : end], self._powers_w[self._head : end]
        tail_count = end - self._max_points
        times = np.concatenate((self._times[self._head :], self._times[:tail_count]))
        powers = np.concatenate((self._powers_w[self._head :], self._powers_w[:tail_count]))
        return times, powers

    def rows_snapshot(self) -> list[tuple[float, float]]:
        """Return a chronological list copy of all retained ``(elapsed_s, power_w)`` pairs."""
        times, powers = self._ordered_arrays()
        return list(zip(times.tolist(), powers.tolist(), strict=True))

    def redraw(
        self,
        elapsed_now: float,
        window_s: float,
        *,
        unit: str | None = None,
        force: bool = False,
    ) -> bool:
        """Render the visible time window using NaN-preserving vectorized unit conversion."""
        active_unit = self._unit if unit is None else unit
        if active_unit != self._rendered_unit:
            self.set_unit(active_unit)

        window_key = (float(elapsed_now), float(window_s))
        window_changed = self._last_window != window_key
        if not (force or self._dirty or window_changed):
            return False

        if self._count > 0:
            times, raw_powers = self._ordered_arrays()
            visible_mask = times >= (elapsed_now - window_s)
            if np.any(visible_mask):
                converted = convert_power_array(raw_powers[visible_mask], active_unit)
                self.curve.setData(times[visible_mask], converted, connect="finite")
            else:
                self.curve.setData([], [])
        elif force or self._dirty:
            self.curve.setData([], [])

        if window_changed or force:
            self.plot.setXRange(max(0.0, elapsed_now - window_s), max(window_s, elapsed_now))
            self._last_window = window_key
        self._dirty = False
        return True

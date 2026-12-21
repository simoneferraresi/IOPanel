"""Single-channel PM5020 controls widget composing ``PM5020ChannelTraceWidget``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from PySide6.QtCore import QSignalBlocker, QSize, Qt, Slot
from PySide6.QtGui import QDoubleValidator, QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from hardware.pm5020_types import ChannelConfig, PowerChannel, PowerReading
from logic.pm5020_presenter import (
    MAX_HISTORY_POINTS,
    POWER_RANGE_SCALES,
    convert_manual_range_text,
    format_watts_in_unit,
    parse_manual_range_watts,
    power_range_bounds_for_unit,
)
from logic.pm5020_units import DISPLAY_UNITS, format_power
from ui.assets import ui_icon
from ui.plots.pm5020_trace_view import PM5020ChannelTraceWidget
from ui.primitives.numeric_inputs import create_double_validator
from ui.typography import make_font, style_group_box_title


class PM5020ChannelControls(QGroupBox):
    """Channel settings and display; raw powers are always stored in watts."""

    def __init__(
        self,
        channel: PowerChannel,
        *,
        default_wavelength_nm: float,
        default_unit: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(f"CH{channel.value} — Optical Power", parent)
        style_group_box_title(self)
        self.setTitle("")
        self.channel = channel
        self._previous_range_unit_value = "mW"
        self._latest_power_w: float | None = None
        self._latest_timestamp: datetime | None = None

        layout = QVBoxLayout(self)
        layout.setSpacing(5)
        self._build_reading_row(layout, default_unit)
        self._build_settings_form(layout, default_wavelength_nm)
        self._build_trace_view(default_unit)
        self.unit.currentTextChanged.connect(self.refresh_reading)

    def _build_reading_row(self, layout: QVBoxLayout, default_unit: str) -> None:
        ch_num = self.channel.value
        self.enabled = QCheckBox(f"CH{ch_num}")
        self.enabled.setObjectName(f"pm5020Ch{ch_num}Enabled")
        self.enabled.setChecked(True)
        self.enabled.setFont(make_font("sans", 20, QFont.Weight.Bold))
        self.enabled.setToolTip("Include this sensor channel in configuration and monitoring")

        reading_row = QHBoxLayout()
        self._reading_row = reading_row
        reading_row.setSpacing(6)
        reading_row.addWidget(self.enabled, alignment=Qt.AlignmentFlag.AlignVCenter)
        reading_row.addStretch(1)

        self.reading_group = QWidget(self)
        self.reading_group.setObjectName(f"pm5020Ch{ch_num}ReadingGroup")
        reading_group_layout = QHBoxLayout(self.reading_group)
        reading_group_layout.setContentsMargins(0, 0, 0, 0)
        reading_group_layout.setSpacing(6)
        self.reading_label = QLabel("—")
        self.reading_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.reading_label.setFont(make_font("mono", 20, QFont.Weight.Bold))
        self.reading_label.setMinimumHeight(44)
        reading_group_layout.addWidget(self.reading_label)

        self.unit = QComboBox()
        self.unit.setObjectName(f"pm5020Ch{ch_num}DisplayUnit")
        self.unit.addItems(DISPLAY_UNITS)
        self.unit.setCurrentText(default_unit)
        self.unit.setToolTip("Display only; also selects this channel's plot Y-axis units")
        reading_group_layout.addWidget(self.unit)
        reading_row.addWidget(self.reading_group, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(reading_row)

    def _build_settings_form(self, layout: QVBoxLayout, default_wavelength_nm: float) -> None:
        ch_num = self.channel.value
        form = QGridLayout()
        form.setHorizontalSpacing(5)
        form.addWidget(QLabel("Wavelength (nm):"), 0, 0)
        self.wavelength = QLineEdit(f"{default_wavelength_nm:.1f}")
        self.wavelength.setObjectName(f"pm5020Ch{ch_num}Wavelength")
        self.wavelength.setValidator(
            create_double_validator(
                1.0,
                100000.0,
                17,
                self.wavelength,
                notation=QDoubleValidator.Notation.ScientificNotation,
            )
        )
        self.wavelength.setToolTip("Sensor-specific wavelength support is checked by the Thorlabs driver")
        self.wavelength.editingFinished.connect(self._format_wavelength_display)
        form.addWidget(self.wavelength, 0, 1, 1, 3)

        form.addWidget(QLabel("Power range:"), 1, 0)
        self.auto_range = QCheckBox("Auto")
        self.auto_range.setChecked(True)
        form.addWidget(self.auto_range, 1, 1)
        self.manual_range = QLineEdit("1")
        self.manual_range.setObjectName(f"pm5020Ch{ch_num}ManualRange")
        self.manual_range.setMinimumWidth(56)
        self.set_range_validator("mW")
        self.manual_range.setToolTip("Requested manual range. Physical SDK validates supported sensor ranges.")
        form.addWidget(self.manual_range, 1, 2)

        self.range_unit = QComboBox()
        self.range_unit.addItems(list(POWER_RANGE_SCALES))
        self.range_unit.setCurrentText("mW")
        form.addWidget(self.range_unit, 1, 3)
        self.auto_range.toggled.connect(self.manual_range.setDisabled)
        self.auto_range.toggled.connect(self.range_unit.setDisabled)
        self.range_unit.currentTextChanged.connect(self._change_range_unit)
        self.manual_range.setEnabled(False)
        self.range_unit.setEnabled(False)
        layout.addLayout(form)

    def _build_trace_view(self, default_unit: str) -> None:
        ch_num = self.channel.value
        color = "#1976d2" if self.channel is PowerChannel.CH1 else "#d95f02"
        self.trace_view = PM5020ChannelTraceWidget(
            self.channel,
            default_unit=default_unit,
            color=color,
            max_points=MAX_HISTORY_POINTS,
            parent=self,
        )
        self.plot = self.trace_view.plot
        self.curve = self.trace_view.curve
        self.plot_host = self.trace_view.plot_host
        self.plot_actions = self.trace_view.plot_actions
        self.clear_button = self.trace_view.clear_button
        self.save_traces_button = self.trace_view.save_traces_button

        self.input_filter = QToolButton(self.plot_host)
        self.input_filter.setObjectName(f"pm5020Ch{ch_num}InputFilterButton")
        self.input_filter.setCheckable(True)
        self.input_filter.setAutoRaise(True)
        self.input_filter.setIcon(ui_icon("filter-lowpass.svg"))
        self.input_filter.setToolTip(f"Toggle the PM5020 input filter / smoothing for CH{ch_num}")
        self.input_filter.setAccessibleName(f"Toggle PM5020 input filter for channel {ch_num}")
        self.input_filter.setIconSize(QSize(18, 18))
        self.input_filter.setFixedSize(28, 28)
        self.input_filter.setStyleSheet(
            "QToolButton:checked { background-color: #e3f2fd; border: 1px solid #1976d2; border-radius: 4px; }"
        )
        self.trace_view.add_action_widget(self.input_filter, index=1)

    @property
    def previous_range_unit(self) -> str:
        return self._previous_range_unit_value

    @previous_range_unit.setter
    def previous_range_unit(self, value: str) -> None:
        self._previous_range_unit_value = value

    @property
    def _previous_range_unit(self) -> str:
        return self._previous_range_unit_value

    @_previous_range_unit.setter
    def _previous_range_unit(self, value: str) -> None:
        self._previous_range_unit_value = value

    @property
    def rendered_left_unit(self) -> str:
        return self.trace_view.rendered_unit

    @rendered_left_unit.setter
    def rendered_left_unit(self, value: str) -> None:
        self.trace_view.rendered_unit = value

    @property
    def _rendered_left_unit(self) -> str:
        return self.trace_view.rendered_unit

    @_rendered_left_unit.setter
    def _rendered_left_unit(self, value: str) -> None:
        self.trace_view.rendered_unit = value

    @property
    def _rows(self) -> list[tuple[float, float]]:
        return self.trace_view.rows_snapshot()

    @_rows.setter
    def _rows(self, rows: Sequence[tuple[float, float]]) -> None:
        self.trace_view.replace_rows(rows)

    def set_range_validator(self, unit: str) -> None:
        """Bind a C-locale scientific-notation validator rejecting group separators for ``unit``."""
        bottom, top = power_range_bounds_for_unit(unit)
        validator = create_double_validator(
            bottom,
            top,
            17,
            self.manual_range,
            notation=QDoubleValidator.Notation.ScientificNotation,
        )
        self.manual_range.setValidator(validator)

    def _set_range_validator(self, unit: str) -> None:
        self.set_range_validator(unit)

    @Slot(str)
    def _change_range_unit(self, unit: str) -> None:
        """Change manual-range presentation without changing the physical range."""
        formatted = convert_manual_range_text(
            self.manual_range.text(),
            self._previous_range_unit_value,
            unit,
            acceptable_input=self.manual_range.hasAcceptableInput(),
        )
        self.set_range_validator(unit)
        with QSignalBlocker(self.manual_range):
            self.manual_range.setText(formatted)
        self._previous_range_unit_value = unit

    def manual_range_w(self) -> float:
        """Validate and return the channel's configured manual power range in watts."""
        return parse_manual_range_watts(
            self.manual_range.text(),
            self.range_unit.currentText(),
            channel_value=self.channel.value,
            acceptable_input=self.manual_range.hasAcceptableInput(),
        )

    def _manual_range_w(self) -> float:
        return self.manual_range_w()

    @Slot()
    def _format_wavelength_display(self) -> None:
        """Show at least one decimal, without silently rounding sensor settings."""
        if not self.wavelength.hasAcceptableInput():
            return
        value = float(self.wavelength.text())
        if value == round(value, 1):
            formatted = f"{value:.1f}"
            if self.wavelength.text() != formatted:
                self.wavelength.setText(formatted)

    def apply_preferences(self, prefs: Mapping[str, Any]) -> None:
        """Restore persisted channel presentation preferences without emitting change signals."""
        blockers = [
            QSignalBlocker(widget)
            for widget in (
                self.enabled,
                self.wavelength,
                self.auto_range,
                self.manual_range,
                self.range_unit,
                self.unit,
                self.input_filter,
            )
        ]
        self.enabled.setChecked(bool(prefs["enabled"]))
        self.wavelength.setText(repr(prefs["wavelength_nm"]))
        auto_range = bool(prefs["auto_range"])
        self.auto_range.setChecked(auto_range)
        range_unit = str(prefs["range_unit"])
        self.range_unit.setCurrentText(range_unit)
        self.previous_range_unit = range_unit
        self.set_range_validator(range_unit)
        self.manual_range.setText(format_watts_in_unit(float(prefs["power_range_w"]), range_unit))
        self.manual_range.setEnabled(not auto_range)
        self.range_unit.setEnabled(not auto_range)
        display_unit = str(prefs["display_unit"])
        self.unit.setCurrentText(display_unit)
        self.trace_view.set_unit(display_unit)
        self.input_filter.setChecked(bool(prefs["input_filter_enabled"]))
        del blockers

    def preferences_snapshot(self) -> dict[str, Any]:
        """Collect independently valid channel preferences without recording live instrument state."""
        try:
            config = self.channel_config()
        except ValueError:
            config = None
        wavelength = self._valid_wavelength_or_none()
        manual_range_w = config.power_range_w if config is not None else self._valid_manual_range_or_none()
        return {
            "enabled": self.enabled.isChecked(),
            "wavelength_nm": wavelength,
            "auto_range": self.auto_range.isChecked(),
            "power_range_w": manual_range_w,
            "range_unit": self.range_unit.currentText(),
            "display_unit": self.unit.currentText(),
            "input_filter_enabled": self.input_filter.isChecked(),
        }

    def _valid_wavelength_or_none(self) -> float | None:
        if not self.wavelength.hasAcceptableInput():
            return None
        try:
            candidate = float(self.wavelength.text())
        except (ValueError, OverflowError):
            return None
        return candidate if 1.0 <= candidate <= 100000.0 else None

    def _valid_manual_range_or_none(self) -> float | None:
        if not self.manual_range.hasAcceptableInput():
            return None
        try:
            candidate = self.manual_range_w()
        except (ValueError, OverflowError):
            return None
        return candidate if 1e-15 <= candidate <= 1e3 else None

    def set_controls_enabled(self, *, editable: bool, manual_enabled: bool, can_save_traces: bool) -> None:
        """Apply computed channel-level control availability flags."""
        self.save_traces_button.setEnabled(can_save_traces)
        for widget in (self.wavelength, self.auto_range, self.input_filter, self.enabled):
            widget.setEnabled(editable)
        self.manual_range.setEnabled(manual_enabled)
        self.range_unit.setEnabled(manual_enabled)
        self.unit.setEnabled(True)

    def set_input_filter_tooltip_status(self, status_suffix: str) -> None:
        """Update the input filter button tooltip to reflect pending or acknowledged configuration."""
        selected = "enabled" if self.input_filter.isChecked() else "disabled"
        self.input_filter.setToolTip(f"PM5020 input filter requested {selected}; {status_suffix}")

    def channel_config(self) -> ChannelConfig:
        if not self.wavelength.hasAcceptableInput():
            raise ValueError(f"CH{self.channel.value}: enter a valid wavelength in nm")
        manual_range = None if self.auto_range.isChecked() else self.manual_range_w()
        return ChannelConfig(
            wavelength_nm=float(self.wavelength.text()),
            auto_range=self.auto_range.isChecked(),
            power_range_w=manual_range,
            input_filter_enabled=self.input_filter.isChecked(),
        )

    def set_reading(self, reading: PowerReading, elapsed_s: float) -> None:
        self._latest_power_w = reading.power_w
        self._latest_timestamp = reading.acquired_at_utc
        self.trace_view.append_point(elapsed_s, reading.power_w)
        self.refresh_reading()

    @Slot()
    def refresh_reading(self) -> None:
        unit = self.unit.currentText()
        self.trace_view.set_unit(unit)
        if self._latest_power_w is not None:
            formatted = format_power(self._latest_power_w, unit)
            self.reading_label.setText(formatted.rsplit(" ", 1)[0] if formatted != "—" else formatted)

    def redraw(self, elapsed_now: float, window_s: float, *, force: bool = False) -> None:
        self.trace_view.redraw(elapsed_now, window_s, unit=self.unit.currentText(), force=force)

    def clear_history(self) -> None:
        self.trace_view.clear()
        self._latest_power_w = None
        self._latest_timestamp = None
        self.reading_label.setText("—")

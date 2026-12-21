"""Zero-hardware C-locale numeric validators and unit-coupled numeric input widgets."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import override

from PySide6.QtCore import QLocale, QObject, QSignalBlocker, Signal, Slot
from PySide6.QtGui import QDoubleValidator, QIntValidator
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLineEdit, QWidget

from logic.laser_power import (
    DEFAULT_MAX_LASER_POWER_MW,
    DEFAULT_MIN_LASER_POWER_MW,
    POWER_DISPLAY_DECIMALS,
    VALID_POWER_UNITS,
    PowerUnit,
    convert_display_power_text,
    normalize_power_unit,
    parse_laser_power_mw,
    power_bounds_for_unit,
)


def c_locale_no_group_sep() -> QLocale:
    """Return the C locale configured to reject thousands group separators."""
    locale = QLocale.c()
    locale.setNumberOptions(QLocale.NumberOption.RejectGroupSeparator)
    return locale


def create_double_validator(
    bottom: float,
    top: float,
    decimals: int,
    parent: QObject | None = None,
    *,
    notation: QDoubleValidator.Notation = QDoubleValidator.Notation.ScientificNotation,
) -> QDoubleValidator:
    """Create a C-locale ``QDoubleValidator`` rejecting group separators with configurable notation."""
    validator = QDoubleValidator(bottom, top, decimals, parent)
    validator.setNotation(notation)
    validator.setLocale(c_locale_no_group_sep())
    return validator


def create_int_validator(bottom: int, top: int, parent: QObject | None = None) -> QIntValidator:
    """Create a C-locale ``QIntValidator`` rejecting thousands group separators."""
    validator = QIntValidator(bottom, top, parent)
    validator.setLocale(c_locale_no_group_sep())
    return validator


class UnitCoupledNumericInput(QWidget):
    """Generic C-locale ``QLineEdit`` + ``QComboBox`` rebinding validator bounds and converting text on unit changes."""

    value_text_changed = Signal(str)
    editing_finished = Signal()
    unit_changed = Signal(str)

    def __init__(
        self,
        *,
        units: Sequence[str],
        initial_unit: str,
        bounds_for_unit: Callable[[str], tuple[float, float, int]],
        convert_text: Callable[[str, str, str], str | None],
        notation: QDoubleValidator.Notation = QDoubleValidator.Notation.ScientificNotation,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        unit_tuple = tuple(units)
        if not unit_tuple:
            raise ValueError("units must contain at least one unit")
        if initial_unit not in unit_tuple:
            raise ValueError(f"initial_unit {initial_unit!r} must be one of {unit_tuple!r}")

        self._units = unit_tuple
        self._bounds_for_unit = bounds_for_unit
        self._convert_text = convert_text
        self._notation = notation
        self._current_unit = initial_unit

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.line_edit = QLineEdit(self)
        self.unit_combo = QComboBox(self)
        self.unit_combo.addItems(list(self._units))
        self.unit_combo.setCurrentText(initial_unit)
        layout.addWidget(self.line_edit, stretch=1)
        layout.addWidget(self.unit_combo)

        self._apply_validator(initial_unit)
        self.line_edit.textChanged.connect(self.value_text_changed)
        self.line_edit.editingFinished.connect(self.editing_finished)
        self.unit_combo.currentTextChanged.connect(self._on_unit_changed)

    @property
    def unit(self) -> str:
        return self._current_unit

    def value_text(self) -> str:
        return self.line_edit.text()

    def has_acceptable_input(self) -> bool:
        return self.line_edit.hasAcceptableInput()

    def _apply_validator(self, unit: str) -> None:
        bottom, top, decimals = self._bounds_for_unit(unit)
        existing = self.line_edit.validator()
        if isinstance(existing, QDoubleValidator) and existing.parent() is self.line_edit:
            existing.setRange(bottom, top, decimals)
            existing.setNotation(self._notation)
            existing.setLocale(c_locale_no_group_sep())
            return
        validator = create_double_validator(bottom, top, decimals, self.line_edit, notation=self._notation)
        self.line_edit.setValidator(validator)

    def set_unit_without_conversion(self, unit: str) -> None:
        """Select ``unit`` and rebind validator bounds without converting the current text."""
        if unit not in self._units:
            raise ValueError(f"Unsupported unit {unit!r}; expected one of {self._units!r}")
        self._apply_validator(unit)
        self._current_unit = unit
        index = self.unit_combo.findText(unit)
        if index >= 0:
            with QSignalBlocker(self.unit_combo):
                self.unit_combo.setCurrentIndex(index)

    def set_value_without_conversion(self, text: str, unit: str) -> None:
        """Set unit and text together without triggering unit-toggle conversion."""
        self.set_unit_without_conversion(unit)
        self.line_edit.setText(text)

    @Slot(str)
    def _on_unit_changed(self, new_unit: str) -> None:
        if new_unit not in self._units:
            return
        previous_unit = self._current_unit
        self._apply_validator(new_unit)
        self._current_unit = new_unit
        if previous_unit != new_unit:
            current_text = self.line_edit.text()
            if current_text.strip():
                converted = self._convert_text(current_text, previous_unit, new_unit)
                if converted is not None and converted != current_text:
                    self.line_edit.setText(converted)
        self.unit_changed.emit(new_unit)


class LaserPowerInput(UnitCoupledNumericInput):
    """Pre-wired mW <-> dBm numeric input using canonical ``logic.laser_power`` bounds and conversions."""

    def __init__(
        self,
        initial_unit: PowerUnit = "mW",
        *,
        min_mw: float = DEFAULT_MIN_LASER_POWER_MW,
        max_mw: float = DEFAULT_MAX_LASER_POWER_MW,
        decimals: int = POWER_DISPLAY_DECIMALS,
        parent: QWidget | None = None,
    ) -> None:
        normalized = normalize_power_unit(initial_unit)
        self._min_mw = min_mw
        self._max_mw = max_mw
        self._decimals = decimals

        def _bounds(unit: str) -> tuple[float, float, int]:
            low, high = power_bounds_for_unit(unit, min_mw=self._min_mw, max_mw=self._max_mw)
            return (low, high, self._decimals)

        def _convert(text: str, from_unit: str, to_unit: str) -> str | None:
            return convert_display_power_text(
                text,
                from_unit,
                to_unit,
                decimals=self._decimals,
                min_mw=self._min_mw,
                max_mw=self._max_mw,
            )

        super().__init__(
            units=VALID_POWER_UNITS,
            initial_unit=normalized,
            bounds_for_unit=_bounds,
            convert_text=_convert,
            parent=parent,
        )

    @override
    def set_unit_without_conversion(self, unit: str) -> None:
        super().set_unit_without_conversion(normalize_power_unit(unit))

    @override
    def set_value_without_conversion(self, text: str, unit: str) -> None:
        super().set_value_without_conversion(text, normalize_power_unit(unit))

    def power_mw(self) -> float:
        """Validate and return the configured optical power in mW."""
        unit = self.unit_combo.currentText()
        text = self.line_edit.text()
        if not self.has_acceptable_input():
            raise ValueError(f"Laser power {text!r} {unit} is outside the allowed range or format.")
        return parse_laser_power_mw(text, unit, min_mw=self._min_mw, max_mw=self._max_mw)

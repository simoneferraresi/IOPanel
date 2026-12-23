"""Left-hand control stack for AlignmentPanel using shared LaserPowerInput."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6 import QtWidgets
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont, QIcon

from hardware.ct400_types import LaserInput
from logic import laser_power as lp
from logic.alignment_models import AlignmentAvailabilityState, format_map_points_summary, format_power_reading
from ui.primitives.numeric_inputs import LaserPowerInput, create_double_validator
from ui.primitives.styling import repolish_widget
from ui.typography import make_font, style_group_box_title

if TYPE_CHECKING:
    from logic.config_model import AppConfig

__all__ = ["ALIGNMENT_ACTION_BUTTON_STYLE", "AlignmentControlsWidget"]

ALIGNMENT_ACTION_BUTTON_STYLE = (
    "QPushButton#alignButton, QPushButton#mapButton { background-color: #2e7d32; color: white; }\n"
    'QPushButton#alignButton[running="true"], QPushButton#mapButton[running="true"], '
    "QPushButton#stopButton { background-color: #c62828; color: white; }\n"
    'QPushButton#alignButton:disabled, QPushButton#alignButton[running="true"]:disabled, '
    'QPushButton#mapButton:disabled, QPushButton#mapButton[running="true"]:disabled, '
    "QPushButton#stopButton:disabled { background-color: #e0e0e0; color: #888888; }\n"
)


def _hbox(*widgets: QtWidgets.QWidget) -> QtWidgets.QHBoxLayout:
    layout = QtWidgets.QHBoxLayout()
    for w in widgets:
        layout.addWidget(w)
    return layout


def _form_group(title: str) -> tuple[QtWidgets.QGroupBox, QtWidgets.QFormLayout]:
    group = QtWidgets.QGroupBox(title)
    style_group_box_title(group)
    form = QtWidgets.QFormLayout(group)
    form.setSpacing(5)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
    return group, form


def _action_btn(
    label: str, obj_name: str, icon: str, *, checkable: bool = False, tooltip: str = ""
) -> QtWidgets.QPushButton:
    btn = QtWidgets.QPushButton(label)
    btn.setObjectName(obj_name)
    btn.setStyleSheet(ALIGNMENT_ACTION_BUTTON_STYLE)
    btn.setIcon(QIcon(icon))
    btn.setMinimumHeight(35)
    if checkable:
        btn.setCheckable(True)
    if tooltip:
        btn.setToolTip(tooltip)
    return btn


class AlignmentControlsWidget(QtWidgets.QWidget):
    """Left-hand control groups, settings inputs, and status widgets for AlignmentPanel."""

    map_bounds_changed = Signal()

    def __init__(self, config: AppConfig | None = None, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        sd = config.scan_defaults if config is not None else None
        self._min_wl = sd.min_wavelength_nm if sd is not None else lp.DEFAULT_MIN_WAVELENGTH_NM
        self._max_wl = sd.max_wavelength_nm if sd is not None else lp.DEFAULT_MAX_WAVELENGTH_NM

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)
        cols = QtWidgets.QHBoxLayout()
        cols.setContentsMargins(0, 0, 0, 0)

        self.laser_group, self.align_group = self._build_laser_group(config), self._build_alignment_group()
        self.map_group, self.power_group = self._build_mapping_group(), self._build_power_group()
        for pair in ((self.laser_group, self.align_group), (self.map_group, self.power_group)):
            col = QtWidgets.QVBoxLayout()
            for grp in pair:
                col.addWidget(grp)
            col.addStretch()
            cols.addLayout(col)
        root.addLayout(cols)

        self.stop_operation_button = _action_btn("Stop Alignment", "stopButton", "icons:stop.svg")
        self.stop_operation_button.setEnabled(False)
        root.addWidget(self.stop_operation_button)

        for spin in self._map_spins:
            spin.valueChanged.connect(self.map_bounds_changed)
        self.butt_coupling_cb.toggled.connect(self.map_bounds_changed)
        self.map_left_radio.toggled.connect(self.map_bounds_changed)

    def _build_laser_group(self, config: AppConfig | None) -> QtWidgets.QGroupBox:
        group, form = _form_group("Laser Settings")
        sd = config.scan_defaults if config is not None else None
        unit: lp.PowerUnit = lp.normalize_power_unit(sd.power_unit) if sd is not None else "mW"
        wl_text = (
            lp.format_wavelength_nm(
                sd.safe_parking_wavelength, min_wavelength_nm=self._min_wl, max_wavelength_nm=self._max_wl
            )
            if sd is not None
            else str(lp.DEFAULT_SAFE_PARKING_WAVELENGTH_NM)
        )
        pwr_text = lp.format_power_for_unit(lp.laser_power_to_mw(sd.laser_power, unit), unit) if sd else "1.0"
        self.wavelength_input = QtWidgets.QLineEdit(wl_text)
        self.wavelength_input.setValidator(
            create_double_validator(self._min_wl, self._max_wl, lp.WAVELENGTH_DISPLAY_DECIMALS, self.wavelength_input)
        )
        form.addRow("Wavelength (nm):", self.wavelength_input)
        self.laser_power_input = LaserPowerInput(initial_unit=unit, parent=group)
        self.laser_power_input.set_value_without_conversion(pwr_text, unit)
        self.power_input, self.power_unit_combo = self.laser_power_input.line_edit, self.laser_power_input.unit_combo
        form.addRow("Power:", self.laser_power_input)
        self.input_port_combo = QtWidgets.QComboBox()
        for port in range(1, 5):
            self.input_port_combo.addItem(f"Port {port}", userData=port)
        if sd is not None and (idx := self.input_port_combo.findData(sd.input_port)) != -1:
            self.input_port_combo.setCurrentIndex(idx)
        form.addRow("Input Port:", self.input_port_combo)
        return group

    def _build_alignment_group(self) -> QtWidgets.QGroupBox:
        group, form = _form_group("Alignment Settings")
        self.iterations_spin = QtWidgets.QSpinBox(minimum=1, maximum=20, value=2)
        self.step_spin = QtWidgets.QDoubleSpinBox(minimum=10, maximum=1000, value=100)
        self.avg_spin = QtWidgets.QSpinBox(minimum=1, maximum=10, value=1)
        self.spiral_radius_spin = QtWidgets.QDoubleSpinBox(
            minimum=1.0, maximum=20.0, value=5.0, singleStep=0.5, suffix=" µm"
        )
        self.spiral_step_spin = QtWidgets.QDoubleSpinBox(
            minimum=0.1, maximum=2.0, value=0.5, singleStep=0.1, suffix=" µm"
        )
        form.addRow("Iterations:", self.iterations_spin)
        form.addRow("Step (nm):", self.step_spin)
        form.addRow("Avg. Samples/Pt:", self.avg_spin)
        form.addRow("Spiral Radius:", self.spiral_radius_spin)
        form.addRow("Spiral Step:", self.spiral_step_spin)
        self.butt_coupling_cb, self.top_coupling_cb = QtWidgets.QRadioButton("Butt"), QtWidgets.QRadioButton("Top")
        self.coupling_button_group = QtWidgets.QButtonGroup(group)
        self.coupling_button_group.setExclusive(True)
        self.coupling_button_group.addButton(self.butt_coupling_cb)
        self.coupling_button_group.addButton(self.top_coupling_cb)
        self.butt_coupling_cb.setChecked(True)
        form.addRow("Coupling:", _hbox(self.butt_coupling_cb, self.top_coupling_cb))
        tip_sp = "Recommended: Performs a wide search then a fine alignment."
        tip_ft = "Runs only the fine-tuning alignment from the current position."
        self.spiral_align_button = _action_btn(
            "Start Spiral Alignment", "alignButton", "icons:play.svg", tooltip=tip_sp
        )
        self.align_button = _action_btn(
            "Start Fine-Tune Only", "alignButton", "icons:play.svg", checkable=True, tooltip=tip_ft
        )
        form.addRow(self.spiral_align_button)
        form.addRow(self.align_button)
        return group

    def _build_mapping_group(self) -> QtWidgets.QGroupBox:
        group, form = _form_group("3D Mapping Settings")
        self.map_left_radio = QtWidgets.QRadioButton("Left Stage")
        self.map_right_radio = QtWidgets.QRadioButton("Right Stage")
        self.map_left_radio.setChecked(True)
        form.addRow("Target:", _hbox(self.map_left_radio, self.map_right_radio))
        self.x_min_spin = QtWidgets.QSpinBox(minimum=-5000, maximum=5000, value=-3000, singleStep=100)
        self.x_max_spin = QtWidgets.QSpinBox(minimum=-5000, maximum=5000, value=3000, singleStep=100)
        self.y_min_spin = QtWidgets.QSpinBox(minimum=-5000, maximum=5000, value=-3000, singleStep=100)
        self.y_max_spin = QtWidgets.QSpinBox(minimum=-5000, maximum=5000, value=3000, singleStep=100)
        self.x_step_spin = QtWidgets.QSpinBox(minimum=10, maximum=1000, value=500, singleStep=10)
        self.y_step_spin = QtWidgets.QSpinBox(minimum=10, maximum=1000, value=500, singleStep=10)
        self._map_spins = (self.x_min_spin, self.x_max_spin, self.x_step_spin) + (
            self.y_min_spin,
            self.y_max_spin,
            self.y_step_spin,
        )
        form.addRow("X Range (nm):", _hbox(self.x_min_spin, self.x_max_spin))
        form.addRow("Y Range (nm):", _hbox(self.y_min_spin, self.y_max_spin))
        form.addRow("Step X/Y (nm):", _hbox(self.x_step_spin, self.y_step_spin))
        self.map_points_label = QtWidgets.QLabel()
        form.addRow("Grid Points:", self.map_points_label)
        self.map_button = _action_btn("Generate 3D Map", "mapButton", "icons:play.svg", checkable=True)
        form.addRow(self.map_button)
        self.map_progress = QtWidgets.QProgressBar()
        self.map_progress.setVisible(False)
        self.map_progress.setTextVisible(True)
        self.map_progress.setFormat("%p%")
        form.addRow(self.map_progress)
        return group

    def _build_power_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("Live Status")
        style_group_box_title(group)
        box = QtWidgets.QVBoxLayout(group)
        self.status_label = QtWidgets.QLabel("Status: Idle")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.power_label = QtWidgets.QLabel("--.-- dBm")
        self.power_label.setFont(make_font("mono", 20, QFont.Weight.Bold))
        self.power_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.power_label.setMinimumHeight(60)
        self.power_bar = QtWidgets.QProgressBar()
        self.power_bar.setRange(-80, 0)
        self.power_bar.setValue(-80)
        self.power_bar.setTextVisible(False)
        for widget in (self.status_label, self.power_label, self.power_bar):
            box.addWidget(widget)
        return group

    def bind_to_panel(self, panel: object) -> None:
        for attr, value in vars(self).items():
            if not attr.startswith("_"):
                setattr(panel, attr, value)

    def apply_availability(self, state: AlignmentAvailabilityState) -> None:
        self.laser_group.setEnabled(state.laser_group_enabled)
        self.align_group.setEnabled(state.align_group_enabled)
        self.map_group.setEnabled(state.map_group_enabled)
        self.power_group.setEnabled(state.power_group_enabled)
        self.stop_operation_button.setEnabled(state.stop_button_enabled)
        self.stop_operation_button.setText(state.stop_button_text)

    def set_laser_power_input(self, value_text: str, unit: str) -> None:
        self.laser_power_input.set_value_without_conversion(value_text, unit)

    def get_laser_power_mw(self) -> float:
        return self.laser_power_input.power_mw()

    def validated_laser_settings(self) -> tuple[float, float, lp.PowerUnit, int]:
        if not self.wavelength_input.hasAcceptableInput():
            txt = self.wavelength_input.text()
            raise ValueError(f"Wavelength {txt!r} nm is outside allowed range [{self._min_wl:g}, {self._max_wl:g}] nm.")
        wl = lp.parse_wavelength_nm(
            self.wavelength_input.text(),
            min_wavelength_nm=self._min_wl,
            max_wavelength_nm=self._max_wl,
            field_name="Wavelength",
        )
        _ = self.get_laser_power_mw()
        unit = lp.normalize_power_unit(self.power_unit_combo.currentText())
        power = lp.parse_c_locale_float(self.power_input.text(), field_name=f"Laser power ({unit})")
        return (wl, power, unit, int(LaserInput(self.input_port_combo.currentData())))

    def _base_worker_kwargs(self) -> dict[str, Any]:
        wl, power, unit, port = self.validated_laser_settings()
        coupling = "butt" if self.butt_coupling_cb.isChecked() else "top"
        return {
            "laser_wavelength_nm": wl,
            "laser_power": power,
            "power_unit": unit,
            "input_port": port,
            "samples_per_point": self.avg_spin.value(),
            "settling_time_ms": 100,
            "coupling_type": coupling,
        }

    def spiral_bounds(self) -> tuple[float, float]:
        return (self.spiral_radius_spin.value(), self.spiral_step_spin.value())

    def begin_mapping_ui(self) -> None:
        self.set_button_running(self.map_button, True, "Stop Map")
        self.map_progress.setValue(0)
        self.map_progress.setVisible(True)

    def show_mapping_progress(self, percent: int, total_points: int) -> None:
        self.status_label.setText(f"Status: Mapping... ({percent}%)")
        self.map_progress.setValue(percent)
        self.map_progress.setFormat(f"{percent}% ({total_points} points)")

    def alignment_kwargs(self) -> dict[str, Any]:
        return {
            **self._base_worker_kwargs(),
            "iterations": self.iterations_spin.value(),
            "step_nm": self.step_spin.value(),
        }

    def mapping_kwargs(self) -> dict[str, Any]:
        x0, x1, xs, y0, y1, ys = self.map_bounds_tuple()
        stage = "left" if self.map_left_radio.isChecked() else "right"
        kw = self._base_worker_kwargs()
        kw.update(x_min_nm=x0, x_max_nm=x1, x_step_nm=xs, y_min_nm=y0, y_max_nm=y1, y_step_nm=ys, stage_to_map=stage)
        return kw

    def set_button_running(self, button: QtWidgets.QPushButton, running: bool, label: str) -> None:
        button.setText(label)
        button.setIcon(QIcon("icons:stop.svg" if running else "icons:play.svg"))
        repolish_widget(button, prop_name="running", value=running)

    def reset_action_buttons(self) -> None:
        self.spiral_align_button.setEnabled(True)
        for btn, idle in ((self.align_button, "Start Fine-Tune Only"), (self.map_button, "Generate 3D Map")):
            btn.setChecked(False)
            self.set_button_running(btn, False, idle)
            btn.setEnabled(True)

    def update_power_display(self, power: float) -> None:
        formatted = format_power_reading(power, min_dbm=self.power_bar.minimum(), max_dbm=self.power_bar.maximum())
        if formatted is not None:
            self.power_label.setText(formatted[0])
            self.power_bar.setValue(formatted[1])

    def map_bounds_tuple(self) -> tuple[int, int, int, int, int, int]:
        x0, x1, xs = self.x_min_spin.value(), self.x_max_spin.value(), self.x_step_spin.value()
        y0, y1, ys = self.y_min_spin.value(), self.y_max_spin.value(), self.y_step_spin.value()
        return (x0, x1, xs, y0, y1, ys)

    def update_map_points_summary(self, point_count: int | None, *, max_points: int) -> None:
        butt_left = self.butt_coupling_cb.isChecked() and self.map_left_radio.isChecked()
        self.map_points_label.setText(
            format_map_points_summary(point_count, butt_left=butt_left, max_points=max_points)
        )

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING
from weakref import WeakMethod

import numpy as np
from PySide6.QtCore import QLocale, QSignalBlocker, Qt, QThread, Signal, Slot
from PySide6.QtGui import QDoubleValidator, QFont, QIcon
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from hardware.alignment_worker import AlignmentSettings, AlignmentWorker, MappingSettings, SpiralSearchSettings
from hardware.ct400_types import LaserInput
from hardware.interfaces import AbstractCT400, CT400SafetyIssue
from hardware.piezo import PiezoController
from logic.laser_power import (
    DEFAULT_MAX_WAVELENGTH_NM,
    DEFAULT_MIN_WAVELENGTH_NM,
    DEFAULT_SAFE_PARKING_WAVELENGTH_NM,
    POWER_DISPLAY_DECIMALS,
    VALID_POWER_UNITS,
    WAVELENGTH_DISPLAY_DECIMALS,
    PowerUnit,
    convert_display_power_text,
    format_power_for_unit,
    format_wavelength_nm,
    laser_power_to_mw,
    normalize_power_unit,
    parse_c_locale_float,
    parse_laser_power_mw,
    parse_wavelength_nm,
    power_bounds_for_unit,
)
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from ui.alignment_colorbar import ColorBarWidget
from ui.typography import make_font, style_group_box_title

if TYPE_CHECKING:
    from config_model import AppConfig

logger = logging.getLogger("LabApp.AlignmentPanel")

ALIGNMENT_ACTION_BUTTON_STYLE = """
QPushButton#alignButton { background-color: #2e7d32; color: white; }
QPushButton#alignButton[running="true"] { background-color: #c62828; color: white; }
QPushButton#alignButton:disabled,
QPushButton#alignButton[running="true"]:disabled { background-color: #e0e0e0; color: #888888; }
QPushButton#mapButton { background-color: #2e7d32; color: white; }
QPushButton#mapButton[running="true"] { background-color: #c62828; color: white; }
QPushButton#mapButton:disabled,
QPushButton#mapButton[running="true"]:disabled { background-color: #e0e0e0; color: #888888; }
QPushButton#stopButton { background-color: #c62828; color: white; }
QPushButton#stopButton:disabled { background-color: #e0e0e0; color: #888888; }
"""

_ALIGNMENT_ACTION_BUTTON_MIN_HEIGHT = 35


def _c_locale_no_group_sep() -> QLocale:
    locale = QLocale.c()
    locale.setNumberOptions(QLocale.NumberOption.RejectGroupSeparator)
    return locale


class AlignmentPanel(QWidget):
    start_alignment_requested = Signal(object)
    start_mapping_requested = Signal(object)
    start_spiral_alignment_requested = Signal(object, object)
    alignment_safety_uncertain = Signal(object)
    operation_started = Signal()
    operation_finished = Signal()

    def __init__(
        self,
        ct400: AbstractCT400 | None,
        piezo_left: PiezoController | None,
        piezo_right: PiezoController | None,
        parent: QWidget | None = None,
        config: AppConfig | None = None,
    ):
        super().__init__(parent)
        # --- MODIFICATION: Store hardware, but don't use it yet ---
        self.ct400 = ct400
        self.piezo_left = piezo_left
        self.piezo_right = piezo_right
        self.config = config
        self._min_wavelength_nm = (
            config.scan_defaults.min_wavelength_nm if config is not None else DEFAULT_MIN_WAVELENGTH_NM
        )
        self._max_wavelength_nm = (
            config.scan_defaults.max_wavelength_nm if config is not None else DEFAULT_MAX_WAVELENGTH_NM
        )
        self._power_unit_value: PowerUnit = "mW"

        # --- MODIFICATION: These will be initialized later ---
        self.worker_thread: QThread | None = None
        self.alignment_worker: AlignmentWorker | None = None
        self._hardware_ready = False
        self._ct400_operation_state = "IDLE"
        self._active_mode: str | None = None
        self._stop_requested = False
        self._safety_quarantined = False
        self._last_safety_issue: CT400SafetyIssue | None = None
        self._start_authorizer: WeakMethod | None = None

        self._init_ui()
        # --- MODIFICATION: Don't initialize worker immediately ---
        # self._init_worker() # This is now called from set_hardware

        # --- MODIFICATION: Set initial state based on hardware availability ---
        self.set_hardware_ready(bool(ct400 and piezo_left and piezo_right))

    def _init_ui(self):
        """Initializes all UI elements to replicate the target design."""
        # Main layout of the panel: Controls on the left, Plot on the right
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(5, 5, 5, 5)
        main_layout.setSpacing(10)

        # --- Left Side: A single container for all controls ---
        controls_container = QWidget()
        controls_v_layout = QVBoxLayout(controls_container)
        controls_v_layout.setContentsMargins(0, 0, 0, 0)
        controls_v_layout.setSpacing(8)

        # --- Two-Column Layout Container ---
        columns_layout = QHBoxLayout()
        columns_layout.setContentsMargins(0, 0, 0, 0)

        # --- Left Column ---
        left_column_layout = QVBoxLayout()

        # Group 1.1: Laser Settings
        self.laser_group = QGroupBox("Laser Settings")
        style_group_box_title(self.laser_group)
        laser_form = QFormLayout()
        laser_form.setSpacing(5)
        laser_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        initial_power_unit: PowerUnit = (
            normalize_power_unit(self.config.scan_defaults.power_unit) if self.config is not None else "mW"
        )
        initial_wl_text = (
            format_wavelength_nm(
                self.config.scan_defaults.safe_parking_wavelength,
                min_wavelength_nm=self._min_wavelength_nm,
                max_wavelength_nm=self._max_wavelength_nm,
            )
            if self.config is not None
            else str(DEFAULT_SAFE_PARKING_WAVELENGTH_NM)
        )
        initial_power_text = (
            format_power_for_unit(
                laser_power_to_mw(self.config.scan_defaults.laser_power, initial_power_unit),
                initial_power_unit,
            )
            if self.config is not None
            else "1.0"
        )
        self.wavelength_input = QLineEdit(initial_wl_text)
        wavelength_validator = QDoubleValidator(
            self._min_wavelength_nm,
            self._max_wavelength_nm,
            WAVELENGTH_DISPLAY_DECIMALS,
            self.wavelength_input,
        )
        wavelength_validator.setLocale(_c_locale_no_group_sep())
        self.wavelength_input.setValidator(wavelength_validator)
        laser_form.addRow("Wavelength (nm):", self.wavelength_input)
        self.power_input = QLineEdit(initial_power_text)
        self.power_unit_combo = QComboBox()
        self.power_unit_combo.addItems(list(VALID_POWER_UNITS))
        self._set_power_unit_without_conversion(initial_power_unit)
        self.power_unit_combo.currentTextChanged.connect(self._on_power_unit_changed)
        laser_form.addRow("Power:", self._create_hbox(self.power_input, self.power_unit_combo))
        self.input_port_combo = QComboBox()
        for i in range(1, 5):
            self.input_port_combo.addItem(f"Port {i}", userData=i)
        if self.config is not None:
            port_idx = self.input_port_combo.findData(self.config.scan_defaults.input_port)
            if port_idx != -1:
                self.input_port_combo.setCurrentIndex(port_idx)
        self.input_port_combo.currentIndexChanged.connect(self._update_control_availability)
        laser_form.addRow("Input Port:", self.input_port_combo)
        self.laser_group.setLayout(laser_form)
        left_column_layout.addWidget(self.laser_group)

        # Group 1.2: Alignment Settings
        self.align_group = QGroupBox("Alignment Settings")
        style_group_box_title(self.align_group)
        align_form = QFormLayout()
        align_form.setSpacing(5)
        align_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.iterations_spin = QSpinBox(minimum=1, maximum=20, value=2)
        align_form.addRow("Iterations:", self.iterations_spin)
        self.step_spin = QDoubleSpinBox(minimum=10, maximum=1000, value=100)
        align_form.addRow("Step (nm):", self.step_spin)
        self.avg_spin = QSpinBox(minimum=1, maximum=10, value=1)
        align_form.addRow("Avg. Samples/Pt:", self.avg_spin)
        self.spiral_radius_spin = QDoubleSpinBox(minimum=1.0, maximum=20.0, value=5.0, singleStep=0.5, suffix=" µm")
        align_form.addRow("Spiral Radius:", self.spiral_radius_spin)
        self.spiral_step_spin = QDoubleSpinBox(minimum=0.1, maximum=2.0, value=0.5, singleStep=0.1, suffix=" µm")
        align_form.addRow("Spiral Step:", self.spiral_step_spin)
        self.butt_coupling_cb = QRadioButton("Butt")
        self.top_coupling_cb = QRadioButton("Top")
        self.coupling_button_group = QButtonGroup(self.align_group)
        self.coupling_button_group.setExclusive(True)
        self.coupling_button_group.addButton(self.butt_coupling_cb)
        self.coupling_button_group.addButton(self.top_coupling_cb)
        self.butt_coupling_cb.setChecked(True)
        align_form.addRow("Coupling:", self._create_hbox(self.butt_coupling_cb, self.top_coupling_cb))

        self.spiral_align_button = QPushButton("Start Spiral Alignment")
        self.spiral_align_button.setObjectName("alignButton")
        self.spiral_align_button.setStyleSheet(ALIGNMENT_ACTION_BUTTON_STYLE)
        self.spiral_align_button.setIcon(QIcon(":/icons/play.svg"))
        self.spiral_align_button.setMinimumHeight(_ALIGNMENT_ACTION_BUTTON_MIN_HEIGHT)
        self.spiral_align_button.setToolTip("Recommended: Performs a wide search then a fine alignment.")

        self.align_button = QPushButton("Start Fine-Tune Only")
        self.align_button.setCheckable(True)
        self.align_button.setObjectName("alignButton")
        self.align_button.setStyleSheet(ALIGNMENT_ACTION_BUTTON_STYLE)
        self.align_button.setIcon(QIcon(":/icons/play.svg"))
        self.align_button.setMinimumHeight(_ALIGNMENT_ACTION_BUTTON_MIN_HEIGHT)
        self.align_button.setToolTip("Runs only the fine-tuning alignment from the current position.")

        # Add both buttons to the form
        align_form.addRow(self.spiral_align_button)
        align_form.addRow(self.align_button)

        self.align_group.setLayout(align_form)
        left_column_layout.addWidget(self.align_group)
        left_column_layout.addStretch()

        # --- Right Column ---
        right_column_layout = QVBoxLayout()

        # Group 2.1: 3D Mapping Settings
        self.map_group = QGroupBox("3D Mapping Settings")
        style_group_box_title(self.map_group)
        map_form = QFormLayout()
        map_form.setSpacing(5)
        map_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.map_left_radio = QRadioButton("Left Stage")
        self.map_right_radio = QRadioButton("Right Stage")
        self.map_left_radio.setChecked(True)
        map_form.addRow("Target:", self._create_hbox(self.map_left_radio, self.map_right_radio))
        self.x_min_spin = QSpinBox(minimum=-5000, maximum=5000, value=-3000, singleStep=100)
        self.x_max_spin = QSpinBox(minimum=-5000, maximum=5000, value=3000, singleStep=100)
        map_form.addRow("X Range (nm):", self._create_hbox(self.x_min_spin, self.x_max_spin))
        self.y_min_spin = QSpinBox(minimum=-5000, maximum=5000, value=-3000, singleStep=100)
        self.y_max_spin = QSpinBox(minimum=-5000, maximum=5000, value=3000, singleStep=100)
        map_form.addRow("Y Range (nm):", self._create_hbox(self.y_min_spin, self.y_max_spin))
        self.x_step_spin = QSpinBox(minimum=10, maximum=1000, value=500, singleStep=10)
        self.y_step_spin = QSpinBox(minimum=10, maximum=1000, value=500, singleStep=10)
        map_form.addRow("Step X/Y (nm):", self._create_hbox(self.x_step_spin, self.y_step_spin))
        self.map_button = QPushButton("Generate 3D Map")
        self.map_button.setObjectName("mapButton")
        self.map_button.setStyleSheet(ALIGNMENT_ACTION_BUTTON_STYLE)
        self.map_button.setIcon(QIcon(":/icons/play.svg"))
        self.map_button.setCheckable(True)
        self.map_button.setMinimumHeight(_ALIGNMENT_ACTION_BUTTON_MIN_HEIGHT)
        map_form.addRow(self.map_button)
        self.map_progress = QProgressBar()
        self.map_progress.setVisible(False)
        self.map_progress.setTextVisible(True)
        self.map_progress.setFormat("%p%")
        map_form.addRow(self.map_progress)
        self.map_group.setLayout(map_form)
        right_column_layout.addWidget(self.map_group)

        # Group 2.2: Live Power
        self.power_group = QGroupBox("Live Status")
        style_group_box_title(self.power_group)
        power_box_layout = QVBoxLayout()

        # NEW: Status label
        self.status_label = QLabel("Status: Idle")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        power_box_layout.addWidget(self.status_label)

        self.power_label = QLabel("--.-- dBm")
        font = make_font("mono", 20, QFont.Weight.Bold)
        self.power_label.setFont(font)
        self.power_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.power_label.setMinimumHeight(60)
        power_box_layout.addWidget(self.power_label)

        # NEW: Power bar
        self.power_bar = QProgressBar()
        self.power_bar.setRange(-80, 0)  # Typical dBm range
        self.power_bar.setValue(-80)
        self.power_bar.setTextVisible(False)
        power_box_layout.addWidget(self.power_bar)

        self.power_group.setLayout(power_box_layout)
        right_column_layout.addWidget(self.power_group)

        right_column_layout.addStretch()

        # --- Assemble Columns ---
        columns_layout.addLayout(left_column_layout)
        columns_layout.addLayout(right_column_layout)
        controls_v_layout.addLayout(columns_layout)
        self.stop_operation_button = QPushButton("Stop Alignment")
        self.stop_operation_button.setObjectName("stopButton")
        self.stop_operation_button.setStyleSheet(ALIGNMENT_ACTION_BUTTON_STYLE)
        self.stop_operation_button.setIcon(QIcon(":/icons/stop.svg"))
        self.stop_operation_button.setMinimumHeight(_ALIGNMENT_ACTION_BUTTON_MIN_HEIGHT)
        self.stop_operation_button.setEnabled(False)
        controls_v_layout.addWidget(self.stop_operation_button)

        # --- Final Assembly ---
        main_layout.addWidget(controls_container)

        # Keep the plot area stable while the OpenGL renderer remains unloaded.
        self._plot3d_widget = None
        self._plot3d_initializing = False
        self._pending_mapping = None
        self._plot_host = QWidget(self)
        # The 3D visualizer yields vertical space before the alignment controls.
        self._plot_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self._plot_host_layout = QVBoxLayout(self._plot_host)
        self._plot_host_layout.setContentsMargins(0, 0, 0, 0)
        self._plot_placeholder = QLabel("Select Auto Alignment to initialize the 3D viewer")
        self._plot_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._plot_host_layout.addWidget(self._plot_placeholder)
        self.colorbar_widget = ColorBarWidget()
        main_layout.addWidget(self._plot_host, stretch=1)
        main_layout.addWidget(self.colorbar_widget)

        # --- Connect signals to slots ---
        self.align_button.clicked.connect(self.toggle_alignment)
        self.map_button.clicked.connect(self.toggle_mapping)
        self.spiral_align_button.clicked.connect(self.toggle_spiral_alignment)
        self.stop_operation_button.clicked.connect(self.request_stop)

        # --- NEW: Connect the plot's signal to the color bar's slot ---

    @property
    def plot3d_widget(self):
        """Create and retain the OpenGL plot on the GUI thread when first needed."""
        if self._plot3d_widget is None:
            if self._plot3d_initializing:
                return None

            widget = None
            self._plot3d_initializing = True
            self._plot_placeholder.setText("Select Auto Alignment to initialize the 3D viewer")
            try:
                widget = self._create_plot3d_widget()
                widget.colormap_updated.connect(self.colorbar_widget.update_colormap)
                if self._pending_mapping is not None:
                    x_coords, y_coords, z_grid, title = self._pending_mapping
                    widget.update_plot(x_coords, y_coords, z_grid)
                    widget.title_label.setText(title)
                self._plot_host_layout.removeWidget(self._plot_placeholder)
                self._plot_placeholder.hide()
                self._plot3d_widget = widget
                self._plot_host_layout.addWidget(widget)
                if self._pending_mapping is not None:
                    self._pending_mapping = None
            except Exception:
                if self._plot3d_widget is widget:
                    self._plot3d_widget = None
                if widget is not None:
                    self._plot_host_layout.removeWidget(widget)
                    widget.setParent(None)
                    widget.deleteLater()
                if self._plot_host_layout.indexOf(self._plot_placeholder) < 0:
                    self._plot_host_layout.addWidget(self._plot_placeholder)
                self._plot_placeholder.show()
                raise
            finally:
                self._plot3d_initializing = False
        return self._plot3d_widget

    def _create_plot3d_widget(self):
        """Factory seam for lifecycle tests; the production path imports OpenGL lazily."""
        from ui.plot_3d_widget import Plot3DWidget

        return Plot3DWidget(self._plot_host)

    def _discard_plot3d_widget(self):
        widget = self._plot3d_widget
        if widget is not None:
            self._plot_host_layout.removeWidget(widget)
            widget.setParent(None)
            widget.deleteLater()
            self._plot3d_widget = None
        self._plot_placeholder.show()

    def showEvent(self, event):
        super().showEvent(event)
        try:
            _ = self.plot3d_widget
        except Exception as exc:
            logger.exception("Could not initialize the 3D power map")
            self._discard_plot3d_widget()
            self._plot_placeholder.setText(f"3D viewer unavailable: {exc}. Select Auto Alignment to retry.")

    @Slot()
    def toggle_spiral_alignment(self):
        if not self._can_start_operation():
            return
        try:
            align_settings = self._alignment_settings()
            spiral_settings = SpiralSearchSettings(
                radius_um=self.spiral_radius_spin.value(),
                step_um=self.spiral_step_spin.value(),
            )
        except (ValueError, TypeError) as exc:
            QMessageBox.critical(self, "Invalid Input", f"Please check laser settings. Error: {exc}")
            return
        if self._claim_operation("spiral"):
            self._start_worker_operation(
                self.start_spiral_alignment_requested.emit,
                align_settings,
                spiral_settings,
            )

    def disable_all_buttons(self):
        """Compatibility helper that refreshes controls from current ownership."""
        self._update_control_availability()

    def _create_hbox(self, *widgets):
        """Helper to create a QHBoxLayout for a row, reducing boilerplate."""
        layout = QHBoxLayout()
        for widget in widgets:
            layout.addWidget(widget)
        return layout

    def set_hardware(
        self,
        ct400: AbstractCT400,
        piezo_left: PiezoController,
        piezo_right: PiezoController,
    ):
        """Bind the persistent worker to one current hardware tuple."""
        if self._active_mode is not None or self._ct400_operation_state == "ALIGNMENT":
            logger.warning("Ignoring alignment hardware replacement while an operation is active.")
            return
        same_hardware = self.ct400 is ct400 and self.piezo_left is piezo_left and self.piezo_right is piezo_right
        if same_hardware and self.worker_thread is not None and self.worker_thread.isRunning():
            self.set_hardware_ready(True)
            return

        self.set_hardware_ready(False)
        self._teardown_worker()
        if ct400 is not self.ct400:
            self._safety_quarantined = False
            self._last_safety_issue = None
        self.ct400 = ct400
        self.piezo_left = piezo_left
        self.piezo_right = piezo_right
        self._setup_worker_and_connections()
        self.set_hardware_ready(self.alignment_worker is not None and self.worker_thread is not None)

    def safety_issue(self) -> CT400SafetyIssue | None:
        """Return the active unconfirmed laser-disable safety issue, if any."""
        if self._last_safety_issue is not None:
            return self._last_safety_issue
        worker = self.alignment_worker
        return worker.safety_issue() if worker is not None else None

    def clear_safety_quarantine(self) -> None:
        """Clear panel-local and worker safe-state quarantine after explicit operator recovery."""
        self._safety_quarantined = False
        self._last_safety_issue = None
        if self.alignment_worker is not None:
            self.alignment_worker.clear_safety_issue()
        self._update_control_availability()

    def clear_hardware(self):
        """Detach current hardware while idle and leave controls unavailable."""
        if self._active_mode is not None or self._ct400_operation_state == "ALIGNMENT":
            logger.warning("Ignoring hardware clear while an alignment operation is active.")
            return
        self.set_hardware_ready(False)
        self._teardown_worker()
        self.ct400 = None
        self.piezo_left = None
        self.piezo_right = None
        self._active_mode = None

    def _teardown_worker(self):
        """Stop the idle persistent worker thread and release its bindings."""
        worker = self.alignment_worker
        thread = self.worker_thread
        if worker is not None:
            for signal, slot in (
                (self.start_alignment_requested, worker.run_alignment),
                (self.start_mapping_requested, worker.run_mapping),
                (self.start_spiral_alignment_requested, worker.run_spiral_alignment),
            ):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        if thread is not None:
            if thread.isRunning():
                thread.quit()
                thread.wait()
            self.worker_thread = None
        self.alignment_worker = None

    def set_hardware_ready(self, is_ready: bool):
        """Enables or disables the panel's controls."""
        self._hardware_ready = bool(is_ready)
        self._update_control_availability()

        if not is_ready:
            self.setToolTip("Hardware for alignment is not yet available or failed to initialize.")
        else:
            self.setToolTip("")

    def set_ct400_operation_state(self, state: str):
        self._ct400_operation_state = state
        self._update_control_availability()

    def set_start_authorizer(self, authorizer: Callable[[], bool]):
        """Set MainWindow's current CT400 authorization check for operation starts."""
        self._start_authorizer = WeakMethod(authorizer)
        self._update_control_availability()

    def _is_start_authorized(self) -> bool:
        authorizer = self._start_authorizer() if self._start_authorizer is not None else None
        if self._start_authorizer is not None and authorizer is None:
            return False
        try:
            return True if authorizer is None else bool(authorizer())
        except Exception:
            logger.exception("Alignment start authorization check failed; blocking operation.")
            return False

    def _update_control_availability(self):
        idle_ready = (
            self._hardware_ready
            and self._ct400_operation_state == "IDLE"
            and self._active_mode is None
            and not self._safety_quarantined
            and self._is_start_authorized()
        )
        # Keep local laser/input settings editable when a different port is
        # selected: authorization must block *starts*, not trap the port picker
        # inside its disabled parent group (making re-selection impossible).
        settings_editable = self._hardware_ready and self._ct400_operation_state == "IDLE" and self._active_mode is None
        self.laser_group.setEnabled(settings_editable)
        self.align_group.setEnabled(idle_ready)
        self.map_group.setEnabled(idle_ready)
        self.power_group.setEnabled(
            self._hardware_ready and not self._safety_quarantined and self._is_start_authorized()
        )
        alignment_owned = self._ct400_operation_state == "ALIGNMENT" and self._active_mode is not None
        self.stop_operation_button.setEnabled(alignment_owned and not self._stop_requested)
        self.stop_operation_button.setText(f"Stop {self._active_mode.title()}" if alignment_owned else "Stop Alignment")

    def _can_start_operation(self) -> bool:
        if (
            not self._hardware_ready
            or self._ct400_operation_state != "IDLE"
            or self._active_mode is not None
            or self._safety_quarantined
            or not self._is_start_authorized()
        ):
            return False
        try:
            return (
                self.alignment_worker is not None and self.worker_thread is not None and self.worker_thread.isRunning()
            )
        except RuntimeError:
            return False

    def _claim_operation(self, mode: str) -> bool:
        if not self._can_start_operation():
            return False
        self._active_mode = mode
        self._stop_requested = False
        self._last_safety_issue = None
        self.operation_started.emit()
        if self._ct400_operation_state != "ALIGNMENT":
            self._active_mode = None
            self._update_control_availability()
            return False
        self.alignment_worker.begin_operation()
        self._update_control_availability()
        return True

    def _start_worker_operation(self, emit_operation, *args):
        try:
            emit_operation(*args)
        except Exception as exc:
            logger.exception("Could not start alignment worker operation.")
            QMessageBox.critical(self, "Alignment Start Error", str(exc))
            self.alignment_worker.stop()
            self._active_mode = None
            self._stop_requested = False
            self.operation_finished.emit()

    def request_stop(self):
        if self._ct400_operation_state != "ALIGNMENT" or self._active_mode is None or self._stop_requested:
            return
        self._stop_requested = True
        self.status_label.setText(f"Status: Stopping {self._active_mode}…")
        self.alignment_worker.stop()
        self._update_control_availability()

    def _setup_worker_and_connections(self):
        """Creates the worker and thread, and connects signals."""
        if self.worker_thread is not None:
            # Already initialized
            return

        if not all([self.ct400, self.piezo_left, self.piezo_right]):
            logger.error("Cannot setup worker, hardware dependencies are missing.")
            return

        self.worker_thread = QThread(self)
        self.alignment_worker = AlignmentWorker(
            self.ct400,
            self.piezo_left,
            self.piezo_right,
            config=self.config,
        )
        self.alignment_worker.moveToThread(self.worker_thread)
        retire_worker_on_thread_finish(self.worker_thread, self.alignment_worker)
        self.worker_thread.finished.connect(self.worker_thread.deleteLater)

        # Connect signals
        self.start_alignment_requested.connect(self.alignment_worker.run_alignment)
        self.alignment_worker.progress_updated.connect(self.on_progress_update)
        self.alignment_worker.alignment_finished.connect(self.on_alignment_finished)
        self.alignment_worker.error_occurred.connect(self.on_worker_error)
        self.start_mapping_requested.connect(self.alignment_worker.run_mapping)
        self.start_spiral_alignment_requested.connect(self.alignment_worker.run_spiral_alignment)
        self.alignment_worker.mapping_progress.connect(self.on_mapping_progress)
        self.alignment_worker.mapping_finished.connect(self.on_mapping_finished)
        self.alignment_worker.safety_uncertain.connect(self._on_worker_safety_uncertain)
        self.alignment_worker.operation_finished.connect(self._on_worker_operation_finished)

        self.worker_thread.start()
        logger.info("Alignment worker and thread started successfully.")

    @Slot(bool)
    def toggle_alignment(self, checked):
        if checked:
            if not self._can_start_operation():
                self.align_button.setChecked(False)
                return
            try:
                settings = self._alignment_settings()
            except (ValueError, TypeError) as e:
                QMessageBox.critical(self, "Invalid Input", f"Please check laser settings. Error: {e}")
                self.align_button.setChecked(False)
                return

            if not self._claim_operation("fine alignment"):
                self.align_button.setChecked(False)
                return
            self.align_button.setText("Stop Alignment")
            self.align_button.setIcon(QIcon(":/icons/stop.svg"))
            self.align_button.setProperty("running", True)
            self._start_worker_operation(self.start_alignment_requested.emit, settings)
        else:
            if self._active_mode == "fine alignment":
                self.request_stop()
            else:
                self.align_button.setChecked(False)

        # Refresh the style
        self.align_button.style().unpolish(self.align_button)
        self.align_button.style().polish(self.align_button)

    @Slot(bool)
    def toggle_mapping(self, checked):
        """Starts or stops the power mapping process."""
        if checked:
            if not self._can_start_operation():
                self.map_button.setChecked(False)
                return
            try:
                laser_wavelength_nm, laser_power, power_unit, input_port = self._validated_laser_settings()
                settings = MappingSettings(
                    # NEW: Gather laser settings
                    laser_wavelength_nm=laser_wavelength_nm,
                    laser_power=laser_power,
                    power_unit=power_unit,
                    input_port=input_port,
                    # Existing mapping settings
                    x_min_nm=self.x_min_spin.value(),
                    x_max_nm=self.x_max_spin.value(),
                    x_step_nm=self.x_step_spin.value(),
                    y_min_nm=self.y_min_spin.value(),
                    y_max_nm=self.y_max_spin.value(),
                    y_step_nm=self.y_step_spin.value(),
                    samples_per_point=self.avg_spin.value(),
                    stage_to_map="left" if self.map_left_radio.isChecked() else "right",
                    settling_time_ms=100,
                )
            except (ValueError, TypeError) as e:
                QMessageBox.critical(self, "Invalid Input", f"Please check laser settings. Error: {e}")
                self.map_button.setChecked(False)
                self.map_progress.setVisible(False)
                return

            if not self._claim_operation("mapping"):
                self.map_button.setChecked(False)
                return
            self.map_button.setText("Stop Map")
            self.map_button.setIcon(QIcon(":/icons/stop.svg"))
            self.map_button.setProperty("running", True)
            self.map_progress.setValue(0)
            self.map_progress.setVisible(True)
            self._start_worker_operation(self.start_mapping_requested.emit, settings)
        else:
            if self._active_mode == "mapping":
                self.request_stop()
            else:
                self.map_button.setChecked(False)

        # Refresh the style
        self.map_button.style().unpolish(self.map_button)
        self.map_button.style().polish(self.map_button)

    def reset_buttons(self):
        """Helper to re-enable all action buttons to their idle state."""
        # Reset Spiral Alignment Button
        self.spiral_align_button.setEnabled(True)

        # Reset Fine-Tune Button
        self.align_button.setChecked(False)
        self.align_button.setText("Start Fine-Tune Only")
        self.align_button.setIcon(QIcon(":/icons/play.svg"))
        self.align_button.setProperty("running", False)
        self.align_button.style().unpolish(self.align_button)
        self.align_button.style().polish(self.align_button)
        self.align_button.setEnabled(True)

        # Reset Mapping Button
        self.map_button.setChecked(False)
        self.map_button.setText("Generate 3D Map")
        self.map_button.setIcon(QIcon(":/icons/play.svg"))
        self.map_button.setProperty("running", False)
        self.map_button.style().unpolish(self.map_button)
        self.map_button.style().polish(self.map_button)
        self.map_button.setEnabled(True)
        self._update_control_availability()

    def _configure_power_validator(self, unit: str) -> None:
        min_val, max_val = power_bounds_for_unit(unit)
        validator = QDoubleValidator(min_val, max_val, POWER_DISPLAY_DECIMALS, self.power_input)
        validator.setLocale(_c_locale_no_group_sep())
        self.power_input.setValidator(validator)

    def _set_power_unit_without_conversion(self, unit: str) -> None:
        normalized = normalize_power_unit(unit)
        self._configure_power_validator(normalized)
        self._power_unit_value = normalized
        idx = self.power_unit_combo.findText(normalized)
        if idx != -1:
            with QSignalBlocker(self.power_unit_combo):
                self.power_unit_combo.setCurrentIndex(idx)

    def set_laser_power_input(self, value_text: str, unit: str) -> None:
        """Set laser power unit and numeric text together without unit-toggle conversion."""
        self._set_power_unit_without_conversion(unit)
        self.power_input.setText(value_text)

    @Slot(str)
    def _on_power_unit_changed(self, new_unit: str) -> None:
        if new_unit not in VALID_POWER_UNITS:
            return
        normalized = normalize_power_unit(new_unit)
        previous_unit = self._power_unit_value
        self._configure_power_validator(normalized)
        self._power_unit_value = normalized
        if previous_unit == normalized:
            return
        current_text = self.power_input.text()
        if not current_text.strip():
            return
        converted = convert_display_power_text(current_text, previous_unit, normalized)
        if converted is not None and converted != current_text:
            self.power_input.setText(converted)

    def _get_laser_power_mw(self) -> float:
        unit = self.power_unit_combo.currentText()
        text = self.power_input.text()
        if not self.power_input.hasAcceptableInput():
            raise ValueError(f"Laser power {text!r} {unit} is outside the allowed range or format.")
        return parse_laser_power_mw(text, unit)

    def _validated_laser_settings(self) -> tuple[float, float, PowerUnit, int]:
        if not self.wavelength_input.hasAcceptableInput():
            raise ValueError(
                f"Wavelength {self.wavelength_input.text()!r} nm is outside allowed range "
                f"[{self._min_wavelength_nm:g}, {self._max_wavelength_nm:g}] nm."
            )
        wavelength_nm = parse_wavelength_nm(
            self.wavelength_input.text(),
            min_wavelength_nm=self._min_wavelength_nm,
            max_wavelength_nm=self._max_wavelength_nm,
            field_name="Wavelength",
        )
        # Enforce bounds and locale validity in mW before propagating raw display values.
        _ = self._get_laser_power_mw()
        power_unit = normalize_power_unit(self.power_unit_combo.currentText())
        laser_power = parse_c_locale_float(self.power_input.text(), field_name=f"Laser power ({power_unit})")
        input_port = int(LaserInput(self.input_port_combo.currentData()))
        return wavelength_nm, laser_power, power_unit, input_port

    def _alignment_settings(self) -> AlignmentSettings:
        laser_wavelength_nm, laser_power, power_unit, input_port = self._validated_laser_settings()
        return AlignmentSettings(
            laser_wavelength_nm=laser_wavelength_nm,
            laser_power=laser_power,
            power_unit=power_unit,
            input_port=input_port,
            iterations=self.iterations_spin.value(),
            step_nm=self.step_spin.value(),
            samples_per_point=self.avg_spin.value(),
            coupling_type="butt" if self.butt_coupling_cb.isChecked() else "top",
            settling_time_ms=100,
        )

    @Slot(object)
    def _on_worker_safety_uncertain(self, issue: CT400SafetyIssue):
        """Latch panel-local safe-state quarantine and escalate to MainWindow."""
        self._safety_quarantined = True
        self._last_safety_issue = issue
        self._update_control_availability()
        self.alignment_safety_uncertain.emit(issue)

    @Slot()
    def _on_worker_operation_finished(self):
        """Release panel-local state only after worker laser cleanup completed."""
        self._active_mode = None
        self._stop_requested = False
        self.status_label.setText("Status: Idle")
        self.reset_buttons()
        self.operation_finished.emit()

    @Slot(str, float, bool)
    def on_progress_update(self, message: str, power: float, is_final_for_axis: bool):
        """Updates the UI with progress from the alignment worker."""
        self.status_label.setText(f"Status: {message}")
        if power > -900:  # Filter out initial -999 values
            self.power_label.setText(f"{power:.2f} dBm")
            self.power_bar.setValue(int(power))
        logger.info(message)

    @Slot(str, float, float, object, object)
    def on_alignment_finished(
        self, status: str, initial_power: float, final_power: float, initial_positions: dict, final_positions: dict
    ):
        self.reset_buttons()  # This call is now valid
        self.status_label.setText("Status: Finishing laser cleanup…")

        if status == "Alignment successful" and initial_positions and final_positions:
            self.power_label.setText(f"{final_power:.2f} dBm")
            self.power_bar.setValue(int(final_power))

            gain = final_power - initial_power

            # --- CALCULATE DELTAS ---
            delta_lx = final_positions["left_x"] - initial_positions["left_x"]
            delta_ly = final_positions["left_y"] - initial_positions["left_y"]
            delta_rx = final_positions["right_x"] - initial_positions["right_x"]
            delta_ry = final_positions["right_y"] - initial_positions["right_y"]

            summary_text = f"""<b>Alignment Complete!</b><br><br>
            Status: {status}<br>
            Initial Power: {initial_power:.2f} dBm<br>
            Final Power: <b>{final_power:.2f} dBm</b><br>
            Total Gain: <font color='{"green" if gain >= 0 else "red"}'>{gain:+.2f} dB</font><br><br>
            <u>Final Voltages (V):</u><br>
            Left Stage:  X={final_positions["left_x"]:.2f} <font color='#666'>(Δ{delta_lx:+.2f})</font>, Y={final_positions["left_y"]:.2f} <font color='#666'>(Δ{delta_ly:+.2f})</font><br>
            Right Stage: X={final_positions["right_x"]:.2f} <font color='#666'>(Δ{delta_rx:+.2f})</font>, Y={final_positions["right_y"]:.2f} <font color='#666'>(Δ{delta_ry:+.2f})</font>
            """
            QMessageBox.information(self, "Alignment Summary", summary_text)
        else:
            QMessageBox.warning(self, "Alignment Stopped", f"Alignment finished with status: {status}")

    @Slot(int, int)
    def on_mapping_progress(self, percent: int, total_points: int):
        """Updates the mapping progress bar and status label."""
        self.status_label.setText(f"Status: Mapping... ({percent}%)")
        self.map_progress.setValue(percent)
        self.map_progress.setFormat(f"{percent}% ({total_points} points)")

    @Slot(object, object, object)
    def on_mapping_finished(self, x_coords, y_coords, z_power_grid):
        """Receives the completed map data, updates the plot, and resets the UI."""
        logger.info("Mapping finished. Updating 3D plot.")
        peak_power = z_power_grid.max()
        peak_indices = np.unravel_index(np.argmax(z_power_grid), z_power_grid.shape)
        peak_x = x_coords[peak_indices[0]]
        peak_y = y_coords[peak_indices[1]]
        title = f"Power Map (Peak: {peak_power:.3f} mW at X={peak_x:.2f}, Y={peak_y:.2f} \u00b5m)"
        snapshot = (
            np.array(x_coords, copy=True),
            np.array(y_coords, copy=True),
            np.array(z_power_grid, copy=True),
            title,
        )
        plot = getattr(self, "_plot3d_widget", None)
        pending_supported = hasattr(self, "_pending_mapping")
        if plot is None and pending_supported:
            self._pending_mapping = snapshot
        else:
            plot = plot if plot is not None else self.plot3d_widget
            if pending_supported:
                self._pending_mapping = snapshot
        render_failed = False
        if plot is not None:
            try:
                plot.update_plot(*snapshot[:3])
                plot.title_label.setText(title)
                if pending_supported:
                    self._pending_mapping = None
            except Exception as exc:
                render_failed = True
                logger.exception("Could not render the completed power map")
                if pending_supported:
                    self._discard_plot3d_widget()
                    self._plot_placeholder.setText(
                        f"Power map retained; 3D viewer unavailable: {exc}. Select Auto Alignment to retry."
                    )
        self.reset_buttons()
        self.status_label.setText("Status: Finishing laser cleanup…")
        self.map_progress.setVisible(False)
        message = (
            "Power map data is retained. Select Auto Alignment to retry the 3D viewer."
            if render_failed
            else "Power map has been generated."
        )
        QMessageBox.information(self, "Map Complete", message)

    @Slot(str)
    def on_worker_error(self, message: str):
        """Handles errors reported by the worker thread."""
        QMessageBox.critical(self, "Worker Error", message)
        self.status_label.setText("Status: Error!")
        self.map_progress.setVisible(False)
        self._update_control_availability()

    def cleanup(self):
        """Gracefully shuts down the worker thread."""
        if self._active_mode is not None or self._ct400_operation_state == "ALIGNMENT":
            self.request_stop()
            logger.warning("Alignment cleanup deferred until its CT400 operation has completed.")
            return False
        self._teardown_worker()
        return True

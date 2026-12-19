"""Standalone, independently operated PM5020 monitoring panel."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import override

import pyqtgraph as pg
from PySide6.QtCore import QCoreApplication, QLocale, QSignalBlocker, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent, QDoubleValidator, QFont, QHideEvent, QIcon, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from app_settings import AppSettings
from hardware.pm5020_types import ChannelConfig, PM5020State, PowerChannel, PowerReading
from logic.device_lease_registry import DeviceLeaseRegistry, DeviceRecoveryRequired, LeaseState
from logic.export_file_io import export_selected_formats, write_staged_csv_mat
from logic.export_task_lifecycle import ExportTaskLifecycle
from logic.pm5020_monitor import DISPLAY_UNITS, ConfigurationRequest, PM5020MonitorWorker, convert_power, format_power
from logic.pm5020_trace_export import (
    MAX_PM5020_TRACE_SAMPLES,
    PM5020TraceRecording,
    PM5020TraceSampleBuffer,
    build_pm5020_trace_export_from_columns,
    build_pm5020_trace_export_v1,
    default_pm5020_trace_export_name,
    derive_pm5020_trace_export_targets,
    validate_pm5020_trace_metadata,
)
from logic.power_monitor_export import PowerMonitorExportPayload
from logic.power_monitor_export_worker import PowerMonitorExportOutcome
from logic.task_runner import BaseWorker, TaskRunner
from ui.power_monitor_export_dialog import PowerMonitorExportDialog
from ui.typography import make_font, pyqtgraph_title_style, style_group_box_title
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

logger = logging.getLogger("LabApp.pm5020_panel")

HISTORY_SECONDS = (10, 30, 60, 300, 600)
MAX_HISTORY_POINTS = 2400
MAX_TRACE_SAMPLES = MAX_PM5020_TRACE_SAMPLES
POWER_RANGE_SCALES = {"W": 1.0, "mW": 1e-3, "µW": 1e-6, "nW": 1e-9}
_POWER_RANGE_EXPONENTS = {"W": 0, "mW": -3, "µW": -6, "nW": -9}
_DEFAULT_SAVE_TRACES_TOOLTIP = "Save complete PM5020 recording (CH1 and CH2), not only this plot"
_REDRAW_COALESCE_INTERVAL_MS = 20


class PM5020TraceExportWorker(BaseWorker):
    """Build and atomically write PM5020 CSV/MAT exports entirely off the GUI thread."""

    outcome = Signal(object)

    def __init__(
        self,
        payload_builder: Callable[[], PowerMonitorExportPayload],
        targets: dict[str, Path],
        confirmed_overwrites: frozenset[Path],
    ) -> None:
        super().__init__()
        self._payload_builder = payload_builder
        self._targets = dict(targets)
        self._confirmed_overwrites = confirmed_overwrites

    @Slot()
    @override
    def run(self) -> None:
        try:
            try:
                payload = self._payload_builder()
            except Exception as exc:  # noqa: BLE001  # Report validation/build errors cleanly to the GUI.
                logger.warning("PM5020 trace export payload build failed: %s", exc)
                self.outcome.emit(PowerMonitorExportOutcome((), (str(exc),)))
                return

            def write_format(name: str, destination: Path, overwrite_confirmed: bool) -> None:
                write_staged_csv_mat(
                    name,
                    destination,
                    payload,
                    overwrite_confirmed=overwrite_confirmed,
                    temp_prefix=".iopanel-monitor-",
                    error_context="PM5020",
                )

            saved, errors = export_selected_formats(
                self._targets,
                self._confirmed_overwrites,
                write_format,
                logger=logger,
                error_log_template="PM5020 %s export failed: %s",
            )
            self.outcome.emit(PowerMonitorExportOutcome(saved, errors))
        finally:
            self.finished.emit()


def _format_range_decimal(value: Decimal) -> str:
    """Format a positive manual range with bounded precision accepted by QDoubleValidator."""
    normalized = value.normalize()
    return f"{float(normalized):.12g}"


def _format_watts_in_unit(watts: float, unit: str) -> str:
    """Convert a watt float to an exact decimal string in ``unit`` without binary-float tails."""
    exponent = _POWER_RANGE_EXPONENTS[unit]
    watts_decimal = Decimal(f"{float(watts):.12g}")
    return _format_range_decimal(watts_decimal.scaleb(-exponent))


# Follow the existing CT400 monitor (blue) and Stop Alignment (red) controls.
PM5020_ACTION_BUTTON_STYLE = """
QPushButton#pm5020StartButton { background-color: #1976d2; color: white; }
QPushButton#pm5020StartButton:disabled { background-color: #e0e0e0; color: #888888; }
QPushButton#pm5020StopButton { background-color: #c62828; color: white; }
QPushButton#pm5020StopButton:disabled { background-color: #e0e0e0; color: #888888; }
"""


class PM5020ChannelControls(QGroupBox):
    """Channel settings and display; raw powers are always stored in watts."""

    def __init__(self, channel: PowerChannel, *, default_wavelength_nm: float, default_unit: str):
        super().__init__(f"CH{channel.value} — Optical Power")
        style_group_box_title(self)
        self.setTitle("")
        self.channel = channel
        self._rows: deque[tuple[float, float]] = deque(maxlen=MAX_HISTORY_POINTS)
        layout = QVBoxLayout(self)
        layout.setSpacing(5)

        self.enabled = QCheckBox(f"CH{channel.value}")
        self.enabled.setObjectName(f"pm5020Ch{channel.value}Enabled")
        self.enabled.setChecked(True)
        self.enabled.setFont(make_font("sans", 20, QFont.Weight.Bold))
        self.enabled.setToolTip("Include this sensor channel in configuration and monitoring")

        # A single compact row: [enabled CH1]  [reading] [unit].
        # The channel name uses Geist Sans and the measurement Geist Mono.
        reading_row = QHBoxLayout()
        self._reading_row = reading_row
        reading_row.setSpacing(6)
        reading_row.addWidget(self.enabled, alignment=Qt.AlignmentFlag.AlignVCenter)
        reading_row.addStretch(1)
        self.reading_group = QWidget(self)
        self.reading_group.setObjectName(f"pm5020Ch{channel.value}ReadingGroup")
        reading_group_layout = QHBoxLayout(self.reading_group)
        reading_group_layout.setContentsMargins(0, 0, 0, 0)
        reading_group_layout.setSpacing(6)
        self.reading_label = QLabel("—")
        self.reading_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.reading_label.setFont(make_font("mono", 20, QFont.Weight.Bold))
        self.reading_label.setMinimumHeight(44)
        reading_group_layout.addWidget(self.reading_label)
        self.unit = QComboBox()
        self.unit.setObjectName(f"pm5020Ch{channel.value}DisplayUnit")
        self.unit.addItems(DISPLAY_UNITS)
        self.unit.setCurrentText(default_unit)
        self.unit.setToolTip("Display only; also selects this channel's plot Y-axis units")
        reading_group_layout.addWidget(self.unit)
        reading_row.addWidget(self.reading_group, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(reading_row)

        form = QGridLayout()
        form.setHorizontalSpacing(5)
        form.addWidget(QLabel("Wavelength (nm):"), 0, 0)
        self.wavelength = QLineEdit(f"{default_wavelength_nm:.1f}")
        self.wavelength.setObjectName(f"pm5020Ch{channel.value}Wavelength")
        wavelength_validator = QDoubleValidator(1.0, 100000.0, 17, self.wavelength)
        wavelength_validator.setLocale(QLocale.c())
        self.wavelength.setValidator(wavelength_validator)
        self.wavelength.setToolTip("Sensor-specific wavelength support is checked by the Thorlabs driver")
        self.wavelength.editingFinished.connect(self._format_wavelength_display)
        form.addWidget(self.wavelength, 0, 1, 1, 3)

        form.addWidget(QLabel("Power range:"), 1, 0)
        self.auto_range = QCheckBox("Auto")
        self.auto_range.setChecked(True)
        form.addWidget(self.auto_range, 1, 1)
        self.manual_range = QLineEdit("1")
        self.manual_range.setObjectName(f"pm5020Ch{channel.value}ManualRange")
        self.manual_range.setMinimumWidth(56)
        self._set_range_validator("mW")
        self.manual_range.setToolTip("Requested manual range. Physical SDK validates supported sensor ranges.")
        form.addWidget(self.manual_range, 1, 2)
        self.range_unit = QComboBox()
        self.range_unit.addItems(list(POWER_RANGE_SCALES))
        self.range_unit.setCurrentText("mW")
        self._previous_range_unit = "mW"
        form.addWidget(self.range_unit, 1, 3)
        self.auto_range.toggled.connect(self.manual_range.setDisabled)
        self.auto_range.toggled.connect(self.range_unit.setDisabled)
        self.range_unit.currentTextChanged.connect(self._change_range_unit)
        self.manual_range.setEnabled(False)
        self.range_unit.setEnabled(False)

        self.input_filter = QToolButton()
        self.input_filter.setObjectName(f"pm5020Ch{channel.value}InputFilterButton")
        self.input_filter.setCheckable(True)
        self.input_filter.setAutoRaise(True)
        self.input_filter.setIcon(QIcon(":/icons/filter-lowpass.svg"))
        self.input_filter.setToolTip(f"Toggle the PM5020 input filter / smoothing for CH{channel.value}")
        self.input_filter.setAccessibleName(f"Toggle PM5020 input filter for channel {channel.value}")
        self.input_filter.setIconSize(QSize(18, 18))
        self.input_filter.setFixedSize(28, 28)
        self.input_filter.setStyleSheet(
            "QToolButton:checked { background-color: #e3f2fd; border: 1px solid #1976d2; border-radius: 4px; }"
        )
        layout.addLayout(form)

        self.plot = pg.PlotWidget(background="w")
        self.plot.setLabel("bottom", "Elapsed time", units="s", siPrefixEnableRanges=())
        self.plot.getAxis("bottom").enableAutoSIPrefix(False)
        self.plot.setLabel("left", "Optical power", units=default_unit, siPrefixEnableRanges=())
        self.plot.getAxis("left").enableAutoSIPrefix(False)
        self._rendered_left_unit = default_unit
        self.plot.showGrid(x=True, y=True, alpha=0.2)
        # The two traces may shrink below their former 155 px floor; the
        # adjacent channel controls remain the actual minimum-height bound.
        self.plot.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.plot.setTitle(f"CH{channel.value} Power vs Time", **pyqtgraph_title_style())
        self.curve = self.plot.plot(pen=pg.mkPen("#1976d2" if channel is PowerChannel.CH1 else "#d95f02", width=2))
        self.plot_host = QWidget()
        plot_layout = QGridLayout(self.plot_host)
        plot_layout.setContentsMargins(0, 0, 0, 0)
        plot_layout.addWidget(self.plot, 0, 0)
        self.plot_actions = QWidget(self.plot_host)
        actions_layout = QHBoxLayout(self.plot_actions)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(2)
        self.clear_button = QToolButton(self.plot_host)
        self.clear_button.setObjectName(f"pm5020Ch{channel.value}ClearPlotButton")
        self.clear_button.setIcon(QIcon(":/icons/eraser.svg"))
        self.clear_button.setToolTip(
            f"Clear CH{channel.value} plot history, latest reading, and captured CH{channel.value} trace samples"
        )
        self.clear_button.setAccessibleName(f"Clear PM5020 channel {channel.value} plot")
        self.clear_button.setAutoRaise(True)
        self.clear_button.setFixedSize(28, 28)
        actions_layout.addWidget(self.clear_button)
        actions_layout.addWidget(self.input_filter)
        self.save_traces_button = QToolButton(self.plot_host)
        self.save_traces_button.setObjectName(f"pm5020Ch{channel.value}SaveTracesButton")
        self.save_traces_button.setIcon(QIcon(":/icons/save.svg"))
        self.save_traces_button.setToolTip(_DEFAULT_SAVE_TRACES_TOOLTIP)
        self.save_traces_button.setAccessibleName(f"Save PM5020 CH1 and CH2 traces from channel {channel.value} plot")
        self.save_traces_button.setAutoRaise(True)
        self.save_traces_button.setFixedSize(28, 28)
        self.save_traces_button.setEnabled(False)
        actions_layout.addWidget(self.save_traces_button)
        plot_layout.addWidget(self.plot_actions, 0, 0, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)
        self.plot_actions.raise_()
        self.unit.currentTextChanged.connect(self.refresh_reading)
        self._latest_power_w: float | None = None
        self._latest_timestamp: datetime | None = None

    @Slot(str)
    def _change_range_unit(self, unit: str) -> None:
        """Change manual-range presentation without changing the physical range."""
        target_exponent = _POWER_RANGE_EXPONENTS[unit]
        if self.manual_range.hasAcceptableInput():
            try:
                current = Decimal(self.manual_range.text().strip())
                scaled = current.scaleb(_POWER_RANGE_EXPONENTS[self._previous_range_unit] - target_exponent)
                if not scaled.is_finite() or scaled <= 0:
                    scaled = Decimal("1e-3").scaleb(-target_exponent)
            except InvalidOperation:
                scaled = Decimal("1e-3").scaleb(-target_exponent)
        else:
            scaled = Decimal("1e-3").scaleb(-target_exponent)
        self._set_range_validator(unit)
        with QSignalBlocker(self.manual_range):
            self.manual_range.setText(_format_range_decimal(scaled))
        self._previous_range_unit = unit

    def _set_range_validator(self, unit: str) -> None:
        exponent = _POWER_RANGE_EXPONENTS[unit]
        bottom = float(Decimal("1e-15").scaleb(-exponent))
        top = float(Decimal("1e3").scaleb(-exponent))
        validator = QDoubleValidator(bottom, top, 17, self.manual_range)
        validator.setLocale(QLocale.c())
        self.manual_range.setValidator(validator)

    def _manual_range_w(self) -> float:
        if not self.manual_range.hasAcceptableInput():
            raise ValueError(f"CH{self.channel.value}: enter a valid manual power range")
        try:
            value = Decimal(self.manual_range.text().strip())
        except InvalidOperation as exc:
            raise ValueError(f"CH{self.channel.value}: enter a valid manual power range") from exc
        if not value.is_finite() or value <= 0:
            raise ValueError(f"CH{self.channel.value}: manual power range must be positive")
        return float(value.scaleb(_POWER_RANGE_EXPONENTS[self.range_unit.currentText()]))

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

    def channel_config(self) -> ChannelConfig:
        if not self.wavelength.hasAcceptableInput():
            raise ValueError(f"CH{self.channel.value}: enter a valid wavelength in nm")
        manual_range = None
        if not self.auto_range.isChecked():
            manual_range = self._manual_range_w()
        return ChannelConfig(
            wavelength_nm=float(self.wavelength.text()),
            auto_range=self.auto_range.isChecked(),
            power_range_w=manual_range,
            input_filter_enabled=self.input_filter.isChecked(),
        )

    def set_reading(self, reading: PowerReading, elapsed_s: float) -> None:
        self._latest_power_w = reading.power_w
        self._latest_timestamp = reading.acquired_at_utc
        self._rows.append((elapsed_s, reading.power_w))
        self.refresh_reading()

    @Slot()
    def refresh_reading(self) -> None:
        unit = self.unit.currentText()
        if unit != self._rendered_left_unit:
            self.plot.setLabel("left", "Optical power", units=unit, siPrefixEnableRanges=())
            self.plot.getAxis("left").enableAutoSIPrefix(False)
            self._rendered_left_unit = unit
        if self._latest_power_w is not None:
            formatted = format_power(self._latest_power_w, unit)
            self.reading_label.setText(formatted.rsplit(" ", 1)[0] if formatted != "—" else formatted)

    def redraw(self, elapsed_now: float, window_s: float) -> None:
        visible = [(x, y) for x, y in self._rows if x >= elapsed_now - window_s]
        unit = self.unit.currentText()
        if unit != self._rendered_left_unit:
            self.plot.setLabel("left", "Optical power", units=unit, siPrefixEnableRanges=())
            self.plot.getAxis("left").enableAutoSIPrefix(False)
            self._rendered_left_unit = unit
        if visible:
            times, raw_powers = zip(*visible, strict=True)
            powers = [convert_power(power, unit) for power in raw_powers]
            self.curve.setData(times, [float("nan") if power is None else power for power in powers], connect="finite")
        else:
            self.curve.setData([], [])
        # Keep both channel plots on the same elapsed-time window even if one is empty.
        self.plot.setXRange(max(0.0, elapsed_now - window_s), max(window_s, elapsed_now))

    def clear_history(self) -> None:
        self._rows.clear()
        self.curve.setData([], [])
        self._latest_power_w = None
        self._latest_timestamp = None
        self.reading_label.setText("—")


class PM5020Panel(QWidget):
    """PM5020 configuration, measurement, and plotting UI owned by one worker."""

    connection_status_changed = Signal(object, str)
    sync_quiesce_requested = Signal(int, int)
    sync_arm_requested = Signal(int, int, object, object, object)
    sync_triggers_delivered = Signal(int, int, int)
    sync_retrieve_requested = Signal(int, int)
    sync_cleanup_requested = Signal(int, int)
    sync_recovery_requested = Signal(bool)
    connect_requested = Signal(str, str, int)
    configure_requested = Signal(object)
    channels_requested = Signal(object)
    start_requested = Signal(int)
    pause_requested = Signal()
    resume_requested = Signal(int)
    interval_update_requested = Signal(int, int, int, int)
    stop_requested = Signal()
    disconnect_requested = Signal(int)
    recovery_confirm_requested = Signal(int, bool)
    shutdown_requested = Signal()
    shutdown_complete = Signal()
    shutdown_timeout = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        worker: PM5020MonitorWorker | None = None,
        backend_mode: str = "simulation",
        resource_name: str = "",
        wrapper_path: str = "",
        dll_path: str = "",
        wrapper_sha256: str = "",
        settings: AppSettings | None = None,
        lease_registry: DeviceLeaseRegistry | None = None,
        max_trace_samples: int = MAX_TRACE_SAMPLES,
    ):
        super().__init__(parent)
        if backend_mode not in {"physical", "simulation"}:
            raise ValueError(f"Unsupported PM5020 backend mode: {backend_mode!r}")
        self.backend_mode = backend_mode
        self.settings = settings
        self.resource_name = resource_name
        self._connection_request_pending = False
        self._connection_operation_started = False
        self._sync_active = False
        self._backend_state = PM5020State.DISCONNECTED
        self._activity = "Disconnected"
        self._configuration_applied = False
        self._configuration_dirty = True
        self._settings_revision = 0
        self._connection_generation = 0
        self._next_connection_generation = 0
        self._configuration_request_id = 0
        self._pending_configuration: tuple[int, int, int] | None = None
        self._monitor_session_id = 0
        self._interval_request_id = 0
        self._pending_interval_request: tuple[int, int, int] | None = None
        self._in_flight_interval_requests: dict[tuple[int, int, int], int] = {}
        self._resuming_interval_ms: int | None = None
        self._requested_interval_ms = 1000
        self._acknowledged_interval_ms = 1000
        self._starting_interval_ms = 1000
        self._monitor_session = False
        self._paused = False
        self._last_elapsed = 0.0
        # Compact bounded ring buffer for exportable readings (capped to prevent
        # unbounded long-session RAM growth and cleared on Clear Plot / new start).
        self._max_trace_samples = max_trace_samples
        self._trace_samples: PM5020TraceSampleBuffer | list[tuple[PowerReading, float]] = PM5020TraceSampleBuffer(
            maxlen=max_trace_samples
        )
        self._trace_overflow_warned = False
        self._last_save_tooltip_dropped: int | None = None
        self._trace_configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()
        self._pending_start_configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()
        self._trace_started_at_utc: datetime | None = None
        self._trace_completed_at_utc: datetime | None = None
        self._trace_recording_active = False
        self._trace_initial_poll_ms = 1000
        self._trace_final_poll_ms = 1000
        self._trace_session_generation = 0
        self._saved_trace_generation: int | None = None
        self._export_trace_generation: int | None = None
        self._trace_export_lifecycle = ExportTaskLifecycle[PowerMonitorExportOutcome](self)
        self._pm_owner_retired = False
        self._shutdown_requested = False
        self._shutdown_dispatched = False
        self._shutdown_complete = False
        self._pending_widget_close = False
        self._thread_started = False
        self._redraw_pending = True
        self._icon_play = QIcon(":/icons/play.svg")
        self._icon_pause = QIcon(":/icons/pause.svg")
        self._icon_stop = QIcon(":/icons/stop.svg")
        self._pause_button_shows_resume: bool | None = None
        self._redraw_timer = QTimer(self)
        self._redraw_timer.setSingleShot(True)
        self._redraw_timer.setInterval(_REDRAW_COALESCE_INTERVAL_MS)
        self._redraw_timer.timeout.connect(self._flush_pending_redraw)
        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setSingleShot(True)
        self._shutdown_timer.setInterval(5000)
        self._shutdown_timer.timeout.connect(self._on_shutdown_timeout)
        self._configuration_timer = QTimer(self)
        self._configuration_timer.setSingleShot(True)
        self._configuration_timer.setInterval(120)
        self._configuration_timer.timeout.connect(self._request_automatic_configuration)

        self.worker = (
            worker
            if worker is not None
            else PM5020MonitorWorker(
                wrapper_path=wrapper_path or None,
                dll_path=dll_path or None,
                wrapper_sha256=wrapper_sha256 or None,
            )
        )
        if lease_registry is not None:
            self.worker.bind_lease_registry(lease_registry)
        if self.backend_mode == "simulation":
            self.worker.allow_simulated_sync()
        self.task = TaskRunner(self.worker, auto_start_run=False)
        # Keep an unstarted runner panel-owned so closing/destroying an unused
        # PM5020 tab never leaks a QCoreApplication child while preserving live
        # wrapper validity while the panel exists; reparent to QCoreApplication
        # on start() for thread retirement.
        self.task.setParent(self)
        self.task.worker_thread.setObjectName("PM5020-monitor")
        self.task.worker_thread.started.connect(self.worker.initialize)
        self.worker.instrument_state.connect(self._on_instrument_state)
        self.worker.activity_state.connect(self._on_activity_state)
        self.worker.connection_generation_changed.connect(self._on_connection_generation_changed)
        self.worker.reading_ready.connect(self._on_reading)
        self.worker.error_occurred.connect(self._show_error)
        self.task.worker_thread.finished.connect(self._on_thread_finished, Qt.ConnectionType.QueuedConnection)
        self.worker.configuration_result.connect(self._on_configuration_result)
        self.worker.monitoring_started.connect(self._on_monitoring_started)
        self.worker.monitor_interval_result.connect(self._on_monitor_interval_result)
        self.worker.recovery_completed.connect(self._on_recovery_completed)
        self._set_request_connections()

        # Match the Wavelength Scan and Power Monitor tabs: settings on the left,
        # visualization on the right. Only settings scroll in a shallow splitter.
        root = QHBoxLayout(self)
        root.setContentsMargins(5, 5, 5, 5)
        root.setSpacing(10)
        # Match CT400ControlPanel's plain QWidget + QVBoxLayout structure.
        # No scroll container or custom background palette: Fusion draws the
        # same native group surfaces and label backgrounds as Wavelength Scan.
        self.controls_panel = QWidget(self)
        self.controls_panel.setObjectName("pm5020ControlsContent")
        self.controls_panel.setMinimumWidth(320)
        self.controls_panel.setMaximumWidth(400)
        layout = QVBoxLayout(self.controls_panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # Connection ownership and backend mode live in the Instruments menu
        # and permanent status bar.
        mode_text = "Simulation — readings are simulated" if backend_mode == "simulation" else "Physical PM5020"
        self.mode_label = QLabel(mode_text)
        self.mode_label.setObjectName("pm5020BackendModeLabel")
        self.mode_label.hide()
        self.error_label = QLabel("")
        self.error_label.setObjectName("pm5020ErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #b71c1c;")
        self.error_label.hide()
        layout.addWidget(self.error_label)
        self.confirm_recovery_button = QPushButton("Confirm PM5020 Recovery")
        self.confirm_recovery_button.setObjectName("pm5020ConfirmRecoveryButton")
        self.confirm_recovery_button.setToolTip(
            "Confirm that the PM5020 has been verified or reset externally and release quarantine"
        )
        self.confirm_recovery_button.setEnabled(False)
        self.confirm_recovery_button.hide()
        self.confirm_recovery_button.clicked.connect(self.prompt_operator_recovery)
        layout.addWidget(self.confirm_recovery_button)

        self.ch1 = PM5020ChannelControls(PowerChannel.CH1, default_wavelength_nm=1550.0, default_unit="mW")
        self.ch2 = PM5020ChannelControls(PowerChannel.CH2, default_wavelength_nm=775.0, default_unit="nW")
        layout.addWidget(self.ch1)
        layout.addWidget(self.ch2)

        controls = QGroupBox("Operation")
        controls.setObjectName("pm5020OperationGroup")
        style_group_box_title(controls)
        controls_layout = QGridLayout(controls)
        self.interval = QLineEdit("1")
        self.interval.setObjectName("pm5020UpdateInterval")
        self.interval.setMinimumWidth(56)
        interval_validator = QDoubleValidator(0.25, 5.0, 3, self.interval)
        interval_validator.setLocale(QLocale.c())
        self.interval.setValidator(interval_validator)
        self.interval.setToolTip(
            "Requested polling interval; actual acquisition rate depends on USB/instrument latency"
        )
        self.interval_unit = QComboBox()
        self.interval_unit.addItems(("ms", "s"))
        self.interval_unit.setCurrentText("s")
        self._previous_interval_unit = "s"
        self.interval_unit.setFixedWidth(58)
        self.interval_unit.currentTextChanged.connect(self._change_interval_unit)
        self.interval.editingFinished.connect(self._interval_edit_finished)
        self.history = QComboBox()
        for seconds in HISTORY_SECONDS:
            label = f"{seconds} s" if seconds < 60 else f"{seconds // 60} min"
            self.history.addItem(label, seconds)
        self.start_button = QPushButton("Start")
        self.start_button.setObjectName("pm5020StartButton")
        self.start_button.setStyleSheet(PM5020_ACTION_BUTTON_STYLE)
        self.start_button.setIcon(self._icon_play)
        self.start_button.setMinimumHeight(35)
        self.pause_resume_button = QPushButton("Pause")
        self.pause_resume_button.setObjectName("pm5020PauseResumeButton")
        self.pause_resume_button.setIcon(self._icon_pause)
        self.pause_resume_button.setMinimumHeight(35)
        self.stop_button = QPushButton("Stop")
        self.stop_button.setObjectName("pm5020StopButton")
        self.stop_button.setStyleSheet(PM5020_ACTION_BUTTON_STYLE)
        self.stop_button.setIcon(self._icon_stop)
        self.stop_button.setMinimumHeight(35)
        for button in (self.start_button, self.pause_resume_button, self.stop_button):
            button.setEnabled(False)
        controls_layout.addWidget(QLabel("Update every:"), 0, 0)
        update_row = QHBoxLayout()
        update_row.addWidget(self.interval, stretch=1)
        update_row.addWidget(self.interval_unit)
        controls_layout.addLayout(update_row, 0, 1)
        controls_layout.addWidget(QLabel("Plot history:"), 1, 0)
        controls_layout.addWidget(self.history, 1, 1)
        actions_layout = QHBoxLayout()
        actions_layout.addWidget(self.start_button, stretch=1)
        actions_layout.addWidget(self.pause_resume_button, stretch=1)
        actions_layout.addWidget(self.stop_button, stretch=1)
        controls_layout.addLayout(actions_layout, 2, 0, 1, 2)
        layout.addWidget(controls)
        layout.addStretch(1)
        root.addWidget(self.controls_panel, stretch=0)

        self.plot_container = QWidget()
        self.plot_container.setObjectName("pm5020PlotsContainer")
        plots = QVBoxLayout(self.plot_container)
        plots.setContentsMargins(0, 0, 0, 0)
        plots.setSpacing(6)
        plots.addWidget(self.ch1.plot_host, stretch=1)
        plots.addWidget(self.ch2.plot_host, stretch=1)
        root.addWidget(self.plot_container, stretch=1)

        self.start_button.clicked.connect(self._start)
        self.pause_resume_button.clicked.connect(self._toggle_pause_resume)
        self.stop_button.clicked.connect(self.stop_requested)
        self.ch1.save_traces_button.clicked.connect(self._save_traces)
        self.ch2.save_traces_button.clicked.connect(self._save_traces)
        self.ch1.clear_button.clicked.connect(lambda: self._clear_channel(self.ch1))
        self.ch2.clear_button.clicked.connect(lambda: self._clear_channel(self.ch2))
        self.history.currentIndexChanged.connect(self._redraw)
        self.interval.textChanged.connect(self._interval_text_changed)
        self.interval_unit.currentTextChanged.connect(self._update_controls)
        for channel in (self.ch1, self.ch2):
            channel.wavelength.textChanged.connect(self._configuration_input_changed)
            channel.wavelength.editingFinished.connect(self._configuration_edited)
            channel.auto_range.toggled.connect(self._configuration_edited)
            channel.manual_range.textChanged.connect(self._configuration_input_changed)
            channel.manual_range.editingFinished.connect(self._configuration_edited)
            channel.input_filter.toggled.connect(self._configuration_edited)
            channel.enabled.toggled.connect(self._configuration_edited)
            channel.range_unit.currentTextChanged.connect(self._configuration_edited)
            channel.unit.currentTextChanged.connect(lambda _text: self._redraw())
        if settings is not None:
            self._restore_preferences(settings)
        self._redraw()
        self._update_controls()

    def _restore_preferences(self, settings: AppSettings) -> None:
        """Restore presentation controls without queuing hardware configuration."""
        channels = [self.ch1, self.ch2]
        values = [settings.pm5020_channel_preferences(1), settings.pm5020_channel_preferences(2)]
        if not any(item["enabled"] for item in values):
            # The application requires one selected channel before connection.
            # Recover predictably from stale or manually corrupted preferences.
            values[0]["enabled"] = True
        for controls, prefs in zip(channels, values, strict=True):
            blockers = [
                QSignalBlocker(widget)
                for widget in (
                    controls.enabled,
                    controls.wavelength,
                    controls.auto_range,
                    controls.manual_range,
                    controls.range_unit,
                    controls.unit,
                    controls.input_filter,
                )
            ]
            controls.enabled.setChecked(prefs["enabled"])
            controls.wavelength.setText(repr(prefs["wavelength_nm"]))
            controls.auto_range.setChecked(prefs["auto_range"])
            range_unit = prefs["range_unit"]
            controls.range_unit.setCurrentText(range_unit)
            controls._previous_range_unit = range_unit
            controls._set_range_validator(range_unit)
            controls.manual_range.setText(_format_watts_in_unit(prefs["power_range_w"], range_unit))
            controls.manual_range.setEnabled(not prefs["auto_range"])
            controls.range_unit.setEnabled(not prefs["auto_range"])
            controls.unit.setCurrentText(prefs["display_unit"])
            controls.plot.setLabel("left", "Optical power", units=prefs["display_unit"], siPrefixEnableRanges=())
            controls.plot.getAxis("left").enableAutoSIPrefix(False)
            controls._rendered_left_unit = prefs["display_unit"]
            controls.input_filter.setChecked(prefs["input_filter_enabled"])
            del blockers

        shared = settings.pm5020_preferences()
        blocker = QSignalBlocker(self.interval_unit)
        self.interval_unit.setCurrentText(shared["interval_unit"])
        del blocker
        self._previous_interval_unit = shared["interval_unit"]
        if self._previous_interval_unit == "s":
            validator = QDoubleValidator(0.25, 5.0, 3, self.interval)
        else:
            validator = QDoubleValidator(250, 5000, 0, self.interval)
        validator.setLocale(QLocale.c())
        self.interval.setValidator(validator)
        factor = 1000 if self._previous_interval_unit == "s" else 1
        self.interval.setText(f"{shared['monitor_interval_ms'] / factor:g}")
        self._requested_interval_ms = shared["monitor_interval_ms"]
        self.history.setCurrentIndex(self.history.findData(shared["history_seconds"]))

    def save_preferences(self, settings: AppSettings | None = None) -> None:
        """Capture valid UI preferences without recording live instrument state."""
        target = settings or self.settings
        if target is None:
            return
        for controls in (self.ch1, self.ch2):
            try:
                config = controls.channel_config()
            except ValueError:
                config = None
            # Preserve independently valid controls when another field is being edited.
            wavelength = None
            if controls.wavelength.hasAcceptableInput():
                try:
                    candidate = float(controls.wavelength.text())
                    if 1.0 <= candidate <= 100000.0:
                        wavelength = candidate
                except (ValueError, OverflowError):
                    pass
            manual_range_w = config.power_range_w if config is not None else None
            if manual_range_w is None and controls.manual_range.hasAcceptableInput():
                try:
                    candidate = controls._manual_range_w()
                    if 1e-15 <= candidate <= 1e3:
                        manual_range_w = candidate
                except (ValueError, OverflowError):
                    pass
            target.set_pm5020_channel_preferences(
                controls.channel.value,
                {
                    "enabled": controls.enabled.isChecked(),
                    "wavelength_nm": wavelength,
                    "auto_range": controls.auto_range.isChecked(),
                    "power_range_w": manual_range_w,
                    "range_unit": controls.range_unit.currentText(),
                    "display_unit": controls.unit.currentText(),
                    "input_filter_enabled": controls.input_filter.isChecked(),
                },
            )
        try:
            interval_ms = self._interval_ms()
        except ValueError:
            interval_ms = None
        target.set_pm5020_preferences(
            monitor_interval_ms=interval_ms,
            interval_unit=self.interval_unit.currentText(),
            history_seconds=int(self.history.currentData()),
        )

    @Slot(str)
    def _change_interval_unit(self, unit: str) -> None:
        """Keep the requested interval constant when the display unit changes."""
        milliseconds: float | None = None
        if self.interval.hasAcceptableInput():
            old_factor = 1000 if self._previous_interval_unit == "s" else 1
            candidate = round(float(self.interval.text()) * old_factor)
            if 250 <= candidate <= 5000:
                milliseconds = float(candidate)
        with QSignalBlocker(self.interval):
            if unit == "s":
                validator = QDoubleValidator(0.25, 5.0, 3, self.interval)
                validator.setLocale(QLocale.c())
                self.interval.setValidator(validator)
            else:
                validator = QDoubleValidator(250, 5000, 0, self.interval)
                validator.setLocale(QLocale.c())
                self.interval.setValidator(validator)
            if milliseconds is not None:
                self.interval.setText(f"{milliseconds / 1000:g}" if unit == "s" else f"{milliseconds:g}")
        self._previous_interval_unit = unit
        self._update_controls()
        if milliseconds is not None:
            self._interval_edit_finished()
        else:
            self._show_error("Enter an update interval between 250 and 5000 ms.")

    def _interval_ms(self) -> int:
        factor = 1000 if self.interval_unit.currentText() == "s" else 1
        if not self.interval.hasAcceptableInput():
            raise ValueError("Enter an update interval between 250 and 5000 ms.")
        milliseconds = round(float(self.interval.text()) * factor)
        if not 250 <= milliseconds <= 5000:
            raise ValueError("Enter an update interval between 250 and 5000 ms.")
        return milliseconds

    def _set_request_connections(self) -> None:
        self.connect_requested.connect(self.worker.connect_instrument)
        self.configure_requested.connect(self.worker.configure_channels)
        self.channels_requested.connect(self.worker.set_channels)
        self.start_requested.connect(self.worker.start_monitoring)
        self.pause_requested.connect(self.worker.pause_monitoring)
        self.resume_requested.connect(self.worker.resume_monitoring)
        self.interval_update_requested.connect(self.worker.update_monitor_interval)
        self.stop_requested.connect(self.worker.stop_monitoring)
        self.disconnect_requested.connect(self.worker.disconnect_instrument)
        self.recovery_confirm_requested.connect(self.worker.confirm_operator_recovery)
        self.shutdown_requested.connect(self.worker.shutdown)
        self.sync_quiesce_requested.connect(self.worker.quiesce_for_synchronized, Qt.ConnectionType.QueuedConnection)
        self.sync_arm_requested.connect(self.worker.arm_synchronized, Qt.ConnectionType.QueuedConnection)
        self.sync_triggers_delivered.connect(
            self.worker.deliver_synchronized_triggers, Qt.ConnectionType.QueuedConnection
        )
        self.sync_retrieve_requested.connect(self.worker.retrieve_synchronized, Qt.ConnectionType.QueuedConnection)
        self.sync_cleanup_requested.connect(self.worker.cleanup_synchronized, Qt.ConnectionType.QueuedConnection)
        self.sync_recovery_requested.connect(self.worker.recover_synchronized, Qt.ConnectionType.QueuedConnection)

    def _is_shutting_down(self) -> bool:
        if self._shutdown_requested or self._shutdown_complete:
            return True
        top_window = self.window()
        return bool(
            top_window is not None and top_window is not self and getattr(top_window, "_shutdown_requested", False)
        )

    def prepare_shutdown(self) -> None:
        """Latch shutdown admission guards immediately without interrupting an active SHG handoff."""
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        self._configuration_timer.stop()
        self._redraw_timer.stop()
        self._update_controls()

    def _ensure_worker_started(self) -> None:
        if (
            not self._thread_started
            and not self._is_shutting_down()
            and isValid(self.task)
            and isValid(self.task.worker_thread)
            and not self.task.worker_thread.isRunning()
        ):
            self._thread_started = True
            self.task.setParent(QCoreApplication.instance())
            self.task.start()

    def synchronized_channel_configs(self) -> tuple[tuple[PowerChannel, ChannelConfig], ...]:
        """Snapshot valid CH1/CH2 calibration configs for synchronized SHG archive provenance."""
        configs: list[tuple[PowerChannel, ChannelConfig]] = []
        for controls in (self.ch1, self.ch2):
            try:
                configs.append((controls.channel, controls.channel_config()))
            except ValueError:
                continue
        return tuple(configs)

    def begin_synchronized_handoff(self, token: int) -> int:
        """Lock ordinary UI before emitting the queued PM owner request."""
        if self.backend_mode != "simulation" or self._is_shutting_down() or self._sync_active:
            raise RuntimeError("Synchronized acquisition requires an available simulated PM5020")
        if self._connection_request_pending or self._activity in {"Connecting", "Disconnecting"}:
            raise RuntimeError("PM5020 connection transition must finish first")
        self._sync_active = True
        self._invalidate_configuration()
        self._ensure_worker_started()
        generation = self._connection_generation
        self.sync_quiesce_requested.emit(token, generation)
        self._update_controls()
        self.connection_status_changed.emit(self._backend_state, self._activity)
        return generation

    def finish_synchronized_handoff(self) -> None:
        self._sync_active = False
        self._monitor_session = False
        self._paused = False
        self._pending_interval_request = None
        self._in_flight_interval_requests.clear()
        self._resuming_interval_ms = None
        self._invalidate_configuration()
        if self.is_quarantined and not self._shutdown_requested:
            self._activity = "Recovery required"
            if not self.error_label.text():
                self._show_error(
                    self.quarantine_reason
                    or "PM5020 is quarantined after synchronized acquisition; confirm operator recovery."
                )
        self._update_controls()
        self.connection_status_changed.emit(self._backend_state, self._activity)

    def request_synchronized_recovery(self, operator_confirmed: bool = True) -> None:
        """Queue owner-thread cleanup of synchronized PM state after explicit operator confirmation."""
        if operator_confirmed is not True or self._is_shutting_down():
            return
        has_sync_state = (
            self.worker._sync_token is not None
            or self.worker._sync_lease is not None
            or self.worker._backend is not None
        )
        if (
            not (isValid(self.task) and isValid(self.task.worker_thread) and self.task.worker_thread.isRunning())
            and not has_sync_state
        ):
            return
        self._ensure_worker_started()
        self.sync_recovery_requested.emit(True)

    def refresh_after_external_recovery(self) -> None:
        """Refresh panel UI after an external coordinator releases PM5020 quarantine."""
        if self.is_quarantined:
            return
        self.error_label.setText("")
        self.error_label.hide()
        if (
            self._activity == "Recovery required"
            or self._backend_state in {PM5020State.DISCONNECTED, PM5020State.ERROR}
            or (self._backend_state is not PM5020State.IDLE and not self._monitor_session and not self._paused)
        ):
            self._backend_state = PM5020State.DISCONNECTED
            self._activity = "Disconnected"
            self._connection_request_pending = False
            self._connection_operation_started = False
            self._monitor_session = False
            self._paused = False
            self._pending_interval_request = None
            self._in_flight_interval_requests.clear()
            self._resuming_interval_ms = None
            self._invalidate_configuration()
        self._update_controls()
        self.connection_status_changed.emit(self._backend_state, self._activity)

    @property
    def is_quarantined(self) -> bool:
        snapshot = self.worker.pm5020_lease_snapshot()
        return snapshot is not None and snapshot.state is LeaseState.UNCERTAIN

    @property
    def quarantine_reason(self) -> str | None:
        snapshot = self.worker.pm5020_lease_snapshot()
        if snapshot is not None and snapshot.state is LeaseState.UNCERTAIN:
            return snapshot.reason or "PM5020 ownership is uncertain; explicit operator recovery is required."
        return None

    @property
    def can_confirm_recovery(self) -> bool:
        snapshot = self.worker.pm5020_lease_snapshot()
        return (
            snapshot is not None and snapshot.state is LeaseState.UNCERTAIN and snapshot.owner == "pm5020-owner-worker"
        )

    @Slot()
    def prompt_operator_recovery(self) -> bool:
        """Ask the operator to explicitly confirm external PM5020 recovery before releasing quarantine."""
        if self._sync_active or self._is_shutting_down() or self._connection_request_pending:
            return False
        if not self.can_confirm_recovery:
            if self.is_quarantined:
                self._show_error(
                    "PM5020 is quarantined by a synchronized acquisition; confirm recovery on the SHG tab."
                )
            return False
        reason = self.quarantine_reason or "PM5020 disconnect or state verification failed."
        answer = QMessageBox.question(
            self,
            "Confirm PM5020 Recovery",
            f"PM5020 is quarantined because its hardware state is uncertain:\n\n{reason}\n\n"
            "Have you physically checked, reconnected, or reset the PM5020 and verified it is ready "
            "to release quarantine? Reconnecting remains a separate explicit action.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        if self._is_shutting_down():
            return False
        return self.confirm_recovery(operator_confirmed=True)

    def _allocate_connection_generation(self) -> int:
        self._next_connection_generation = max(self._next_connection_generation, self._connection_generation) + 1
        return self._next_connection_generation

    @Slot(int)
    def _on_connection_generation_changed(self, generation: int) -> None:
        self._connection_generation = generation
        self._next_connection_generation = max(self._next_connection_generation, generation)

    def confirm_recovery(self, *, operator_confirmed: bool = False) -> bool:
        """Dispatch explicit operator recovery confirmation for a quarantined PM5020 owner lease."""
        if operator_confirmed is not True:
            raise DeviceRecoveryRequired("External operator must confirm PM5020 recovery explicitly")
        if self._sync_active or self._is_shutting_down() or self._connection_request_pending:
            return False
        if not self.is_quarantined:
            return False
        if not self.can_confirm_recovery:
            self._show_error("PM5020 is quarantined by a synchronized acquisition; confirm recovery on the SHG tab.")
            return False
        self._ensure_worker_started()
        generation = self._allocate_connection_generation()
        self._monitor_session_id = 0
        self._pending_interval_request = None
        self._in_flight_interval_requests.clear()
        self._resuming_interval_ms = None
        self._invalidate_configuration()
        self._connection_request_pending = True
        self._connection_operation_started = False
        self._activity = "Disconnecting"
        self.recovery_confirm_requested.emit(generation, True)
        self._update_controls()
        self.connection_status_changed.emit(self._backend_state, self._activity)
        return True

    @Slot(int, bool, str)
    def _on_recovery_completed(self, _generation: int, success: bool, message: str) -> None:
        self._connection_request_pending = False
        self._connection_operation_started = False
        if success and not self.is_quarantined:
            self.error_label.clear()
            self.error_label.hide()
        elif message:
            self._show_error(message)
        self._update_controls()
        self.connection_status_changed.emit(self._backend_state, self._activity)

    @Slot()
    def _connect(self) -> None:
        self.request_connect()

    def request_connect(self) -> None:
        if self._sync_active or self._is_shutting_down() or self._connection_request_pending:
            return
        if self.is_quarantined:
            self._activity = "Recovery required"
            if not self.error_label.text():
                self._show_error(self.quarantine_reason or "PM5020 is quarantined until explicit recovery.")
            else:
                self.error_label.show()
            self._update_controls()
            self.connection_status_changed.emit(self._backend_state, self._activity)
            return
        if self._backend_state is not PM5020State.DISCONNECTED or self._activity in {"Connecting", "Disconnecting"}:
            return
        self.error_label.clear()
        self.error_label.hide()
        self._ensure_worker_started()
        generation = self._allocate_connection_generation()
        self._invalidate_configuration()
        mode = "Simulator" if self.backend_mode == "simulation" else "Physical PM5020"
        self.connect_requested.emit(mode, self.resource_name, generation)
        self._connection_request_pending = True
        self._connection_operation_started = False
        self._activity = "Connecting"
        self._update_controls()
        self.connection_status_changed.emit(self._backend_state, self._activity)

    @Slot()
    def _disconnect(self) -> None:
        self.request_disconnect()

    def request_disconnect(self) -> None:
        if self._sync_active or self._shutdown_requested or self._connection_request_pending:
            return
        if self._backend_state is PM5020State.DISCONNECTED or self._activity in {"Connecting", "Disconnecting"}:
            return
        generation = self._allocate_connection_generation()
        self._monitor_session_id = 0
        self._pending_interval_request = None
        self._in_flight_interval_requests.clear()
        self._resuming_interval_ms = None
        self._invalidate_configuration()
        self.disconnect_requested.emit(generation)
        self._connection_request_pending = True
        self._connection_operation_started = False
        self._activity = "Disconnecting"
        self._update_controls()
        self.connection_status_changed.emit(self._backend_state, self._activity)

    @Slot()
    def _request_automatic_configuration(self) -> None:
        if (
            self._sync_active
            or self._shutdown_requested
            or not self._configuration_dirty
            or self._pending_configuration is not None
            or self._backend_state is not PM5020State.IDLE
            or self._monitor_session
            or self._paused
        ):
            return
        channels = [channel for channel in (self.ch1, self.ch2) if channel.enabled.isChecked()]
        if not channels:
            self._show_error("Enable at least one channel before starting monitoring.")
            return
        try:
            settings = [(channel.channel, channel.channel_config()) for channel in channels]
        except ValueError as exc:
            self._show_error(f"Invalid channel settings: {exc}")
            return
        self.channels_requested.emit(tuple(channel.channel for channel in channels))
        self._configuration_request_id += 1
        request = ConfigurationRequest(
            self._connection_generation,
            self._configuration_request_id,
            self._settings_revision,
            tuple(settings),
        )
        self._pending_configuration = (request.generation, request.request_id, request.settings_revision)
        self._configuration_applied = False
        self.configure_requested.emit(request)
        self._update_controls()

    @Slot()
    def _interval_text_changed(self, *_args: object) -> None:
        self._update_controls()

    @Slot()
    def _interval_edit_finished(self) -> None:
        try:
            value = self._interval_ms()
        except ValueError as exc:
            self._show_error(str(exc))
            self._update_controls()
            return
        self._requested_interval_ms = value
        self._update_controls()
        if self._monitor_session and not self._paused:
            effective_target = (
                self._in_flight_interval_requests.get(self._pending_interval_request, self._acknowledged_interval_ms)
                if self._pending_interval_request is not None
                else self._acknowledged_interval_ms
            )
            if value != effective_target:
                self._send_interval_update()

    def _send_interval_update(self) -> None:
        if (
            self._backend_state is not PM5020State.IDLE
            or not self._monitor_session
            or self._paused
            or not self._monitor_session_id
            or self._shutdown_requested
        ):
            return
        self._interval_request_id += 1
        request_id = self._interval_request_id
        key = (self._connection_generation, self._monitor_session_id, request_id)
        target_ms = self._requested_interval_ms
        self._pending_interval_request = key
        self._in_flight_interval_requests[key] = target_ms
        self.interval_update_requested.emit(
            self._connection_generation, self._monitor_session_id, request_id, target_ms
        )

    @Slot(int, int, int, bool, str)
    def _on_monitor_interval_result(
        self, generation: int, session_id: int, request_id: int, success: bool, message: str
    ) -> None:
        key = (generation, session_id, request_id)
        requested_ms = self._in_flight_interval_requests.pop(key, None)
        is_latest = self._pending_interval_request == key
        if is_latest:
            self._pending_interval_request = None
        if requested_ms is None:
            return
        if success and generation == self._connection_generation and session_id == self._monitor_session_id:
            self._acknowledged_interval_ms = requested_ms
            self._trace_final_poll_ms = requested_ms
            self.interval.setToolTip(
                f"Active interval confirmed at {self._acknowledged_interval_ms} ms; "
                "actual acquisition rate depends on USB/instrument latency"
            )
        elif is_latest and message and self._monitor_session and not self._paused:
            self._show_error(f"Could not update monitoring interval: {message}")

    @Slot()
    def _start(self) -> None:
        if self._sync_active or not self.start_button.isEnabled():
            return
        enabled = tuple(channel.channel for channel in (self.ch1, self.ch2) if channel.enabled.isChecked())
        if not enabled:
            self._show_error("Enable at least one channel before monitoring.")
            return
        try:
            interval_ms = self._interval_ms()
        except ValueError as exc:
            self._show_error(str(exc))
            return
        try:
            self._pending_start_configs = tuple(
                (channel.channel, channel.channel_config())
                for channel in (self.ch1, self.ch2)
                if channel.enabled.isChecked()
            )
        except ValueError as exc:
            self._show_error(str(exc))
            return
        if self.has_unsaved_acquisition():
            if not confirm_discard_unsaved_acquisition(
                self,
                title="Replace Unsaved PM5020 Traces?",
                message=(
                    "The previous PM5020 monitoring traces have not been saved.\n\n"
                    "Start a new monitoring session and discard the previous traces?"
                ),
                context="PM5020Panel._start",
                message_box_cls=QMessageBox,
            ):
                self._pending_start_configs = ()
                return
            if (
                self._sync_active
                or self._is_shutting_down()
                or self._monitor_session
                or not self.start_button.isEnabled()
            ):
                logger.info("Aborting PM5020 monitoring start after confirmation because state changed.")
                self._pending_start_configs = ()
                return
        self.channels_requested.emit(enabled)
        self._requested_interval_ms = interval_ms
        self._starting_interval_ms = interval_ms
        self.start_requested.emit(interval_ms)

    @Slot()
    def _toggle_pause_resume(self) -> None:
        if self._sync_active or not self.pause_resume_button.isEnabled():
            return
        if self._paused:
            if self._resuming_interval_ms is not None:
                return
            resume_ms = self._requested_interval_ms
            self._resuming_interval_ms = resume_ms
            self._update_controls()
            self.resume_requested.emit(resume_ms)
        else:
            self._resuming_interval_ms = None
            self.pause_requested.emit()

    @Slot()
    def _configuration_input_changed(self, *_args: object) -> None:
        self._settings_revision += 1
        self._configuration_applied = False
        self._configuration_dirty = True
        self._pending_configuration = None
        self._configuration_timer.stop()
        self._update_controls()

    @Slot()
    def _configuration_edited(self, *_args: object) -> None:
        self._settings_revision += 1
        self._configuration_applied = False
        self._configuration_dirty = True
        self._pending_configuration = None
        self._configuration_timer.stop()
        if self._backend_state is PM5020State.IDLE and not self._monitor_session and not self._paused:
            self._configuration_timer.start()
        for channel in (self.ch1, self.ch2):
            selected = "enabled" if channel.input_filter.isChecked() else "disabled"
            channel.input_filter.setToolTip(
                f"PM5020 input filter requested {selected}; awaiting configuration acknowledgement"
            )
        self._update_controls()

    def _invalidate_configuration(self) -> None:
        self._configuration_applied = False
        self._configuration_dirty = True
        self._pending_configuration = None
        self._configuration_timer.stop()

    @Slot(object)
    def _on_instrument_state(self, state: PM5020State) -> None:
        if (
            state is PM5020State.DISCONNECTED
            and self._connection_request_pending
            and not self._connection_operation_started
        ):
            return
        self._backend_state = state
        if state in {PM5020State.IDLE, PM5020State.ERROR} or (
            state is PM5020State.DISCONNECTED and self._connection_operation_started
        ):
            self._connection_request_pending = False
            self._connection_operation_started = False
        if state is PM5020State.DISCONNECTED or state is PM5020State.ERROR:
            self._invalidate_configuration()
        quarantined = self.is_quarantined
        if state is PM5020State.ERROR or quarantined:
            self._finish_trace_recording()
            if self._activity != "Disconnecting" or not self._connection_request_pending:
                self._activity = "Recovery required"
            self._monitor_session = False
            self._paused = False
            self._pending_interval_request = None
            self._in_flight_interval_requests.clear()
            self._resuming_interval_ms = None
            if not self.error_label.text():
                self._show_error(
                    self.quarantine_reason
                    or "Recovery required. Stop monitoring, disconnect, and reconnect deliberately."
                )
            else:
                self.error_label.show()
        self._update_controls()
        if (
            state is PM5020State.IDLE
            and not quarantined
            and self._configuration_dirty
            and self._pending_configuration is None
        ):
            self._configuration_timer.start()
        self.connection_status_changed.emit(self._backend_state, self._activity)

    @Slot(str)
    def _on_activity_state(self, activity: str) -> None:
        if activity in {"Connecting", "Disconnecting"}:
            self._connection_operation_started = True
        elif activity == "Disconnected" and self._connection_request_pending and not self._connection_operation_started:
            return
        quarantined = self.is_quarantined
        if (
            self._backend_state is PM5020State.ERROR or (quarantined and not self._shutdown_requested)
        ) and activity not in {
            "Recovery required",
            "Disconnecting",
        }:
            activity = "Recovery required"
        self._activity = activity
        if activity in {"Connected / idle", "Disconnected"} and not quarantined:
            self.error_label.clear()
            self.error_label.hide()
        elif quarantined:
            if not self.error_label.text():
                self._show_error(self.quarantine_reason or "PM5020 is quarantined until explicit recovery.")
            else:
                self.error_label.show()
        if activity == "Paused":
            self._paused = True
        elif activity in {"Monitoring", "Busy with acquisition"}:
            was_paused = self._paused
            self._monitor_session = True
            self._paused = False
            if was_paused:
                applied_ms = (
                    self._resuming_interval_ms
                    if self._resuming_interval_ms is not None
                    else self._requested_interval_ms
                )
                self._resuming_interval_ms = None
                self._acknowledged_interval_ms = applied_ms
                self._trace_final_poll_ms = applied_ms
                self.interval.setToolTip(
                    f"Active interval confirmed at {self._acknowledged_interval_ms} ms; "
                    "actual acquisition rate depends on USB/instrument latency"
                )
                if self._requested_interval_ms != self._acknowledged_interval_ms:
                    self._send_interval_update()
        elif activity in {"Connected / idle", "Disconnected", "Recovery required"}:
            self._finish_trace_recording()
            self._monitor_session = False
            self._paused = False
            self._pending_interval_request = None
            self._in_flight_interval_requests.clear()
            self._resuming_interval_ms = None
        self._update_controls()
        if (
            activity == "Connected / idle"
            and not quarantined
            and self._configuration_dirty
            and self._pending_configuration is None
        ):
            self._configuration_timer.start()
        if activity in {"Connected / idle", "Disconnected", "Recovery required"}:
            self._connection_request_pending = False
            self._connection_operation_started = False
        if (
            self._redraw_pending
            and activity in {"Monitoring", "Paused", "Connected / idle", "Disconnected", "Recovery required"}
            and self.isVisible()
            and not self._is_shutting_down()
        ):
            self._flush_pending_redraw()
        self.connection_status_changed.emit(self._backend_state, self._activity)

    def _trace_dropped_count(self) -> int:
        if isinstance(self._trace_samples, PM5020TraceSampleBuffer):
            return self._trace_samples.dropped_count
        return 0

    def _trace_has_channel(self, channel: PowerChannel) -> bool:
        if isinstance(self._trace_samples, PM5020TraceSampleBuffer):
            return self._trace_samples.has_channel(channel)
        return any(reading.channel is channel for reading, _elapsed in self._trace_samples)

    def _remove_trace_channel(self, channel: PowerChannel) -> int:
        if isinstance(self._trace_samples, PM5020TraceSampleBuffer):
            return self._trace_samples.remove_channel(channel)
        before = len(self._trace_samples)
        self._trace_samples = [item for item in self._trace_samples if item[0].channel is not channel]
        return before - len(self._trace_samples)

    def _clear_trace_samples_buffer(self) -> None:
        if isinstance(self._trace_samples, PM5020TraceSampleBuffer):
            self._trace_samples.clear()
        else:
            self._trace_samples = PM5020TraceSampleBuffer(maxlen=self._max_trace_samples)
        self._trace_overflow_warned = False

    def _schedule_redraw(self) -> None:
        self._redraw_pending = True
        if self.isVisible() and not self._is_shutting_down() and not self._redraw_timer.isActive():
            self._redraw_timer.start()

    @Slot()
    def _flush_pending_redraw(self) -> None:
        self._redraw_timer.stop()
        if not self._redraw_pending or not self.isVisible() or self._is_shutting_down():
            return
        self._redraw_pending = False
        self._redraw_now()

    @Slot(object, float)
    def _on_reading(self, reading: PowerReading, elapsed_s: float) -> None:
        if self._trace_recording_active:
            if isinstance(self._trace_samples, PM5020TraceSampleBuffer):
                evicted = self._trace_samples.append((reading, elapsed_s))
                if evicted and not self._trace_overflow_warned:
                    self._trace_overflow_warned = True
                    logger.warning(
                        "PM5020 trace buffer reached its %d-sample limit; oldest samples will be dropped.",
                        self._max_trace_samples,
                    )
                    self._update_controls()
            else:
                if len(self._trace_samples) >= self._max_trace_samples:
                    del self._trace_samples[: len(self._trace_samples) - self._max_trace_samples + 1]
                self._trace_samples.append((reading, elapsed_s))
        (self.ch1 if reading.channel is PowerChannel.CH1 else self.ch2).set_reading(reading, elapsed_s)
        self._last_elapsed = max(self._last_elapsed, elapsed_s)
        self._schedule_redraw()

    @Slot(str)
    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))

    def _clear_channel(self, channel: PM5020ChannelControls, *, confirm: bool = True) -> bool:
        """Clear this channel's plot and captured trace samples; monitoring and the other channel continue."""
        has_channel_samples = self._trace_has_channel(channel.channel)
        if confirm and has_channel_samples and not self._trace_export_lifecycle.busy and self.has_unsaved_acquisition():
            if not confirm_discard_unsaved_acquisition(
                self,
                title=f"Clear Unsaved PM5020 CH{channel.channel.value} Trace?",
                message=(
                    f"The captured PM5020 CH{channel.channel.value} trace samples have not been saved.\n\n"
                    f"Clear the CH{channel.channel.value} plot and discard its unsaved trace samples?"
                ),
                context="PM5020Panel._clear_channel",
                message_box_cls=QMessageBox,
            ):
                return False
            if self._is_shutting_down():
                return False
        channel.clear_history()
        if has_channel_samples and not self._trace_export_lifecycle.busy:
            self._remove_trace_channel(channel.channel)
            if not self._trace_samples:
                self._trace_overflow_warned = False
                if not self._trace_recording_active:
                    self._trace_configs = ()
                    self._trace_started_at_utc = None
                    self._trace_completed_at_utc = None
                    self._saved_trace_generation = None
            self._update_controls()
        self._redraw()
        return True

    @Slot()
    def _clear_history(self, *, confirm: bool = False) -> bool:
        if confirm and not self._trace_export_lifecycle.busy and self.has_unsaved_acquisition():
            if not confirm_discard_unsaved_acquisition(
                self,
                title="Clear Unsaved PM5020 Traces?",
                message=(
                    "The captured PM5020 monitoring traces have not been saved.\n\n"
                    "Clear both plots and discard the unsaved traces?"
                ),
                context="PM5020Panel._clear_history",
                message_box_cls=QMessageBox,
            ):
                return False
            if self._is_shutting_down():
                return False
        self.ch1.clear_history()
        self.ch2.clear_history()
        self._last_elapsed = 0.0
        if not self._trace_export_lifecycle.busy:
            self._clear_trace_samples_buffer()
            if not self._trace_recording_active:
                self._trace_configs = ()
                self._trace_started_at_utc = None
                self._trace_completed_at_utc = None
                self._saved_trace_generation = None
            self._update_controls()
        self._redraw()
        return True

    @Slot(int, int, int, bool, str)
    def _on_configuration_result(
        self, generation: int, request_id: int, revision: int, success: bool, message: str
    ) -> None:
        if self._pending_configuration != (generation, request_id, revision):
            return
        self._pending_configuration = None
        valid = (
            success
            and generation == self._connection_generation
            and revision == self._settings_revision
            and self._backend_state is PM5020State.IDLE
        )
        self._configuration_applied = valid
        self._configuration_dirty = False
        if valid and not self.is_quarantined:
            self.error_label.clear()
            self.error_label.hide()
            self._activity = "Connected / idle"
        else:
            self._show_error(message or "Settings changed or the PM5020 state changed before confirmation.")
        for channel in (self.ch1, self.ch2):
            selected = "enabled" if channel.input_filter.isChecked() else "disabled"
            channel.input_filter.setToolTip(
                f"PM5020 input filter requested {selected}; "
                f"{'configuration acknowledged' if valid else 'setting not confirmed' if not success else 'settings changed before acknowledgement'}."
            )
        self._update_controls()

    def has_unsaved_acquisition(self) -> bool:
        """Whether captured PM5020 session traces lack a successful export."""
        return bool(self._trace_samples) and self._saved_trace_generation != self._trace_session_generation

    def clear_trace_recording(self, *, confirm: bool = True) -> bool:
        """Discard the retained completed PM5020 trace session after optional unsaved-data confirmation."""
        if self._trace_recording_active or self._monitor_session or self._trace_export_lifecycle.busy:
            return False
        if confirm and self.has_unsaved_acquisition():
            if not confirm_discard_unsaved_acquisition(
                self,
                title="Clear Unsaved PM5020 Traces?",
                message=(
                    "The captured PM5020 monitoring traces have not been saved.\n\n"
                    "Clear and discard the unsaved traces?"
                ),
                context="PM5020Panel.clear_trace_recording",
                message_box_cls=QMessageBox,
            ):
                return False
            if (
                self._trace_recording_active
                or self._monitor_session
                or self._trace_export_lifecycle.busy
                or self._is_shutting_down()
            ):
                return False
        self._clear_trace_samples_buffer()
        self._trace_configs = ()
        self._trace_started_at_utc = None
        self._trace_completed_at_utc = None
        self._saved_trace_generation = None
        self._update_controls()
        return True

    @Slot(int, int)
    def _on_monitoring_started(self, generation: int, session_id: int) -> None:
        if (
            generation != self._connection_generation
            or self._connection_request_pending
            or self._activity == "Disconnecting"
            or self._is_shutting_down()
        ):
            return
        self._clear_history()
        self._trace_session_generation += 1
        self._saved_trace_generation = None
        self._clear_trace_samples_buffer()
        self._trace_configs = self._pending_start_configs or tuple(
            (channel.channel, channel.channel_config())
            for channel in (self.ch1, self.ch2)
            if channel.enabled.isChecked()
        )
        self._pending_start_configs = ()
        self._trace_started_at_utc = datetime.now(UTC)
        self._trace_completed_at_utc = None
        self._trace_initial_poll_ms = self._starting_interval_ms
        self._trace_final_poll_ms = self._starting_interval_ms
        self._trace_recording_active = True
        self._monitor_session_id = session_id
        self._monitor_session = True
        self._paused = False
        self._pending_interval_request = None
        self._in_flight_interval_requests.clear()
        self._resuming_interval_ms = None
        self._acknowledged_interval_ms = self._starting_interval_ms
        self._activity = "Monitoring"
        self._update_controls()
        if self._requested_interval_ms != self._acknowledged_interval_ms:
            self._send_interval_update()

    @Slot()
    def _redraw(self, *_args: object) -> None:
        if not self.isVisible():
            self._redraw_pending = True
            self._redraw_timer.stop()
            return
        self._redraw_timer.stop()
        self._redraw_pending = False
        self._redraw_now()

    def _redraw_now(self) -> None:
        window_s = int(self.history.currentData())
        self.ch1.redraw(self._last_elapsed, window_s)
        self.ch2.redraw(self._last_elapsed, window_s)

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._redraw_pending and not self._is_shutting_down():
            self._flush_pending_redraw()

    @override
    def hideEvent(self, event: QHideEvent) -> None:
        self._redraw_timer.stop()
        super().hideEvent(event)

    @Slot()
    def _update_controls(self, *_args: object) -> None:
        quarantined = self.is_quarantined
        can_recover = self.can_confirm_recovery
        recovering = self._backend_state is PM5020State.ERROR or quarantined
        ready = self._backend_state is PM5020State.IDLE and not quarantined
        self.confirm_recovery_button.setVisible(can_recover)
        self.confirm_recovery_button.setEnabled(
            can_recover
            and not self._sync_active
            and not self._is_shutting_down()
            and not self._connection_request_pending
        )
        if quarantined:
            if not self.error_label.text():
                self._show_error(self.quarantine_reason or "PM5020 is quarantined until explicit recovery.")
            else:
                self.error_label.show()
        interval_valid = self.interval.hasAcceptableInput()
        if interval_valid:
            try:
                interval_valid = 250 <= self._interval_ms() <= 5000
            except ValueError:
                interval_valid = False
        can_start = (
            ready
            and self._configuration_applied
            and interval_valid
            and not recovering
            and not self._monitor_session
            and not self._sync_active
        )
        self.start_button.setEnabled(can_start)
        if self._pause_button_shows_resume != self._paused:
            self._pause_button_shows_resume = self._paused
            self.pause_resume_button.setText("Resume" if self._paused else "Pause")
            self.pause_resume_button.setIcon(self._icon_play if self._paused else self._icon_pause)
        self.pause_resume_button.setEnabled(
            self._monitor_session
            and not recovering
            and self._resuming_interval_ms is None
            and (not self._paused or interval_valid)
            and not self._sync_active
        )
        self.stop_button.setEnabled((self._monitor_session or self._paused) and not self._sync_active)
        can_save_traces = (
            bool(self._trace_samples)
            and not self._trace_recording_active
            and not self._monitor_session
            and not self._sync_active
            and not self._shutdown_requested
            and not self._trace_export_lifecycle.busy
        )
        dropped_samples = self._trace_dropped_count()
        if dropped_samples != self._last_save_tooltip_dropped:
            self._last_save_tooltip_dropped = dropped_samples
            tooltip = (
                f"Save PM5020 recording (CH1 and CH2; ring buffer capped at "
                f"{self._max_trace_samples:,} samples, {dropped_samples:,} older samples dropped)"
                if dropped_samples > 0
                else _DEFAULT_SAVE_TRACES_TOOLTIP
            )
            for channel in (self.ch1, self.ch2):
                channel.save_traces_button.setToolTip(tooltip)
        for channel in (self.ch1, self.ch2):
            channel.save_traces_button.setEnabled(can_save_traces)
            for widget in (channel.wavelength, channel.auto_range, channel.input_filter, channel.enabled):
                widget.setEnabled(not self._monitor_session and not self._paused and not self._sync_active)
            manual_enabled = (
                not self._monitor_session
                and not self._paused
                and not channel.auto_range.isChecked()
                and not self._sync_active
            )
            channel.manual_range.setEnabled(manual_enabled)
            channel.range_unit.setEnabled(manual_enabled)
            channel.unit.setEnabled(True)

    def _finish_trace_recording(self) -> None:
        """Complete the current session without changing displayed history."""
        if self._trace_recording_active:
            self._trace_recording_active = False
            self._trace_completed_at_utc = datetime.now(UTC)
            if self._trace_started_at_utc is not None and self._trace_completed_at_utc < self._trace_started_at_utc:
                logger.warning(
                    "PM5020: System wall clock stepped backward during trace recording (%s -> %s); "
                    "retaining trace with monotonic elapsed_s.",
                    self._trace_started_at_utc.isoformat(),
                    self._trace_completed_at_utc.isoformat(),
                )

    @Slot()
    def _save_traces(self) -> None:
        if (
            self._is_shutting_down()
            or self._trace_recording_active
            or self._monitor_session
            or self._sync_active
            or self._trace_export_lifecycle.busy
            or not self._trace_samples
        ):
            return
        started_at = self._trace_started_at_utc
        completed_at = self._trace_completed_at_utc
        if started_at is None or completed_at is None:
            return
        try:
            validated_configs, wall_clock_step_detected, wall_clock_step_warning = validate_pm5020_trace_metadata(
                channel_configs=self._trace_configs,
                started_at_utc=started_at,
                completed_at_utc=completed_at,
                backend=self.backend_mode,
                initial_poll_interval_ms=self._trace_initial_poll_ms,
                final_poll_interval_ms=self._trace_final_poll_ms,
                dropped_sample_count=self._trace_dropped_count(),
            )
        except ValueError as exc:
            self._show_error(f"Could not prepare PM5020 trace export: {exc}")
            if not self._is_shutting_down():
                QMessageBox.warning(self, "Save PM5020 Traces", str(exc))
            return
        if wall_clock_step_detected and wall_clock_step_warning:
            logger.warning("PM5020: %s", wall_clock_step_warning)

        directory = self.settings.pm5020_trace_export_directory() if self.settings else Path.cwd()
        formats = self.settings.pm5020_trace_export_formats() if self.settings else (True, True)
        dialog = PowerMonitorExportDialog(
            directory,
            default_pm5020_trace_export_name(started_at),
            formats,
            self,
            title="Save PM5020 Channel Traces",
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        if (
            self._is_shutting_down()
            or self._trace_recording_active
            or self._monitor_session
            or self._sync_active
            or self._trace_export_lifecycle.busy
            or not self._trace_samples
        ):
            logger.info("Aborting PM5020 trace export after dialog because shutdown or state change occurred.")
            return
        request = dialog.export_request
        if request is None or not (request.csv or request.mat):
            return
        targets = derive_pm5020_trace_export_targets(
            request.directory / request.base_name,
            include_csv=request.csv,
            include_mat=request.mat,
        )
        conflicts = frozenset(path for path in targets.values() if path.exists())
        if conflicts:
            response = QMessageBox.question(
                self,
                "Overwrite Existing Files?",
                "The following export targets already exist:\n"
                + "\n".join(str(path) for path in sorted(conflicts))
                + "\n\nOverwrite all listed files?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if response != QMessageBox.StandardButton.Yes:
                return
            if (
                self._is_shutting_down()
                or self._trace_recording_active
                or self._monitor_session
                or self._sync_active
                or self._trace_export_lifecycle.busy
                or not self._trace_samples
            ):
                logger.info(
                    "Aborting PM5020 trace export after overwrite confirmation because shutdown or state change occurred."
                )
                return
        if self.settings:
            self.settings.set_pm5020_trace_export_directory(request.directory)
            self.settings.set_pm5020_trace_export_formats(csv=request.csv, mat=request.mat)
            self.settings.sync()

        backend = self.backend_mode
        initial_poll_ms = self._trace_initial_poll_ms
        final_poll_ms = self._trace_final_poll_ms
        export_comment = request.comment
        if isinstance(self._trace_samples, PM5020TraceSampleBuffer):
            columns = self._trace_samples.snapshot_columns()

            def _build_payload() -> PowerMonitorExportPayload:
                return build_pm5020_trace_export_from_columns(
                    columns,
                    channel_configs=validated_configs,
                    started_at_utc=started_at,
                    completed_at_utc=completed_at,
                    backend=backend,
                    initial_poll_interval_ms=initial_poll_ms,
                    final_poll_interval_ms=final_poll_ms,
                    comment=export_comment,
                )
        else:
            raw_samples = tuple(self._trace_samples)

            def _build_payload() -> PowerMonitorExportPayload:
                snapshot = PM5020TraceRecording(
                    samples=raw_samples,
                    channel_configs=validated_configs,
                    started_at_utc=started_at,
                    completed_at_utc=completed_at,
                    backend=backend,
                    initial_poll_interval_ms=initial_poll_ms,
                    final_poll_interval_ms=final_poll_ms,
                )
                return build_pm5020_trace_export_v1(snapshot, comment=export_comment)

        self._export_trace_generation = self._trace_session_generation
        self._trace_export_lifecycle.start(
            PM5020TraceExportWorker(_build_payload, targets, conflicts),
            on_outcome=self._on_trace_export_outcome,
            on_thread_finished=self._on_trace_export_thread_finished,
            on_destroyed=self._on_trace_export_task_destroyed,
        )
        self._update_controls()

    @Slot(object)
    def _on_trace_export_outcome(self, outcome: PowerMonitorExportOutcome) -> None:
        self._trace_export_lifecycle.set_outcome(outcome)
        self._finish_trace_export_if_ready()

    @Slot()
    def _on_trace_export_thread_finished(self) -> None:
        self._trace_export_lifecycle.set_thread_finished()
        self._finish_trace_export_if_ready()

    def _finish_trace_export_if_ready(self) -> None:
        result = self._trace_export_lifecycle.take_ready_result()
        if result is not None:
            exported_generation = self._export_trace_generation
            self._export_trace_generation = None
            if result.saved and exported_generation is not None:
                self._saved_trace_generation = exported_generation
            if not self._shutdown_requested:
                files = "\n".join(str(path) for path in result.saved)
                if result.errors:
                    QMessageBox.warning(
                        self,
                        "PM5020 Export Issues",
                        "Files saved:\n" + files + "\n\nErrors:\n" + "\n".join(result.errors),
                    )
                elif result.saved:
                    QMessageBox.information(self, "PM5020 Export Complete", "Saved:\n" + files)
        self._notify_trace_export_idle()

    def _on_trace_export_task_destroyed(self, task_id: int) -> None:
        self._trace_export_lifecycle.release_destroyed(task_id)
        self._notify_trace_export_idle()

    def _notify_trace_export_idle(self) -> None:
        if self._trace_export_lifecycle.take_idle_notification():
            self._update_controls()
            self._complete_shutdown_if_ready()

    def _complete_shutdown_if_ready(self) -> None:
        if self._shutdown_complete or not self._pm_owner_retired or self._trace_export_lifecycle.busy:
            return
        self._shutdown_complete = True
        self.connection_status_changed.emit(self._backend_state, "Disconnected")
        self.shutdown_complete.emit()
        if self._pending_widget_close:
            self._pending_widget_close = False
            QTimer.singleShot(0, self, self.close)

    @Slot()
    def _on_thread_finished(self) -> None:
        if self._shutdown_complete:
            return
        self._shutdown_timer.stop()
        self._pm_owner_retired = True
        self._complete_shutdown_if_ready()

    @Slot()
    def _on_shutdown_timeout(self) -> None:
        if self._shutdown_complete:
            return
        message = (
            "PM5020 is still finishing a device call. The application is waiting safely; "
            "the instrument thread will not be terminated."
        )
        self._show_error(message)
        self.shutdown_timeout.emit(message)

    def request_shutdown(self) -> None:
        """Stop and close on the owner thread without waiting in the GUI thread."""
        if self._shutdown_complete or self._shutdown_dispatched:
            return
        self._shutdown_requested = True
        self._shutdown_dispatched = True
        self._configuration_timer.stop()
        self._redraw_timer.stop()
        self._update_controls()
        self.connection_status_changed.emit(self._backend_state, "Shutting down")
        if isValid(self.task) and isValid(self.task.worker_thread) and self.task.worker_thread.isRunning():
            self._shutdown_timer.start()
            self.shutdown_requested.emit()
        else:
            self._pm_owner_retired = True
            self._complete_shutdown_if_ready()

    @property
    def shutdown_finished(self) -> bool:
        return (self._shutdown_complete or not self._thread_started) and not self._trace_export_lifecycle.busy

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        self.request_shutdown()
        if not self.shutdown_finished:
            self._pending_widget_close = True
            event.ignore()
            return
        super().closeEvent(event)

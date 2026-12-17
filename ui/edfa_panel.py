"""EDFA tab: explicit read-only connection and nonblocking telemetry display."""

from __future__ import annotations

import logging
from datetime import UTC
from typing import override

from PySide6.QtCore import QCoreApplication, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent, QFont, QIcon
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from hardware.edfa_types import EDFAConfiguration, EDFAOpticalPower, EDFAState, EDFATelemetry
from logic.edfa_monitor import EDFAMonitorWorker
from logic.task_runner import TaskRunner
from ui.typography import make_font, style_group_box_title

logger = logging.getLogger("LabApp.edfa_panel")


def format_edfa_power(value: EDFAOpticalPower | None, *, nonnumeric_reply: str | None = None) -> str:
    if value is None:
        return f"{nonnumeric_reply} (instrument reply; not a measurement)" if nonnumeric_reply else "—"
    if value.raw_negative_offset is not None:
        return f"{value.value:.5g} {value.unit.value} (dark offset: {value.raw_negative_offset:.5g} {value.unit.value})"
    return f"{value.value:.5g} {value.unit.value}"


class EDFAReadOnlyPanel(QWidget):
    """Read-only EDFA controls. No device is initialized at startup."""

    connect_requested = Signal(str, str, int, str, str)
    disconnect_requested = Signal()
    read_requested = Signal()
    configuration_requested = Signal()
    start_requested = Signal(int)
    stop_requested = Signal()
    shutdown_requested = Signal()
    shutdown_complete = Signal()
    shutdown_timeout = Signal(str)
    connection_status_changed = Signal(object, str)
    observations_changed = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        backend_mode: str = "simulation",
        resource_name: str = "",
        timeout_ms: int = 3000,
        write_termination: str = "none",
        read_termination: str = "none",
        worker: EDFAMonitorWorker | None = None,
    ) -> None:
        super().__init__(parent)
        if backend_mode not in {"simulation", "physical"}:
            raise ValueError(f"Unsupported EDFA backend: {backend_mode!r}")
        self.backend_mode = backend_mode
        self.resource_name = resource_name
        self.timeout_ms = timeout_ms
        self.write_termination = write_termination
        self.read_termination = read_termination
        self._backend_state = EDFAState.DISCONNECTED
        self._activity = "Disconnected"
        self._operation_pending = False
        self._monitoring = False
        self._shutdown_requested = False
        self._shutdown_complete = False
        self._pending_widget_close = False
        self._thread_started = False
        self._connect_started = False
        self._identity_text = ""
        self._last_observations: str | None = None
        self._last_error: str | None = None
        self._last_configuration: EDFAConfiguration | None = None
        self._configuration_pending = False

        self.worker = worker if worker is not None else EDFAMonitorWorker()
        self.task = TaskRunner(self.worker, auto_start_run=False)
        # Keep an unstarted runner panel-owned so closing/destroying an unused
        # EDFA tab never leaks a QCoreApplication child while preserving live
        # wrapper validity while the panel exists; reparent to QCoreApplication
        # on start() for thread retirement.
        self.task.setParent(self)
        self.task.worker_thread.setObjectName("EDFA-readonly-monitor")
        self.task.worker_thread.started.connect(self.worker.initialize)
        self.task.worker_thread.finished.connect(self._on_thread_finished, Qt.ConnectionType.QueuedConnection)
        self.connect_requested.connect(self.worker.connect_instrument)
        self.disconnect_requested.connect(self.worker.disconnect_instrument)
        self.read_requested.connect(self.worker.read_once)
        self.configuration_requested.connect(self.worker.read_configuration)
        self.start_requested.connect(self.worker.start_monitoring)
        self.stop_requested.connect(self.worker.stop_monitoring)
        self.shutdown_requested.connect(self.worker.shutdown)
        self.worker.state_changed.connect(self._on_state)
        self.worker.identity_ready.connect(self._set_identity)
        self.worker.telemetry_ready.connect(self._on_telemetry)
        self.worker.configuration_ready.connect(self._on_configuration)
        self.worker.error_occurred.connect(self._on_error)

        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setSingleShot(True)
        self._shutdown_timer.setInterval(5000)
        self._shutdown_timer.timeout.connect(self._on_shutdown_timeout)

        # Follow the PM5020 tab: a compact fixed-width control column and
        # a flexible readout area, both native QWidget layouts. No QScrollArea.
        root = QHBoxLayout(self)
        root.setContentsMargins(5, 5, 5, 5)
        root.setSpacing(10)
        self.controls_panel = QWidget(self)
        self.controls_panel.setObjectName("edfaControlsContent")
        self.controls_panel.setMinimumWidth(320)
        self.controls_panel.setMaximumWidth(400)
        controls_layout = QVBoxLayout(self.controls_panel)
        controls_layout.setContentsMargins(10, 10, 10, 10)
        controls_layout.setSpacing(10)

        # Connection, backend mode and identity are shown in the Instruments
        # menu and the persistent status bar rather than duplicate tab widgets.
        operation = QGroupBox("Read-only acquisition")
        operation.setObjectName("edfaOperationGroup")
        style_group_box_title(operation)
        operation_layout = QVBoxLayout(operation)
        operation_layout.setSpacing(7)
        self.read_button = QPushButton("Read once")
        self.read_button.setObjectName("edfaReadButton")
        self.read_button.setMinimumHeight(35)
        operation_layout.addWidget(self.read_button)
        self.configuration_button = QPushButton("Read configuration")
        self.configuration_button.setObjectName("edfaConfigurationButton")
        self.configuration_button.setMinimumHeight(35)
        self.configuration_button.setToolTip(
            "On-demand configuration and limits: never part of periodic monitoring; "
            "new physical GPIB queries require supervised qualification."
        )
        operation_layout.addWidget(self.configuration_button)
        interval_row = QHBoxLayout()
        interval_row.addWidget(QLabel("Update every:"))
        self.interval_combo = QComboBox()
        self.interval_combo.setObjectName("edfaIntervalCombo")
        for seconds in (2, 5, 10):
            self.interval_combo.addItem(f"{seconds} s", seconds * 1000)
        interval_row.addWidget(self.interval_combo, stretch=1)
        operation_layout.addLayout(interval_row)
        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.start_button = QPushButton("Start")
        self.start_button.setObjectName("edfaStartButton")
        self.start_button.setIcon(QIcon(":/icons/play.svg"))
        self.stop_button = QPushButton("Stop")
        self.stop_button.setObjectName("edfaStopButton")
        self.stop_button.setIcon(QIcon(":/icons/stop.svg"))
        self.start_button.setStyleSheet(
            "QPushButton#edfaStartButton { background-color: #1976d2; color: white; }"
            "QPushButton#edfaStartButton:disabled { background-color: #e0e0e0; color: #888888; }"
        )
        self.stop_button.setStyleSheet(
            "QPushButton#edfaStopButton { background-color: #c62828; color: white; }"
            "QPushButton#edfaStopButton:disabled { background-color: #e0e0e0; color: #888888; }"
        )
        for button in (self.start_button, self.stop_button):
            button.setMinimumHeight(35)
            actions.addWidget(button, stretch=1)
        operation_layout.addLayout(actions)
        controls_layout.addWidget(operation)

        self.error_label = QLabel("")
        self.error_label.setObjectName("edfaErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #b71c1c;")
        self.error_label.hide()
        controls_layout.addWidget(self.error_label)
        self.safety_label = QLabel(
            "Read-only observations cannot certify safe optical conditions. "
            "This tab provides no emission, gain, diode-current, or optical-power controls."
        )
        self.safety_label.setObjectName("edfaSafetyLabel")
        self.safety_label.setWordWrap(True)
        controls_layout.addWidget(self.safety_label)
        controls_layout.addStretch(1)
        root.addWidget(self.controls_panel, stretch=0)

        self.dashboard_panel = QWidget(self)
        self.dashboard_panel.setObjectName("edfaTelemetryContent")
        self.dashboard_panel.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        dashboard_layout = QHBoxLayout(self.dashboard_panel)
        dashboard_layout.setContentsMargins(0, 0, 0, 0)
        dashboard_layout.setSpacing(10)
        self.reading_labels: dict[str, QLabel] = {}

        def metric(grid: QGridLayout, object_name: str, caption: str, row: int, column: int, *, size: int = 15) -> None:
            """Make a compact selectable readout using the app's Geist typography."""
            cell = QWidget()
            stack = QVBoxLayout(cell)
            stack.setContentsMargins(6, 5, 6, 5)
            stack.setSpacing(3)
            heading = QLabel(caption)
            heading.setFont(make_font("sans", 10))
            value = QLabel("—")
            value.setObjectName(object_name)
            value.setFont(make_font("mono", size, QFont.Weight.DemiBold))
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.reading_labels[object_name] = value
            stack.addWidget(heading)
            stack.addWidget(value)
            grid.addWidget(cell, row, column)

        optical = QGroupBox("Optical monitoring")
        optical.setObjectName("edfaOpticalGroup")
        style_group_box_title(optical)
        optical_grid = QGridLayout(optical)
        optical_grid.setContentsMargins(10, 14, 10, 8)
        optical_grid.setSpacing(8)
        optical_grid.setColumnStretch(0, 1)
        optical_grid.setColumnStretch(1, 1)
        metric(optical_grid, "edfaOutputLabel", "Output optical power", 0, 0, size=18)
        metric(optical_grid, "edfaInputLabel", "Input optical power (indicative)", 0, 1, size=18)
        metric(optical_grid, "edfaInputThresholdLabel", "Reported minimum input", 1, 0)
        metric(optical_grid, "edfaSetpointLabel", "Output setpoint (not measured)", 1, 1)
        optical_column = QWidget()
        optical_stack = QVBoxLayout(optical_column)
        optical_stack.setContentsMargins(0, 0, 0, 0)
        optical_stack.setSpacing(10)
        optical_stack.addWidget(optical)

        configuration = QGroupBox("Configuration and limits (manual refresh)")
        configuration.setObjectName("edfaConfigurationGroup")
        style_group_box_title(configuration)
        configuration_grid = QGridLayout(configuration)
        configuration_grid.setContentsMargins(10, 14, 10, 8)
        configuration_grid.setSpacing(5)
        for column in range(2):
            configuration_grid.setColumnStretch(column, 1)
        metric(configuration_grid, "edfaPowerLimitLabel", "Output power limit", 0, 0, size=12)
        metric(configuration_grid, "edfaCurrentSetpointLabel", "Diode current setpoint", 0, 1, size=12)
        metric(configuration_grid, "edfaCurrentLimitLabel", "Diode current limit", 1, 0, size=12)
        metric(configuration_grid, "edfaGainSetpointLabel", "Gain setpoint", 1, 1, size=12)
        metric(configuration_grid, "edfaGainLimitLabel", "Gain limit", 2, 0, size=12)
        metric(configuration_grid, "edfaConfigUpdatedLabel", "Settings read at (UTC)", 2, 1, size=11)
        optical_stack.addWidget(configuration)
        optical_stack.addStretch(1)
        dashboard_layout.addWidget(optical_column, stretch=1)

        health = QGroupBox("Amplifier status")
        health.setObjectName("edfaHealthGroup")
        style_group_box_title(health)
        health_grid = QGridLayout(health)
        health_grid.setContentsMargins(10, 14, 10, 8)
        health_grid.setSpacing(6)
        # Two columns keep long status words and UTC timestamps readable.
        for column in range(2):
            health_grid.setColumnStretch(column, 1)
        metric(health_grid, "edfaCurrentLabel", "Pump diode current", 0, 0, size=13)
        metric(health_grid, "edfaTemperatureLabel", "Case temperature", 0, 1, size=13)
        metric(health_grid, "edfaControlModeLabel", "Control mode", 1, 0, size=13)
        metric(health_grid, "edfaReflectionLabel", "Back-reflection (% of max.)", 1, 1, size=12)
        metric(health_grid, "edfaRawStatusLabel", "Raw status word", 2, 0, size=12)
        metric(health_grid, "edfaUpdatedLabel", "Sampled at (UTC)", 2, 1, size=12)
        metric(health_grid, "edfaEmissionStartingLabel", "Emission starting (bit 5)", 3, 0, size=12)
        metric(health_grid, "edfaThreeSecondStartupLabel", "3-second startup (bit 14)", 3, 1, size=12)
        self.startup_banner_label = QLabel("")
        self.startup_banner_label.setObjectName("edfaStartupBannerLabel")
        self.startup_banner_label.setWordWrap(True)
        self.startup_banner_label.setFont(make_font("sans", 10, QFont.Weight.DemiBold))
        self.startup_banner_label.setStyleSheet(
            "background-color: #fff3e0; color: #b71c1c; border: 1px solid #e65100; padding: 6px; border-radius: 3px;"
        )
        self.startup_banner_label.hide()
        health_grid.addWidget(self.startup_banner_label, 4, 0, 1, 2)
        dashboard_layout.addWidget(health, stretch=1)
        root.addWidget(self.dashboard_panel, stretch=1)

        self.read_button.clicked.connect(self.request_read)
        self.configuration_button.clicked.connect(self.request_configuration)
        self.start_button.clicked.connect(self.request_monitoring)
        self.stop_button.clicked.connect(self.request_stop)
        self._update_controls()

    @property
    def backend_state(self) -> EDFAState:
        """Current read-only EDFA backend connection state."""
        return self._backend_state

    @property
    def shutdown_finished(self) -> bool:
        return self._shutdown_complete or not self._thread_started

    def _is_shutting_down(self) -> bool:
        if self._shutdown_requested or self._shutdown_complete:
            return True
        top_window = self.window()
        return bool(
            top_window is not None and top_window is not self and getattr(top_window, "_shutdown_requested", False)
        )

    def _ensure_worker_started(self) -> None:
        if not self._thread_started and not self._is_shutting_down() and isValid(self.task):
            self._thread_started = True
            self.task.setParent(QCoreApplication.instance())
            self.task.start()

    def request_connect(self) -> None:
        if self._is_shutting_down() or self._operation_pending or self._backend_state is not EDFAState.DISCONNECTED:
            return
        if self.backend_mode == "physical":
            if not self.resource_name:
                self._on_error("Configure the EDFA GPIB resource in the local INI before connecting.")
                return
            result = QMessageBox.question(
                self,
                "Confirm read-only EDFA connection",
                "Connecting can change the GPIB remote/local state. Confirm emission is OFF, "
                "the optical setup is supervised and no other software owns the GPIB controller.\n\n"
                f"Connect read-only to {self.resource_name}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if result != QMessageBox.StandardButton.Yes:
                return
            if self._is_shutting_down() or self._operation_pending or self._backend_state is not EDFAState.DISCONNECTED:
                logger.info("Aborting EDFA connect after confirmation because shutdown or state change occurred.")
                return
        self._operation_pending = True
        self._connect_started = False
        self._identity_text = ""
        self._last_observations = None
        self._last_error = None
        self._last_configuration = None
        self._configuration_pending = False
        self._clear_configuration()
        self._activity = "Connecting"
        self.error_label.clear()
        self.error_label.hide()
        self._update_controls()
        self._publish_status_observations()
        self.connection_status_changed.emit(self._backend_state, self._activity)
        self._ensure_worker_started()
        self.connect_requested.emit(
            self.backend_mode, self.resource_name, self.timeout_ms, self.write_termination, self.read_termination
        )

    def request_disconnect(self) -> None:
        if self._is_shutting_down() or self._operation_pending or self._backend_state is EDFAState.DISCONNECTED:
            return
        self._operation_pending = True
        self._monitoring = False
        self._activity = "Disconnecting"
        self._last_error = None
        self._update_controls()
        self._publish_status_observations()
        self.connection_status_changed.emit(self._backend_state, self._activity)
        self.disconnect_requested.emit()

    def request_read(self) -> None:
        if self._is_shutting_down() or self._operation_pending or self._backend_state is not EDFAState.IDLE:
            return
        self.read_requested.emit()

    def request_configuration(self) -> None:
        if (
            self._is_shutting_down()
            or self._operation_pending
            or self._backend_state is not EDFAState.IDLE
            or self._monitoring
            or self._configuration_pending
        ):
            return
        if self.backend_mode == "physical":
            result = QMessageBox.question(
                self,
                "Confirm extended read-only EDFA queries",
                "Five new configuration readbacks have not yet been qualified on this firmware. "
                "Use the supervised CLI command-by-command procedure first. "
                "These reads do not enable emission, but can change GPIB remote/local state "
                "and may time out. Is this readback explicitly authorized?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if result != QMessageBox.StandardButton.Yes:
                return
            if (
                self._is_shutting_down()
                or self._operation_pending
                or self._backend_state is not EDFAState.IDLE
                or self._monitoring
                or self._configuration_pending
            ):
                logger.info(
                    "Aborting EDFA extended configuration read after confirmation because shutdown or state change occurred."
                )
                return
        self._configuration_pending = True
        self._update_controls()
        self.configuration_requested.emit()

    def request_monitoring(self) -> None:
        if self._is_shutting_down() or self._operation_pending or self._monitoring:
            return
        if self._backend_state is EDFAState.IDLE:
            self.start_requested.emit(int(self.interval_combo.currentData()))

    def request_stop(self) -> None:
        if not self._is_shutting_down() and self._monitoring:
            self.stop_requested.emit()

    @Slot(object, str)
    def _on_state(self, state: EDFAState, activity: str) -> None:
        if self._shutdown_requested:
            return
        # The worker announces initial Disconnected when its thread starts.
        # Do not treat that as the result of our still-queued Connect request.
        if activity == "Disconnected" and self._operation_pending and not self._connect_started:
            return
        if activity == "Connecting":
            self._connect_started = True
        self._backend_state = state
        self._activity = activity
        self._operation_pending = activity in {"Connecting", "Disconnecting"}
        self._monitoring = activity == "Monitoring (read-only)"
        if state is not EDFAState.IDLE:
            self._configuration_pending = False
            if state in (EDFAState.DISCONNECTED, EDFAState.ERROR):
                self._clear_telemetry()
        self._update_controls()
        self._publish_status_observations()
        self.connection_status_changed.emit(state, activity)

    @Slot(str)
    def _set_identity(self, identity: str) -> None:
        if not self._shutdown_requested:
            self._identity_text = identity
            self._publish_status_observations()

    @Slot(object)
    def _on_telemetry(self, report: EDFATelemetry) -> None:
        if self._shutdown_requested:
            return
        previous = self._last_configuration
        relevant_bits = (1 << 0) | (1 << 9) | (1 << 16) | (1 << 18) | (1 << 20)
        if previous is not None and (previous.status.raw_word ^ report.status.raw_word) & relevant_bits:
            self._clear_configuration()
        status = report.status
        data = {
            "edfaOutputLabel": format_edfa_power(
                report.output_power, nonnumeric_reply=report.output_power_non_numeric_reply
            ),
            "edfaInputLabel": format_edfa_power(report.input_power),
            "edfaInputThresholdLabel": format_edfa_power(report.minimum_input_power),
            "edfaSetpointLabel": format_edfa_power(report.power_setpoint),
            "edfaCurrentLabel": f"{report.diode_current_a:.5g} A",
            "edfaTemperatureLabel": f"{report.case_temperature_c:.5g} °C",
            "edfaReflectionLabel": (
                f"{report.back_reflection_percent_of_max:.5g} %"
                if report.back_reflection_percent_of_max is not None
                else "Not available"
            ),
            "edfaControlModeLabel": status.control_mode.name if status.control_mode else "Unknown",
            "edfaRawStatusLabel": f"{status.raw_word} (0x{status.raw_word:08X})",
            "edfaUpdatedLabel": report.acquired_at_utc.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "edfaEmissionStartingLabel": (
                "ASSERTED (bit 5 — startup in progress; not proof of steady emission)"
                if status.emission_starting
                else "Clear (not a safety check)"
            ),
            "edfaThreeSecondStartupLabel": (
                "ASSERTED (bit 14 — 3 s startup delay active)" if status.three_second_startup else "Clear"
            ),
        }
        for key, value in data.items():
            self.reading_labels[key].setText(value)
        self.reading_labels["edfaEmissionStartingLabel"].setStyleSheet(
            "color: #b71c1c;" if status.emission_starting else ""
        )
        self.reading_labels["edfaThreeSecondStartupLabel"].setStyleSheet(
            "color: #b71c1c;" if status.three_second_startup else ""
        )
        startup_flags: list[str] = []
        if status.emission_starting:
            startup_flags.append("Emission starting (bit 5)")
        if status.three_second_startup:
            startup_flags.append("3-second startup (bit 14)")
        if startup_flags:
            self.startup_banner_label.setText(
                "TRANSIENT STARTUP STATE: "
                + "; ".join(startup_flags)
                + " — read-only indicator; not proof of steady emission or optical safety."
            )
            self.startup_banner_label.show()
        else:
            self.startup_banner_label.clear()
            self.startup_banner_label.hide()
        alarms: list[str] = []
        if status.emission_starting:
            alarms.append("Emission starting (bit 5 — not proof of steady emission)")
        if status.three_second_startup:
            alarms.append("3-second startup active (bit 14)")
        if status.interlock_open:
            alarms.append("Interlock open")
        if status.overtemperature:
            alarms.append("Overtemperature")
        if status.input_power_low:
            alarms.append("Input-low flag")
        if status.back_reflection_alarm:
            alarms.append("Back-reflection alarm")
        if status.unassigned_bits:
            alarms.append(f"Unassigned status bits set (0x{status.unassigned_bits:08X})")
        if (
            report.input_power is not None
            and report.minimum_input_power is not None
            and report.input_power.unit is report.minimum_input_power.unit
            and report.input_power.value < report.minimum_input_power.value
        ):
            alarms.append("Input reading below device threshold (even if the input-low flag is clear)")
        self._last_observations = "; ".join(alarms) if alarms else "No alarm bits asserted (not a safety check)"
        self._last_error = None
        self._publish_status_observations()
        self.error_label.clear()
        self.error_label.hide()

    @Slot(object)
    def _on_configuration(self, report: EDFAConfiguration) -> None:
        if self._shutdown_requested:
            return
        self._last_configuration = report
        self._configuration_pending = False
        self._update_controls()
        gain_available = report.status.agc_available
        values = {
            "edfaPowerLimitLabel": format_edfa_power(report.power_limit),
            "edfaCurrentSetpointLabel": f"{report.diode_current_setpoint_a:.5g} A",
            "edfaCurrentLimitLabel": f"{report.diode_current_limit_a:.5g} A",
            "edfaGainSetpointLabel": (
                f"{report.gain_setpoint_db:.5g} dB"
                if report.gain_setpoint_db is not None
                else "Not available"
                if not gain_available
                else "—"
            ),
            "edfaGainLimitLabel": (
                f"{report.gain_limit_db:.5g} dB"
                if report.gain_limit_db is not None
                else "Not available"
                if not gain_available
                else "—"
            ),
            "edfaConfigUpdatedLabel": report.acquired_at_utc.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
        }
        for key, value in values.items():
            self.reading_labels[key].setText(value)
        self._last_error = None
        self.error_label.clear()
        self.error_label.hide()

    @Slot(str)
    def _on_error(self, message: str) -> None:
        self._configuration_pending = False
        self._update_controls()
        self._last_error = message
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))
        self._publish_status_observations()

    def _clear_configuration(self) -> None:
        self._last_configuration = None
        for key in (
            "edfaPowerLimitLabel",
            "edfaCurrentSetpointLabel",
            "edfaCurrentLimitLabel",
            "edfaGainSetpointLabel",
            "edfaGainLimitLabel",
            "edfaConfigUpdatedLabel",
        ):
            self.reading_labels[key].setText("—")

    def _clear_telemetry(self) -> None:
        for label in self.reading_labels.values():
            label.setText("—")
        self.reading_labels["edfaEmissionStartingLabel"].setStyleSheet("")
        self.reading_labels["edfaThreeSecondStartupLabel"].setStyleSheet("")
        self.startup_banner_label.clear()
        self.startup_banner_label.hide()
        self._last_observations = None
        self._last_configuration = None

    def _publish_status_observations(self) -> None:
        """Publish connection and last observation together, never a stale disconnect."""
        prefix = "EDFA [SIM]" if self.backend_mode == "simulation" else "EDFA [GPIB]"
        if self._last_error:
            detail = "Error — see EDFA tab"
        elif self._operation_pending:
            detail = self._activity
        elif self._backend_state is EDFAState.DISCONNECTED:
            detail = "Disconnected"
        elif self._backend_state is EDFAState.ERROR:
            detail = "Recovery required"
        elif self._last_observations is not None:
            detail = self._last_observations
        else:
            detail = "Monitoring — awaiting telemetry" if self._monitoring else "Connected — awaiting telemetry"
        self.observations_changed.emit(f"{prefix}: {detail}")

    def _update_controls(self) -> None:
        ready = self._backend_state is EDFAState.IDLE
        blocked = self._operation_pending or self._shutdown_requested
        self.read_button.setEnabled(not blocked and ready)
        self.configuration_button.setEnabled(
            not blocked and ready and not self._monitoring and not self._configuration_pending
        )
        self.start_button.setEnabled(not blocked and ready and not self._monitoring)
        self.stop_button.setEnabled(not self._shutdown_requested and self._monitoring)
        self.interval_combo.setEnabled(not blocked and not self._monitoring)

    def request_shutdown(self) -> None:
        if self._shutdown_requested or self._shutdown_complete:
            return
        self._shutdown_requested = True
        self._monitoring = False
        self._update_controls()
        if (
            self._thread_started
            and isValid(self.task)
            and isValid(self.task.worker_thread)
            and self.task.worker_thread.isRunning()
        ):
            self._shutdown_timer.start()
            self.shutdown_requested.emit()
        else:
            self._shutdown_complete = True
            self.shutdown_complete.emit()

    @Slot()
    def _on_thread_finished(self) -> None:
        if self._shutdown_complete:
            return
        self._shutdown_timer.stop()
        self._shutdown_complete = True
        self.shutdown_complete.emit()
        if self._pending_widget_close:
            self._pending_widget_close = False
            QTimer.singleShot(0, self, self.close)

    @Slot()
    def _on_shutdown_timeout(self) -> None:
        if self._shutdown_complete:
            return
        message = "EDFA thread is completing a VISA operation; waiting without force-terminating hardware I/O."
        self._on_error(message)
        self.shutdown_timeout.emit(message)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        self.request_shutdown()
        if not self.shutdown_finished:
            self._pending_widget_close = True
            event.ignore()
            return
        self._pending_widget_close = False
        super().closeEvent(event)

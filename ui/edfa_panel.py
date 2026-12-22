"""EDFA tab: explicit read-only connection and nonblocking telemetry display."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Unpack, override

from PySide6.QtCore import QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QMessageBox, QWidget

from hardware.edfa_types import (
    EDFAConfiguration,
    EDFAObservationStatusInput,
    EDFAState,
    EDFATelemetry,
    format_edfa_configuration_fields,
    format_edfa_observations_status,
    format_edfa_power,
    format_edfa_telemetry_view,
)
from logic.edfa_monitor import EDFAMonitorWorker
from ui.edfa_view import (
    ALERT_LABEL_KEYS,
    CONFIG_LABEL_KEYS,
    EDFAPanelKwargs,
    EDFAPanelOptions,
    build_edfa_panel_widgets,
    resolve_edfa_options,
)
from ui.primitives.lifecycle import DeferredCloseGuard, ServiceTaskController, is_widget_shutting_down
from ui.primitives.modals import confirm_guarded_action
from ui.primitives.styling import COLOR_ERROR_TEXT

logger = logging.getLogger("LabApp.edfa_panel")

__all__ = [
    "EDFAPanelKwargs",
    "EDFAPanelOptions",
    "EDFAReadOnlyPanel",
    "EDFAStatusSnapshot",
    "QMessageBox",
    "format_edfa_power",
]

_CONNECT_MSG = (
    "Connecting can change the GPIB remote/local state. Confirm emission is OFF, "
    "the optical setup is supervised and no other software owns the GPIB controller.\n\n"
    "Connect read-only to {resource}?"
)
_CONFIG_MSG = (
    "Five new configuration readbacks have not yet been qualified on this firmware. "
    "Use the supervised CLI command-by-command procedure first. "
    "These reads do not enable emission, but can change GPIB remote/local state "
    "and may time out. Is this readback explicitly authorized?"
)


@dataclass(frozen=True, slots=True)
class EDFAStatusSnapshot:
    """Immutable snapshot of read-only EDFA connection and identity state."""

    state: EDFAState
    activity: str
    shutdown_requested: bool
    operation_pending: bool
    identity_text: str
    simulated: bool
    resource_name: str
    monitoring: bool = False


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
        options: EDFAPanelOptions | None = None,
        **legacy_kwargs: Unpack[EDFAPanelKwargs],
    ) -> None:
        super().__init__(parent)
        opts = resolve_edfa_options(options, legacy_kwargs)
        self.backend_mode, self.resource_name, self.timeout_ms = opts.backend_mode, opts.resource_name, opts.timeout_ms
        self.write_termination, self.read_termination = opts.write_termination, opts.read_termination
        self._backend_state, self._activity, self._identity_text = EDFAState.DISCONNECTED, "Disconnected", ""
        self._operation_pending = self._monitoring = self._configuration_pending = False
        self._shutdown_requested = self._shutdown_complete = self._connect_started = False
        self._last_observations: str | None = None
        self._last_error: str | None = None
        self._last_configuration: EDFAConfiguration | None = None
        self._close_guard = DeferredCloseGuard(self)

        self._init_service_controller(opts.worker)
        w = build_edfa_panel_widgets(self)
        self.controls_panel, self.dashboard_panel = w.controls_panel, w.dashboard_panel
        self.read_button, self.configuration_button, self.interval_combo = (
            w.read_button,
            w.configuration_button,
            w.interval_combo,
        )
        self.start_button, self.stop_button = w.start_button, w.stop_button
        self.error_label, self.safety_label = w.error_label, w.safety_label
        self.reading_labels, self.startup_banner_label = w.reading_labels, w.startup_banner_label
        self.read_button.clicked.connect(self.request_read)
        self.configuration_button.clicked.connect(self.request_configuration)
        self.start_button.clicked.connect(self.request_monitoring)
        self.stop_button.clicked.connect(self.request_stop)
        self._update_controls()

    def _init_service_controller(self, worker: EDFAMonitorWorker | None) -> None:
        self.worker = w = worker if worker is not None else EDFAMonitorWorker()
        ctrl = self._service_controller = ServiceTaskController(
            self, w, thread_name="EDFA-readonly-monitor", shutdown_timeout_ms=5000
        )
        self.task = ctrl.task
        self.task.setParent(self)
        for sig, slot in (
            (ctrl.worker_thread.started, w.initialize),
            (ctrl.service_retired, self._on_thread_finished),
            (ctrl.shutdown_timed_out, self._on_shutdown_timeout),
            (self.connect_requested, w.connect_instrument),
            (self.disconnect_requested, w.disconnect_instrument),
            (self.read_requested, w.read_once),
            (self.configuration_requested, w.read_configuration),
            (self.start_requested, w.start_monitoring),
            (self.stop_requested, w.stop_monitoring),
            (self.shutdown_requested, w.shutdown),
            (w.state_changed, self._on_state),
            (w.identity_ready, self._set_identity),
            (w.telemetry_ready, self.handle_telemetry),
            (w.configuration_ready, self.handle_configuration),
            (w.error_occurred, self.handle_error),
        ):
            sig.connect(slot)

    @property
    def backend_state(self) -> EDFAState:
        return self._backend_state

    @property
    def _thread_started(self) -> bool:
        return self._service_controller.started

    @property
    def _shutdown_timer(self) -> QTimer:
        return self._service_controller.shutdown_timer

    @property
    def _pending_widget_close(self) -> bool:
        return self._close_guard.close_pending

    @_pending_widget_close.setter
    def _pending_widget_close(self, value: bool) -> None:
        self._close_guard.mark_close_pending() if value else self._close_guard.clear_close_pending()

    @property
    def close_pending(self) -> bool:
        return self._close_guard.close_pending

    @property
    def shutdown_finished(self) -> bool:
        return self._shutdown_complete or not self._thread_started

    def status_snapshot(self) -> EDFAStatusSnapshot:
        """Return an immutable snapshot of read-only EDFA connection and identity state."""
        return EDFAStatusSnapshot(
            self._backend_state,
            self._activity,
            self._shutdown_requested,
            self._operation_pending,
            self._identity_text,
            self.backend_mode == "simulation",
            self.resource_name,
            self._monitoring,
        )

    def reset_for_test_reuse(self, *, resource_name: str | None = None) -> None:
        """Reset transient connection, telemetry, and control state for module-scoped test reuse."""
        if resource_name is not None:
            self.resource_name = resource_name
        self._backend_state, self._activity, self._identity_text = EDFAState.DISCONNECTED, "Disconnected", ""
        self._operation_pending = self._monitoring = self._configuration_pending = False
        self._shutdown_requested = self._shutdown_complete = self._connect_started = False
        self._last_observations = self._last_error = self._last_configuration = None
        self._close_guard.clear_close_pending()
        self.clear_telemetry()
        self.error_label.clear_message()
        self._update_controls()

    def is_shutdown_requested(self) -> bool:
        return self._shutdown_requested or self._shutdown_complete

    def _is_shutting_down(self) -> bool:
        return is_widget_shutting_down(self, self._shutdown_requested, self._shutdown_complete)

    def _emit_status(self) -> None:
        self._update_controls()
        self._publish_status_observations()
        self.connection_status_changed.emit(self._backend_state, self._activity)

    def request_connect(self) -> None:
        if self._is_shutting_down() or self._operation_pending or self._backend_state is not EDFAState.DISCONNECTED:
            return
        if self.backend_mode == "physical":
            if not self.resource_name:
                self.handle_error("Configure the EDFA GPIB resource in the local INI before connecting.")
                return
            if not confirm_guarded_action(
                self,
                "Confirm read-only EDFA connection",
                _CONNECT_MSG.format(resource=self.resource_name),
                still_valid=lambda: not self._operation_pending and self._backend_state is EDFAState.DISCONNECTED,
                context="EDFAReadOnlyPanel.request_connect",
            ):
                return
        self._operation_pending, self._connect_started, self._configuration_pending = True, False, False
        self._identity_text, self._activity = "", "Connecting"
        self._last_observations = self._last_error = self._last_configuration = None
        self._clear_configuration()
        self.error_label.clear_message()
        self._emit_status()
        self._service_controller.ensure_started(is_shutting_down=self._is_shutting_down())
        self.connect_requested.emit(
            self.backend_mode, self.resource_name, self.timeout_ms, self.write_termination, self.read_termination
        )

    def request_disconnect(self) -> None:
        if self._is_shutting_down() or self._operation_pending or self._backend_state is EDFAState.DISCONNECTED:
            return
        self._operation_pending, self._monitoring, self._activity, self._last_error = True, False, "Disconnecting", None
        self._emit_status()
        self.disconnect_requested.emit()

    def request_read(self) -> None:
        if not self._is_shutting_down() and not self._operation_pending and self._backend_state is EDFAState.IDLE:
            self.read_requested.emit()

    def _can_request_configuration(self) -> bool:
        return self._backend_state is EDFAState.IDLE and not (
            self._is_shutting_down() or self._operation_pending or self._monitoring or self._configuration_pending
        )

    def request_configuration(self) -> None:
        if not self._can_request_configuration():
            return
        if self.backend_mode == "physical" and not confirm_guarded_action(
            self,
            "Confirm extended read-only EDFA queries",
            _CONFIG_MSG,
            still_valid=self._can_request_configuration,
            context="EDFAReadOnlyPanel.request_configuration",
        ):
            return
        self._configuration_pending = True
        self._update_controls()
        self.configuration_requested.emit()

    def request_monitoring(self) -> None:
        if self._backend_state is EDFAState.IDLE and not (
            self._is_shutting_down() or self._operation_pending or self._monitoring
        ):
            self.start_requested.emit(int(self.interval_combo.currentData()))

    def request_stop(self) -> None:
        if not self._is_shutting_down() and self._monitoring:
            self.stop_requested.emit()

    @Slot(object, str)
    def _on_state(self, state: EDFAState, activity: str) -> None:
        if self._shutdown_requested or (
            activity == "Disconnected" and self._operation_pending and not self._connect_started
        ):
            return
        if activity == "Connecting":
            self._connect_started = True
        self._backend_state, self._activity = state, activity
        self._operation_pending = activity in {"Connecting", "Disconnecting"}
        self._monitoring = activity == "Monitoring (read-only)"
        if state is not EDFAState.IDLE:
            self._configuration_pending = False
            if state in (EDFAState.DISCONNECTED, EDFAState.ERROR):
                self.clear_telemetry()
        self._emit_status()

    @Slot(str)
    def _set_identity(self, identity: str) -> None:
        if not self._shutdown_requested:
            self._identity_text = identity
            self._publish_status_observations()

    @Slot(object)
    def handle_telemetry(self, report: EDFATelemetry) -> None:
        if self._shutdown_requested:
            return
        view = format_edfa_telemetry_view(report, previous_configuration=self._last_configuration)
        if view.invalidates_configuration:
            self._clear_configuration()
        for key, value in view.field_texts:
            self.reading_labels[key].setText(value)
        alert_qss = f"color: {COLOR_ERROR_TEXT};"
        flags = (view.alarms.emission_starting_alert, view.alarms.three_second_startup_alert)
        for key, active in zip(ALERT_LABEL_KEYS, flags, strict=True):
            self.reading_labels[key].setStyleSheet(alert_qss if active else "")
        self.startup_banner_label.show_message(view.alarms.startup_banner_text or "")
        self._last_observations, self._last_error = view.alarms.observations_summary, None
        self._publish_status_observations()
        self.error_label.clear_message()

    @Slot(object)
    def handle_configuration(self, report: EDFAConfiguration) -> None:
        if self._shutdown_requested:
            return
        self._last_configuration, self._configuration_pending, self._last_error = report, False, None
        self._update_controls()
        for key, value in format_edfa_configuration_fields(report):
            self.reading_labels[key].setText(value)
        self.error_label.clear_message()

    @Slot(str)
    def handle_error(self, message: str) -> None:
        self._configuration_pending, self._last_error = False, message
        self._update_controls()
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))
        self._publish_status_observations()

    def _clear_configuration(self) -> None:
        self._last_configuration = None
        for key in CONFIG_LABEL_KEYS:
            self.reading_labels[key].setText("—")

    def clear_telemetry(self) -> None:
        for label in self.reading_labels.values():
            label.setText("—")
        for key in ALERT_LABEL_KEYS:
            self.reading_labels[key].setStyleSheet("")
        self.startup_banner_label.clear_message()
        self._last_observations = self._last_configuration = None

    def _publish_status_observations(self) -> None:
        status = EDFAObservationStatusInput(
            self.backend_mode,
            self._backend_state,
            self._activity,
            self._operation_pending,
            self._monitoring,
            self._last_error,
            self._last_observations,
        )
        self.observations_changed.emit(format_edfa_observations_status(status))

    def _update_controls(self) -> None:
        ready, blocked = self._backend_state is EDFAState.IDLE, self._operation_pending or self._shutdown_requested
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
        self._shutdown_requested, self._monitoring = True, False
        self._update_controls()
        self._service_controller.begin_shutdown(self.shutdown_requested.emit)

    @Slot()
    def _on_thread_finished(self) -> None:
        if self._shutdown_complete:
            return
        self._shutdown_timer.stop()
        self._shutdown_complete = True
        self.shutdown_complete.emit()
        self._close_guard.resume_close_if_pending()

    @Slot()
    def _on_shutdown_timeout(self) -> None:
        if self._shutdown_complete:
            return
        msg = "EDFA thread is completing a VISA operation; waiting without force-terminating hardware I/O."
        self.handle_error(msg)
        self.shutdown_timeout.emit(msg)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self._close_guard.handle_close_event(
            event, is_ready_to_close=lambda: self.shutdown_finished, begin_shutdown=self.request_shutdown
        ):
            super().closeEvent(event)

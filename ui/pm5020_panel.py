"""Standalone, independently operated PM5020 monitoring panel."""

from __future__ import annotations

from typing import Unpack, override

from PySide6.QtCore import QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent, QHideEvent, QIcon, QShowEvent
from PySide6.QtWidgets import QWidget

from hardware.pm5020_types import ChannelConfig, PM5020State, PowerChannel, PowerReading
from logic.pm5020_presenter import (
    HISTORY_SECONDS,
    MAX_HISTORY_POINTS,
    POWER_RANGE_SCALES,
    PM5020StatusSnapshot,
    parse_interval_ms,
)
from logic.pm5020_session import PM5020PanelEnv, PM5020SessionState, pm5020_lease_flags
from logic.pm5020_trace_export import MAX_PM5020_TRACE_SAMPLES, build_pm5020_trace_export_from_columns
from ui.app_settings import AppSettings
from ui.pm5020_actions import PM5020ActionCoordinator
from ui.pm5020_channel_widget import PM5020ChannelControls
from ui.pm5020_controls_view import (
    PM5020PanelKwargs,
    PM5020PanelOptions,
    apply_control_availability,
    build_pm5020_panel_widgets,
    connect_pm5020_channel_signals,
    connect_pm5020_command_signals,
    convert_interval_widget_unit,
    create_pm5020_worker,
    resolve_panel_options,
    restore_pm5020_preferences,
    save_pm5020_preferences,
    synchronized_channel_configs,
)
from ui.pm5020_trace_controller import PM5020TraceController, TraceExportContext
from ui.power_monitor_export_dialog import PowerMonitorExportDialog
from ui.primitives.lifecycle import DeferredCloseGuard, ServiceTaskController, is_widget_shutting_down

MAX_TRACE_SAMPLES = MAX_PM5020_TRACE_SAMPLES

__all__ = [
    "HISTORY_SECONDS",
    "MAX_HISTORY_POINTS",
    "MAX_TRACE_SAMPLES",
    "POWER_RANGE_SCALES",
    "PM5020ChannelControls",
    "PM5020Panel",
    "PM5020PanelKwargs",
    "PM5020PanelOptions",
    "PM5020StatusSnapshot",
    "PowerMonitorExportDialog",
    "QIcon",
    "build_pm5020_trace_export_from_columns",
]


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
        options: PM5020PanelOptions | None = None,
        **legacy_kwargs: Unpack[PM5020PanelKwargs],
    ) -> None:
        super().__init__(parent)
        opts = resolve_panel_options(options, legacy_kwargs)
        self.backend_mode, self.settings, self.resource_name = opts.backend_mode, opts.settings, opts.resource_name
        self.session = PM5020SessionState()
        self.traces = PM5020TraceController(
            self, max_trace_samples=opts.max_trace_samples, on_flush_redraw=self.flush_pending_redraw
        )
        self.action_coordinator = PM5020ActionCoordinator(self)
        self._trace_export_runner = self.traces.export_runner
        self._trace_export_runner.completed.connect(self._on_trace_export_completed)
        self._trace_export_runner.became_idle.connect(self._on_trace_export_idle)
        self._pm_owner_retired = self._shutdown_requested = self._shutdown_dispatched = self._shutdown_complete = False
        self._pause_button_shows_resume: bool | None = None
        self._previous_interval_unit = "s"
        self._close_guard = DeferredCloseGuard(self)
        self.configuration_timer = QTimer(self)
        self.configuration_timer.setSingleShot(True)
        self.configuration_timer.setInterval(120)
        self.configuration_timer.timeout.connect(self._request_automatic_configuration)

        self._init_service_controller(opts)
        w = self._widgets = build_pm5020_panel_widgets(self, backend_mode=self.backend_mode)
        self.controls_panel, self.mode_label, self.error_label = w.controls_panel, w.mode_label, w.error_label
        self.confirm_recovery_button, self.ch1, self.ch2 = w.confirm_recovery_button, w.ch1, w.ch2
        self.interval, self.interval_unit, self.history = w.interval, w.interval_unit, w.history
        self.start_button, self.pause_resume_button, self.stop_button, self.plot_container = (
            w.start_button,
            w.pause_resume_button,
            w.stop_button,
            w.plot_container,
        )
        self._connect_ui_signals()
        if opts.settings is not None:
            self.restore_preferences(opts.settings)
        self._redraw()
        self.update_controls()

    def _init_service_controller(self, opts: PM5020PanelOptions) -> None:
        self.worker = w = create_pm5020_worker(opts)
        ctrl = self.service_controller = ServiceTaskController(
            self, w, thread_name="PM5020-monitor", shutdown_timeout_ms=5000
        )
        self.task = ctrl.task
        self.task.setParent(self)
        for sig, slot in (
            (ctrl.worker_thread.started, w.initialize),
            (ctrl.service_retired, self._on_thread_finished),
            (ctrl.shutdown_timed_out, self._on_shutdown_timeout),
            (w.instrument_state, self._on_instrument_state),
            (w.activity_state, self.handle_activity_state),
            (w.connection_generation_changed, self.session.record_connection_generation),
            (w.reading_ready, self.handle_reading),
            (w.error_occurred, self._show_error),
            (w.configuration_result, self._on_configuration_result),
            (w.monitoring_started, self._on_monitoring_started),
            (w.monitor_interval_result, self.handle_monitor_interval_result),
            (w.recovery_completed, self._on_recovery_completed),
        ):
            sig.connect(slot)
        connect_pm5020_command_signals(self, w)

    def _connect_ui_signals(self) -> None:
        for sig, slot in (
            (self.confirm_recovery_button.clicked, self.prompt_operator_recovery),
            (self.interval_unit.currentTextChanged, self._change_interval_unit),
            (self.interval.editingFinished, self._interval_edit_finished),
            (self.start_button.clicked, self._start),
            (self.pause_resume_button.clicked, self._toggle_pause_resume),
            (self.stop_button.clicked, self.stop_requested),
            (self.ch1.save_traces_button.clicked, self._save_traces),
            (self.ch2.save_traces_button.clicked, self._save_traces),
            (self.ch1.clear_button.clicked, lambda: self._clear_channel(self.ch1)),
            (self.ch2.clear_button.clicked, lambda: self._clear_channel(self.ch2)),
            (self.history.currentIndexChanged, self._redraw),
            (self.interval.textChanged, self._update_controls),
            (self.interval_unit.currentTextChanged, self._update_controls),
        ):
            sig.connect(slot)
        connect_pm5020_channel_signals(
            (self.ch1, self.ch2),
            on_input_changed=self._configuration_input_changed,
            on_edited=self._configuration_edited,
            on_redraw=self._redraw,
        )

    @property
    def _pending_widget_close(self) -> bool:
        return self._close_guard.close_pending

    @_pending_widget_close.setter
    def _pending_widget_close(self, value: bool) -> None:
        self._close_guard.mark_close_pending() if value else self._close_guard.clear_close_pending()

    @property
    def shutdown_flag_set(self) -> bool:
        return self._shutdown_requested

    @property
    def shutdown_finished(self) -> bool:
        return (self._shutdown_complete or not self.service_controller.started) and not self._trace_export_runner.busy

    @property
    def shutdown_completed(self) -> bool:
        return self._shutdown_complete

    @property
    def is_quarantined(self) -> bool:
        return pm5020_lease_flags(self.worker.pm5020_lease_snapshot())[0]

    @property
    def quarantine_reason(self) -> str | None:
        return pm5020_lease_flags(self.worker.pm5020_lease_snapshot())[1]

    @property
    def can_confirm_recovery(self) -> bool:
        return pm5020_lease_flags(self.worker.pm5020_lease_snapshot())[2]

    def status_snapshot(self) -> PM5020StatusSnapshot:
        """Return an immutable snapshot of PM5020 state, quarantine, and shutdown flags."""
        return self.session.status_snapshot(
            self.worker.pm5020_lease_snapshot(),
            shutdown_requested=self._shutdown_requested,
            simulated=self.backend_mode == "simulation",
            resource_name=self.resource_name,
        )

    def show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))

    @Slot(str)
    def _show_error(self, message: str) -> None:
        self.show_error(message)

    def is_shutdown_requested(self) -> bool:
        return self._shutdown_requested or self._shutdown_complete

    def shutdown_active(self) -> bool:
        return is_widget_shutting_down(self, self._shutdown_requested, self._shutdown_complete)

    def build_panel_env(self, *, include_controls: bool = False) -> PM5020PanelEnv:
        quarantined, reason, can_confirm = pm5020_lease_flags(self.worker.pm5020_lease_snapshot())
        return PM5020PanelEnv(
            quarantined,
            reason,
            can_confirm,
            bool(self.error_label.text()),
            self._shutdown_requested,
            self.shutdown_active(),
            self.isVisible(),
            self.traces.redraw_pending,
            self._is_interval_valid() if include_controls else True,
            bool(self.traces.samples),
            self.traces.recording_active,
            self._trace_export_runner.busy,
            self.ch1.auto_range.isChecked(),
            self.ch2.auto_range.isChecked(),
        )

    def emit_status(self) -> None:
        self.update_controls()
        self.connection_status_changed.emit(self.session.backend_state, self.session.activity)

    def restore_preferences(self, settings: AppSettings) -> None:
        self._previous_interval_unit, self.session.requested_interval_ms = restore_pm5020_preferences(
            settings, self._widgets
        )

    def save_preferences(self, settings: AppSettings | None = None) -> None:
        if (target := settings or self.settings) is not None:
            save_pm5020_preferences(target, self._widgets)

    def interval_ms(self) -> int:
        return parse_interval_ms(
            self.interval.text(), self.interval_unit.currentText(), acceptable_input=self.interval.hasAcceptableInput()
        )

    def _is_interval_valid(self) -> bool:
        try:
            self.interval_ms()
        except ValueError:
            return False
        return True

    @Slot(str)
    def _change_interval_unit(self, unit: str) -> None:
        ms = convert_interval_widget_unit(self.interval, self._previous_interval_unit, unit)
        self._previous_interval_unit = unit
        self.update_controls()
        if ms is not None:
            self.action_coordinator.on_interval_edit_finished()
        else:
            self.show_error("Enter an update interval between 250 and 5000 ms.")

    def stop_ui_timers(self) -> None:
        """Stop all panel-owned UI, redraw, and shutdown timers."""
        self.traces.redraw_timer.stop()
        self.service_controller.shutdown_timer.stop()
        self.configuration_timer.stop()

    def reset_for_test_reuse(self) -> None:
        """Reset transient shutdown, session, and trace state for module-scoped test reuse."""
        self.stop_ui_timers()
        self._shutdown_requested = False
        self._shutdown_dispatched = False
        self._shutdown_complete = False
        self._pm_owner_retired = False
        self._close_guard.clear_close_pending()
        self._previous_interval_unit = self.interval_unit.currentText() or "s"
        self.traces.recording_active = False
        self.session.monitor_session = False
        self.session.paused = False
        self.session.sync_active = False
        self.clear_trace_recording(confirm=False)

    def prepare_shutdown(self) -> None:
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        self.configuration_timer.stop()
        self.traces.redraw_timer.stop()
        self.update_controls()

    def ensure_worker_started(self) -> None:
        self.service_controller.ensure_started(is_shutting_down=self.shutdown_active())

    def synchronized_channel_configs(self) -> tuple[tuple[PowerChannel, ChannelConfig], ...]:
        return synchronized_channel_configs(self.ch1, self.ch2)

    def begin_synchronized_handoff(self, token: int) -> int:
        return self.action_coordinator.begin_synchronized_handoff(token)

    def finish_synchronized_handoff(self) -> None:
        self.action_coordinator.finish_synchronized_handoff()

    def request_synchronized_recovery(self, operator_confirmed: bool = True) -> None:
        self.action_coordinator.request_synchronized_recovery(operator_confirmed=operator_confirmed)

    def refresh_after_external_recovery(self) -> None:
        self.action_coordinator.refresh_after_external_recovery()

    @Slot()
    def prompt_operator_recovery(self) -> bool:
        return self.action_coordinator.prompt_operator_recovery()

    def confirm_recovery(self, *, operator_confirmed: bool = False) -> bool:
        return self.action_coordinator.confirm_recovery(operator_confirmed=operator_confirmed)

    @Slot(int, bool, str)
    def _on_recovery_completed(self, _generation: int, success: bool, message: str) -> None:
        self.action_coordinator.on_recovery_completed(success, message)

    def request_connect(self) -> None:
        self.action_coordinator.request_connect()

    def request_disconnect(self) -> None:
        self.action_coordinator.request_disconnect()

    @Slot()
    def _request_automatic_configuration(self) -> None:
        self.action_coordinator.request_automatic_configuration()

    @Slot()
    def _interval_edit_finished(self) -> None:
        self.action_coordinator.on_interval_edit_finished()

    @Slot(int, int, int, bool, str)
    def handle_monitor_interval_result(
        self, generation: int, session_id: int, request_id: int, success: bool, message: str
    ) -> None:
        self.action_coordinator.on_monitor_interval_result(generation, session_id, request_id, success, message)

    @Slot()
    def _start(self) -> None:
        self.action_coordinator.start_monitoring()

    @Slot()
    def _toggle_pause_resume(self) -> None:
        self.action_coordinator.toggle_pause_resume()

    @Slot()
    def _configuration_input_changed(self, *_args: object) -> None:
        self.action_coordinator.on_configuration_input_changed()

    @Slot()
    def _configuration_edited(self, *_args: object) -> None:
        self.action_coordinator.on_configuration_edited()

    @Slot(object)
    def _on_instrument_state(self, state: PM5020State) -> None:
        self.action_coordinator.on_instrument_state(state)

    @Slot(str)
    def handle_activity_state(self, activity: str) -> None:
        self.action_coordinator.on_activity_state(activity)

    @Slot(int, int, int, bool, str)
    def _on_configuration_result(
        self, generation: int, request_id: int, revision: int, success: bool, message: str
    ) -> None:
        self.action_coordinator.on_configuration_result(generation, request_id, revision, success, message)

    @Slot(int, int)
    def _on_monitoring_started(self, generation: int, session_id: int) -> None:
        self.action_coordinator.on_monitoring_started(generation, session_id)

    def has_unsaved_acquisition(self) -> bool:
        return self.traces.has_unsaved()

    def clear_trace_recording(self, *, confirm: bool = True) -> bool:
        cleared = self.traces.clear_recording(
            self,
            confirm=confirm,
            is_monitor_session_active=lambda: self.session.monitor_session,
            is_shutting_down=self.shutdown_active,
        )
        if cleared:
            self.update_controls()
        return cleared

    def _clear_channel(self, channel: PM5020ChannelControls, *, confirm: bool = True) -> bool:
        return self.action_coordinator.clear_channel(channel, confirm=confirm)

    def clear_history(self, *, confirm: bool = False) -> bool:
        return self.action_coordinator.clear_history(confirm=confirm)

    @Slot(object, float)
    def handle_reading(self, reading: PowerReading, elapsed_s: float) -> None:
        if self.traces.handle_reading(self, self._widgets, reading, elapsed_s, shutting_down=self.shutdown_active()):
            self.update_controls()
        self.session.last_elapsed = max(self.session.last_elapsed, elapsed_s)

    @Slot()
    def flush_pending_redraw(self) -> None:
        self.traces.flush_redraw(self, self._widgets, self.session.last_elapsed, shutting_down=self.shutdown_active())

    def request_redraw(self) -> None:
        self.traces.request_redraw(self, self._widgets, self.session.last_elapsed)

    @Slot()
    def _redraw(self, *_args: object) -> None:
        self.request_redraw()

    def redraw_now(self) -> None:
        self.traces.redraw_now(self._widgets, self.session.last_elapsed)

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self.traces.redraw_pending and not self.shutdown_active():
            self.flush_pending_redraw()

    @override
    def hideEvent(self, event: QHideEvent) -> None:
        self.traces.redraw_timer.stop()
        super().hideEvent(event)

    def update_controls(self) -> None:
        avail = self.session.compute_availability(self.build_panel_env(include_controls=True))
        self._pause_button_shows_resume = apply_control_availability(
            self._widgets,
            avail,
            pause_shows_resume=self._pause_button_shows_resume,
            tooltip_update=self.traces.next_tooltip_if_changed(),
        )

    @Slot()
    def _update_controls(self, *_args: object) -> None:
        self.update_controls()

    @Slot()
    def _save_traces(self) -> None:
        ctx = TraceExportContext(
            self,
            self.backend_mode,
            self.settings,
            PowerMonitorExportDialog,
            build_pm5020_trace_export_from_columns,
            lambda: self.traces.can_start_export(
                shutting_down=self.shutdown_active(),
                monitor_session=self.session.monitor_session,
                sync_active=self.session.sync_active,
            ),
            self.show_error,
        )
        if self.traces.save_traces(ctx):
            self.update_controls()

    @Slot(object)
    def _on_trace_export_completed(self, outcome: object) -> None:
        self.traces.handle_export_completed(self, outcome)

    @Slot()
    def _on_trace_export_idle(self) -> None:
        self.update_controls()
        self._complete_shutdown_if_ready()

    def _complete_shutdown_if_ready(self) -> None:
        if self._shutdown_complete or not self._pm_owner_retired or self._trace_export_runner.busy:
            return
        self._shutdown_complete = True
        self.connection_status_changed.emit(self.session.backend_state, "Disconnected")
        self.shutdown_complete.emit()
        self._close_guard.resume_close_if_pending()

    @Slot()
    def _on_thread_finished(self) -> None:
        if self._shutdown_complete:
            return
        self.service_controller.shutdown_timer.stop()
        self._pm_owner_retired = True
        self._complete_shutdown_if_ready()

    @Slot()
    def _on_shutdown_timeout(self) -> None:
        if self._shutdown_complete:
            return
        msg = (
            "PM5020 is still finishing a device call. The application is waiting safely; "
            "the instrument thread will not be terminated."
        )
        self.show_error(msg)
        self.shutdown_timeout.emit(msg)

    def request_shutdown(self) -> None:
        if self._shutdown_complete or self._shutdown_dispatched:
            return
        self._shutdown_requested = self._shutdown_dispatched = True
        self.configuration_timer.stop()
        self.traces.redraw_timer.stop()
        self.update_controls()
        self.connection_status_changed.emit(self.session.backend_state, "Shutting down")
        self.service_controller.begin_shutdown(self.shutdown_requested.emit)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self._close_guard.handle_close_event(
            event, is_ready_to_close=lambda: self.shutdown_finished, begin_shutdown=self.request_shutdown
        ):
            super().closeEvent(event)

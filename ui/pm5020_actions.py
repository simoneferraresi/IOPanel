"""Connection, recovery, synchronized-handoff, and monitoring action coordinator for ``PM5020Panel``."""

from __future__ import annotations

from typing import Any

from shiboken6 import isValid

from hardware.pm5020_types import PM5020State
from logic.device_lease_registry import DeviceRecoveryRequired
from logic.pm5020_presenter import validate_start_preconditions
from logic.pm5020_session import pm5020_lease_flags
from ui.pm5020_controls_view import prompt_pm5020_recovery

_CONFIRMED_INTERVAL_TIP = (
    "Active interval confirmed at {ms} ms; actual acquisition rate depends on USB/instrument latency"
)
_SYNC_QUARANTINE_ERR = "PM5020 is quarantined by a synchronized acquisition; confirm recovery on the SHG tab."


class PM5020ActionCoordinator:
    """Orchestrate PM5020 connect/disconnect, recovery, configuration, and monitoring flows."""

    def __init__(self, panel: Any) -> None:
        self._panel = panel

    def begin_synchronized_handoff(self, token: int) -> int:
        p = self._panel
        generation = p.session.begin_synchronized_handoff(
            backend_mode=p.backend_mode, shutting_down=p.shutdown_active()
        )
        p.configuration_timer.stop()
        p.ensure_worker_started()
        p.sync_quiesce_requested.emit(token, generation)
        p.emit_status()
        return generation

    def finish_synchronized_handoff(self) -> None:
        p = self._panel
        p.configuration_timer.stop()
        quarantined, reason, _ = pm5020_lease_flags(p.worker.pm5020_lease_snapshot())
        err = p.session.finish_synchronized_handoff(
            quarantined=quarantined,
            shutdown_requested=p.shutdown_flag_set,
            quarantine_reason=reason,
            has_error_text=bool(p.error_label.text()),
        )
        if err is not None:
            p.show_error(err)
        p.emit_status()

    def request_synchronized_recovery(self, *, operator_confirmed: bool) -> None:
        p = self._panel
        if operator_confirmed is not True or p.shutdown_active():
            return
        if not p.service_controller.is_running and not p.worker.has_synchronized_state:
            return
        p.ensure_worker_started()
        p.sync_recovery_requested.emit(True)

    def refresh_after_external_recovery(self) -> None:
        p = self._panel
        if p.is_quarantined:
            return
        p.error_label.clear_message()
        p.session.reset_for_external_recovery()
        p.configuration_timer.stop()
        p.emit_status()

    def prompt_operator_recovery(self) -> bool:
        p = self._panel
        quarantined, reason, can_confirm = pm5020_lease_flags(p.worker.pm5020_lease_snapshot())
        gate = p.session.check_recovery_gate(
            shutting_down=p.shutdown_active(), quarantined=quarantined, can_confirm=can_confirm
        )
        if gate == "external_quarantine":
            p.show_error(_SYNC_QUARANTINE_ERR)
        if gate != "confirm":
            return False
        confirmed = prompt_pm5020_recovery(
            p,
            reason or "PM5020 disconnect or state verification failed.",
            still_valid=lambda: (
                not p.session.sync_active and not p.session.connection_request_pending and p.can_confirm_recovery
            ),
        )
        return p.confirm_recovery(operator_confirmed=True) if confirmed else False

    def confirm_recovery(self, *, operator_confirmed: bool) -> bool:
        p = self._panel
        if operator_confirmed is not True:
            raise DeviceRecoveryRequired("External operator must confirm PM5020 recovery explicitly")
        quarantined, _reason, can_confirm = pm5020_lease_flags(p.worker.pm5020_lease_snapshot())
        gate = p.session.check_recovery_gate(
            shutting_down=p.shutdown_active(), quarantined=quarantined, can_confirm=can_confirm
        )
        if gate == "external_quarantine":
            p.show_error(_SYNC_QUARANTINE_ERR)
        if gate != "confirm":
            return False
        p.ensure_worker_started()
        p.configuration_timer.stop()
        p.recovery_confirm_requested.emit(p.session.begin_recovery(), True)
        p.emit_status()
        return True

    def on_recovery_completed(self, success: bool, message: str) -> None:
        p = self._panel
        p.session.connection_request_pending = p.session.connection_operation_started = False
        if success and not p.is_quarantined:
            p.error_label.clear_message()
        elif message:
            p.show_error(message)
        p.emit_status()

    def request_connect(self) -> None:
        p = self._panel
        quarantined, reason, _ = pm5020_lease_flags(p.worker.pm5020_lease_snapshot())
        gate = p.session.check_connect_gate(shutting_down=p.shutdown_active(), quarantined=quarantined)
        if gate == "ignore":
            return
        if gate == "quarantined":
            if p.error_label.text():
                p.error_label.show()
            else:
                p.show_error(reason or "PM5020 is quarantined until explicit recovery.")
            p.emit_status()
            return
        p.error_label.clear_message()
        p.ensure_worker_started()
        p.configuration_timer.stop()
        mode = "Simulator" if p.backend_mode == "simulation" else "Physical PM5020"
        p.connect_requested.emit(mode, p.resource_name, p.session.begin_connect())
        p.emit_status()

    def request_disconnect(self) -> None:
        p = self._panel
        if not p.session.check_disconnect_gate(shutdown_requested=p.shutdown_flag_set):
            return
        p.configuration_timer.stop()
        p.disconnect_requested.emit(p.session.begin_disconnect())
        p.emit_status()

    def request_automatic_configuration(self) -> None:
        p = self._panel
        if not p.session.can_auto_configure(shutdown_requested=p.shutdown_flag_set):
            return
        channels = [ch for ch in (p.ch1, p.ch2) if ch.enabled.isChecked()]
        if not channels:
            p.show_error("Enable at least one channel before starting monitoring.")
            return
        try:
            settings = tuple((ch.channel, ch.channel_config()) for ch in channels)
        except ValueError as exc:
            p.show_error(f"Invalid channel settings: {exc}")
            return
        p.channels_requested.emit(tuple(ch.channel for ch in channels))
        p.configure_requested.emit(p.session.build_configuration_request(settings))
        p.update_controls()

    def send_interval_update(self) -> None:
        p = self._panel
        if (payload := p.session.allocate_interval_update(shutdown_requested=p.shutdown_flag_set)) is not None:
            p.interval_update_requested.emit(*payload)

    def on_interval_edit_finished(self) -> None:
        p = self._panel
        try:
            value = p.interval_ms()
        except ValueError as exc:
            p.show_error(str(exc))
            p.update_controls()
            return
        p.session.requested_interval_ms = value
        p.update_controls()
        if p.session.needs_interval_update(value):
            self.send_interval_update()

    def on_monitor_interval_result(
        self, generation: int, session_id: int, request_id: int, success: bool, message: str
    ) -> None:
        p = self._panel
        confirmed_ms, report_error = p.session.apply_interval_result(
            generation, session_id, request_id, success=success
        )
        if confirmed_ms is not None:
            p.traces.final_poll_ms = confirmed_ms
            p.interval.setToolTip(_CONFIRMED_INTERVAL_TIP.format(ms=confirmed_ms))
        elif report_error and message:
            p.show_error(f"Could not update monitoring interval: {message}")

    def start_monitoring(self) -> None:
        p = self._panel
        enabled_controls = tuple(ch for ch in (p.ch1, p.ch2) if ch.enabled.isChecked())
        enabled = tuple(ch.channel for ch in enabled_controls)
        pre = validate_start_preconditions(
            enabled, sync_active=p.session.sync_active, start_button_enabled=p.start_button.isEnabled()
        )
        if not pre.can_proceed:
            if pre.error_message:
                p.show_error(pre.error_message)
            return
        try:
            interval_ms = p.interval_ms()
            p.session.pending_start_configs = tuple((ch.channel, ch.channel_config()) for ch in enabled_controls)
        except ValueError as exc:
            p.show_error(str(exc))
            return
        still_ok = lambda: (
            not (p.session.sync_active or p.shutdown_active() or p.session.monitor_session)
            and p.start_button.isEnabled()
        )
        if not p.traces.confirm_replace_before_start(p, still_valid=still_ok):
            if isValid(p):
                p.session.pending_start_configs = ()
            return
        p.channels_requested.emit(enabled)
        p.session.requested_interval_ms = p.session.starting_interval_ms = interval_ms
        p.start_requested.emit(interval_ms)

    def toggle_pause_resume(self) -> None:
        p = self._panel
        if p.session.sync_active or not p.pause_resume_button.isEnabled():
            return
        action, interval_ms = p.session.request_pause_or_resume()
        if action == "resume" and interval_ms is not None:
            p.update_controls()
            p.resume_requested.emit(interval_ms)
        elif action == "pause":
            p.pause_requested.emit()

    def _apply_banner(self, error_message: str | None, show_existing: bool) -> None:
        p = self._panel
        if error_message is not None:
            p.show_error(error_message)
        elif show_existing:
            p.error_label.show()

    def on_instrument_state(self, state: PM5020State) -> None:
        p = self._panel
        tr = p.session.apply_instrument_state(state, p.build_panel_env())
        if tr.ignore:
            return
        if tr.invalidate_configuration:
            p.configuration_timer.stop()
        if tr.enter_recovery:
            p.traces.finish_recording()
            self._apply_banner(tr.error_message, tr.show_existing_error)
        p.update_controls()
        if tr.start_configuration_timer:
            p.configuration_timer.start()
        p.connection_status_changed.emit(p.session.backend_state, p.session.activity)

    def on_activity_state(self, activity: str) -> None:
        p = self._panel
        tr = p.session.apply_activity_state(activity, p.build_panel_env())
        if tr.ignore:
            return
        if tr.clear_error:
            p.error_label.clear_message()
        else:
            self._apply_banner(tr.error_message, tr.show_existing_error)
        if tr.session_action == "monitor" and tr.resumed_interval_ms is not None:
            p.traces.final_poll_ms = tr.resumed_interval_ms
            p.interval.setToolTip(_CONFIRMED_INTERVAL_TIP.format(ms=tr.resumed_interval_ms))
            if tr.send_interval_update:
                self.send_interval_update()
        elif tr.session_action == "stop":
            p.traces.finish_recording()
        p.update_controls()
        if tr.start_configuration_timer:
            p.configuration_timer.start()
        if tr.flush_redraw:
            p.flush_pending_redraw()
        p.connection_status_changed.emit(p.session.backend_state, p.session.activity)

    def on_configuration_result(
        self, generation: int, request_id: int, revision: int, success: bool, message: str
    ) -> None:
        p = self._panel
        matched, valid, suffix = p.session.apply_configuration_result(generation, request_id, revision, success=success)
        if not matched:
            return
        if valid and not p.is_quarantined:
            p.error_label.clear_message()
            p.session.activity = "Connected / idle"
        else:
            p.show_error(message or "Settings changed or the PM5020 state changed before confirmation.")
        for ch in (p.ch1, p.ch2):
            ch.set_input_filter_tooltip_status(suffix)
        p.update_controls()

    def on_monitoring_started(self, generation: int, session_id: int) -> None:
        p = self._panel
        if not p.session.can_accept_monitoring_started(generation, shutting_down=p.shutdown_active()):
            return
        p.clear_history()
        configs = p.session.pending_start_configs or tuple(
            (ch.channel, ch.channel_config()) for ch in (p.ch1, p.ch2) if ch.enabled.isChecked()
        )
        p.session.pending_start_configs = ()
        p.traces.begin_session(configs, p.session.starting_interval_ms)
        need_update = p.session.apply_monitoring_started(session_id)
        p.update_controls()
        if need_update:
            self.send_interval_update()

    def on_configuration_input_changed(self) -> None:
        p = self._panel
        p.session.bump_settings_revision()
        p.configuration_timer.stop()
        p.update_controls()

    def on_configuration_edited(self) -> None:
        p = self._panel
        p.session.bump_settings_revision()
        p.configuration_timer.stop()
        if p.session.can_schedule_config_edit():
            p.configuration_timer.start()
        for ch in (p.ch1, p.ch2):
            ch.set_input_filter_tooltip_status("awaiting configuration acknowledgement")
        p.update_controls()

    def clear_channel(self, channel: Any, *, confirm: bool) -> bool:
        p = self._panel
        cleared, dirty = p.traces.clear_channel(p, channel, confirm=confirm, is_shutting_down=p.shutdown_active)
        if not cleared:
            return False
        if dirty:
            p.update_controls()
        p.request_redraw()
        return True

    def clear_history(self, *, confirm: bool) -> bool:
        p = self._panel
        cleared, dirty = p.traces.clear_all(p, (p.ch1, p.ch2), confirm=confirm, is_shutting_down=p.shutdown_active)
        if not cleared:
            return False
        p.session.last_elapsed = 0.0
        if dirty:
            p.update_controls()
        p.request_redraw()
        return True

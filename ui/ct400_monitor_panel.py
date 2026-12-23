"""CT400 live power-monitor and recording control panel (Layer 3C; zero Tab-1 scan coupling)."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from typing import override

from PySide6.QtCore import QMetaObject, QSignalBlocker, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QWidget

from hardware.ct400_types import Enable, LaserInput, PowerData
from hardware.interfaces import AbstractCT400, CT400SafetyIssue
from logic.config_model import AppConfig
from logic.ct400_panel_presenter import MonitorInputDraft, map_detector_powers_to_ui, validate_monitor_inputs
from logic.ct400_workers import PowerFetchWorker
from logic.laser_power import format_wavelength_nm, resolve_safe_disable_parameters
from logic.power_monitor_recording import (
    PowerMonitorRecording,
    PowerMonitorRecordingSample,
    PowerMonitorRecordingStopReason,
)
from logic.power_monitor_session import RecordingSettingsDraft, build_monitor_disable_safety_issue
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from ui.assets import ui_icon
from ui.constants import ID_CT400_MONITOR_PANEL, MONITOR_TIMER_INTERVAL_MS, PROP_MONITORING
from ui.ct400_common_controls import CT400InstrumentPanelBase, is_panel_shutting_down
from ui.ct400_monitor_recording import build_monitor_panel_sections
from ui.primitives.lifecycle import DeferredCloseGuard
from ui.primitives.styling import repolish_widget

logger = logging.getLogger("LabApp.control_panel")


def _ct400_error_types() -> tuple[type[Exception], ...]:
    ct400_mod = sys.modules.get("hardware.ct400")
    error_cls = getattr(ct400_mod, "CT400Error", None) if ct400_mod is not None else None
    return (error_cls,) if isinstance(error_cls, type) and issubclass(error_cls, Exception) else ()


class HistogramControlPanel(CT400InstrumentPanelBase):
    """Tab-0 CT400 live power monitor and time-series recording control panel."""

    shutdown_complete = Signal()
    power_data_ready = Signal(dict)
    monitor_safety_uncertain = Signal(object)
    operation_started = Signal()
    operation_finished = Signal()
    recording_started = Signal(object)
    recording_sample_captured = Signal(object)
    recording_completed = Signal(object)
    recording_discarded = Signal()
    recording_finalization_failed = Signal(str)

    def __init__(
        self,
        ct400_device: AbstractCT400 | None,
        config: AppConfig,
        parent: QWidget | None = None,
    ) -> None:
        self.monitoring = self._monitor_stop_pending = self._monitor_starting = False
        self._active_monitor_device: AbstractCT400 | None = None
        self._active_monitor_laser_input: LaserInput | None = None
        self._monitor_laser_active = self._safety_quarantined = False
        self._last_disable_safety_issue: CT400SafetyIssue | None = None
        self._worker_shutdown_requested = self._worker_shutdown_complete = False
        super().__init__(ct400_device, config, initial_power_unit=config.histogram_defaults.power_unit, parent=parent)
        self.power_fetch_thread = QThread(self)
        self.power_fetch_worker = PowerFetchWorker(ct400_device)
        self.timer = QTimer(self)
        self._close_guard = DeferredCloseGuard(self)

        self.setObjectName(ID_CT400_MONITOR_PANEL)
        self._init_ui()
        self.input_port.currentIndexChanged.connect(self._refresh_action_state)
        self._setup_worker_and_timer()
        self.on_instrument_connected(self.is_instrument_connected)
        self.power_fetch_thread.start()

    @property
    def _close_pending(self) -> bool:
        return self._close_guard.close_pending

    @_close_pending.setter
    def _close_pending(self, value: bool) -> None:
        self._close_guard.mark_close_pending() if value else self._close_guard.clear_close_pending()

    @property
    def last_recording(self) -> PowerMonitorRecording | None:
        return self.recording.last_recording

    @last_recording.setter
    def last_recording(self, value: PowerMonitorRecording | None) -> None:
        self.recording.last_recording = value

    @property
    def monitor_stop_pending(self) -> bool:
        return self._monitor_stop_pending

    @property
    def monitor_starting(self) -> bool:
        return self._monitor_starting

    @property
    def safety_quarantined(self) -> bool:
        return self._safety_quarantined

    def _init_ui(self) -> None:
        sections = build_monitor_panel_sections(self, self.config)
        self.wavelength_input, self.detector_cbs = sections.wavelength_input, sections.detector_cbs
        self.monitor_btn, self.recording = sections.monitor_btn, sections.recording
        self.record_btn = self.recording.record_btn
        self._record_icon, self._stop_recording_icon = self.recording.record_icon, self.recording.stop_recording_icon
        self.recording_elapsed_label, self.recording_error_label = (
            self.recording.elapsed_label,
            self.recording.error_label,
        )
        self.recording.recording_started.connect(self.recording_started)
        self.recording.recording_sample_captured.connect(self.recording_sample_captured)
        self.recording.recording_completed.connect(self.recording_completed)
        self.recording.recording_discarded.connect(self.recording_discarded)
        self.recording.recording_finalization_failed.connect(self.recording_finalization_failed)
        for group in (sections.config_group, sections.detector_group, sections.operation_group):
            self.main_layout.addWidget(group)
        self.main_layout.addStretch(1)
        self.monitor_btn.clicked.connect(self._toggle_monitoring)
        self.record_btn.clicked.connect(self._toggle_recording)
        for cb in self.detector_cbs:
            cb.stateChanged.connect(self._detector_selection_changed)
        self.load_defaults_from_config()

    def load_defaults_from_config(self, config: AppConfig | None = None) -> None:
        cfg = self.config if config is None else config
        scan_defaults, hist_defaults = cfg.scan_defaults, cfg.histogram_defaults
        self.wavelength_input.setText(
            format_wavelength_nm(
                hist_defaults.wavelength_nm,
                min_wavelength_nm=scan_defaults.min_wavelength_nm,
                max_wavelength_nm=scan_defaults.max_wavelength_nm,
            )
        )
        self.common_laser_group.set_power_from_defaults(hist_defaults.laser_power, hist_defaults.power_unit)
        self.common_laser_group.select_input_port_value(hist_defaults.input_port)
        for index, checkbox in enumerate(self.detector_cbs):
            with QSignalBlocker(checkbox):
                checkbox.setChecked(getattr(hist_defaults, f"detector_{index + 1}_enabled", False))

    def _setup_worker_and_timer(self) -> None:
        self.power_fetch_worker.moveToThread(self.power_fetch_thread)
        self.power_fetch_worker.data_ready.connect(self._handle_worker_data_ready)
        self.power_fetch_worker.error_occurred.connect(self._handle_worker_error)
        self.power_fetch_worker.stop_completed.connect(self._finish_monitor_stop)
        self.power_fetch_thread.started.connect(lambda: logger.info("Power fetch worker thread started."))
        retire_worker_on_thread_finish(self.power_fetch_thread, self.power_fetch_worker)
        self.power_fetch_thread.finished.connect(self._finish_worker_shutdown)
        self.power_fetch_thread.finished.connect(
            lambda: logger.info("Power fetch worker thread finished and cleaned up.")
        )
        # Connect deleteLater LAST so cross-thread QObject::doActivate never
        # destroys power_fetch_thread before queuing _finish_worker_shutdown.
        self.power_fetch_thread.finished.connect(self.power_fetch_thread.deleteLater)
        self.timer.setInterval(MONITOR_TIMER_INTERVAL_MS)
        self.timer.timeout.connect(self._request_power_fetch_from_worker)

    @override
    def set_instrument(self, ct400_device: AbstractCT400 | None, *, simulated: bool | None = None) -> None:
        if ct400_device is not self.ct400:
            self._safety_quarantined = False
            self._last_disable_safety_issue = None
        super().set_instrument(ct400_device, simulated=simulated)
        if hasattr(self, "power_fetch_worker"):
            self.power_fetch_worker.set_instrument(self.ct400)

    @override
    def is_shutting_down(self) -> bool:
        return is_panel_shutting_down(self, self._shutdown_requested, self._worker_shutdown_requested)

    _is_shutting_down = is_shutting_down

    def safety_issue(self) -> CT400SafetyIssue | None:
        return self._last_disable_safety_issue

    def clear_safety_quarantine(self) -> None:
        self._safety_quarantined = False
        self._last_disable_safety_issue = None
        self.on_instrument_connected(self.is_instrument_connected)

    @override
    def _get_configurable_widgets(self) -> list[QWidget]:
        return [self.wavelength_input, *self.common_laser_group.configurable_widgets()]

    @override
    def is_busy(self) -> bool:
        return self.monitoring or self._monitor_stop_pending

    @override
    def _force_stop(self) -> None:
        self._stop_monitoring(instrument_error_or_disconnect=True)

    @override
    def _owns_operation_state(self, state: str) -> bool:
        return state == "MONITORING" and self.monitoring and not self._monitor_stop_pending

    @override
    def on_instrument_connected(self, is_connected: bool) -> None:
        super().on_instrument_connected(is_connected)
        availability = self._apply_control_availability(
            is_connected=is_connected,
            action_kind="monitor",
            action_button=self.monitor_btn,
            stop_pending=self._monitor_stop_pending,
            safety_quarantined=self._safety_quarantined,
        )
        detectors_enabled = (
            availability.config_inputs_enabled and not self._worker_shutdown_requested and not self._safety_quarantined
        )
        for cb in self.detector_cbs:
            cb.setEnabled(detectors_enabled)

    @Slot()
    def _toggle_monitoring(self) -> None:
        self._stop_monitoring() if self.monitoring else self.start_monitoring()

    def _validate_and_command_monitor(self, ct400: AbstractCT400) -> None:
        params = validate_monitor_inputs(
            MonitorInputDraft(
                wavelength_text=self.wavelength_input.text(),
                wavelength_acceptable=self.wavelength_input.hasAcceptableInput(),
                laser_power_mw=self.get_laser_power_mw(),
                input_port=self.input_port.currentData(),
                detector_flags=tuple(cb.isChecked() for cb in self.detector_cbs),
                min_wavelength_nm=self.config.scan_defaults.min_wavelength_nm,
                max_wavelength_nm=self.config.scan_defaults.max_wavelength_nm,
            )
        )
        det_enables = [Enable.ENABLE if checked else Enable.DISABLE for checked in params.detector_flags]
        ct400.set_detector_array(det_enables[1], det_enables[2], det_enables[3], Enable.DISABLE)
        ct400.cmd_laser(params.input_port, Enable.ENABLE, params.wavelength_nm, params.laser_power_mw)
        self._active_monitor_device, self._active_monitor_laser_input = ct400, params.input_port
        self._monitor_laser_active, self._last_disable_safety_issue = True, None
        logger.info(
            "Monitor Panel: Laser commanded for monitoring. Port %s, WL %snm, P %.3fmW",
            params.input_port.value,
            params.wavelength_nm,
            params.laser_power_mw,
        )

    def _apply_monitoring_settings(self) -> bool:
        if self.ct400_operation_state != "IDLE" and not self._monitor_starting:
            return False
        ct400 = self._require_connected_ct400(
            inconsistent_log="Monitor Panel: Inconsistent connected state; CT400 device reference is unavailable.",
            show_warning=False,
        )
        if ct400 is None:
            logger.error("Monitor Panel: Cannot apply settings, instrument not connected.")
            return False
        if len(self.detector_cbs) != 4:
            logger.error("Monitor Panel: Incorrect number of detector checkboxes (%s).", len(self.detector_cbs))
            return False
        try:
            self._validate_and_command_monitor(ct400)
            return True
        except TypeError:
            logger.error("Invalid data type for input port: %s.", type(self.input_port.currentData()))
            self._show_modal("critical", "Internal Error", "Invalid laser input port configuration.", context="mon_cfg")
        except ValueError as ve:
            self._show_modal("critical", "Invalid Input", f"Invalid monitoring parameter: {ve}", context="mon_cfg")
            logger.warning("Monitor Panel: Settings validation failed: %s", ve)
        except _ct400_error_types() as ce:
            self._show_modal("critical", "Instrument Error", f"Failed to apply settings: {ce}", context="mon_cfg")
            logger.error("Monitor Panel: CT400 Error applying settings: %s", ce)
        except Exception as exc:
            self._show_modal("critical", "Error", f"Unexpected error applying settings: {exc}", context="mon_cfg")
            logger.exception("Monitor Panel: Error applying settings")
        return False

    def _can_start_monitoring(self) -> bool:
        return not (
            self.is_shutting_down()
            or self._worker_shutdown_requested
            or self._monitor_stop_pending
            or self._calibration_blocked
            or self._safety_quarantined
            or self.ct400_operation_state != "IDLE"
            or not self._lease_start_allowed()
        )

    def start_monitoring(self) -> None:
        if not self._can_start_monitoring():
            return
        ct400 = self._require_connected_ct400(
            inconsistent_log="Monitor Panel: Inconsistent connected state; CT400 device reference is unavailable.",
            show_warning=True,
            context="mon_start",
        )
        if ct400 is None or self.monitoring:
            return
        self._monitor_starting = True
        self.operation_started.emit()
        if not self._apply_monitoring_settings():
            self._monitor_starting = False
            self.operation_finished.emit()
            return
        self._monitor_starting, self.monitoring = False, True
        logger.info("Monitor Panel: Starting power monitoring.")
        self.power_fetch_worker.mark_running()
        self.monitor_btn.setText("Stop Monitoring")
        self.monitor_btn.setIcon(ui_icon("icons:stop-circle.svg"))
        repolish_widget(self.monitor_btn, prop_name=PROP_MONITORING, value=True)
        self.on_instrument_connected(True)
        self.timer.start()
        self._update_recording_button()

    def stop_monitoring(self, *, instrument_error_or_disconnect: bool = False) -> None:
        """Public facade stopping active live power monitoring cooperatively."""
        self._stop_monitoring(instrument_error_or_disconnect=instrument_error_or_disconnect)

    def _stop_monitoring(self, instrument_error_or_disconnect: bool = False) -> None:
        if (not self.monitoring and not instrument_error_or_disconnect) or self._monitor_stop_pending:
            return
        if self.recording.session.active:
            reason = (
                PowerMonitorRecordingStopReason.MONITORING_ERROR
                if instrument_error_or_disconnect
                else PowerMonitorRecordingStopReason.MONITORING_STOPPED
            )
            self._finalize_recording_safely(reason)
        logger.info("Monitor Panel: Stopping monitoring. Forced: %s", instrument_error_or_disconnect)
        was_active, self.monitoring = self.monitoring, False
        self._monitor_stop_pending = was_active
        if self.timer.isActive():
            self.timer.stop()
        if hasattr(self, "power_fetch_worker"):
            self.power_fetch_worker.request_stop()
            QMetaObject.invokeMethod(self.power_fetch_worker, "acknowledge_stop", Qt.ConnectionType.QueuedConnection)
        if not was_active:
            self._finish_monitor_stop()
        else:
            self.monitor_btn.setText("Stopping Monitoring…")
            self.monitor_btn.setEnabled(False)
        self._update_recording_button()

    @Slot()
    def _finish_monitor_stop(self) -> None:
        if self._monitor_stop_pending:
            self._monitor_stop_pending = False
            self._perform_laser_disable()
            safety_issue = self._last_disable_safety_issue
            self._monitor_laser_active = False
            self._active_monitor_device = self._active_monitor_laser_input = None
            self.monitor_btn.setText("Start Monitoring")
            self.monitor_btn.setIcon(ui_icon("icons:play.svg"))
            repolish_widget(self.monitor_btn, prop_name=PROP_MONITORING, value=False)
            self.on_instrument_connected(self.is_instrument_connected)
            if safety_issue is not None:
                logger.error("Monitor Panel: Physical CT400 authorization requires recovery: %s", safety_issue.reason)
                self.monitor_safety_uncertain.emit(safety_issue)
            self.operation_finished.emit()
        if self._worker_shutdown_requested:
            self.power_fetch_thread.quit()

    def _resolve_disable_laser_input(self) -> LaserInput:
        if self._active_monitor_laser_input is not None:
            return self._active_monitor_laser_input
        port_data = self.input_port.currentData()
        if isinstance(port_data, LaserInput):
            return port_data
        logger.warning("Monitor Panel: input_port.currentData() was %s; falling back to text.", type(port_data))
        return LaserInput(int(self.input_port.currentText()))

    def _handle_disable_failure(
        self, ct400: AbstractCT400, input_port_enum: LaserInput | None, error: Exception, *, unexpected: bool = False
    ) -> bool:
        port_name = getattr(input_port_enum, "name", "unknown")
        if unexpected:
            logger.error("Monitor Panel: Laser disable could not be confirmed for input %s", port_name, exc_info=error)
        else:
            logger.error("Monitor Panel: Laser disable could not be confirmed for input %s: %s", port_name, error)
        issue = build_monitor_disable_safety_issue(ct400, input_port_enum, error)
        if issue is not None:
            self._safety_quarantined, self._last_disable_safety_issue = True, issue
        if not self._show_modal(
            "warning",
            "Laser Disable Not Confirmed",
            f"Laser disable could not be confirmed for input {port_name}:\n\n{error}",
            context="mon_disable",
        ):
            logger.error("Suppressing Laser Disable Not Confirmed modal during shutdown for input %s.", port_name)
        return False

    def _perform_laser_disable(self) -> bool:
        self._last_disable_safety_issue = None
        ct400 = self._active_monitor_device if self._active_monitor_device is not None else self.ct400
        if not ((self.is_instrument_connected or self._monitor_laser_active) and ct400 is not None):
            logger.warning("Monitor Panel: Cannot disable laser; CT400 not connected or unavailable.")
            return False
        input_port_enum: LaserInput | None = self._active_monitor_laser_input
        try:
            input_port_enum = self._resolve_disable_laser_input()
            disable_params = resolve_safe_disable_parameters(self.config.scan_defaults)
            ct400.cmd_laser(input_port_enum, Enable.DISABLE, disable_params.wavelength_nm, disable_params.power_mw)
            logger.info("Monitor Panel: Laser disable command sent for port %s.", input_port_enum.name)
            return True
        except (*_ct400_error_types(), ValueError) as exc:
            return self._handle_disable_failure(ct400, input_port_enum, exc, unexpected=False)
        except Exception as exc:  # noqa: BLE001  # Preserve CT400 safe-state quarantine on unexpected disable failure.
            return self._handle_disable_failure(ct400, input_port_enum, exc, unexpected=True)

    @Slot()
    def _request_power_fetch_from_worker(self) -> None:
        worker = getattr(self, "power_fetch_worker", None)
        if self.monitoring and worker is not None and worker.is_worker_running():
            QMetaObject.invokeMethod(worker, "fetch_power", Qt.ConnectionType.QueuedConnection)

    @Slot(object)
    def _handle_worker_data_ready(self, power_data_tuple: PowerData) -> None:
        if not self.monitoring:
            return
        self.recording.try_capture_and_emit(power_data_tuple)
        try:
            emit_data = map_detector_powers_to_ui(power_data_tuple, [cb.isChecked() for cb in self.detector_cbs])
            self.power_data_ready.emit(emit_data)
        except Exception:
            logger.exception("Monitor Panel (Main Thread): Error processing worker data")

    def set_unsaved_recording_checker(self, checker: Callable[[], bool] | None) -> None:
        self.recording.set_unsaved_checker(checker)

    def has_active_recording_samples(self) -> bool:
        """Return True when an active recording session already has captured samples."""
        return self.recording.session.active and self.recording.session.sample_count > 0

    def has_unsaved_acquisition(self) -> bool:
        return self.recording.has_unsaved_acquisition()

    def discard_last_recording(self) -> None:
        self.recording.discard_last_recording()

    def _show_recording_error_banner(self, message: str) -> None:
        self.recording.show_error_banner(message)

    def _clear_recording_error_banner(self) -> None:
        self.recording.clear_error_banner()

    def _toggle_recording(self) -> None:
        if self.recording.session.active:
            self._finalize_recording_safely(PowerMonitorRecordingStopReason.USER_STOPPED)
        else:
            self._start_recording()

    def _can_start_recording(self) -> bool:
        return (
            self.monitoring
            and not self._monitor_stop_pending
            and not self.recording.session.active
            and not self.is_shutting_down()
        )

    def _build_recording_draft(self, port: LaserInput, power_mw: float) -> RecordingSettingsDraft:
        return RecordingSettingsDraft(
            wavelength_text=self.wavelength_input.text(),
            min_wavelength_nm=self.config.scan_defaults.min_wavelength_nm,
            max_wavelength_nm=self.config.scan_defaults.max_wavelength_nm,
            entered_laser_power=self.laser_power.text(),
            entered_laser_power_unit=self.power_unit.currentText(),
            laser_power_mw=power_mw,
            laser_input=port,
            detector_flags=[cb.isChecked() for cb in self.detector_cbs],
            requested_poll_interval_ms=self.timer.interval(),
        )

    def _start_recording(self) -> None:
        if not self._can_start_recording():
            return
        self.recording.start_from_draft(
            input_port=self.input_port.currentData(),
            resolve_power_mw=self.get_laser_power_mw,
            build_draft=self._build_recording_draft,
            still_valid=self._can_start_recording,
            monitoring=self.monitoring,
            stop_pending=self._monitor_stop_pending,
        )

    def _capture_recording_sample(self, power_data: PowerData) -> PowerMonitorRecordingSample | None:
        return self.recording.capture_sample(power_data)

    def _finalize_recording(self, reason: PowerMonitorRecordingStopReason) -> None:
        self.recording.finalize(
            reason, ct400=self.ct400, monitoring=self.monitoring, stop_pending=self._monitor_stop_pending
        )

    def _finalize_recording_safely(self, reason: PowerMonitorRecordingStopReason) -> None:
        self.recording.finalize_safely(
            reason, ct400=self.ct400, monitoring=self.monitoring, stop_pending=self._monitor_stop_pending
        )

    def clear_recording_state(self) -> None:
        """Public facade clearing active recording session state and error banner."""
        self._clear_recording_state()
        self._clear_recording_error_banner()

    def _clear_recording_state(self) -> None:
        self.recording.clear_state(monitoring=self.monitoring, stop_pending=self._monitor_stop_pending)

    def _update_recording_button(self) -> None:
        self.recording.update_button(monitoring=self.monitoring, stop_pending=self._monitor_stop_pending)

    def reset_for_test_reuse(self, config: AppConfig) -> None:
        """Reset transient monitoring, recording, and safety state for module-scoped test reuse."""
        self.timer.stop()
        self._worker_shutdown_requested = self._monitor_stop_pending = self._monitor_starting = self.monitoring = False
        self._active_monitor_device = self._active_monitor_laser_input = None
        self._monitor_laser_active = False
        self.reset_common_state_for_reuse(config)
        self.clear_safety_quarantine()
        self.discard_last_recording()
        self.clear_recording_state()
        self.load_defaults_from_config(config)

    @Slot(str)
    def _handle_worker_error(self, error_msg: str) -> None:
        logger.error("Monitor Panel (Main Thread): Error from power fetch worker: %s", error_msg)
        if self.monitoring:
            self._stop_monitoring(instrument_error_or_disconnect=True)
            if not self._show_modal(
                "critical",
                "Monitoring Error",
                f"Failed to read power: {error_msg}\nMonitoring stopped.",
                context="mon_worker_err",
            ):
                logger.error("Suppressing Monitoring Error modal during shutdown: %s", error_msg)

    def cleanup_worker_thread(self) -> None:
        if self._worker_shutdown_requested:
            return
        self._worker_shutdown_requested = True
        for cb in self.detector_cbs:
            cb.setEnabled(False)
        self.timer.stop()
        if self.monitoring:
            self._stop_monitoring()
        elif not self._monitor_stop_pending:
            self.power_fetch_worker.request_stop()
            self.power_fetch_thread.quit()

    @property
    def shutdown_finished(self) -> bool:
        return self._worker_shutdown_complete

    @Slot()
    def _finish_worker_shutdown(self) -> None:
        self._worker_shutdown_complete = True
        self.shutdown_complete.emit()
        self._close_guard.resume_close_if_pending()

    @Slot()
    def _detector_selection_changed(self) -> None:
        ct400 = self.ct400
        if (
            not self.is_instrument_connected
            or ct400 is None
            or not self._can_start_monitoring()
            or self.is_busy()
            or not self._selected_input_is_authorized()
        ):
            return
        logger.info("Monitor Panel: Detector selection changed, re-applying to CT400.")
        try:
            det_enables = [Enable.ENABLE if cb.isChecked() else Enable.DISABLE for cb in self.detector_cbs]
            if len(det_enables) == 4:
                ct400.set_detector_array(det_enables[1], det_enables[2], det_enables[3], Enable.DISABLE)
            else:
                logger.error("Monitor Panel: Incorrect detector checkbox count (%s).", len(det_enables))
        except _ct400_error_types() as exc:
            logger.error("Monitor Panel: Failed to update CT400 detector array: %s", exc)
            self._show_modal("warning", "Detector Error", f"Failed to update detector selection on CT400: {exc}")
        except Exception as exc:
            logger.exception("Monitor Panel: Unexpected error updating CT400 detectors")
            self._show_modal("warning", "Detector Error", f"Error updating detectors on CT400: {exc}")

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._close_guard.handle_close_event(
            event,
            is_ready_to_close=self.shutdown_finished,
            begin_shutdown=None if self.shutdown_finished else self.cleanup_worker_thread,
        ):
            return
        super().closeEvent(event)

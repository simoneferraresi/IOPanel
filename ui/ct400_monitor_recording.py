"""Tab-0 CT400 Power Monitor UI sections and recording lifecycle coordinator (Layer 3C)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QGridLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from config_model import AppConfig
from hardware.ct400_types import LaserInput, PowerData
from hardware.interfaces import AbstractCT400
from logic.laser_power import WAVELENGTH_DISPLAY_DECIMALS
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingSample,
    PowerMonitorRecordingStopReason,
)
from logic.power_monitor_session import (
    PowerMonitorRecordingSession,
    RecordingSettingsDraft,
    build_recording_acquisition_settings,
    format_recording_elapsed,
)
from ui.assets import ui_icon
from ui.constants import ID_MONITOR_BUTTON, PROP_MONITORING
from ui.ct400_common_controls import (
    MAIN_ACTION_BUTTON_MIN_HEIGHT,
    build_ct400_toggle_button,
    build_detector_checkbox_group,
    confirm_unsaved_overwrite_guarded,
    resolve_control_panel_attr,
)
from ui.primitives.numeric_inputs import create_double_validator
from ui.primitives.styling import StatusBannerLabel
from ui.typography import style_group_box_title

logger = logging.getLogger("LabApp.control_panel")


@dataclass(frozen=True)
class MonitorPanelSections:
    """Constructed Tab-0 Power Monitor group boxes and interactive child widgets."""

    config_group: QGroupBox
    detector_group: QGroupBox
    operation_group: QGroupBox
    wavelength_input: QLineEdit
    detector_cbs: list[QCheckBox]
    monitor_btn: QPushButton
    recording: PowerMonitorRecordingController


def build_monitor_panel_sections(owner: QWidget, config: AppConfig) -> MonitorPanelSections:
    """Build the monitor configuration, active detector, and operation/recording UI sections."""
    min_wl, max_wl = config.scan_defaults.min_wavelength_nm, config.scan_defaults.max_wavelength_nm
    config_group = QGroupBox("Monitor-Specific Configuration", owner)
    style_group_box_title(config_group)
    config_layout = QGridLayout(config_group)
    config_layout.setSpacing(8)
    config_layout.addWidget(QLabel("Wavelength (nm):", config_group), 0, 0)
    wavelength_input = QLineEdit(config_group)
    wavelength_input.setValidator(
        create_double_validator(min_wl, max_wl, WAVELENGTH_DISPLAY_DECIMALS, wavelength_input)
    )
    config_layout.addWidget(wavelength_input, 0, 1)
    config_layout.setColumnStretch(1, 1)

    detector_group, detector_cbs = build_detector_checkbox_group(
        "Active Detectors",
        owner,
        object_name="powerMonitorActiveDetectorsGroup",
        default_checked=(True, True, True, True),
    )

    operation_group = QGroupBox("Operation", owner)
    operation_group.setObjectName("powerMonitorOperationGroup")
    style_group_box_title(operation_group)
    op_layout = QVBoxLayout(operation_group)
    monitor_btn = build_ct400_toggle_button(
        "Start Monitoring",
        role="toggle_blue_red",
        object_name=ID_MONITOR_BUTTON,
        dynamic_prop=PROP_MONITORING,
        parent=operation_group,
    )
    op_layout.addWidget(monitor_btn)
    recording = PowerMonitorRecordingController(owner, operation_group, op_layout)

    return MonitorPanelSections(
        config_group=config_group,
        detector_group=detector_group,
        operation_group=operation_group,
        wavelength_input=wavelength_input,
        detector_cbs=detector_cbs,
        monitor_btn=monitor_btn,
        recording=recording,
    )


class PowerMonitorRecordingController(QObject):
    """Owns the Power Monitor recording widgets, contiguous float64 session, and recording lifecycle."""

    recording_started = Signal(object)
    recording_sample_captured = Signal(object)
    recording_completed = Signal(object)
    recording_discarded = Signal()
    recording_finalization_failed = Signal(str)

    def __init__(self, owner: QWidget, operation_group: QWidget, operation_layout: QVBoxLayout) -> None:
        super().__init__(owner)
        self._owner = owner
        self.session = PowerMonitorRecordingSession()
        self.last_recording: PowerMonitorRecording | None = None
        self._unsaved_checker: Callable[[], bool] | None = None

        self.record_btn = QPushButton("Record", operation_group)
        self.record_btn.setObjectName("powerMonitorRecordButton")
        self.record_btn.setEnabled(False)
        self.record_btn.setMinimumHeight(MAIN_ACTION_BUTTON_MIN_HEIGHT)
        self.record_icon = ui_icon("icons:record.svg")
        self.stop_recording_icon = ui_icon("icons:stop.svg")
        self.record_btn.setIcon(self.record_icon)
        operation_layout.addWidget(self.record_btn)

        self.elapsed_label = QLabel("Recording: 00:00", operation_group)
        self.elapsed_label.setObjectName("powerMonitorRecordingElapsedLabel")
        self.elapsed_label.hide()
        operation_layout.addWidget(self.elapsed_label)

        self.error_label = StatusBannerLabel(
            "error_box", object_name="powerMonitorRecordingErrorLabel", parent=operation_group
        )
        operation_layout.addWidget(self.error_label)

    def set_unsaved_checker(self, checker: Callable[[], bool] | None) -> None:
        self._unsaved_checker = checker

    def has_unsaved_acquisition(self) -> bool:
        if self._unsaved_checker is not None:
            return bool(self._unsaved_checker())
        recording = self.last_recording
        return recording is not None and len(recording.elapsed_s) > 0

    def discard_last_recording(self) -> None:
        self.last_recording = None

    def show_error_banner(self, message: str) -> None:
        self.error_label.show_message(message)

    def clear_error_banner(self) -> None:
        self.error_label.clear_message()

    def update_button(self, *, monitoring: bool, stop_pending: bool) -> None:
        self.record_btn.setEnabled(monitoring and not stop_pending)
        self.record_btn.setText("Stop Recording" if self.session.active else "Record")
        self.record_btn.setIcon(self.stop_recording_icon if self.session.active else self.record_icon)

    def clear_state(self, *, monitoring: bool, stop_pending: bool) -> None:
        self.session.clear()
        self.elapsed_label.hide()
        self.elapsed_label.setText("Recording: 00:00")
        self.update_button(monitoring=monitoring, stop_pending=stop_pending)

    def start_from_draft(
        self,
        *,
        input_port: object,
        resolve_power_mw: Callable[[], float],
        build_draft: Callable[[LaserInput, float], RecordingSettingsDraft],
        still_valid: Callable[[], bool],
        monitoring: bool,
        stop_pending: bool,
    ) -> None:
        """Validate UI draft, confirm unsaved overwrite if needed, and start recording."""
        if not isinstance(input_port, LaserInput):
            logger.error("Monitor Panel: Cannot record with an invalid laser input.")
            return
        try:
            settings = build_recording_acquisition_settings(build_draft(input_port, resolve_power_mw()))
        except (TypeError, ValueError) as error:
            logger.error("Monitor Panel: Cannot snapshot recording settings: %s", error)
            return
        self.start_recording(settings, still_valid=still_valid, monitoring=monitoring, stop_pending=stop_pending)

    def start_recording(
        self,
        settings: PowerMonitorAcquisitionSettings,
        *,
        still_valid: Callable[[], bool],
        monitoring: bool,
        stop_pending: bool,
    ) -> None:
        if self.has_unsaved_acquisition() and not confirm_unsaved_overwrite_guarded(
            self._owner,
            title="Replace Unsaved Recording?",
            message=(
                "The previous Power Monitor recording has not been saved.\n\n"
                "Start a new recording and discard the previous one?"
            ),
            context="HistogramControlPanel._start_recording",
            still_valid=still_valid,
            abort_log="Aborting Power Monitor recording start after confirmation because state changed.",
        ):
            return
        self.last_recording = None
        self.clear_error_banner()
        dt_cls = resolve_control_panel_attr("datetime", datetime)
        self.session.start(settings, monotonic_now=time.monotonic(), started_at_utc=dt_cls.now(UTC))
        self.elapsed_label.setText("Recording: 00:00")
        self.elapsed_label.show()
        self.update_button(monitoring=monitoring, stop_pending=stop_pending)
        try:
            self.recording_started.emit(settings)
        except Exception:  # BLE001: visualization observers are subordinate to recording capture.
            logger.exception("Monitor Panel: Recording-start observer failed.")

    def capture_sample(self, power_data: PowerData) -> PowerMonitorRecordingSample | None:
        sample = self.session.capture_sample(power_data, monotonic_now=time.monotonic())
        if sample is not None:
            self.elapsed_label.setText(format_recording_elapsed(sample.elapsed_s))
        return sample

    def try_capture_and_emit(self, power_data: PowerData) -> None:
        if not self.session.active:
            return
        try:
            sample = self.capture_sample(power_data)
        except Exception:  # BLE001: recording is optional and must not interrupt live monitor delivery.
            logger.exception("Monitor Panel: Recording sample rejected; live monitoring will continue.")
            return
        if sample is not None:
            try:
                self.recording_sample_captured.emit(sample)
            except Exception:  # BLE001: sample visualization must not alter recording or live monitoring.
                logger.exception("Monitor Panel: Recording sample observer failed.")

    def finalize(
        self,
        reason: PowerMonitorRecordingStopReason,
        *,
        ct400: AbstractCT400 | None,
        monitoring: bool,
        stop_pending: bool,
    ) -> None:
        if not self.session.active:
            return
        dt_cls = resolve_control_panel_attr("datetime", datetime)
        recording_cls = resolve_control_panel_attr("PowerMonitorRecording", PowerMonitorRecording)
        recording = self.session.finalize(
            reason,
            ct400=ct400,
            monotonic_now=time.monotonic(),
            completed_at_utc=dt_cls.now(UTC),
            recording_cls=recording_cls,
        )
        if recording is None:
            logger.error("Monitor Panel: Active recording state is incomplete; clearing it safely.")
            self.clear_state(monitoring=monitoring, stop_pending=stop_pending)
            return
        if recording.wall_clock_step_detected:
            logger.warning("Monitor Panel: %s", recording.wall_clock_step_warning)
        self.last_recording = recording
        self.clear_error_banner()
        self.clear_state(monitoring=monitoring, stop_pending=stop_pending)
        try:
            self.recording_completed.emit(recording)
        except Exception:  # BLE001: completion observers must not interfere with monitor lifecycle.
            logger.exception("Monitor Panel: Recording-completed observer failed.")

    def finalize_safely(
        self,
        reason: PowerMonitorRecordingStopReason,
        *,
        ct400: AbstractCT400 | None,
        monitoring: bool,
        stop_pending: bool,
    ) -> None:
        try:
            self.finalize(reason, ct400=ct400, monitoring=monitoring, stop_pending=stop_pending)
        except Exception as error:  # BLE001: recording failures must not alter monitor stop behavior.
            logger.exception("Monitor Panel: Recording finalization failed; discarding the active capture.")
            self.last_recording = None
            self.clear_state(monitoring=monitoring, stop_pending=stop_pending)
            banner_message = f"Power Monitor recording finalization failed and capture was discarded: {error}"
            self.show_error_banner(banner_message)
            for sig, args in ((self.recording_finalization_failed, (banner_message,)), (self.recording_discarded, ())):
                try:
                    sig.emit(*args)
                except Exception:  # BLE001: observers must not interfere with monitor lifecycle.
                    logger.exception("Monitor Panel: Recording failure observer failed.")

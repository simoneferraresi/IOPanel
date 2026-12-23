"""CT400 wavelength scan control panel (Layer 3C; retains S-VETO-2 direct ScanWorker retirement)."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any, override

from PySide6.QtCore import Qt, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QCheckBox, QGroupBox, QLabel, QLineEdit, QProgressBar, QVBoxLayout, QWidget

from hardware.ct400_types import CT400ScanResultKind, Detector, InstrumentError, LaserInput
from hardware.interfaces import AbstractCT400, is_simulated_ct400
from logic import ct400_panel_presenter as scan_presenter
from logic.config_model import AppConfig
from logic.ct400_scan_worker import ScanWorker
from logic.laser_power import (
    WAVELENGTH_DISPLAY_DECIMALS,
    format_power_for_unit,
    format_scan_wavelength_pair,
    resolve_safe_disable_parameters,
)
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from logic.scan_measurement import ScanMeasurement
from logic.scan_settings import ScanSettings
from ui import constants as ui_const
from ui.assets import ui_icon
from ui.ct400_common_controls import (
    CT400InstrumentPanelBase,
    build_ct400_toggle_button,
    build_detector_checkbox_group,
    build_labeled_line_edit_group,
    confirm_unsaved_overwrite_guarded,
)
from ui.primitives.modals import show_modal_unless_shutting_down
from ui.primitives.numeric_inputs import create_double_validator, create_int_validator
from ui.primitives.styling import repolish_widget
from ui.typography import style_group_box_title

logger = logging.getLogger("LabApp.control_panel")
_SCAN_DETECTORS: tuple[Detector, ...] = (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)


class CT400ControlPanel(CT400InstrumentPanelBase):
    """Tab-1 CT400 wavelength scan panel composing ``CT400CommonLaserGroup``."""

    scan_data_ready = Signal(object)
    scan_timing_ready = Signal(object)
    scan_safety_uncertain = Signal(object)
    scan_warning = Signal(str)
    operation_started = Signal()
    operation_finished = Signal()

    def __init__(
        self,
        shared_settings: ScanSettings,
        ct400_device: AbstractCT400 | None,
        config: AppConfig,
        parent: QWidget | None = None,
    ) -> None:
        self.shared_settings = shared_settings
        self.scanning = False
        self.scan_worker: ScanWorker | None = None
        self.scan_thread: QThread | None = None
        self.scan_detector_cbs: dict[Detector, QCheckBox] = {}
        super().__init__(ct400_device, config, initial_power_unit=config.scan_defaults.power_unit, parent=parent)

        self._scan_started_at: float | None = None
        self._next_scan_id: str | None = None
        self._scan_estimated_duration_seconds: float | None = None
        self._scan_eta_calibrated = self._scan_stopping = self._scan_warning_received = False
        self._scan_elapsed_timer = QTimer(self)
        self._scan_elapsed_timer.setInterval(1000)
        self._scan_elapsed_timer.timeout.connect(self._update_scan_elapsed)
        self._calibration_owner: object | None = None
        self._calibration_dispatch_armed = False
        self._unsaved_acquisition_checker: Callable[[], bool] | None = None

        self.setObjectName(ui_const.ID_CT400_SCAN_PANEL)
        self._init_ui()
        self.input_port.currentIndexChanged.connect(self._refresh_action_state)
        self._connect_settings_signals()
        self.on_instrument_connected(self.is_instrument_connected)

    def _init_ui(self) -> None:
        min_wl, max_wl = self.config.scan_defaults.min_wavelength_nm, self.config.scan_defaults.max_wavelength_nm
        self.initial_wl, self.final_wl = QLineEdit(self), QLineEdit(self)
        self.resolution, self.motor_speed = QLineEdit(self), QLineEdit(self)
        for edit in (self.initial_wl, self.final_wl):
            edit.setValidator(create_double_validator(min_wl, max_wl, WAVELENGTH_DISPLAY_DECIMALS, edit))
        self.resolution.setValidator(create_int_validator(1, 1000, self.resolution))
        self.motor_speed.setValidator(create_int_validator(1, 100, self.motor_speed))
        config_rows = (
            ("Start λ (nm):", self.initial_wl),
            ("End λ (nm):", self.final_wl),
            ("Resolution (pm):", self.resolution),
            ("Speed (nm/s):", self.motor_speed),
        )
        config_group = build_labeled_line_edit_group("Scan-Specific Configuration", config_rows, self)
        detector_group, det_cbs = build_detector_checkbox_group(
            "Scan Detectors",
            self,
            checkbox_prefix="scanDetector",
            default_checked=(True, False, False, False),
            lock_first_tooltip="Detector 1 is always enabled by the CT400.",
        )
        self.scan_detector_cbs = dict(zip(_SCAN_DETECTORS, det_cbs, strict=True))

        control_group = QGroupBox("Operation", self)
        style_group_box_title(control_group)
        ctrl_layout = QVBoxLayout(control_group)
        self.scan_btn = build_ct400_toggle_button(
            "Start Scan",
            role="toggle_green_red",
            object_name=ui_const.ID_SCAN_BUTTON,
            dynamic_prop=ui_const.PROP_SCANNING,
            parent=control_group,
        )
        self.scan_status_label = QLabel(ui_const.MSG_SCAN_READY, control_group)
        self.progress_bar = QProgressBar(control_group)
        self.progress_bar.setVisible(False)
        self.progress_bar.setTextVisible(False)
        self.scan_elapsed_label = QLabel("Elapsed: 00:00", control_group)
        self.scan_elapsed_label.setVisible(False)
        for widget in (self.scan_btn, self.scan_status_label, self.progress_bar, self.scan_elapsed_label):
            ctrl_layout.addWidget(widget)
        for widget in (config_group, detector_group, control_group):
            self.main_layout.addWidget(widget)
        self.main_layout.addStretch(1)
        self.scan_btn.clicked.connect(self._toggle_scan)
        self.load_defaults_from_config()

    def set_unsaved_acquisition_checker(self, checker: Callable[[], bool] | None) -> None:
        self._unsaved_acquisition_checker = checker

    @override
    def set_laser_power_input(self, value_text: str, unit: str) -> None:
        super().set_laser_power_input(value_text, unit)
        self.update_shared_settings()

    @override
    def set_connected_laser_input(
        self, laser_input: LaserInput | None, *, configured_speed_nm_s: int | None = None
    ) -> None:
        super().set_connected_laser_input(laser_input, configured_speed_nm_s=configured_speed_nm_s)
        if laser_input is not None and configured_speed_nm_s is not None:
            self.motor_speed.setText(str(configured_speed_nm_s))

    def set_next_scan_id(self, scan_id: str) -> None:
        if QThread.currentThread() != self.thread():
            raise RuntimeError("scan IDs must be assigned from the control panel's GUI thread")
        if self.scanning or self.is_busy() or self._next_scan_id is not None:
            raise RuntimeError("a scan ID can only be assigned once while the CT400 panel is idle")
        if not scan_id.strip():
            raise ValueError("scan_id must not be empty")
        self._next_scan_id = scan_id

    def clear_next_scan_id(self) -> None:
        if QThread.currentThread() != self.thread():
            raise RuntimeError("scan IDs must be cleared from the control panel's GUI thread")
        self._next_scan_id = None

    def reserve_calibration(self, owner: object) -> None:
        if self._calibration_owner is not None or self.scanning or self.scan_thread is not None:
            raise RuntimeError("CT400 scan panel is already owned or busy")
        if self.ct400_operation_state != "IDLE" or not self.is_instrument_connected:
            raise RuntimeError("CT400 scan panel must be connected and idle")
        self._calibration_owner = owner
        self.set_calibration_blocked(True)

    def release_calibration(self, owner: object) -> None:
        if self._calibration_owner is not owner:
            raise RuntimeError("Only the reservation owner can release CT400 calibration")
        if self.scanning or self.scan_thread is not None:
            raise RuntimeError("Cannot release calibration before scan cleanup finishes")
        self._calibration_owner = self._next_scan_id = None
        self.set_calibration_blocked(False)

    def run_calibration_scan(
        self,
        owner: object,
        *,
        run: Any,
        laser_power_mw: float,
        laser_input: LaserInput,
        configured_speed_nm_s: float | None = None,
    ) -> None:
        if self._calibration_owner is not owner or self._calibration_dispatch_armed:
            raise RuntimeError("Calibration ownership missing")
        if self.scanning or self.scan_thread is not None or self.ct400_operation_state != "IDLE":
            raise RuntimeError("CT400 is busy")
        if not self.is_instrument_connected or self.connected_laser_input is not laser_input:
            raise RuntimeError("Calibration laser input is not authorized")
        scan_presenter.resolve_calibration_speed(
            configured_speed_nm_s=configured_speed_nm_s,
            connected_speed_nm_s=self.connected_speed_nm_s,
            default_speed_nm_s=self.config.scan_defaults.speed_nm_s,
            requested_speed_nm_s=run.speed_block_nm_s,
        )
        self.initial_wl.setText(f"{run.start_wavelength_nm:g}")
        self.final_wl.setText(f"{run.end_wavelength_nm:g}")
        self.resolution.setText(str(run.resolution_pm))
        self.motor_speed.setText(f"{run.speed_block_nm_s:g}")
        self.set_laser_power_input(format_power_for_unit(laser_power_mw, "mW"), "mW")
        self.input_port.setCurrentIndex(self.input_port.findData(laser_input))
        for detector, checkbox in self.scan_detector_cbs.items():
            checkbox.setChecked(detector.name in run.detectors)
        self.set_next_scan_id(run.run_id)
        self._calibration_dispatch_armed = True
        try:
            self.start_scan()
        finally:
            self._calibration_dispatch_armed = False
        if not self.scanning:
            self.clear_next_scan_id()
            raise RuntimeError("CT400 ScanWorker did not start")

    def load_defaults_from_config(self, config: AppConfig | None = None) -> None:
        defaults = (self.config if config is None else config).scan_defaults
        start_text, end_text = format_scan_wavelength_pair(
            defaults.start_wavelength_nm,
            defaults.end_wavelength_nm,
            min_wavelength_nm=defaults.min_wavelength_nm,
            max_wavelength_nm=defaults.max_wavelength_nm,
        )
        self.initial_wl.setText(start_text)
        self.final_wl.setText(end_text)
        self.resolution.setText(str(defaults.resolution_pm))
        self.motor_speed.setText(str(defaults.speed_nm_s))
        self.common_laser_group.set_power_from_defaults(defaults.laser_power, defaults.power_unit)
        self.common_laser_group.select_input_port_value(defaults.input_port)
        self.update_shared_settings()

    def _connect_settings_signals(self) -> None:
        for edit in (self.resolution, self.motor_speed, self.laser_power):
            edit.textChanged.connect(self.update_shared_settings)
        self.power_unit.currentIndexChanged.connect(self.update_shared_settings)
        QTimer.singleShot(0, self.update_shared_settings)

    @override
    def _get_configurable_widgets(self) -> list[QWidget]:
        scan_edits: list[QWidget] = [self.initial_wl, self.final_wl, self.resolution, self.motor_speed]
        return [
            *scan_edits,
            *self.common_laser_group.configurable_widgets(),
            *(self.scan_detector_cbs[d] for d in _SCAN_DETECTORS[1:]),
        ]

    def selected_scan_detectors(self) -> tuple[Detector, ...]:
        return tuple(d for d in _SCAN_DETECTORS if d is Detector.DE_1 or self.scan_detector_cbs[d].isChecked())

    _selected_scan_detectors = selected_scan_detectors

    @override
    def is_busy(self) -> bool:
        return self.scanning

    @override
    def _force_stop(self) -> None:
        self._stop_scan(cancelled=True)

    @override
    def _owns_operation_state(self, state: str) -> bool:
        return state == "SCANNING" and self.scanning and not self._scan_stopping

    @override
    def on_instrument_connected(self, is_connected: bool) -> None:
        super().on_instrument_connected(is_connected)
        self._apply_control_availability(
            is_connected=is_connected,
            action_kind="scan",
            action_button=self.scan_btn,
            stop_pending=self._scan_stopping,
        )
        self.motor_speed.setReadOnly(is_connected and not self.is_simulated)
        tip = scan_presenter.motor_speed_tooltip(
            is_connected=is_connected, is_simulated=self.is_simulated, connected_speed_nm_s=self.connected_speed_nm_s
        )
        self.motor_speed.setToolTip(tip)

    @Slot()
    def _toggle_scan(self) -> None:
        self._stop_scan(cancelled=True) if self.scanning else self.start_scan()

    def update_shared_settings(self) -> None:
        try:
            self.shared_settings.resolution = self.resolution.text()
            self.shared_settings.motor_speed = self.motor_speed.text()
            self.shared_settings.laser_power = self.laser_power.text()
            self.shared_settings.power_unit = self.power_unit.currentText()
        except Exception as exc:  # noqa: BLE001  # Preserve CT400 worker recovery and cleanup behavior.
            logger.warning("Could not update shared settings: %s", exc)

    def _read_and_validate_scan_parameters(self, ct400: AbstractCT400) -> scan_presenter.ValidatedScanParameters | None:
        defaults = self.config.scan_defaults
        draft = scan_presenter.ScanInputDraft(
            start_wl_text=self.initial_wl.text(),
            start_wl_acceptable=self.initial_wl.hasAcceptableInput(),
            end_wl_text=self.final_wl.text(),
            end_wl_acceptable=self.final_wl.hasAcceptableInput(),
            resolution_text=self.resolution.text(),
            resolution_acceptable=self.resolution.hasAcceptableInput(),
            motor_speed_text=self.motor_speed.text(),
            motor_speed_acceptable=self.motor_speed.hasAcceptableInput(),
            entered_laser_power=self.laser_power.text(),
            entered_laser_power_unit=self.power_unit.currentText(),
            laser_power_mw=self.get_laser_power_mw(),
            input_port=self.input_port.currentData(),
            selected_detectors=self.selected_scan_detectors(),
            min_wavelength_nm=defaults.min_wavelength_nm,
            max_wavelength_nm=defaults.max_wavelength_nm,
            disable_params=resolve_safe_disable_parameters(defaults),
            is_simulated=is_simulated_ct400(ct400),
            connected_speed_nm_s=self.connected_speed_nm_s,
        )
        try:
            return scan_presenter.validate_scan_inputs(draft)
        except TypeError:
            logger.error("Invalid data type for input port: %s. Expected LaserInput.", type(draft.input_port))
            self._show_modal("critical", "Internal Error", "Invalid laser input port configuration.", context="scan")
            self.reset_scan_ui()
            return None

    def _can_begin_scan_start(self) -> AbstractCT400 | None:
        if self.is_shutting_down():
            return None
        if self._calibration_owner is not None and not self._calibration_dispatch_armed:
            logger.warning("Rejected manually requested scan during supervised calibration.")
            return None
        if self.ct400_operation_state != "IDLE" or not self._lease_start_allowed():
            logger.warning("CT400 scan denied by operation state or lease owner.")
            return None
        ct400 = self._require_connected_ct400(
            inconsistent_log="Inconsistent CT400 scan panel state: connected flag is true, but device is unavailable.",
            show_warning=True,
            context="scan_start",
        )
        return None if (ct400 is None or self.scanning) else ct400

    def _port_matches_connected(self, params: scan_presenter.ValidatedScanParameters, *, post_modal: bool) -> bool:
        if self.connected_laser_input is None or params.input_port_enum == self.connected_laser_input:
            return True
        if post_modal:
            logger.info(
                "Aborting scan after confirmation: port %s != %s.", params.input_port_enum, self.connected_laser_input
            )
            return False
        logger.warning("Rejecting scan start: port %s != %s.", params.input_port_enum, self.connected_laser_input)
        self._show_modal("warning", "Not Connected", "CT400 device is not connected.", context="scan_start")
        return False

    def _post_modal_scan_state_valid(self) -> bool:
        can_run = (
            self._calibration_owner is None and self.ct400_operation_state == "IDLE" and self._lease_start_allowed()
        )
        device_ok = self.is_instrument_connected and self.ct400 is not None and self._selected_input_is_authorized()
        return not self.is_shutting_down() and can_run and device_ok and not self.scanning

    def _validate_start_with_modal_recheck(
        self, ct400: AbstractCT400
    ) -> tuple[AbstractCT400, scan_presenter.ValidatedScanParameters] | None:
        params = self._read_and_validate_scan_parameters(ct400)
        if params is None or not self._port_matches_connected(params, post_modal=False):
            return None
        checker = self._unsaved_acquisition_checker
        if self._calibration_owner is not None or checker is None or not checker():
            return ct400, params
        msg = (
            "The current acquired wavelength scan has not been saved.\n\n"
            "Start a new scan and replace it when this scan completes?"
        )
        if not confirm_unsaved_overwrite_guarded(
            self,
            title="Replace Unsaved Scan?",
            message=msg,
            context="CT400ControlPanel._start_scan",
            still_valid=self._post_modal_scan_state_valid,
            abort_log="Aborting CT400 scan start after unsaved-scan confirmation because state changed.",
        ):
            return None
        if self.ct400 is None:
            return None
        # Re-read and re-validate ALL scan parameters strictly after the modal returns.
        params = self._read_and_validate_scan_parameters(self.ct400)
        if params is None or not self._port_matches_connected(params, post_modal=True):
            return None
        return self.ct400, params

    def _launch_scan_worker(self, ct400: AbstractCT400, params: scan_presenter.ValidatedScanParameters) -> None:
        scan_id, self._next_scan_id = self._next_scan_id, None
        request, estimate = scan_presenter.build_scan_request_and_estimate(
            params,
            is_simulated=is_simulated_ct400(ct400),
            connected_speed_nm_s=self.connected_speed_nm_s,
            scan_id=scan_id,
        )
        self._scan_estimated_duration_seconds = estimate.seconds if estimate is not None else None
        self._scan_eta_calibrated = estimate.calibrated if estimate is not None else False
        self.scanning, self._scan_warning_received = True, False
        self.operation_started.emit()
        self.scan_status_label.setText(ui_const.MSG_SCAN_SCANNING)
        self._start_scan_activity_ui()
        self.scan_btn.setText("Stop Scan")
        self.scan_btn.setIcon(ui_icon("icons:stop.svg"))
        repolish_widget(self.scan_btn, prop_name=ui_const.PROP_SCANNING, value=True)
        self.on_instrument_connected(True)

        # S-VETO-2: keep ScanWorker directly on retire_worker_on_thread_finish(..., delete=False)
        # + manual post-inspection deleteLater() in _scan_thread_finished (never TaskRunner).
        thread, worker = QThread(self), ScanWorker(ct400, request)
        self.scan_thread, self.scan_worker = thread, worker
        worker.moveToThread(thread)
        retire_worker_on_thread_finish(thread, worker, delete=False)
        thread.started.connect(worker.do_scan)
        worker.measurement_ready.connect(self._handle_scan_completed)
        worker.error_signal.connect(self._handle_scan_error)
        worker.warning_signal.connect(self._handle_scan_warning)
        worker.stop_failed_signal.connect(self._handle_stop_failed)
        worker.finished.connect(thread.quit, Qt.ConnectionType.DirectConnection)
        thread.finished.connect(self._scan_thread_finished)
        thread.start()

    def _abort_failed_start(self, *, reset_when_unclaimed: bool) -> None:
        was_claimed = self.scanning
        if was_claimed:
            self.scan_status_label.setText(ui_const.MSG_SCAN_FAILED)
        if was_claimed or reset_when_unclaimed:
            self.reset_scan_ui()
        if was_claimed:
            self.operation_finished.emit()

    def start_scan(self) -> None:
        ct400 = self._can_begin_scan_start()
        if ct400 is None:
            return
        try:
            validated = self._validate_start_with_modal_recheck(ct400)
            if validated is not None:
                self._launch_scan_worker(*validated)
        except ValueError as ve:
            self._show_modal("critical", "Invalid Input", f"Invalid scan parameter: {ve}", context="scan_start")
            logger.warning("Scan start validation failed: %s", ve)
            self._abort_failed_start(reset_when_unclaimed=False)
        except Exception as exc:
            self._show_modal("critical", "Scan Start Error", f"Could not start scan: {exc}", context="scan_start")
            logger.exception("Error starting scan")
            self._abort_failed_start(reset_when_unclaimed=True)

    def request_cancel_scan(self) -> None:
        self._stop_scan(cancelled=True)

    def _stop_scan(self, cancelled: bool = False) -> None:
        logger.info("Stopping scan (Cancelled: %s).", cancelled)
        if self.scan_worker and self.scan_thread and self.scan_thread.isRunning():
            if cancelled:
                self._scan_stopping = True
                self._update_scan_elapsed()
                self.scan_btn.setText("Stopping Scan…")
                self.scan_btn.setEnabled(False)
                self.scan_btn.setToolTip("Waiting for CT400_ScanWaitEnd to confirm the stop request.")
                self.scan_status_label.setText(ui_const.MSG_SCAN_STOPPING)
            self.scan_worker.stop()

    @Slot(InstrumentError)
    def _handle_scan_error(self, error: InstrumentError) -> None:
        logger.error("ScanPanel received result from %s: %s (Code: %s)", error.source, error.message, error.code_name)
        if error.kind == CT400ScanResultKind.USER_CANCELLED:
            return
        if self is not None and self.is_shutting_down():
            logger.error("Suppressing CT400 scan error modal during shutdown: %s", error.message)
            self.scan_warning.emit(f"CT400 scan error during shutdown: {error.message}")
            return
        if error.kind is None:
            title, body = "CT400 Operation Error", f"CT400 operation failed:\n\n{error.message}"
        else:
            title = "CT400 Scan Error" if error.kind == CT400ScanResultKind.FATAL_ERROR else "Unexpected CT400 Result"
            body = f"CT400_ScanWaitEnd returned {error.code_name}:\n\n{error.message}"
        show_modal_unless_shutting_down(self, "critical", title, body)

    @Slot(int, str)
    def _handle_scan_warning(self, code: int, message: str) -> None:
        self._scan_warning_received = True
        warning = f"CT400 scan warning {code}: {message or 'completed with a documented warning.'}"
        logger.warning(warning)
        self.scan_warning.emit(warning)

    @Slot(str)
    def _handle_stop_failed(self, message: str) -> None:
        logger.error("CT400 stop request failed: %s", message)
        if self.is_shutting_down():
            logger.error("Suppressing CT400 Stop Failed modal during shutdown: %s", message)
            self.scan_warning.emit(f"CT400 Stop Failed during shutdown: {message}")
            return
        self._show_modal("critical", "CT400 Stop Failed", message, context="scan_stop_failed")

    def _start_scan_activity_ui(self) -> None:
        self._scan_started_at, self._scan_stopping = time.perf_counter(), False
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setTextVisible(False)
        self.scan_elapsed_label.setText("Elapsed: 00:00")
        self.scan_elapsed_label.setToolTip(
            scan_presenter.ScanActivityPresenter.tooltip_for_eta(calibrated=self._scan_eta_calibrated)
        )
        self.progress_bar.setVisible(True)
        self.scan_elapsed_label.setVisible(True)
        self._update_scan_elapsed()
        self._scan_elapsed_timer.start()

    @Slot()
    def _update_scan_elapsed(self) -> None:
        if self._scan_started_at is None:
            return
        label = scan_presenter.ScanActivityPresenter.format_elapsed_label(
            max(0.0, time.perf_counter() - self._scan_started_at),
            stopping=self._scan_stopping,
            estimated_duration_seconds=self._scan_estimated_duration_seconds,
            eta_calibrated=self._scan_eta_calibrated,
        )
        self.scan_elapsed_label.setText(label)

    def _stop_scan_activity_ui(self) -> None:
        self._scan_elapsed_timer.stop()
        self._scan_started_at = self._scan_estimated_duration_seconds = None
        self._scan_eta_calibrated = self._scan_stopping = False
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.scan_elapsed_label.setText("Elapsed: 00:00")
        self.scan_elapsed_label.setToolTip("")
        self.progress_bar.setVisible(False)
        self.scan_elapsed_label.setVisible(False)

    @Slot(object)
    def _handle_scan_completed(self, measurement: ScanMeasurement) -> None:
        self.scan_data_ready.emit(measurement)

    @Slot()
    def _scan_thread_finished(self) -> None:
        worker, thread = self.scan_worker, self.scan_thread
        safety_issue = worker.safety_issue() if worker else None
        enriched = scan_presenter.ScanActivityPresenter.enrich_scan_timing_summary(
            worker.final_timing_summary if worker else None,
            scan_started_at=self._scan_started_at,
            finished_emitted_at=worker.finished_emitted_at if worker else None,
            now_perf=time.perf_counter(),
        )
        if enriched.duration_mismatch is not None:
            logger.warning(
                "ScanPanel: gui_start_to_completion_seconds (%.6f) < worker_duration_seconds (%.6f).",
                *enriched.duration_mismatch,
            )
        if enriched.gui_completion_latency_seconds is not None:
            payload = {"gui_completion_dispatch_latency_seconds": enriched.gui_completion_latency_seconds}
            logger.info("Scan UI completion timing: %s", json.dumps(payload, separators=(",", ":")))
        if enriched.summary is not None:
            self.scan_timing_ready.emit(enriched.summary)

        status = scan_presenter.ScanActivityPresenter.status_text_for_scan_result(
            worker.final_kind if worker else None, warning_received=self._scan_warning_received
        )
        self.scan_status_label.setText(status)
        if worker:
            worker.deleteLater()
        if thread:
            thread.deleteLater()
        self.scan_worker = self.scan_thread = None

        self.reset_scan_ui()
        if safety_issue is not None:
            logger.error("ScanPanel: Physical CT400 authorization requires recovery: %s", safety_issue.reason)
            self.scan_safety_uncertain.emit(safety_issue)
        self.operation_finished.emit()

    def reset_scan_ui(self) -> None:
        self._stop_scan_activity_ui()
        self.scanning = False
        self.scan_btn.setText("Start Scan")
        self.scan_btn.setToolTip("")
        self.scan_btn.setIcon(ui_icon("icons:play.svg"))
        repolish_widget(self.scan_btn, prop_name=ui_const.PROP_SCANNING, value=False)
        self.on_instrument_connected(self.is_instrument_connected)
        logger.info("Scan panel UI reset. Status: %s", self.scan_status_label.text())

    def reset_for_test_reuse(self, config: AppConfig) -> None:
        """Reset transient scan, calibration, and UI state for module-scoped test reuse."""
        self.scanning = self._scan_stopping = self._scan_warning_received = False
        self._calibration_owner, self._calibration_dispatch_armed = None, False
        self.scan_worker = self.scan_thread = None
        self.clear_next_scan_id()
        self.reset_common_state_for_reuse(config)
        self.reset_scan_ui()
        self.load_defaults_from_config(config)
        self.scan_status_label.setText(ui_const.MSG_SCAN_READY)

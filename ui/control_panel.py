import json
import logging
import math
import threading
import time
import uuid
from abc import ABC, ABCMeta, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypeVar, override

import numpy as np
from PySide6 import QtCore, QtGui
from PySide6.QtCore import (
    QLocale,
    QMetaObject,
    QMutex,
    QMutexLocker,
    QObject,
    QRunnable,
    QSignalBlocker,
    Qt,
    QThread,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from config_model import AppConfig
from hardware.ct400 import CT400CommunicationError, CT400Error
from hardware.ct400_types import (
    CT400ScanResultKind,
    Detector,
    Enable,
    InstrumentError,  # <-- NEW
    LaserInput,
    PowerData,
    ScanWaitResult,
)
from hardware.interfaces import (
    AbstractCT400,
    CT400SafetyIssue,
    is_non_simulated_ct400,
    is_simulated_ct400,
)
from logic.laser_power import (
    POWER_DISPLAY_DECIMALS,
    VALID_POWER_UNITS,
    WAVELENGTH_DISPLAY_DECIMALS,
    PowerUnit,
    SafeDisableParameters,
    convert_display_power_text,
    format_power_for_unit,
    format_scan_wavelength_pair,
    format_wavelength_nm,
    laser_power_to_mw,
    normalize_power_unit,
    parse_laser_power_mw,
    parse_wavelength_nm,
    power_bounds_for_unit,
    resolve_laser_source,
    resolve_safe_disable_parameters,
    validate_laser_power_mw,
    validate_scan_wavelength_range,
)
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingSample,
    PowerMonitorRecordingStopReason,
)
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from logic.scan_eta import estimate_scan_duration, format_duration
from logic.scan_measurement import ScanAcquisitionSettings, ScanMeasurement
from logic.scan_settings import ScanSettings
from ui.constants import (
    ID_CT400_MONITOR_PANEL,
    ID_CT400_SCAN_PANEL,
    ID_MONITOR_BUTTON,
    ID_SCAN_BUTTON,
    MONITOR_TIMER_INTERVAL_MS,
    MSG_SCAN_CANCELLED,
    MSG_SCAN_COMPLETED,
    MSG_SCAN_COMPLETED_WITH_WARNING,
    MSG_SCAN_FAILED,
    MSG_SCAN_READY,
    MSG_SCAN_SCANNING,
    MSG_SCAN_STOPPING,
    PROP_MONITORING,
    PROP_SCANNING,
)
from ui.typography import style_group_box_title
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

logger = logging.getLogger("LabApp.control_panel")
_ScanResult = TypeVar("_ScanResult")


@dataclass(frozen=True)
class _ValidatedScanParameters:
    start_wl: float
    end_wl: float
    resolution: int
    motor_speed: str
    laser_power_mw: float
    input_port_enum: LaserInput
    selected_detectors: tuple[Detector, ...]
    entered_laser_power: str
    entered_laser_power_unit: str
    disable_params: SafeDisableParameters


_MAIN_ACTION_BUTTON_MIN_HEIGHT = 35
_MAIN_ACTION_BUTTON_MIN_WIDTH = 130

SCAN_BUTTON_STYLE = """
QPushButton#scanButton { background-color: #2e7d32; color: white; }
QPushButton#scanButton[scanning="true"] { background-color: #c62828; color: white; }
QPushButton#scanButton:disabled,
QPushButton#scanButton[scanning="true"]:disabled { background-color: #e0e0e0; color: #888888; }
"""

MONITOR_BUTTON_STYLE = """
QPushButton#monitorButton { background-color: #1976d2; color: white; }
QPushButton#monitorButton[monitoring="true"] { background-color: #c62828; color: white; }
QPushButton#monitorButton:disabled,
QPushButton#monitorButton[monitoring="true"]:disabled { background-color: #e0e0e0; color: #888888; }
"""


###############################################################################
# CT400ConnectionWorker (Refactored for QThreadPool)
###############################################################################
class CT400ConnectionSignals(QObject):
    """Holds signals for the CT400ConnectionWorker."""

    connection_succeeded = Signal(str, object, int, object)
    connection_failed = Signal(str, int, object)
    disconnection_succeeded = Signal(str, int, object)
    disconnection_failed = Signal(str, int, object)
    finished = Signal(int, object)


class CT400ConnectionWorker(QRunnable):
    """
    A QRunnable to handle connecting/disconnecting the CT400 in the thread pool.
    """

    def __init__(
        self,
        ct400_device: AbstractCT400,
        config: AppConfig,
        connect: bool,
        laser_input: LaserInput | None = None,
        operation_token: int = 0,
        connect_speed_nm_s: int | None = None,
    ):
        super().__init__()
        self.connect_speed_nm_s = config.scan_defaults.speed_nm_s if connect_speed_nm_s is None else connect_speed_nm_s
        self.ct400 = ct400_device
        self.config = config
        self.is_connect_operation = connect
        self.laser_input = laser_input or LaserInput(config.scan_defaults.input_port)
        self.operation_token = operation_token
        self.signals = CT400ConnectionSignals()

    @override
    @Slot()
    def run(self) -> None:
        """Performs the connection or disconnection logic."""
        try:
            if self.is_connect_operation:
                logger.info("ConnectionWorker (Runnable): Starting connection.")
                gpib = self.config.instruments.tunics_gpib_address
                laser_input = self.laser_input
                min_wl = self.config.scan_defaults.min_wavelength_nm
                max_wl = self.config.scan_defaults.max_wavelength_nm
                speed = self.connect_speed_nm_s
                laser_type_str = self.config.instruments.tunics_laser_type
                laser_type_enum = resolve_laser_source(laser_type_str)
                self.ct400.set_laser(
                    laser_input=laser_input,
                    enable=Enable.ENABLE,
                    gpib_address=gpib,
                    laser_type=laser_type_enum,
                    min_wavelength=min_wl,
                    max_wavelength=max_wl,
                    speed=speed,
                )
                success_msg = f"CT400 Connected (Input {laser_input.value})"
                logger.info(f"ConnectionWorker: {success_msg}")
                self.signals.connection_succeeded.emit(success_msg, self.laser_input, self.operation_token, self.ct400)
            else:
                logger.info("ConnectionWorker (Runnable): Starting disconnection.")
                disable_params = resolve_safe_disable_parameters(self.config.scan_defaults)
                self.ct400.cmd_laser(
                    laser_input=self.laser_input,
                    enable=Enable.DISABLE,
                    wavelength=disable_params.wavelength_nm,
                    power=disable_params.power_mw,
                )
                success_msg = "CT400 Disconnected"
                logger.info(f"ConnectionWorker: {success_msg}")
                self.signals.disconnection_succeeded.emit(success_msg, self.operation_token, self.ct400)

        except Exception as e:
            error_msg = f"Operation Failed: {e}"
            logger.exception(f"ConnectionWorker: {error_msg}")
            if self.is_connect_operation:
                self.signals.connection_failed.emit(error_msg, self.operation_token, self.ct400)
            else:
                self.signals.disconnection_failed.emit(error_msg, self.operation_token, self.ct400)
        finally:
            self.signals.finished.emit(self.operation_token, self.ct400)


ScanSafetyIssue = CT400SafetyIssue


###############################################################################
# ScanWorker
###############################################################################
# --- REFACTOR: Inherit from QObject for the recommended worker-thread pattern ---
class ScanWorker(QtCore.QObject):
    _LASER_COMMAND_DELAY_MS = 150

    measurement_ready = QtCore.Signal(object)
    # The error signal now emits a structured error object
    error_signal = QtCore.Signal(InstrumentError)
    warning_signal = QtCore.Signal(int, str)
    stop_failed_signal = QtCore.Signal(str)
    finished = QtCore.Signal()

    def __init__(
        self,
        ct400: AbstractCT400,
        start_wl: float,
        end_wl: float,
        resolution: int,
        laser_power: float,
        input_port: LaserInput,
        disable_wl: float = 1550.0,
        disable_power: float = 1.0,
        parent: QtCore.QObject | None = None,
        acquisition_settings: ScanAcquisitionSettings | None = None,
        configured_speed_nm_s: float | None = None,
        scan_id: str | None = None,
    ):
        super().__init__(parent)
        if ct400 is None:
            raise ValueError("ScanWorker requires a valid CT400 instance.")
        if isinstance(start_wl, bool) or isinstance(end_wl, bool) or isinstance(disable_wl, bool):
            raise TypeError("ScanWorker wavelengths must be finite numbers.")
        start_wl_f = float(start_wl)
        end_wl_f = float(end_wl)
        disable_wl_f = float(disable_wl)
        if not (math.isfinite(start_wl_f) and math.isfinite(end_wl_f) and math.isfinite(disable_wl_f)):
            raise ValueError("ScanWorker wavelengths must be finite.")
        if start_wl_f <= 0.0 or end_wl_f <= 0.0 or disable_wl_f <= 0.0 or start_wl_f >= end_wl_f:
            raise ValueError("ScanWorker requires positive, strictly ascending wavelengths.")
        if isinstance(resolution, bool):
            raise TypeError("ScanWorker resolution must be a positive integer.")
        if int(resolution) <= 0:
            raise ValueError("ScanWorker resolution must be a positive integer.")
        validated_power_mw = validate_laser_power_mw(laser_power)
        validated_disable_power_mw = validate_laser_power_mw(disable_power)
        self.ct400 = ct400
        self.start_wl = start_wl_f
        self.end_wl = end_wl_f
        self.resolution = int(resolution)
        self.laser_power = validated_power_mw
        self.input_port = input_port
        self.acquisition_settings = acquisition_settings or ScanAcquisitionSettings(
            start_wl_f, end_wl_f, self.resolution, "N/A", "N/A", "", validated_power_mw, input_port, (Detector.DE_1,)
        )
        self.configured_speed_nm_s = configured_speed_nm_s
        self.scan_id = scan_id or str(uuid.uuid4())
        self._stage_timings_seconds: dict[str, float] = {}
        self.final_timing_summary: dict[str, object] | None = None
        self._failed_stages: list[str] = []
        self._timing_outcome = "error"
        self._timing_cleanup_failed = False
        self._returned_sample_count: int | None = None
        self._scan_result_raw_code: int | None = None
        self._scan_result_message: str | None = None
        self.finished_emitted_at: float | None = None
        self.disable_wl = disable_wl_f
        self.disable_power = validated_disable_power_mw
        self._state_lock = threading.Lock()
        self._cancel_requested = False
        self._stop_requested = False
        self._finished = False
        self._started = False
        self._scan_start_in_progress = False
        self._final_kind: CT400ScanResultKind | None = None
        self._stop_failed = False
        self._failure_type: str | None = None
        self._failure_stage: str | None = None
        self.recovery_required = False

    def _is_cancel_requested(self) -> bool:
        with self._state_lock:
            return self._cancel_requested

    def _set_final_kind(self, kind: CT400ScanResultKind):
        with self._state_lock:
            self._final_kind = kind

    @property
    def final_kind(self) -> CT400ScanResultKind | None:
        with self._state_lock:
            return self._final_kind

    def _report_cancelled(self, code: int | None = None, message: str = "Scan was cancelled by the user."):
        self._timing_outcome = "cancellation"
        self._set_final_kind(CT400ScanResultKind.USER_CANCELLED)
        self.error_signal.emit(
            InstrumentError(
                code=code,
                message=message,
                source=self.__class__.__name__,
                kind=CT400ScanResultKind.USER_CANCELLED,
            )
        )

    def _timed_call(self, stage: str, call: Callable[[], _ScanResult]) -> _ScanResult:
        started_at = time.perf_counter()
        try:
            return call()
        except Exception as exc:
            self._failed_stages.append(stage)
            self._failure_stage = stage
            self._failure_type = type(exc).__name__
            raise
        finally:
            self._stage_timings_seconds[stage] = round(max(0.0, time.perf_counter() - started_at), 6)

    def _timing_summary(self, worker_duration_seconds: float) -> dict[str, object]:
        requested_speed = self.acquisition_settings.requested_speed_nm_s
        speed_differs: bool | None = None
        if self.configured_speed_nm_s is not None:
            try:
                speed_differs = float(requested_speed) != float(self.configured_speed_nm_s)
            except (TypeError, ValueError):
                speed_differs = True

        return {
            "scan_id": self.scan_id,
            "outcome": self._timing_outcome,
            "requested_start_wavelength_nm": self.start_wl,
            "requested_end_wavelength_nm": self.end_wl,
            "configured_speed_nm_s_at_connect": self.configured_speed_nm_s,
            "scan_panel_speed_nm_s": requested_speed,
            "scan_panel_speed_differs_from_configured": speed_differs,
            "resolution_pm": self.resolution,
            "active_detector_count": len(self.acquisition_settings.detectors),
            "returned_sample_count": getattr(self, "_returned_sample_count", None),
            "backend": f"{type(self.ct400).__module__}.{type(self.ct400).__qualname__}",
            "simulated": is_simulated_ct400(self.ct400),
            "stage_seconds": self._stage_timings_seconds.copy(),
            "failed_stages": self._failed_stages.copy(),
            "known_stabilization_delay_seconds": self._LASER_COMMAND_DELAY_MS / 1000.0,
            "cleanup_failed": self._timing_cleanup_failed,
            "raw_result_code": self._scan_result_raw_code,
            "result_message": self._scan_result_message,
            "terminal_result_kind": self.final_kind.name if self.final_kind is not None else None,
            "failure_stage": self._failure_stage,
            "failure_type": self._failure_type,
            "stop_failed": self._stop_failed,
            "worker_duration_seconds": worker_duration_seconds,
        }

    def safety_issue(self) -> ScanSafetyIssue | None:
        if not self.recovery_required or not is_non_simulated_ct400(self.ct400):
            return None
        if self._timing_cleanup_failed:
            reason = "The scan worker could not confirm completion of its final laser-disable command."
        elif self._stop_failed:
            reason = "The native ScanStop request failed."
        elif self._failure_stage is not None:
            reason = f"{self._failure_type or 'Unexpected failure'} at {self._failure_stage}."
        else:
            reason = f"The scan ended with unverified native result {self.final_kind!s}."
        return ScanSafetyIssue(
            device=self.ct400,
            laser_input=self.input_port,
            reason=reason,
            failed_stages=tuple(self._failed_stages),
            cleanup_failed=self._timing_cleanup_failed,
            source="scan",
        )

    def _issue_stop_once(self):
        with self._state_lock:
            if not self._started or self._stop_requested or self._finished:
                return False
            self._stop_requested = True
        try:
            self.ct400.stop_scan()
        except Exception as e:  # noqa: BLE001  # Preserve CT400 worker recovery and cleanup behavior.
            self._stop_failed = True
            self._failure_stage = "stop_scan"
            self._failure_type = type(e).__name__
            self._failed_stages.append("stop_scan")
            message = f"CT400_ScanStop failed; scan remains active until ScanWaitEnd returns: {e}"
            logger.error(message)
            self.stop_failed_signal.emit(message)
        return True

    @Slot()
    def do_scan(self):
        """Coordinate the CT400 scan phases, always attempting final laser disable."""
        worker_started_at = time.perf_counter()
        try:
            if self._prepare_scan():
                return
            result = self._start_scan_and_wait()
            self._process_scan_result(result)
        except CT400Error as e:
            self._timing_outcome = "error"
            if self._failure_type is None:
                self._failure_type = type(e).__name__
                self._failure_stage = "ct400_operation"
            logger.exception("ScanWorker: CT400 exception at stage %s (%s)", self._failure_stage, type(e).__name__)
            # Map the generic exception to our structured error type
            err = InstrumentError(code=None, message=str(e), source=self.__class__.__name__)
            self.error_signal.emit(err)
        except Exception as e:
            self._timing_outcome = "error"
            if self._failure_type is None:
                self._failure_type = type(e).__name__
                self._failure_stage = "application_processing"
            logger.exception("ScanWorker: Unexpected exception at stage %s (%s)", self._failure_stage, type(e).__name__)
            err = InstrumentError(
                code=None,
                message=f"An unexpected error occurred: {e}",
                source=self.__class__.__name__,
            )
            self.error_signal.emit(err)
        finally:
            self._finalize_scan(worker_started_at)

    def _prepare_scan(self) -> bool:
        """Keep setup commands and cancellation gates in their original order."""
        if not self._is_cancel_requested():
            logger.info(
                f"ScanWorker: Ensuring laser is disabled on input {self.input_port.name} before starting scan operations."
            )
            self._timed_call(
                "initial_laser_disable_seconds",
                lambda: self.ct400.cmd_laser(
                    laser_input=self.input_port,
                    enable=Enable.DISABLE,
                    wavelength=float(self.disable_wl),
                    power=float(self.disable_power),
                ),
            )
            logger.info(f"ScanWorker: Defensive laser disable command sent for input {self.input_port.name}.")
            self._timed_call(
                "stabilization_delay_observed_seconds", lambda: QThread.msleep(self._LASER_COMMAND_DELAY_MS)
            )
        else:
            logger.info("ScanWorker: Cancelled before scan setup.")
            self._report_cancelled()
            return True

        if self._is_cancel_requested():
            self._report_cancelled()
            return True
        logger.info(
            f"ScanWorker: Setting up scan from {self.start_wl}nm to {self.end_wl}nm, Res: {self.resolution}pm, Power: {self.laser_power}mW"
        )
        self._timed_call("set_scan_seconds", lambda: self.ct400.set_scan(self.laser_power, self.start_wl, self.end_wl))
        if self._is_cancel_requested():
            self._report_cancelled()
            return True
        self._timed_call("set_sampling_res_seconds", lambda: self.ct400.set_sampling_res(self.resolution))
        if self._is_cancel_requested():
            self._report_cancelled()
            return True

        # CT400_PG_1.4v1.5: DE1 is always enabled; SetDetectorArray controls
        # DE2–DE4 and the external BNC-C source represented by DE5.
        detector_set = frozenset(self.acquisition_settings.detectors)
        self._timed_call(
            "set_detector_array_seconds",
            lambda: self.ct400.set_detector_array(
                Enable.ENABLE if Detector.DE_2 in detector_set else Enable.DISABLE,
                Enable.ENABLE if Detector.DE_3 in detector_set else Enable.DISABLE,
                Enable.ENABLE if Detector.DE_4 in detector_set else Enable.DISABLE,
                Enable.ENABLE if Detector.DE_5 in detector_set else Enable.DISABLE,
            ),
        )
        if self._is_cancel_requested():
            self._report_cancelled()
            return True
        return False

    def _start_scan_and_wait(self) -> ScanWaitResult:
        """Preserve ScanStart/Stop synchronization and the single blocking wait."""
        with self._state_lock:
            self._scan_start_in_progress = True
        scan_start_entered_at = time.perf_counter()
        scan_start_returned = False
        logger.info("ScanWorker: CT400_ScanStart entry (scan_id=%s).", self.scan_id)
        try:
            self._timed_call("start_scan_seconds", self.ct400.start_scan)
            scan_start_returned = True
            with self._state_lock:
                self._started = True
        finally:
            with self._state_lock:
                self._scan_start_in_progress = False
            logger.info(
                "ScanWorker: CT400_ScanStart exit (scan_id=%s, returned=%s, elapsed_seconds=%.6f).",
                self.scan_id,
                scan_start_returned,
                max(0.0, time.perf_counter() - scan_start_entered_at),
            )
        logger.info("ScanWorker: CT400 scan started.")
        if self._is_cancel_requested():
            self._issue_stop_once()

        result = self._timed_call("scan_wait_end_seconds", self.ct400.scan_wait_end)
        return result

    def _process_scan_result(self, result: ScanWaitResult) -> None:
        """Classify the vendor result and emit the same signals and measurement."""
        raw_code = int(result.raw_code)
        error_msg = result.error_message
        kind = result.kind
        self._scan_result_raw_code = raw_code
        self._scan_result_message = error_msg
        self._set_final_kind(kind)

        if kind == CT400ScanResultKind.USER_CANCELLED:
            logger.info("ScanWorker: CT400 confirmed user cancellation (code 1).")
            self._report_cancelled(raw_code, error_msg or "Scan was cancelled by the user.")
            return
        if kind == CT400ScanResultKind.FATAL_ERROR:
            self._timing_outcome = "error"
            self.error_signal.emit(
                InstrumentError(
                    code=raw_code,
                    message=error_msg or f"CT400 scan failed with documented error code {raw_code}.",
                    source=self.__class__.__name__,
                    kind=kind,
                )
            )
            return
        if kind == CT400ScanResultKind.UNEXPECTED:
            self._timing_outcome = "error"
            self.error_signal.emit(
                InstrumentError(
                    code=raw_code,
                    message=error_msg or f"Unexpected CT400_ScanWaitEnd return code {raw_code}.",
                    source=self.__class__.__name__,
                    kind=kind,
                )
            )
            return

        if kind == CT400ScanResultKind.WARNING:
            self.warning_signal.emit(raw_code, error_msg)
        else:
            logger.info("ScanWorker: Scan completed successfully.")
        logger.info("ScanWorker: Retrieving data points...")
        detectors_to_get = self.acquisition_settings.detectors
        wavelengths, powers_scan_data = self._timed_call(
            "get_data_points_seconds", lambda: self.ct400.get_data_points(list(detectors_to_get))
        )
        self._returned_sample_count = len(wavelengths)
        logger.info(
            "ScanWorker: Retrieved data for detectors=%s; wavelengths=%d; matrix_shape=%s",
            [detector.name for detector in detectors_to_get],
            len(wavelengths),
            powers_scan_data.shape,
        )
        if len(wavelengths) == 0:
            self._set_final_kind(CT400ScanResultKind.FATAL_ERROR)
            self._failure_stage = "get_data_points_seconds"
            self._failure_type = "CT400CommunicationError"
            self._failed_stages.append("get_data_points_seconds")
            raise CT400CommunicationError("CT400 scan returned 0 resampled data points.")
        laser_output_power_dbm = None
        if len(wavelengths):
            started_at = time.perf_counter()
            try:
                laser_output_power_dbm = self.ct400.get_output_power_resampled(len(wavelengths))
            except Exception:  # Optional channel must not discard valid detector data.
                logger.exception("ScanWorker: Could not retrieve wavelength-resolved CT400 output power.")
            finally:
                self._stage_timings_seconds["get_output_power_resampled_seconds"] = round(
                    max(0.0, time.perf_counter() - started_at), 6
                )
        final_pout = None
        try:
            final_power_reading = self._timed_call("get_all_powers_seconds", self.ct400.get_all_powers)
            final_pout = getattr(final_power_reading, "pout", None)
        except Exception as e:  # noqa: BLE001  # Preserve CT400 worker recovery and cleanup behavior.
            logger.warning(f"ScanWorker: Could not get final Pout: {e}")
        measurement = ScanMeasurement(
            settings=self.acquisition_settings,
            wavelengths_nm=wavelengths,
            detector_data=powers_scan_data,
            detectors=self.acquisition_settings.detectors,
            final_pout=final_pout,
            result_kind=kind,
            raw_result_code=raw_code,
            result_message=error_msg,
            backend=f"{type(self.ct400).__module__}.{type(self.ct400).__qualname__}",
            simulated=is_simulated_ct400(self.ct400),
            completed_at_utc=datetime.now(UTC),
            scan_id=self.scan_id,
            laser_output_power_dbm=laser_output_power_dbm,
            configured_speed_nm_s=(
                float(self.configured_speed_nm_s) if self.configured_speed_nm_s is not None else None
            ),
        )
        self.measurement_ready.emit(measurement)
        self._timing_outcome = "warning" if kind == CT400ScanResultKind.WARNING else "success"

    def _finalize_scan(self, worker_started_at: float) -> None:
        """Attempt the selected-input safe state, record timings, and emit finished."""
        try:
            self._timed_call(
                "final_laser_disable_seconds",
                lambda: self.ct400.cmd_laser(
                    laser_input=self.input_port,
                    enable=Enable.DISABLE,
                    wavelength=float(self.disable_wl),
                    power=float(self.disable_power),
                ),
            )
        except Exception as e:  # Preserve CT400 worker recovery and cleanup behavior.
            self._timing_cleanup_failed = True
            logger.exception(
                "ScanWorker: Laser cleanup failed at stage final_laser_disable_seconds (%s).", type(e).__name__
            )
        self.recovery_required = bool(
            self._timing_cleanup_failed
            or self._stop_failed
            or self._failed_stages
            or self.final_kind
            not in (
                CT400ScanResultKind.SUCCESS,
                CT400ScanResultKind.USER_CANCELLED,
                CT400ScanResultKind.WARNING,
            )
        )
        worker_duration = round(max(0.0, time.perf_counter() - worker_started_at), 6)
        timing_summary = self._timing_summary(worker_duration)
        self.final_timing_summary = timing_summary.copy()
        logger.info("Scan timing summary: %s", json.dumps(timing_summary, separators=(",", ":"), sort_keys=True))
        self.finished_emitted_at = time.perf_counter()
        with self._state_lock:
            self._finished = True
        logger.info("ScanWorker: Finished.")
        self.finished.emit()

    def stop(self):
        """Issue at most one documented Stop request for an active scan.

        The guide defines ScanStop as the user stop action and code 1 as its
        cancellation result. It does not specify a general same-handle DLL
        thread-safety/reentrancy guarantee; this call necessarily overlaps the
        blocking ScanWaitEnd operation in the documented cancellation flow.
        """
        with self._state_lock:
            if self._finished or self._cancel_requested:
                return False
            self._cancel_requested = True
            scan_start_in_progress = self._scan_start_in_progress
        if scan_start_in_progress:
            logger.warning(
                "ScanWorker: Cancellation requested while CT400_ScanStart is in progress; "
                "ScanStop will wait for successful ScanStart return."
            )
        self._issue_stop_once()
        return True


###############################################################################
# PowerFetchWorker
###############################################################################
class PowerFetchWorker(QObject):
    data_ready = Signal(PowerData)
    error_occurred = Signal(str)
    stop_completed = Signal()

    def __init__(self, ct400_device: AbstractCT400 | None, parent: QObject | None = None):
        super().__init__(parent)
        self._ct400_lock = threading.RLock()
        self._ct400: AbstractCT400 | None = ct400_device
        self._is_running_lock = QMutex()
        self._is_actually_running = True
        self._is_busy = False
        self._busy_lock = QMutex()

    @property
    def ct400(self) -> AbstractCT400 | None:
        with self._ct400_lock:
            return self._ct400

    @ct400.setter
    def ct400(self, value: AbstractCT400 | None) -> None:
        with self._ct400_lock:
            self._ct400 = value

    @Slot(object)
    def set_instrument(self, ct400_device: AbstractCT400 | None) -> None:
        """Synchronized device reference update."""
        self.ct400 = ct400_device

    def is_worker_running(self) -> bool:
        with QMutexLocker(self._is_running_lock):
            return self._is_actually_running

    @Slot()
    def fetch_power(self):
        with QMutexLocker(self._busy_lock):
            if self._is_busy:
                return
            self._is_busy = True

        try:
            if not self.is_worker_running() or QThread.currentThread().isInterruptionRequested():
                return

            ct400 = self.ct400
            if ct400 is None:
                if self.is_worker_running():
                    self.error_occurred.emit("CT400 device is not available in worker.")
                return

            power_data_tuple: PowerData = ct400.get_all_powers()
            if self.is_worker_running():
                self.data_ready.emit(power_data_tuple)
        except CT400Error as e:
            if self.is_worker_running():
                self.error_occurred.emit(f"CT400 Error: {e}")
        except Exception as e:  # noqa: BLE001  # Preserve CT400 worker recovery and cleanup behavior.
            if self.is_worker_running():
                self.error_occurred.emit(f"Unexpected error: {e}")
        finally:
            with QMutexLocker(self._busy_lock):
                self._is_busy = False

    def request_stop(self):
        """Thread-safe cancellation flag only; never touches Qt affinity or hardware."""
        with QMutexLocker(self._is_running_lock):
            self._is_actually_running = False

    @Slot()
    def acknowledge_stop(self):
        """Queued behind pending reads, proving native device access has ended."""
        self.stop_completed.emit()


# QWidget uses Shiboken.ObjectType at runtime. Combining QWidget with Python
# ABC requires both that runtime metaclass and ABCMeta; runtime tests validate
# the composition, but Pyright cannot linearize dynamic type(QWidget). The
# __call__ guard restores abstract-instantiation enforcement absent in the
# validated Shiboken runtime.
class QABCMeta(type(QWidget), ABCMeta):  # pyright: ignore[reportGeneralTypeIssues]
    """
    A custom metaclass to resolve the conflict between Qt's C++-backed
    object model (via the QWidget metaclass) and Python's abstract base
    class mechanism (ABCMeta).

    This allows a class to inherit from both QWidget and ABC, enabling
    the use of @abstractmethod within Qt widgets.
    """

    @override
    def __call__(cls, *args, **kwargs):
        abstract_methods = getattr(cls, "__abstractmethods__", None)
        if abstract_methods is None:
            # Shiboken's metaclass may not expose ABCMeta's computed set.
            # Resolve the effective attributes in MRO order as a fallback.
            abstract_methods = set()
            seen = set()
            for base in cls.__mro__:
                for name, value in vars(base).items():
                    if name in seen:
                        continue
                    seen.add(name)
                    if getattr(value, "__isabstractmethod__", False):
                        abstract_methods.add(name)

        if abstract_methods:
            names = ", ".join(sorted(abstract_methods))
            raise TypeError(f"Can't instantiate abstract class {cls.__name__} with abstract methods {names}")

        return super().__call__(*args, **kwargs)


def _c_locale_no_group_sep() -> QLocale:
    locale = QLocale.c()
    locale.setNumberOptions(QLocale.NumberOption.RejectGroupSeparator)
    return locale


class BaseControlPanel(QWidget, ABC, metaclass=QABCMeta):
    """
    An abstract base class for CT400 control panels.

    This class encapsulates the common functionality shared between the
    scan and monitor panels...
    """

    def __init__(
        self,
        ct400_device: AbstractCT400 | None,
        config: AppConfig,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.ct400 = ct400_device
        self.config = config
        self.is_simulated = is_simulated_ct400(ct400_device)
        self.is_instrument_connected = self.is_simulated
        self.connected_laser_input: LaserInput | None = None
        self.connected_speed_nm_s: int | None = None
        self.ct400_operation_state = "IDLE"
        self._calibration_blocked = False
        self._shutdown_requested = False
        self._lease_start_authorizer: Callable[[], bool] | None = None
        self._power_unit_value: PowerUnit = "mW"

        # These will be created in _init_base_ui and used by subclasses
        self.main_layout: QVBoxLayout
        self.laser_power: QLineEdit
        self.power_unit: QComboBox
        self.input_port: QComboBox

        self._init_base_ui()

    def _init_base_ui(self):
        """Initializes UI elements common to all control panels."""
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(10, 10, 10, 10)
        self.main_layout.setSpacing(10)

        # Create a group for settings that are common to both panels
        common_settings_group = QGroupBox("Common Laser Settings")
        style_group_box_title(common_settings_group)
        common_settings_layout = QGridLayout()
        common_settings_layout.setSpacing(8)

        # Laser Power
        common_settings_layout.addWidget(QLabel("Laser Power:"), 0, 0)
        power_layout = QHBoxLayout()
        self.laser_power = QLineEdit()
        self._configure_power_validator("mW")
        power_layout.addWidget(self.laser_power)
        self.power_unit = QComboBox()
        self.power_unit.addItems(list(VALID_POWER_UNITS))
        self.power_unit.currentTextChanged.connect(self._on_power_unit_changed)
        power_layout.addWidget(self.power_unit)
        common_settings_layout.addLayout(power_layout, 0, 1)

        # Laser Input Port
        common_settings_layout.addWidget(QLabel("Laser Input Port:"), 1, 0)
        self.input_port = QComboBox()
        for member in LaserInput:
            display_text = member.name.split("_")[-1]
            self.input_port.addItem(display_text, userData=member)
        common_settings_layout.addWidget(self.input_port, 1, 1)

        common_settings_layout.setColumnStretch(1, 1)
        common_settings_group.setLayout(common_settings_layout)

        # Add the common group to the main layout. Subclasses will add more.
        self.main_layout.addWidget(common_settings_group)

    def set_instrument(self, ct400_device: AbstractCT400 | None, *, simulated: bool | None = None):
        """Assigns the live CT400 device and updates UI state."""
        logger.info(f"'{self.objectName()}' received instrument object: {ct400_device is not None}")
        will_be_simulated = is_simulated_ct400(ct400_device) if simulated is None else simulated
        if self.is_busy() and (ct400_device is not self.ct400 or not will_be_simulated):
            logger.warning(f"Instrument changed during operation on '{self.objectName()}'. Forcing stop.")
            self._force_stop()
        self.ct400 = ct400_device
        self.is_simulated = will_be_simulated
        self.connected_laser_input = None
        self.connected_speed_nm_s = None
        self.on_instrument_connected(self.is_simulated)

    def set_connected_laser_input(
        self, laser_input: LaserInput | None, *, configured_speed_nm_s: int | None = None
    ) -> None:
        """Project confirmed Connect-time input and speed into this panel."""
        will_be_connected = self.is_simulated or laser_input is not None
        if self.is_busy() and (
            not will_be_connected
            or (self.connected_laser_input is not None and laser_input is not self.connected_laser_input)
        ):
            logger.warning(
                "Laser input authorization changed or revoked during operation on '%s'. "
                "Forcing stop before updating input.",
                self.objectName(),
            )
            self._force_stop()
        self.connected_laser_input = laser_input
        self.connected_speed_nm_s = configured_speed_nm_s if laser_input is not None else None
        self.on_instrument_connected(will_be_connected)

    def _selected_input_is_authorized(self) -> bool:
        if self.is_simulated:
            return True
        selected = self.input_port.currentData()
        return isinstance(selected, LaserInput) and selected is self.connected_laser_input

    def _refresh_action_state(self, *_args) -> None:
        self.on_instrument_connected(self.is_simulated or self.connected_laser_input is not None)

    def prepare_shutdown(self) -> None:
        """Latch shutdown state to suppress modals and prevent new operations."""
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        self.on_instrument_connected(self.is_instrument_connected)

    def _is_shutting_down(self) -> bool:
        if self._shutdown_requested:
            return True
        top_window = self.window()
        return bool(
            top_window is not None and top_window is not self and getattr(top_window, "_shutdown_requested", False)
        )

    def on_instrument_connected(self, is_connected: bool):
        """
        Handles UI state changes when the instrument connection status changes.
        This base implementation disables all configurable widgets if the panel
        is busy or the instrument is disconnected.
        """
        logger.info(f"'{self.objectName()}' notified: Instrument connected = {is_connected}")
        # If the instrument disconnects while the panel is busy, initiate forced
        # stop BEFORE clearing is_instrument_connected so subclasses can issue
        # CmdLaser(DISABLE) while connected state is still live.
        if not is_connected and self.is_busy():
            logger.warning(f"Instrument disconnected during operation on '{self.objectName()}'. Forcing stop.")
            self._force_stop()

        self.is_instrument_connected = is_connected
        shutting_down = self._is_shutting_down()

        # Enable configuration inputs only if connected AND not busy.
        enable_config_inputs = (
            is_connected
            and not shutting_down
            and not self.is_busy()
            and self.ct400_operation_state == "IDLE"
            and not self._calibration_blocked
        )

        for widget in self._get_configurable_widgets():
            widget.setEnabled(enable_config_inputs)

        owns_operation = self._owns_operation_state(self.ct400_operation_state)
        self._get_main_action_button().setEnabled(
            is_connected
            and not shutting_down
            and (self.ct400_operation_state == "IDLE" or owns_operation)
            and (owns_operation or self._selected_input_is_authorized())
            and not self._calibration_blocked
        )

    def set_lease_start_authorizer(self, authorizer: Callable[[], bool]) -> None:
        """Fail closed before starting any CT400 worker or laser command."""
        self._lease_start_authorizer = authorizer

    def _lease_start_allowed(self) -> bool:
        callback = self._lease_start_authorizer
        return callback is None or callback()

    def set_calibration_blocked(self, blocked: bool) -> None:
        """Block normal UI actions while a supervised calibration owns this panel."""
        self._calibration_blocked = blocked
        self.on_instrument_connected(self.is_instrument_connected)

    def set_ct400_operation_state(self, state: str):
        self.ct400_operation_state = state
        self.on_instrument_connected(self.is_instrument_connected)

    def _owns_operation_state(self, state: str) -> bool:
        return False

    def _configure_power_validator(self, unit: str) -> None:
        """Apply C-locale unit-aware power bounds to the laser power input."""
        min_val, max_val = power_bounds_for_unit(unit)
        validator = QtGui.QDoubleValidator(min_val, max_val, POWER_DISPLAY_DECIMALS, self.laser_power)
        validator.setLocale(_c_locale_no_group_sep())
        self.laser_power.setValidator(validator)

    def _set_power_unit_without_conversion(self, unit: str) -> None:
        """Select a power unit and matching validator bounds without converting text."""
        normalized = normalize_power_unit(unit)
        self._configure_power_validator(normalized)
        self._power_unit_value = normalized
        idx = self.power_unit.findText(normalized)
        if idx != -1:
            with QSignalBlocker(self.power_unit):
                self.power_unit.setCurrentIndex(idx)

    def set_laser_power_input(self, value_text: str, unit: str) -> None:
        """Set laser power unit and numeric text together without unit-toggle conversion."""
        self._set_power_unit_without_conversion(unit)
        self.laser_power.setText(value_text)

    @Slot(str)
    def _on_power_unit_changed(self, new_unit: str) -> None:
        """Update validator bounds and convert displayed power text when toggling mW <-> dBm."""
        if new_unit not in VALID_POWER_UNITS:
            return
        normalized = normalize_power_unit(new_unit)
        previous_unit = self._power_unit_value
        self._configure_power_validator(normalized)
        self._power_unit_value = normalized
        if previous_unit == normalized:
            return
        current_text = self.laser_power.text()
        if not current_text.strip():
            return
        converted = convert_display_power_text(current_text, previous_unit, normalized)
        if converted is not None and converted != current_text:
            self.laser_power.setText(converted)

    def get_laser_power_mw(self) -> float:
        """Public facade returning the validated laser power setpoint in mW."""
        return self._get_laser_power_mw()

    def _get_laser_power_mw(self) -> float:
        """Validate and convert the power input from mW or dBm to bounded finite mW."""
        unit = self.power_unit.currentText()
        text = self.laser_power.text()
        if not self.laser_power.hasAcceptableInput():
            raise ValueError(f"Laser power {text!r} {unit} is outside the allowed range or format.")
        return parse_laser_power_mw(text, unit)

    # --- Abstract methods for subclasses to implement ---

    @abstractmethod
    def _init_subclass_ui(self):
        """Subclasses must implement this to create their specific UI elements."""
        ...

    @abstractmethod
    def _get_configurable_widgets(self) -> list[QWidget]:
        """Subclasses must return a list of their widgets that should be disabled during operation."""
        ...

    @abstractmethod
    def _get_main_action_button(self) -> QPushButton:
        """Subclasses must return their main action button (e.g., 'Start Scan')."""
        ...

    @abstractmethod
    def is_busy(self) -> bool:
        """Subclasses must return True if they are in an active state (scanning/monitoring)."""
        ...

    @abstractmethod
    def _force_stop(self):
        """Subclasses must implement logic to stop their operation when the instrument disconnects."""
        ...


###############################################################################
# CT400ControlPanel
###############################################################################
class CT400ControlPanel(BaseControlPanel):
    scan_data_ready = QtCore.Signal(object)
    scan_timing_ready = QtCore.Signal(object)
    scan_safety_uncertain = QtCore.Signal(object)
    scan_warning = QtCore.Signal(str)
    operation_started = QtCore.Signal()
    operation_finished = QtCore.Signal()

    def __init__(
        self,
        shared_settings: ScanSettings,
        ct400_device: AbstractCT400 | None,
        config: AppConfig,
        parent: QWidget | None = None,
    ):
        # State specific to this panel
        self.shared_settings = shared_settings
        self.scanning = False
        self.scan_worker: ScanWorker | None = None
        self.scan_thread: QThread | None = None
        self.scan_detector_cbs: dict[Detector, QCheckBox] = {}

        # Call base class __init__ which sets up common UI and properties
        super().__init__(ct400_device, config, parent)

        self._scan_started_at: float | None = None
        self._next_scan_id: str | None = None
        self._scan_estimated_duration_seconds: float | None = None
        self._scan_eta_calibrated = False
        self._scan_stopping = False
        self._scan_elapsed_timer = QTimer(self)
        self._scan_elapsed_timer.setInterval(1000)
        self._scan_elapsed_timer.timeout.connect(self._update_scan_elapsed)
        self._scan_warning_received = False
        self._calibration_owner: object | None = None
        self._calibration_dispatch_armed = False
        self._unsaved_acquisition_checker: Callable[[], bool] | None = None

        self.setObjectName(ID_CT400_SCAN_PANEL)

        # Initialize subclass-specific UI
        self._init_subclass_ui()
        self.input_port.currentIndexChanged.connect(self._refresh_action_state)

        self._connect_settings_signals()
        self.on_instrument_connected(self.is_instrument_connected)

    def set_unsaved_acquisition_checker(self, checker: Callable[[], bool] | None) -> None:
        """Install a host-owned query indicating whether the current scan plot has unsaved data."""
        self._unsaved_acquisition_checker = checker

    def set_next_scan_id(self, scan_id: str) -> None:
        """Attach a caller-owned ID to the next normal scan without starting it."""
        if QThread.currentThread() != self.thread():
            raise RuntimeError("scan IDs must be assigned from the control panel's GUI thread")
        if self.scanning or self.is_busy() or self._next_scan_id is not None:
            raise RuntimeError("a scan ID can only be assigned once while the CT400 panel is idle")
        if not scan_id.strip():
            raise ValueError("scan_id must not be empty")
        self._next_scan_id = scan_id

    def clear_next_scan_id(self) -> None:
        """Discard a queued ID if the caller abandons a planned run."""
        if QThread.currentThread() != self.thread():
            raise RuntimeError("scan IDs must be cleared from the control panel's GUI thread")
        self._next_scan_id = None

    def reserve_calibration(self, owner: object) -> None:
        """Reserve the ordinary scan path for one supervised UI coordinator."""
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
        self._calibration_owner = None
        self._next_scan_id = None
        self.set_calibration_blocked(False)

    def run_calibration_scan(
        self,
        owner: object,
        *,
        run,
        laser_power_mw: float,
        laser_input: LaserInput,
        configured_speed_nm_s: float | None = None,
    ) -> None:
        """Dispatch an operator-authorized run through the existing ScanWorker."""
        if self._calibration_owner is not owner or self._calibration_dispatch_armed:
            raise RuntimeError("Calibration ownership missing")
        if self.scanning or self.scan_thread is not None or self.ct400_operation_state != "IDLE":
            raise RuntimeError("CT400 is busy")
        if not self.is_instrument_connected or self.connected_laser_input is not laser_input:
            raise RuntimeError("Calibration laser input is not authorized")
        if configured_speed_nm_s is not None:
            if self.connected_speed_nm_s is not None and float(self.connected_speed_nm_s) != float(
                configured_speed_nm_s
            ):
                raise RuntimeError("Calibration configured speed differs from connected CT400 speed")
            effective_speed = float(configured_speed_nm_s)
        elif self.connected_speed_nm_s is not None:
            effective_speed = float(self.connected_speed_nm_s)
        else:
            effective_speed = float(self.config.scan_defaults.speed_nm_s)
        if float(run.speed_block_nm_s) != effective_speed:
            raise RuntimeError("Calibration requested speed differs from connected CT400 speed")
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
            self._start_scan()
        finally:
            self._calibration_dispatch_armed = False
        if not self.scanning:
            self.clear_next_scan_id()
            raise RuntimeError("CT400 ScanWorker did not start")

    @override
    def _init_subclass_ui(self) -> None:
        """Creates the UI elements specific to the Scan panel."""
        self._set_power_unit_without_conversion(self.config.scan_defaults.power_unit)
        min_wl = self.config.scan_defaults.min_wavelength_nm
        max_wl = self.config.scan_defaults.max_wavelength_nm

        scan_config_group = QGroupBox("Scan-Specific Configuration")
        style_group_box_title(scan_config_group)
        scan_config_layout = QGridLayout()
        scan_config_layout.setSpacing(8)

        # Note: Laser Power and Input Port are now in the base class's UI
        c_locale = _c_locale_no_group_sep()
        scan_config_layout.addWidget(QLabel("Start λ (nm):"), 0, 0)
        self.initial_wl = QLineEdit()
        start_wl_validator = QtGui.QDoubleValidator(min_wl, max_wl, WAVELENGTH_DISPLAY_DECIMALS, self.initial_wl)
        start_wl_validator.setLocale(c_locale)
        self.initial_wl.setValidator(start_wl_validator)
        scan_config_layout.addWidget(self.initial_wl, 0, 1)

        scan_config_layout.addWidget(QLabel("End λ (nm):"), 1, 0)
        self.final_wl = QLineEdit()
        end_wl_validator = QtGui.QDoubleValidator(min_wl, max_wl, WAVELENGTH_DISPLAY_DECIMALS, self.final_wl)
        end_wl_validator.setLocale(c_locale)
        self.final_wl.setValidator(end_wl_validator)
        scan_config_layout.addWidget(self.final_wl, 1, 1)

        scan_config_layout.addWidget(QLabel("Resolution (pm):"), 2, 0)
        self.resolution = QLineEdit()
        resolution_validator = QtGui.QIntValidator(1, 1000, self.resolution)
        resolution_validator.setLocale(c_locale)
        self.resolution.setValidator(resolution_validator)
        scan_config_layout.addWidget(self.resolution, 2, 1)

        scan_config_layout.addWidget(QLabel("Speed (nm/s):"), 3, 0)
        self.motor_speed = QLineEdit()
        speed_validator = QtGui.QIntValidator(1, 100, self.motor_speed)
        speed_validator.setLocale(c_locale)
        self.motor_speed.setValidator(speed_validator)
        scan_config_layout.addWidget(self.motor_speed, 3, 1)

        scan_config_layout.setColumnStretch(1, 1)
        scan_config_group.setLayout(scan_config_layout)
        self.main_layout.addWidget(scan_config_group)

        detector_group = QGroupBox("Scan Detectors")
        style_group_box_title(detector_group)
        detector_layout = QHBoxLayout()
        for detector in (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4):
            checkbox = QCheckBox(f"Det {detector.value}")
            checkbox.setObjectName(f"scanDetector{detector.value}CheckBox")
            checkbox.setChecked(detector is Detector.DE_1)
            self.scan_detector_cbs[detector] = checkbox
            if detector is Detector.DE_1:
                checkbox.setToolTip("Detector 1 is always enabled by the CT400.")
                checkbox.setEnabled(False)
            detector_layout.addWidget(checkbox)
        detector_group.setLayout(detector_layout)
        self.main_layout.addWidget(detector_group)

        control_group = QGroupBox("Operation")
        style_group_box_title(control_group)
        control_layout = QVBoxLayout()
        self.scan_btn = QPushButton("Start Scan")
        self.scan_btn.setObjectName(ID_SCAN_BUTTON)
        self.scan_btn.setStyleSheet(SCAN_BUTTON_STYLE)
        self.scan_btn.setIcon(QtGui.QIcon(":/icons/play.svg"))
        self.scan_btn.setMinimumHeight(_MAIN_ACTION_BUTTON_MIN_HEIGHT)
        self.scan_btn.setMinimumWidth(_MAIN_ACTION_BUTTON_MIN_WIDTH)
        control_layout.addWidget(self.scan_btn)

        self.scan_status_label = QLabel(MSG_SCAN_READY)
        control_layout.addWidget(self.scan_status_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        self.progress_bar.setTextVisible(False)
        activity_layout = QVBoxLayout()
        activity_layout.addWidget(self.progress_bar)
        self.scan_elapsed_label = QLabel("Elapsed: 00:00")
        self.scan_elapsed_label.setVisible(False)
        activity_layout.addWidget(self.scan_elapsed_label)
        control_layout.addLayout(activity_layout)

        control_group.setLayout(control_layout)
        self.main_layout.addWidget(control_group)
        self.main_layout.addStretch(1)

        self.scan_btn.clicked.connect(self._toggle_scan)
        self.load_defaults_from_config()

    def load_defaults_from_config(self, config: AppConfig | None = None) -> None:
        """Populate scan controls using validator-safe C-locale formatted defaults."""
        cfg = self.config if config is None else config
        defaults = cfg.scan_defaults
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
        power_mw = laser_power_to_mw(defaults.laser_power, defaults.power_unit)
        self.set_laser_power_input(format_power_for_unit(power_mw, defaults.power_unit), defaults.power_unit)
        for i in range(self.input_port.count()):
            port_data = self.input_port.itemData(i)
            if isinstance(port_data, LaserInput) and port_data.value == defaults.input_port:
                self.input_port.setCurrentIndex(i)
                break

    def _connect_settings_signals(self):
        self.resolution.textChanged.connect(self.update_shared_settings)
        self.motor_speed.textChanged.connect(self.update_shared_settings)
        self.laser_power.textChanged.connect(self.update_shared_settings)
        self.power_unit.currentIndexChanged.connect(self.update_shared_settings)
        QTimer.singleShot(0, self.update_shared_settings)

    # --- Implementation of Abstract Methods ---
    @override
    def _get_configurable_widgets(self) -> list[QWidget]:
        return [
            self.initial_wl,
            self.final_wl,
            self.resolution,
            self.motor_speed,
            self.laser_power,
            self.power_unit,
            self.input_port,
            self.scan_detector_cbs[Detector.DE_2],
            self.scan_detector_cbs[Detector.DE_3],
            self.scan_detector_cbs[Detector.DE_4],
        ]

    def selected_scan_detectors(self) -> tuple[Detector, ...]:
        """Return this panel's mandatory DE1 and selected optical scan detectors."""
        return self._selected_scan_detectors()

    def _selected_scan_detectors(self) -> tuple[Detector, ...]:
        """Return this panel's mandatory DE1 and selected optical scan detectors."""
        return tuple(
            detector
            for detector in (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)
            if detector is Detector.DE_1 or self.scan_detector_cbs[detector].isChecked()
        )

    @override
    def _get_main_action_button(self) -> QPushButton:
        return self.scan_btn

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
    def set_connected_laser_input(
        self, laser_input: LaserInput | None, *, configured_speed_nm_s: int | None = None
    ) -> None:
        """Project confirmed Connect-time input and speed into this panel."""
        super().set_connected_laser_input(laser_input, configured_speed_nm_s=configured_speed_nm_s)
        if laser_input is not None and configured_speed_nm_s is not None:
            self.motor_speed.setText(str(configured_speed_nm_s))

    def _disabled_action_reason(self, is_connected: bool) -> str:
        if self._is_shutting_down():
            return "Disabled while the application is shutting down."
        if self._scan_stopping:
            return "Waiting for CT400_ScanWaitEnd to confirm the stop request."
        if self._calibration_blocked:
            return "Disabled while a supervised CT400 calibration campaign owns the instrument."
        if not is_connected:
            return "Connect CT400 before starting a scan."
        if self.ct400_operation_state != "IDLE" and not self._owns_operation_state(self.ct400_operation_state):
            return f"Disabled while CT400 is busy ({self.ct400_operation_state})."
        if not self._owns_operation_state(self.ct400_operation_state) and not self._selected_input_is_authorized():
            connected = self.connected_laser_input.name if self.connected_laser_input is not None else "none"
            return f"Selected laser input does not match the connected CT400 input ({connected})."
        return ""

    @override
    def on_instrument_connected(self, is_connected: bool) -> None:
        super().on_instrument_connected(is_connected)
        # Physical CT400 configures sweep speed only at Connect time via CT400_SetLaser;
        # keep motor_speed read-only while connected so UI text cannot diverge from hardware.
        lock_speed = is_connected and not self.is_simulated
        self.motor_speed.setReadOnly(lock_speed)
        if lock_speed:
            if self.connected_speed_nm_s is not None:
                self.motor_speed.setToolTip(
                    f"Physical scan speed configured at CT400 Connect time ({self.connected_speed_nm_s} nm/s "
                    "via CT400_SetLaser from [ScanDefaults] speed_nm_s or calibration override). "
                    "Read-only while connected."
                )
            else:
                self.motor_speed.setToolTip(
                    "Physical scan speed is configured at CT400 Connect time from [ScanDefaults] speed_nm_s "
                    "or a calibration override, and is read-only while connected."
                )
        elif self.is_simulated:
            self.motor_speed.setToolTip("Simulated scan speed metadata (nm/s).")
        else:
            self.motor_speed.setToolTip(
                "Physical scan speed is configured at CT400 Connect time from [ScanDefaults] speed_nm_s "
                "or a calibration override."
            )
        if self._scan_stopping:
            self.scan_btn.setEnabled(False)
        if not self.scan_btn.isEnabled():
            reason = self._disabled_action_reason(is_connected)
            if reason:
                self.scan_btn.setToolTip(reason)
        elif not self._scan_stopping:
            self.scan_btn.setToolTip("")

    # --- End of Abstract Method Implementation ---

    @Slot()
    def _toggle_scan(self):
        if not self.scanning:
            self._start_scan()
        else:
            self._stop_scan(cancelled=True)

    @override
    def set_laser_power_input(self, value_text: str, unit: str) -> None:
        super().set_laser_power_input(value_text, unit)
        self.update_shared_settings()

    def update_shared_settings(self):
        try:
            self.shared_settings.resolution = self.resolution.text()
            self.shared_settings.motor_speed = self.motor_speed.text()
            self.shared_settings.laser_power = self.laser_power.text()
            self.shared_settings.power_unit = self.power_unit.currentText()
        except Exception as e:  # noqa: BLE001  # Preserve CT400 worker recovery and cleanup behavior.
            logger.warning(f"Could not update shared settings: {e}")

    def _read_and_validate_scan_parameters(self, ct400: AbstractCT400) -> _ValidatedScanParameters | None:
        """Read and validate all scan inputs atomically from the current UI state."""
        min_wl = self.config.scan_defaults.min_wavelength_nm
        max_wl = self.config.scan_defaults.max_wavelength_nm
        if not self.initial_wl.hasAcceptableInput():
            raise ValueError(
                f"Start wavelength {self.initial_wl.text()!r} nm is outside allowed range [{min_wl:g}, {max_wl:g}] nm."
            )
        if not self.final_wl.hasAcceptableInput():
            raise ValueError(
                f"End wavelength {self.final_wl.text()!r} nm is outside allowed range [{min_wl:g}, {max_wl:g}] nm."
            )
        if not self.resolution.hasAcceptableInput():
            raise ValueError(f"Resolution {self.resolution.text()!r} pm is outside the allowed range.")
        if not self.motor_speed.hasAcceptableInput():
            raise ValueError(f"Scan speed {self.motor_speed.text()!r} nm/s is outside the allowed range.")
        speed_text = self.motor_speed.text().strip()
        try:
            parsed_speed = float(speed_text)
        except ValueError as exc:
            raise ValueError(f"Scan speed {self.motor_speed.text()!r} nm/s must be numeric.") from exc
        if not math.isfinite(parsed_speed) or parsed_speed <= 0:
            raise ValueError("Scan speed must be positive.")
        if not is_simulated_ct400(ct400) and self.connected_speed_nm_s is not None and self.connected_speed_nm_s <= 0:
            raise ValueError("Connected CT400 scan speed must be positive.")
        start_wl = parse_wavelength_nm(
            self.initial_wl.text(),
            min_wavelength_nm=min_wl,
            max_wavelength_nm=max_wl,
            field_name="Start wavelength",
        )
        end_wl = parse_wavelength_nm(
            self.final_wl.text(),
            min_wavelength_nm=min_wl,
            max_wavelength_nm=max_wl,
            field_name="End wavelength",
        )
        start_wl, end_wl = validate_scan_wavelength_range(
            start_wl,
            end_wl,
            min_wavelength_nm=min_wl,
            max_wavelength_nm=max_wl,
        )
        resolution = int(self.resolution.text().strip())
        if resolution <= 0:
            raise ValueError("Resolution must be positive.")
        motor_speed = self.motor_speed.text()
        entered_laser_power = self.laser_power.text()
        entered_laser_power_unit = self.power_unit.currentText()
        laser_power_mw = self._get_laser_power_mw()
        disable_params = resolve_safe_disable_parameters(self.config.scan_defaults)
        input_port_enum = self.input_port.currentData()
        if not isinstance(input_port_enum, LaserInput):
            logger.error(f"Invalid data type for input port: {type(input_port_enum)}. Expected LaserInput.")
            QMessageBox.critical(self, "Internal Error", "Invalid laser input port configuration.")
            self._reset_scan_ui()
            return None
        selected_detectors = self._selected_scan_detectors()
        return _ValidatedScanParameters(
            start_wl=start_wl,
            end_wl=end_wl,
            resolution=resolution,
            motor_speed=motor_speed,
            laser_power_mw=laser_power_mw,
            input_port_enum=input_port_enum,
            selected_detectors=selected_detectors,
            entered_laser_power=entered_laser_power,
            entered_laser_power_unit=entered_laser_power_unit,
            disable_params=disable_params,
        )

    def _start_scan(self):
        if self._is_shutting_down():
            logger.info("Ignoring CT400 scan start during application shutdown.")
            return
        if self._calibration_owner is not None and not self._calibration_dispatch_armed:
            logger.warning("Rejected manually requested scan during supervised calibration.")
            return
        if self.ct400_operation_state != "IDLE" or not self._lease_start_allowed():
            logger.warning("CT400 scan denied by operation state or lease owner.")
            return
        ct400 = self.ct400
        if self.is_instrument_connected and ct400 is None:
            logger.error(
                "Inconsistent CT400 scan panel state: connected flag is true, but the device reference is unavailable."
            )
        if not self.is_instrument_connected or ct400 is None or not self._selected_input_is_authorized():
            QMessageBox.warning(self, "Not Connected", "CT400 device is not connected.")
            return
        if self.scanning:
            return
        operation_claimed = False
        try:
            params = self._read_and_validate_scan_parameters(ct400)
            if params is None:
                return
            if self.connected_laser_input is not None and params.input_port_enum != self.connected_laser_input:
                logger.warning(
                    "Rejecting CT400 scan start because input port %s does not match connected input %s.",
                    params.input_port_enum,
                    self.connected_laser_input,
                )
                QMessageBox.warning(self, "Not Connected", "CT400 device is not connected.")
                return
            if (
                self._calibration_owner is None
                and self._unsaved_acquisition_checker is not None
                and self._unsaved_acquisition_checker()
            ):
                if not confirm_discard_unsaved_acquisition(
                    self,
                    title="Replace Unsaved Scan?",
                    message=(
                        "The current acquired wavelength scan has not been saved.\n\n"
                        "Start a new scan and replace it when this scan completes?"
                    ),
                    context="CT400ControlPanel._start_scan",
                    message_box_cls=QMessageBox,
                ):
                    return
                if (
                    self._is_shutting_down()
                    or self._calibration_owner is not None
                    or self.ct400_operation_state != "IDLE"
                    or not self._lease_start_allowed()
                    or not self.is_instrument_connected
                    or self.ct400 is None
                    or not self._selected_input_is_authorized()
                    or self.scanning
                ):
                    logger.info("Aborting CT400 scan start after unsaved-scan confirmation because state changed.")
                    return
                ct400 = self.ct400
                # Re-read and re-validate ALL scan parameters strictly after the
                # modal returns so edits or connection changes during the nested
                # event loop cannot desynchronize hardware commands and metadata.
                params = self._read_and_validate_scan_parameters(ct400)
                if params is None:
                    return
                if self.connected_laser_input is not None and params.input_port_enum != self.connected_laser_input:
                    logger.info(
                        "Aborting CT400 scan start after unsaved-scan confirmation because input port %s "
                        "does not match connected input %s.",
                        params.input_port_enum,
                        self.connected_laser_input,
                    )
                    return

            acquisition_settings = ScanAcquisitionSettings(
                requested_start_wavelength_nm=params.start_wl,
                requested_end_wavelength_nm=params.end_wl,
                requested_resolution_pm=params.resolution,
                requested_speed_nm_s=params.motor_speed,
                entered_laser_power=params.entered_laser_power,
                entered_laser_power_unit=params.entered_laser_power_unit,
                laser_power_mw=params.laser_power_mw,
                laser_input=params.input_port_enum,
                detectors=params.selected_detectors,
            )
            scan_id = self._next_scan_id
            self._next_scan_id = None

            # The scan panel speed is requested metadata. The physical laser speed is
            # configured by ConnectionWorker from scan_defaults when Connect is used.
            # Simulated CT400 devices do not model that sweep timing, so avoid implying otherwise.
            effective_speed = None if is_simulated_ct400(ct400) else self.connected_speed_nm_s
            estimate = estimate_scan_duration(
                params.start_wl, params.end_wl, effective_speed, params.resolution, len(params.selected_detectors)
            )
            self._scan_estimated_duration_seconds = estimate.seconds if estimate is not None else None
            self._scan_eta_calibrated = estimate.calibrated if estimate is not None else False

            self.scanning = True
            self.operation_started.emit()
            operation_claimed = True
            self._scan_warning_received = False
            self.scan_status_label.setText(MSG_SCAN_SCANNING)
            self._start_scan_activity_ui()
            self.scan_btn.setText("Stop Scan")
            self.scan_btn.setIcon(QtGui.QIcon(":/icons/stop.svg"))
            self.scan_btn.setProperty(PROP_SCANNING, True)
            self.scan_btn.style().unpolish(self.scan_btn)
            self.scan_btn.style().polish(self.scan_btn)
            self.on_instrument_connected(True)
            # --- REFACTORED THREADING LOGIC ---
            self.scan_thread = QThread(self)
            self.scan_worker = ScanWorker(
                ct400,
                params.start_wl,
                params.end_wl,
                params.resolution,
                params.laser_power_mw,
                params.input_port_enum,
                acquisition_settings=acquisition_settings,
                configured_speed_nm_s=effective_speed,
                scan_id=scan_id,
                disable_wl=params.disable_params.wavelength_nm,
                disable_power=params.disable_params.power_mw,
            )
            self.scan_worker.moveToThread(self.scan_thread)
            retire_worker_on_thread_finish(self.scan_thread, self.scan_worker, delete=False)

            # Connect signals
            self.scan_thread.started.connect(self.scan_worker.do_scan)
            self.scan_worker.measurement_ready.connect(self._handle_scan_completed)
            self.scan_worker.error_signal.connect(self._handle_scan_error)
            self.scan_worker.warning_signal.connect(self._handle_scan_warning)
            self.scan_worker.stop_failed_signal.connect(self._handle_stop_failed)

            # When worker finishes, it tells the thread to quit immediately
            # from the worker thread without waiting on the GUI event loop.
            self.scan_worker.finished.connect(self.scan_thread.quit, Qt.ConnectionType.DirectConnection)
            # When thread finishes, clean up both thread and worker
            self.scan_thread.finished.connect(self._scan_thread_finished)

            self.scan_thread.start()
            # --- END REFACTORED THREADING LOGIC ---
            logger.info("Scan worker thread started.")
        except ValueError as ve:
            QMessageBox.critical(self, "Invalid Input", f"Invalid scan parameter: {ve}")
            logger.warning(f"Scan start validation failed: {ve}")
            if operation_claimed:
                self.scan_status_label.setText(MSG_SCAN_FAILED)
                self._reset_scan_ui()
                self.operation_finished.emit()
        except Exception as e:
            QMessageBox.critical(self, "Scan Start Error", f"Could not start scan: {e}")
            logger.exception("Error starting scan")
            if operation_claimed:
                self.scan_status_label.setText(MSG_SCAN_FAILED)
            self._reset_scan_ui()
            if operation_claimed:
                self.operation_finished.emit()

    def request_cancel_scan(self) -> None:
        """Request cooperative cancellation of any active CT400 scan."""
        self._stop_scan(cancelled=True)

    def _stop_scan(self, cancelled=False):
        logger.info(f"Stopping scan (Cancelled: {cancelled}).")
        # Check both the worker and thread exist
        if self.scan_worker and self.scan_thread and self.scan_thread.isRunning():
            if cancelled:
                self._scan_stopping = True
                self._update_scan_elapsed()
                self.scan_btn.setText("Stopping Scan…")
                self.scan_btn.setEnabled(False)
                self.scan_btn.setToolTip("Waiting for CT400_ScanWaitEnd to confirm the stop request.")
                self.scan_status_label.setText(MSG_SCAN_STOPPING)
            self.scan_worker.stop()

    @Slot(InstrumentError)  # <-- NEW SIGNATURE
    def _handle_scan_error(self, error: InstrumentError):
        logger.error(f"ScanPanel received result from {error.source}: {error.message} (Code: {error.code_name})")

        if error.kind == CT400ScanResultKind.USER_CANCELLED:
            logger.info("Scan was cancelled, no message box shown.")
            return

        if self is not None and self._is_shutting_down():
            logger.error("Suppressing CT400 scan error modal during shutdown: %s", error.message)
            self.scan_warning.emit(f"CT400 scan error during shutdown: {error.message}")
            return

        if error.kind is None:
            QMessageBox.critical(self, "CT400 Operation Error", f"CT400 operation failed:\n\n{error.message}")
            return

        title = "CT400 Scan Error" if error.kind == CT400ScanResultKind.FATAL_ERROR else "Unexpected CT400 Result"
        QMessageBox.critical(self, title, f"CT400_ScanWaitEnd returned {error.code_name}:\n\n{error.message}")

    @Slot(int, str)
    def _handle_scan_warning(self, code: int, message: str):
        self._scan_warning_received = True
        warning = f"CT400 scan warning {code}: {message or 'completed with a documented warning.'}"
        logger.warning(warning)
        self.scan_warning.emit(warning)

    @Slot(str)
    def _handle_stop_failed(self, message: str):
        logger.error("CT400 stop request failed: %s", message)
        if self is not None and self._is_shutting_down():
            logger.error("Suppressing CT400 Stop Failed modal during shutdown: %s", message)
            self.scan_warning.emit(f"CT400 Stop Failed during shutdown: {message}")
            return
        QMessageBox.critical(self, "CT400 Stop Failed", message)

    def _start_scan_activity_ui(self) -> None:
        self._scan_started_at = time.perf_counter()
        self._scan_stopping = False
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setVisible(True)
        self.scan_elapsed_label.setText("Elapsed: 00:00")
        self.scan_elapsed_label.setVisible(True)
        if self._scan_eta_calibrated:
            self.scan_elapsed_label.setToolTip(
                "Lab-calibrated approximate total scan duration (including worker setup and cleanup). "
                "Valid only for the tested single-detector CT400 conditions; speed is a Connect-time command, "
                "not device readback. The 5 nm/s correction is provisional."
            )
        else:
            self.scan_elapsed_label.setToolTip(
                "Nominal wavelength sweep time only; no validated empirical calibration for these settings. "
                "Setup and cleanup are excluded. Speed is the configured Connect-time command, not device readback."
            )
        self._update_scan_elapsed()
        self._scan_elapsed_timer.start()

    @Slot()
    def _update_scan_elapsed(self) -> None:
        if self._scan_started_at is None:
            return
        elapsed = max(0.0, time.perf_counter() - self._scan_started_at)
        elapsed_seconds = int(elapsed)
        elapsed_minutes, elapsed_remainder = divmod(elapsed_seconds, 60)
        elapsed_text = f"{elapsed_minutes:02d}:{elapsed_remainder:02d}"
        if self._scan_stopping:
            state = "Stopping…"
        elif self._scan_estimated_duration_seconds is None:
            state = "Estimated remaining: unavailable"
        elif elapsed >= self._scan_estimated_duration_seconds:
            state = "Estimated duration exceeded"
        else:
            remaining = self._scan_estimated_duration_seconds - elapsed
            remaining_prefix = "Calibrated ETA remaining" if self._scan_eta_calibrated else "Estimated remaining"
            state = f"{remaining_prefix}: {format_duration(remaining)}"
        self.scan_elapsed_label.setText(f"Elapsed: {elapsed_text}    {state}")

    def _stop_scan_activity_ui(self) -> None:
        self._scan_elapsed_timer.stop()
        self._scan_started_at = None
        self._scan_estimated_duration_seconds = None
        self._scan_eta_calibrated = False
        self._scan_stopping = False
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        self.scan_elapsed_label.setText("Elapsed: 00:00")
        self.scan_elapsed_label.setToolTip("")
        self.scan_elapsed_label.setVisible(False)

    @Slot(object)
    def _handle_scan_completed(self, measurement: ScanMeasurement):
        logger.info("ScanPanel: Scan completed signal received.")
        self.scan_data_ready.emit(measurement)

    # This slot is connected to the thread's finished signal
    @Slot()
    def _scan_thread_finished(self):
        logger.info("ScanPanel: Scan thread finished.")
        safety_issue = self.scan_worker.safety_issue() if self.scan_worker else None
        timing_summary: dict[str, object] | None = None
        if self.scan_worker and self.scan_worker.final_timing_summary is not None:
            timing_summary = self.scan_worker.final_timing_summary.copy()
        if timing_summary is not None:
            started_at = self._scan_started_at
            gui_duration = round(max(0.0, time.perf_counter() - started_at), 6) if started_at is not None else None
            timing_summary["gui_start_to_completion_seconds"] = gui_duration
            worker_duration = timing_summary.get("worker_duration_seconds")
            if (
                gui_duration is not None
                and isinstance(worker_duration, (int, float))
                and not isinstance(worker_duration, bool)
                and math.isfinite(worker_duration)
                and gui_duration < float(worker_duration)
            ):
                logger.warning(
                    "ScanPanel: gui_start_to_completion_seconds (%.6f) < worker_duration_seconds (%.6f).",
                    gui_duration,
                    float(worker_duration),
                )
        if self.scan_worker and self.scan_worker.finished_emitted_at is not None:
            gui_completion_latency = round(max(0.0, time.perf_counter() - self.scan_worker.finished_emitted_at), 6)
            if timing_summary is not None:
                timing_summary["gui_completion_dispatch_latency_seconds"] = gui_completion_latency
            logger.info(
                "Scan UI completion timing: %s",
                json.dumps({"gui_completion_dispatch_latency_seconds": gui_completion_latency}, separators=(",", ":")),
            )
        if timing_summary is not None:
            self.scan_timing_ready.emit(timing_summary)
        final_kind = self.scan_worker.final_kind if self.scan_worker else None
        if final_kind == CT400ScanResultKind.USER_CANCELLED:
            self.scan_status_label.setText(MSG_SCAN_CANCELLED)
        elif final_kind == CT400ScanResultKind.FATAL_ERROR or final_kind == CT400ScanResultKind.UNEXPECTED:
            self.scan_status_label.setText(MSG_SCAN_FAILED)
        elif self._scan_warning_received or final_kind == CT400ScanResultKind.WARNING:
            self.scan_status_label.setText(MSG_SCAN_COMPLETED_WITH_WARNING)
        elif final_kind == CT400ScanResultKind.SUCCESS:
            self.scan_status_label.setText(MSG_SCAN_COMPLETED)
        else:
            self.scan_status_label.setText(MSG_SCAN_FAILED)

        # Now that the thread is finished, we can safely delete the worker and thread objects.
        if self.scan_worker:
            self.scan_worker.deleteLater()
            self.scan_worker = None
        if self.scan_thread:
            self.scan_thread.deleteLater()
            self.scan_thread = None

        self._reset_scan_ui()
        if safety_issue is not None:
            logger.error("ScanPanel: Physical CT400 authorization requires recovery: %s", safety_issue.reason)
            self.scan_safety_uncertain.emit(safety_issue)
        self.operation_finished.emit()

    def _reset_scan_ui(self):
        self._stop_scan_activity_ui()
        self.scanning = False
        self.scan_btn.setText("Start Scan")
        self.scan_btn.setToolTip("")
        self.scan_btn.setIcon(QtGui.QIcon(":/icons/play.svg"))
        self.scan_btn.setProperty(PROP_SCANNING, False)
        self.scan_btn.style().unpolish(self.scan_btn)
        self.scan_btn.style().polish(self.scan_btn)
        # Let the base class handle widget enabling/disabling
        self.on_instrument_connected(self.is_instrument_connected)
        logger.info(f"Scan panel UI reset. Status: {self.scan_status_label.text()}")


###############################################################################
# HistogramControlPanel
###############################################################################
class HistogramControlPanel(BaseControlPanel):
    shutdown_complete = QtCore.Signal()
    power_data_ready = QtCore.Signal(dict)
    monitor_safety_uncertain = QtCore.Signal(object)
    operation_started = QtCore.Signal()
    operation_finished = QtCore.Signal()
    recording_started = QtCore.Signal(object)
    recording_sample_captured = QtCore.Signal(object)
    recording_completed = QtCore.Signal(object)
    recording_discarded = QtCore.Signal()
    recording_finalization_failed = QtCore.Signal(str)

    def __init__(
        self,
        ct400_device: AbstractCT400 | None,
        config: AppConfig,
        parent: QWidget | None = None,
    ):
        # State specific to this panel
        self.monitoring = False
        self._monitor_stop_pending = False
        self._monitor_starting = False
        self._active_monitor_device: AbstractCT400 | None = None
        self._active_monitor_laser_input: LaserInput | None = None
        self._monitor_laser_active = False
        self._last_disable_safety_issue: CT400SafetyIssue | None = None
        self._safety_quarantined = False
        self._worker_shutdown_requested = False
        self._worker_shutdown_complete = False
        self._close_pending = False
        self._recording_active = False
        self._recording_started_monotonic: float | None = None
        self._recording_started_at_utc: datetime | None = None
        self._recording_settings: PowerMonitorAcquisitionSettings | None = None
        self._recording_elapsed: list[float] = []
        self._recording_pout: list[float] = []
        self._recording_detector_values: list[list[float]] = []
        self.last_recording: PowerMonitorRecording | None = None
        self._unsaved_recording_checker: Callable[[], bool] | None = None
        self.power_fetch_thread = QThread(self)
        self.power_fetch_worker = PowerFetchWorker(ct400_device)
        self.timer = QTimer(self)

        # Call base class __init__ which sets up common UI and properties
        super().__init__(ct400_device, config, parent)

        self.setObjectName(ID_CT400_MONITOR_PANEL)

        # Initialize subclass-specific UI
        self._init_subclass_ui()
        self.input_port.currentIndexChanged.connect(self._refresh_action_state)

        # Setup worker and timer
        self._setup_worker_and_timer()

        self.on_instrument_connected(self.is_instrument_connected)
        self.power_fetch_thread.start()

    @override
    def _init_subclass_ui(self) -> None:
        """Creates the UI elements specific to the Monitor panel."""
        self._set_power_unit_without_conversion(self.config.histogram_defaults.power_unit)
        min_wl = self.config.scan_defaults.min_wavelength_nm
        max_wl = self.config.scan_defaults.max_wavelength_nm

        # This group box replaces the need for the "Measurement Configuration" group
        # as the common settings are already handled by the base class.
        config_group = QGroupBox("Monitor-Specific Configuration")
        style_group_box_title(config_group)
        config_layout = QGridLayout()
        config_layout.setSpacing(8)

        config_layout.addWidget(QLabel("Wavelength (nm):"), 0, 0)
        self.wavelength_input = QLineEdit()
        wavelength_validator = QtGui.QDoubleValidator(
            min_wl, max_wl, WAVELENGTH_DISPLAY_DECIMALS, self.wavelength_input
        )
        wavelength_validator.setLocale(_c_locale_no_group_sep())
        self.wavelength_input.setValidator(wavelength_validator)
        config_layout.addWidget(self.wavelength_input, 0, 1)

        config_layout.setColumnStretch(1, 1)
        config_group.setLayout(config_layout)
        self.main_layout.addWidget(config_group)

        detector_group = QGroupBox("Active Detectors")
        detector_group.setObjectName("powerMonitorActiveDetectorsGroup")
        style_group_box_title(detector_group)
        detector_checkbox_layout = QHBoxLayout()
        self.detector_cbs: list[QCheckBox] = []
        for i in range(4):
            cb = QCheckBox(f"Det {i + 1}")
            cb.setChecked(True)
            self.detector_cbs.append(cb)
            detector_checkbox_layout.addWidget(cb)
        detector_group.setLayout(detector_checkbox_layout)

        operation_group = QGroupBox("Operation")
        operation_group.setObjectName("powerMonitorOperationGroup")
        style_group_box_title(operation_group)
        operation_layout = QVBoxLayout()
        self.monitor_btn = QPushButton("Start Monitoring")
        self.monitor_btn.setObjectName(ID_MONITOR_BUTTON)
        self.monitor_btn.setStyleSheet(MONITOR_BUTTON_STYLE)
        self.monitor_btn.setIcon(QtGui.QIcon(":/icons/play.svg"))
        self.monitor_btn.setMinimumHeight(_MAIN_ACTION_BUTTON_MIN_HEIGHT)
        self.monitor_btn.setMinimumWidth(_MAIN_ACTION_BUTTON_MIN_WIDTH)
        operation_layout.addWidget(self.monitor_btn)
        self.record_btn = QPushButton("Record")
        self.record_btn.setObjectName("powerMonitorRecordButton")
        self.record_btn.setEnabled(False)
        self.record_btn.setMinimumHeight(_MAIN_ACTION_BUTTON_MIN_HEIGHT)
        self._record_icon = QtGui.QIcon(":/icons/record.svg")
        self._stop_recording_icon = QtGui.QIcon(":/icons/stop.svg")
        self.record_btn.setIcon(self._record_icon)
        operation_layout.addWidget(self.record_btn)
        self.recording_elapsed_label = QLabel("Recording: 00:00")
        self.recording_elapsed_label.setObjectName("powerMonitorRecordingElapsedLabel")
        self.recording_elapsed_label.hide()
        operation_layout.addWidget(self.recording_elapsed_label)
        self.recording_error_label = QLabel("")
        self.recording_error_label.setObjectName("powerMonitorRecordingErrorLabel")
        self.recording_error_label.setWordWrap(True)
        self.recording_error_label.setStyleSheet(
            "QLabel { background-color: #fdecea; color: #8b1e1e; border: 1px solid #f5c2c7; "
            "border-radius: 4px; padding: 6px 8px; }"
        )
        self.recording_error_label.hide()
        operation_layout.addWidget(self.recording_error_label)
        operation_group.setLayout(operation_layout)

        self.main_layout.addWidget(detector_group)
        self.main_layout.addWidget(operation_group)
        self.main_layout.addStretch(1)

        self.monitor_btn.clicked.connect(self._toggle_monitoring)
        self.record_btn.clicked.connect(self._toggle_recording)
        for cb in self.detector_cbs:
            cb.stateChanged.connect(self._detector_selection_changed)
        self.load_defaults_from_config()

    def load_defaults_from_config(self, config: AppConfig | None = None) -> None:
        """Populate monitor controls using validator-safe C-locale formatted defaults."""
        cfg = self.config if config is None else config
        scan_defaults = cfg.scan_defaults
        hist_defaults = cfg.histogram_defaults
        self.wavelength_input.setText(
            format_wavelength_nm(
                hist_defaults.wavelength_nm,
                min_wavelength_nm=scan_defaults.min_wavelength_nm,
                max_wavelength_nm=scan_defaults.max_wavelength_nm,
            )
        )
        power_mw = laser_power_to_mw(hist_defaults.laser_power, hist_defaults.power_unit)
        self.set_laser_power_input(
            format_power_for_unit(power_mw, hist_defaults.power_unit),
            hist_defaults.power_unit,
        )
        for i in range(self.input_port.count()):
            port_data = self.input_port.itemData(i)
            if isinstance(port_data, LaserInput) and port_data.value == hist_defaults.input_port:
                self.input_port.setCurrentIndex(i)
                break
        for i, checkbox in enumerate(self.detector_cbs):
            is_enabled = getattr(hist_defaults, f"detector_{i + 1}_enabled", False)
            with QSignalBlocker(checkbox):
                checkbox.setChecked(is_enabled)

    def _setup_worker_and_timer(self):
        """Configures the worker, thread, and timer for power fetching."""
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

    # --- Overridden and Implemented Abstract Methods ---
    @override
    def set_instrument(self, ct400_device: AbstractCT400 | None, *, simulated: bool | None = None) -> None:
        """Overrides base method to also update the worker's device instance."""
        if ct400_device is not self.ct400:
            self._safety_quarantined = False
            self._last_disable_safety_issue = None
        super().set_instrument(ct400_device, simulated=simulated)
        if hasattr(self, "power_fetch_worker"):
            self.power_fetch_worker.set_instrument(self.ct400)

    @override
    def _is_shutting_down(self) -> bool:
        return self._worker_shutdown_requested or super()._is_shutting_down()

    def safety_issue(self) -> CT400SafetyIssue | None:
        """Return the active unconfirmed laser-disable safety issue, if any."""
        return self._last_disable_safety_issue

    def clear_safety_quarantine(self) -> None:
        """Clear panel-local safe-state quarantine after explicit operator recovery."""
        self._safety_quarantined = False
        self._last_disable_safety_issue = None
        self.on_instrument_connected(self.is_instrument_connected)

    @override
    def _get_configurable_widgets(self) -> list[QWidget]:
        # Note: self.detector_cbs are handled separately in on_instrument_connected
        return [
            self.wavelength_input,
            self.laser_power,
            self.power_unit,
            self.input_port,
        ]

    @override
    def _get_main_action_button(self) -> QPushButton:
        return self.monitor_btn

    @override
    def is_busy(self) -> bool:
        return self.monitoring or self._monitor_stop_pending

    @override
    def _force_stop(self) -> None:
        self._stop_monitoring(instrument_error_or_disconnect=True)

    @override
    def _owns_operation_state(self, state: str) -> bool:
        return state == "MONITORING" and self.monitoring and not self._monitor_stop_pending

    # --- End of Abstract Method Implementation ---

    def _disabled_action_reason(self, is_connected: bool) -> str:
        if self._is_shutting_down():
            return "Disabled while the application is shutting down."
        if self._safety_quarantined:
            return "Disabled while CT400 safe-state recovery is required."
        if self._monitor_stop_pending:
            return "Waiting for Power Monitor shutdown to complete."
        if self._calibration_blocked:
            return "Disabled while a supervised CT400 calibration campaign owns the instrument."
        if not is_connected:
            return "Connect CT400 before starting Power Monitor."
        if self.ct400_operation_state != "IDLE" and not self._owns_operation_state(self.ct400_operation_state):
            return f"Disabled while CT400 is busy ({self.ct400_operation_state})."
        if not self._owns_operation_state(self.ct400_operation_state) and not self._selected_input_is_authorized():
            connected = self.connected_laser_input.name if self.connected_laser_input is not None else "none"
            return f"Selected laser input does not match the connected CT400 input ({connected})."
        return ""

    # Override on_instrument_connected to apply quarantine/stop-pending lockouts
    # and guard detector checkboxes against concurrent monitor/worker activity.
    @override
    def on_instrument_connected(self, is_connected: bool) -> None:
        # Call the base implementation first to handle common widgets and logic
        super().on_instrument_connected(is_connected)

        if self._safety_quarantined or self._monitor_stop_pending:
            self.monitor_btn.setEnabled(False)

        if not self.monitor_btn.isEnabled():
            reason = self._disabled_action_reason(is_connected)
            if reason:
                self.monitor_btn.setToolTip(reason)
        else:
            self.monitor_btn.setToolTip("")

        # Now, handle the specific logic for detector checkboxes
        detectors_enabled = (
            is_connected
            and not self._is_shutting_down()
            and not self.is_busy()
            and self.ct400_operation_state == "IDLE"
            and not self._calibration_blocked
            and not self._worker_shutdown_requested
            and not self._safety_quarantined
        )
        for cb in self.detector_cbs:
            cb.setEnabled(detectors_enabled)

    @Slot()
    def _toggle_monitoring(self):
        if not self.monitoring:
            self._start_monitoring()
        else:
            self._stop_monitoring()

    def _apply_monitoring_settings(self) -> bool:
        if self.ct400_operation_state != "IDLE" and not self._monitor_starting:
            return False
        ct400 = self.ct400
        if self.is_instrument_connected and ct400 is None:
            logger.error("Monitor Panel: Inconsistent connected state; CT400 device reference is unavailable.")
        if not self.is_instrument_connected or ct400 is None or not self._selected_input_is_authorized():
            logger.error("Monitor Panel: Cannot apply settings, instrument not connected.")
            return False
        try:
            min_wl = self.config.scan_defaults.min_wavelength_nm
            max_wl = self.config.scan_defaults.max_wavelength_nm
            if not self.wavelength_input.hasAcceptableInput():
                raise ValueError(
                    f"Wavelength {self.wavelength_input.text()!r} nm is outside allowed range "
                    f"[{min_wl:g}, {max_wl:g}] nm."
                )
            wavelength = parse_wavelength_nm(
                self.wavelength_input.text(),
                min_wavelength_nm=min_wl,
                max_wavelength_nm=max_wl,
                field_name="Wavelength",
            )
            power_mw = self._get_laser_power_mw()
            input_port_enum = self.input_port.currentData()
            if not isinstance(input_port_enum, LaserInput):
                logger.error(f"Invalid data type for input port: {type(input_port_enum)}. Expected LaserInput.")
                QMessageBox.critical(self, "Internal Error", "Invalid laser input port configuration.")
                return False

            det_enables = [Enable.ENABLE if cb.isChecked() else Enable.DISABLE for cb in self.detector_cbs]
            if len(det_enables) == 4:
                ct400.set_detector_array(det_enables[1], det_enables[2], det_enables[3], Enable.DISABLE)
            else:
                logger.error(f"Monitor Panel: Incorrect number of detector checkboxes ({len(det_enables)}).")
                return False

            ct400.cmd_laser(input_port_enum, Enable.ENABLE, wavelength, power_mw)
            self._active_monitor_device = ct400
            self._active_monitor_laser_input = input_port_enum
            self._monitor_laser_active = True
            self._last_disable_safety_issue = None
            logger.info(
                f"Monitor Panel: Laser commanded for monitoring. Port {input_port_enum.value}, WL {wavelength}nm, P {power_mw:.3f}mW"
            )
            return True
        except ValueError as ve:
            QMessageBox.critical(self, "Invalid Input", f"Invalid monitoring parameter: {ve}")
            logger.warning(f"Monitor Panel: Settings validation failed: {ve}")
            return False
        except CT400Error as ce:
            QMessageBox.critical(self, "Instrument Error", f"Failed to apply settings: {ce}")
            logger.error(f"Monitor Panel: CT400 Error applying settings: {ce}")
            return False
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Unexpected error applying settings: {e}")
            logger.exception("Monitor Panel: Error applying settings")
            return False

    def _start_monitoring(self):
        if (
            self._is_shutting_down()
            or self._worker_shutdown_requested
            or self._monitor_stop_pending
            or self._calibration_blocked
            or self._safety_quarantined
            or self.ct400_operation_state != "IDLE"
            or not self._lease_start_allowed()
        ):
            return
        ct400 = self.ct400
        if self.is_instrument_connected and ct400 is None:
            logger.error("Monitor Panel: Inconsistent connected state; CT400 device reference is unavailable.")
        if not self.is_instrument_connected or ct400 is None or not self._selected_input_is_authorized():
            QMessageBox.warning(self, "Not Connected", "CT400 device is not connected.")
            return
        if self.monitoring:
            return
        self._monitor_starting = True
        self.operation_started.emit()
        if not self._apply_monitoring_settings():
            self._monitor_starting = False
            self.operation_finished.emit()
            return
        self._monitor_starting = False

        logger.info("Monitor Panel: Starting power monitoring.")
        self.monitoring = True
        with QMutexLocker(self.power_fetch_worker._is_running_lock):
            self.power_fetch_worker._is_actually_running = True

        self.monitor_btn.setText("Stop Monitoring")
        self.monitor_btn.setIcon(QtGui.QIcon(":/icons/stop-circle.svg"))
        self.monitor_btn.setProperty(PROP_MONITORING, True)
        self.monitor_btn.style().unpolish(self.monitor_btn)
        self.monitor_btn.style().polish(self.monitor_btn)
        self.on_instrument_connected(True)
        self.timer.start()
        self._update_recording_button()
        logger.debug(f"Monitor Panel: Timer started (Interval: {self.timer.interval()}ms) to trigger worker.")

    def _stop_monitoring(self, instrument_error_or_disconnect=False):
        if (not self.monitoring and not instrument_error_or_disconnect) or self._monitor_stop_pending:
            return

        if self._recording_active:
            reason = (
                PowerMonitorRecordingStopReason.MONITORING_ERROR
                if instrument_error_or_disconnect
                else PowerMonitorRecordingStopReason.MONITORING_STOPPED
            )
            self._finalize_recording_safely(reason)

        logger.info(
            f"Monitor Panel: Stopping power monitoring. Forced by error/disconnect: {instrument_error_or_disconnect}"
        )
        was_actively_monitoring = self.monitoring
        self.monitoring = False
        self._monitor_stop_pending = was_actively_monitoring
        if self.timer.isActive():
            logger.debug("Monitor Panel: Stopping QTimer.")
            self.timer.stop()
        if hasattr(self, "power_fetch_worker"):
            self.power_fetch_worker.request_stop()
            QMetaObject.invokeMethod(
                self.power_fetch_worker,
                "acknowledge_stop",
                Qt.ConnectionType.QueuedConnection,
            )
        if not was_actively_monitoring:
            self._finish_monitor_stop()
        else:
            self.monitor_btn.setText("Stopping Monitoring…")
            self.monitor_btn.setEnabled(False)
        self._update_recording_button()

    @Slot()
    def _finish_monitor_stop(self):
        if self._monitor_stop_pending:
            self._monitor_stop_pending = False
            self._perform_laser_disable()
            safety_issue = self._last_disable_safety_issue
            self._monitor_laser_active = False
            self._active_monitor_device = None
            self._active_monitor_laser_input = None
            self.monitor_btn.setText("Start Monitoring")
            self.monitor_btn.setIcon(QtGui.QIcon(":/icons/play.svg"))
            self.monitor_btn.setProperty(PROP_MONITORING, False)
            self.monitor_btn.style().unpolish(self.monitor_btn)
            self.monitor_btn.style().polish(self.monitor_btn)
            self.on_instrument_connected(self.is_instrument_connected)
            if safety_issue is not None:
                logger.error("Monitor Panel: Physical CT400 authorization requires recovery: %s", safety_issue.reason)
                self.monitor_safety_uncertain.emit(safety_issue)
            self.operation_finished.emit()
            logger.debug("Monitor Panel: selected-input cleanup complete; ownership released.")
        if self._worker_shutdown_requested:
            self.power_fetch_thread.quit()

    def _record_disable_safety_issue(
        self,
        ct400: AbstractCT400,
        laser_input: LaserInput | None,
        error: Exception,
    ) -> None:
        if not is_non_simulated_ct400(ct400):
            return
        self._safety_quarantined = True
        self._last_disable_safety_issue = CT400SafetyIssue(
            device=ct400,
            laser_input=laser_input,
            reason=f"Power Monitor could not confirm completion of its final laser-disable command: {error}",
            failed_stages=("monitor_laser_disable",),
            cleanup_failed=True,
            source="monitor",
        )

    def _perform_laser_disable(self) -> bool:
        self._last_disable_safety_issue = None
        ct400 = self._active_monitor_device if self._active_monitor_device is not None else self.ct400
        if (self.is_instrument_connected or self._monitor_laser_active) and ct400 is not None:
            input_port_enum: LaserInput | None = self._active_monitor_laser_input
            try:
                logger.info("Monitor Panel: Disabling laser via _perform_laser_disable.")
                if input_port_enum is None:
                    input_port_data = self.input_port.currentData()
                    if not isinstance(input_port_data, LaserInput):
                        logger.warning(
                            f"Monitor Panel: input_port.currentData() was not LaserInput type ({type(input_port_data)}). Falling back to currentText."
                        )
                        input_port_str = self.input_port.currentText()
                        input_port_enum = LaserInput(int(input_port_str))
                    else:
                        input_port_enum = input_port_data

                disable_params = resolve_safe_disable_parameters(self.config.scan_defaults)
                ct400.cmd_laser(
                    input_port_enum,
                    Enable.DISABLE,
                    disable_params.wavelength_nm,
                    disable_params.power_mw,
                )
                logger.info(f"Monitor Panel: Laser disable command sent for port {input_port_enum.name}.")
                return True
            except (CT400Error, ValueError) as e:
                logger.error(
                    "Monitor Panel: Laser disable could not be confirmed for input %s: %s",
                    getattr(input_port_enum, "name", "unknown"),
                    e,
                )
                self._record_disable_safety_issue(ct400, input_port_enum, e)
                if self._is_shutting_down():
                    logger.error(
                        "Suppressing Laser Disable Not Confirmed modal during shutdown for input %s.",
                        getattr(input_port_enum, "name", "unknown"),
                    )
                else:
                    QMessageBox.warning(
                        self,
                        "Laser Disable Not Confirmed",
                        f"Laser disable could not be confirmed for input "
                        f"{getattr(input_port_enum, 'name', 'unknown')}:\n\n{e}",
                    )
            except Exception as e_unexp:
                logger.exception(
                    "Monitor Panel: Laser disable could not be confirmed for input %s",
                    getattr(input_port_enum, "name", "unknown"),
                )
                self._record_disable_safety_issue(ct400, input_port_enum, e_unexp)
                if self._is_shutting_down():
                    logger.error(
                        "Suppressing Laser Disable Not Confirmed modal during shutdown for input %s.",
                        getattr(input_port_enum, "name", "unknown"),
                    )
                else:
                    QMessageBox.warning(
                        self,
                        "Laser Disable Not Confirmed",
                        f"Laser disable could not be confirmed for input "
                        f"{getattr(input_port_enum, 'name', 'unknown')}:\n\n{e_unexp}",
                    )
                return False
        else:
            logger.warning(
                "Monitor Panel: Cannot disable laser, CT400 not connected/available or instrument flag is false."
            )
        return False

    @Slot()
    def _request_power_fetch_from_worker(self):
        if not self.monitoring:
            return
        if hasattr(self, "power_fetch_worker") and self.power_fetch_worker is not None:
            if not self.power_fetch_worker.is_worker_running():
                return
            QMetaObject.invokeMethod(
                self.power_fetch_worker,
                "fetch_power",
                Qt.ConnectionType.QueuedConnection,
            )

    @Slot(object)
    def _handle_worker_data_ready(self, power_data_tuple: PowerData):
        if not self.monitoring:
            logger.debug("Monitor Panel: Received worker data but no longer monitoring. Discarding.")
            return

        logger.debug(
            f"Monitor Panel (Main Thread): Received power data from worker: Pout={power_data_tuple.pout}, Detectors={power_data_tuple.detectors}"
        )
        if self._recording_active:
            try:
                sample = self._capture_recording_sample(power_data_tuple)
            except Exception:  # BLE001: recording is optional and must not interrupt live monitor delivery.
                logger.exception("Monitor Panel: Recording sample rejected; live monitoring will continue.")
            else:
                if sample is not None:
                    try:
                        self.recording_sample_captured.emit(sample)
                    except Exception:  # BLE001: sample visualization must not alter recording or live monitoring.
                        logger.exception("Monitor Panel: Recording sample observer failed.")
        try:
            detector_string_map = {
                Detector.DE_1: "Det 1",
                Detector.DE_2: "Det 2",
                Detector.DE_3: "Det 3",
                Detector.DE_4: "Det 4",
            }
            mapped_detector_values: dict[str, object] = {}
            detectors_payload = power_data_tuple.detectors or {}
            for i, (enum_key, str_key) in enumerate(detector_string_map.items()):
                is_checked = i < len(self.detector_cbs) and self.detector_cbs[i].isChecked()
                if not is_checked:
                    mapped_detector_values[str_key] = float("nan")
                elif enum_key in detectors_payload:
                    mapped_detector_values[str_key] = detectors_payload[enum_key]
                else:
                    mapped_detector_values[str_key] = float("nan")
                    logger.debug("Monitor Panel: No data from CT400 for %s, setting to NaN.", str_key)

            emit_data = {
                "pout": power_data_tuple.pout,
                "detectors": mapped_detector_values,
            }
            logger.debug(f"Monitor Panel (Main Thread): Emitting processed power data for UI: {emit_data}")
            self.power_data_ready.emit(emit_data)
        except Exception:
            logger.exception("Monitor Panel (Main Thread): Error processing worker data")

    def set_unsaved_recording_checker(self, checker: Callable[[], bool] | None) -> None:
        """Install a host-owned query indicating whether a completed Power Monitor recording is unsaved."""
        self._unsaved_recording_checker = checker

    def has_unsaved_acquisition(self) -> bool:
        """Whether this monitor holds an unsaved completed Power Monitor recording."""
        if self._unsaved_recording_checker is not None:
            return bool(self._unsaved_recording_checker())
        recording = self.last_recording
        return recording is not None and len(recording.elapsed_s) > 0

    def discard_last_recording(self) -> None:
        """Clear the retained completed recording reference after explicit or error discard."""
        self.last_recording = None

    def _show_recording_error_banner(self, message: str) -> None:
        self.recording_error_label.setText(message)
        self.recording_error_label.setVisible(bool(message))

    def _clear_recording_error_banner(self) -> None:
        self.recording_error_label.clear()
        self.recording_error_label.hide()

    def _toggle_recording(self) -> None:
        if self._recording_active:
            self._finalize_recording_safely(PowerMonitorRecordingStopReason.USER_STOPPED)
        else:
            self._start_recording()

    def _start_recording(self) -> None:
        if not self.monitoring or self._monitor_stop_pending or self._recording_active or self._is_shutting_down():
            return
        input_port = self.input_port.currentData()
        if not isinstance(input_port, LaserInput):
            logger.error("Monitor Panel: Cannot record with an invalid laser input.")
            return
        try:
            settings = PowerMonitorAcquisitionSettings(
                wavelength_nm=parse_wavelength_nm(
                    self.wavelength_input.text(),
                    min_wavelength_nm=self.config.scan_defaults.min_wavelength_nm,
                    max_wavelength_nm=self.config.scan_defaults.max_wavelength_nm,
                    field_name="Wavelength",
                ),
                entered_laser_power=self.laser_power.text(),
                entered_laser_power_unit=self.power_unit.currentText(),
                laser_power_mw=self._get_laser_power_mw(),
                laser_input=input_port,
                detectors=tuple(
                    detector
                    for detector, checkbox in zip(
                        (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4),
                        self.detector_cbs,
                        strict=True,
                    )
                    if checkbox.isChecked()
                ),
                requested_poll_interval_ms=self.timer.interval(),
            )
        except (TypeError, ValueError) as error:
            logger.error("Monitor Panel: Cannot snapshot recording settings: %s", error)
            return
        if self.has_unsaved_acquisition():
            if not confirm_discard_unsaved_acquisition(
                self,
                title="Replace Unsaved Recording?",
                message=(
                    "The previous Power Monitor recording has not been saved.\n\n"
                    "Start a new recording and discard the previous one?"
                ),
                context="HistogramControlPanel._start_recording",
                message_box_cls=QMessageBox,
            ):
                return
            if not self.monitoring or self._monitor_stop_pending or self._recording_active or self._is_shutting_down():
                logger.info("Aborting Power Monitor recording start after confirmation because state changed.")
                return
        self.last_recording = None
        self._clear_recording_error_banner()
        self._recording_settings = settings
        self._recording_started_monotonic = time.monotonic()
        self._recording_started_at_utc = datetime.now(UTC)
        self._recording_elapsed = []
        self._recording_pout = []
        self._recording_detector_values = [[] for _ in settings.detectors]
        self._recording_active = True
        self.recording_elapsed_label.setText("Recording: 00:00")
        self.recording_elapsed_label.show()
        self._update_recording_button()
        try:
            self.recording_started.emit(settings)
        except Exception:  # BLE001: visualization observers are subordinate to recording capture.
            logger.exception("Monitor Panel: Recording-start observer failed.")

    def _capture_recording_sample(self, power_data: PowerData) -> PowerMonitorRecordingSample | None:
        settings = self._recording_settings
        started = self._recording_started_monotonic
        if not self._recording_active or settings is None or started is None:
            return None
        elapsed = max(0.0, time.monotonic() - started)
        pout = float(power_data.pout)
        detector_values = [float(power_data.detectors.get(detector, float("nan"))) for detector in settings.detectors]
        sample = PowerMonitorRecordingSample(
            elapsed_s=elapsed,
            pout=pout,
            detectors=settings.detectors,
            detector_values=tuple(detector_values),
        )
        # Convert the complete sample first so any failed conversion leaves every buffer unchanged.
        self._recording_elapsed.append(elapsed)
        self._recording_pout.append(pout)
        for values, value in zip(self._recording_detector_values, detector_values, strict=True):
            values.append(value)
        total_seconds = int(elapsed)
        minutes, seconds = divmod(total_seconds, 60)
        self.recording_elapsed_label.setText(f"Recording: {minutes:02d}:{seconds:02d}")
        return sample

    def _finalize_recording(self, reason: PowerMonitorRecordingStopReason) -> None:
        if not self._recording_active:
            return
        started = self._recording_started_monotonic
        started_utc = self._recording_started_at_utc
        settings = self._recording_settings
        if started is None or started_utc is None or settings is None:
            logger.error("Monitor Panel: Active recording state is incomplete; clearing it safely.")
            self._clear_recording_state()
            return
        final_monotonic = time.monotonic()
        completed_at_utc = datetime.now(UTC)
        elapsed = np.asarray(self._recording_elapsed, dtype=float)
        detector_data = np.asarray(self._recording_detector_values, dtype=float).reshape(
            (len(settings.detectors), len(elapsed))
        )
        ct400 = self.ct400
        if ct400 is None:
            backend = "unknown"
            simulated = False
        else:
            backend = f"{type(ct400).__module__}.{type(ct400).__qualname__}"
            simulated = is_simulated_ct400(ct400)
        recording = PowerMonitorRecording(
            settings=settings,
            elapsed_s=elapsed,
            pout_data=np.asarray(self._recording_pout, dtype=float),
            detector_data=detector_data,
            detectors=settings.detectors,
            started_at_utc=started_utc,
            completed_at_utc=completed_at_utc,
            duration_s=max(0.0, final_monotonic - started),
            backend=backend,
            simulated=simulated,
            stop_reason=reason,
            detector_unit="dBm",
            pout_unit="dBm",
        )
        if recording.wall_clock_step_detected:
            logger.warning("Monitor Panel: %s", recording.wall_clock_step_warning)
        self.last_recording = recording
        self._clear_recording_error_banner()
        self._clear_recording_state()
        try:
            self.recording_completed.emit(recording)
        except Exception:  # BLE001: completion observers must not interfere with monitor lifecycle.
            logger.exception("Monitor Panel: Recording-completed observer failed.")

    def _finalize_recording_safely(self, reason: PowerMonitorRecordingStopReason) -> None:
        try:
            self._finalize_recording(reason)
        except Exception as error:  # BLE001: recording failures must not alter monitor stop or manual-stop behavior.
            logger.exception("Monitor Panel: Recording finalization failed; discarding the active capture.")
            self.last_recording = None
            self._clear_recording_state()
            banner_message = f"Power Monitor recording finalization failed and capture was discarded: {error}"
            self._show_recording_error_banner(banner_message)
            try:
                self.recording_finalization_failed.emit(banner_message)
            except Exception:  # BLE001: error-banner observers must not interfere with monitor lifecycle.
                logger.exception("Monitor Panel: Recording-finalization-failed observer failed.")
            try:
                self.recording_discarded.emit()
            except Exception:  # BLE001: discard observers must not interfere with monitor lifecycle.
                logger.exception("Monitor Panel: Recording-discarded observer failed.")

    def _clear_recording_state(self) -> None:
        self._recording_active = False
        self._recording_started_monotonic = None
        self._recording_started_at_utc = None
        self._recording_settings = None
        self._recording_elapsed = []
        self._recording_pout = []
        self._recording_detector_values = []
        self.recording_elapsed_label.hide()
        self.recording_elapsed_label.setText("Recording: 00:00")
        self._update_recording_button()

    def _update_recording_button(self) -> None:
        available = self.monitoring and not self._monitor_stop_pending
        self.record_btn.setEnabled(available)
        if self._recording_active:
            self.record_btn.setText("Stop Recording")
            self.record_btn.setIcon(self._stop_recording_icon)
        else:
            self.record_btn.setText("Record")
            self.record_btn.setIcon(self._record_icon)

    @Slot(str)
    def _handle_worker_error(self, error_msg: str):
        logger.error(f"Monitor Panel (Main Thread): Error from power fetch worker: {error_msg}")
        if self.monitoring:
            self._stop_monitoring(instrument_error_or_disconnect=True)
            if self._is_shutting_down():
                logger.error("Suppressing Monitoring Error modal during shutdown: %s", error_msg)
            else:
                QMessageBox.critical(
                    self,
                    "Monitoring Error",
                    f"Failed to read power: {error_msg}\nMonitoring stopped.",
                )

    def cleanup_worker_thread(self):
        """Request permanent teardown; shutdown_complete proves native retirement.

        A blocked driver read keeps this panel and its device owned until it
        returns. There is deliberately no timeout that pretends to cancel it.
        """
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
    def _finish_worker_shutdown(self):
        # The retirement helper's queued join/affinity callback was connected
        # first. Keep ownership until it has joined and scheduled destruction.
        self._worker_shutdown_complete = True
        self.shutdown_complete.emit()
        if self._close_pending:
            QTimer.singleShot(0, self, self.close)

    @Slot()
    def _detector_selection_changed(self):
        ct400 = self.ct400
        if (
            self.is_instrument_connected
            and ct400 is not None
            and not self._is_shutting_down()
            and not self.is_busy()
            and self.ct400_operation_state == "IDLE"
            and not self._calibration_blocked
            and not self._worker_shutdown_requested
            and not self._safety_quarantined
            and self._lease_start_allowed()
            and self._selected_input_is_authorized()
        ):
            logger.info("Monitor Panel: Detector selection changed, re-applying to CT400.")
            try:
                det_enables = [Enable.ENABLE if cb.isChecked() else Enable.DISABLE for cb in self.detector_cbs]
                if len(det_enables) == 4:
                    ct400.set_detector_array(det_enables[1], det_enables[2], det_enables[3], Enable.DISABLE)
                else:
                    logger.error(f"Monitor Panel: Incorrect detector checkbox count ({len(det_enables)}).")
            except CT400Error as e:
                logger.error(f"Monitor Panel: Failed to update CT400 detector array: {e}")
                if not self._is_shutting_down():
                    QMessageBox.warning(
                        self,
                        "Detector Error",
                        f"Failed to update detector selection on CT400: {e}",
                    )
            except Exception as e:
                logger.exception("Monitor Panel: Unexpected error updating CT400 detectors")
                if not self._is_shutting_down():
                    QMessageBox.warning(self, "Detector Error", f"Error updating detectors on CT400: {e}")

    @override
    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        """Handle widget close event to clean up the worker thread."""
        if not self.shutdown_finished:
            self._close_pending = True
            self.cleanup_worker_thread()
            event.ignore()
            return
        super().closeEvent(event)

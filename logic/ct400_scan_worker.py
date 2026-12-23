"""QtCore-only CT400 wavelength scan worker (Layer 2B; zero QtGui/QtWidgets)."""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TypeVar

import numpy as np
from PySide6.QtCore import QObject, QThread, Signal, Slot

from hardware.ct400 import CT400CommunicationError, CT400Error
from hardware.ct400_types import (
    CT400ScanResultKind,
    Detector,
    Enable,
    InstrumentError,
    ScanWaitResult,
)
from hardware.interfaces import (
    AbstractCT400,
    CT400SafetyIssue,
    is_non_simulated_ct400,
    is_simulated_ct400,
)
from logic.ct400_panel_presenter import ScanRequest
from logic.scan_measurement import ScanAcquisitionSettings, ScanMeasurement

logger = logging.getLogger("LabApp.control_panel")
_ScanResult = TypeVar("_ScanResult")


class ScanWorker(QObject):
    """Worker-thread CT400 scan executor preserving selected-input laser safe-state guarantees."""

    _LASER_COMMAND_DELAY_MS = 150

    measurement_ready = Signal(object)
    error_signal = Signal(InstrumentError)
    warning_signal = Signal(int, str)
    stop_failed_signal = Signal(str)
    finished = Signal()

    def __init__(
        self,
        ct400: AbstractCT400,
        request: ScanRequest,
        *,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if ct400 is None:
            raise ValueError("ScanWorker requires a valid CT400 instance.")
        if not isinstance(request, ScanRequest):
            raise TypeError("ScanWorker requires a ScanRequest instance.")

        self.ct400 = ct400
        self.request = request
        self.start_wl = request.start_wl
        self.end_wl = request.end_wl
        self.resolution = request.resolution
        self.laser_power = request.laser_power
        self.input_port = request.input_port
        self.disable_wl = request.disable_wl
        self.disable_power = request.disable_power
        self.acquisition_settings = request.acquisition_settings or ScanAcquisitionSettings(
            self.start_wl,
            self.end_wl,
            self.resolution,
            "N/A",
            "N/A",
            "",
            self.laser_power,
            self.input_port,
            (Detector.DE_1,),
        )
        self.configured_speed_nm_s = request.configured_speed_nm_s
        self.scan_id = request.scan_id or str(uuid.uuid4())
        self._stage_timings_seconds: dict[str, float] = {}
        self.final_timing_summary: dict[str, object] | None = None
        self._failed_stages: list[str] = []
        self._timing_outcome = "error"
        self._timing_cleanup_failed = False
        self._returned_sample_count: int | None = None
        self._scan_result_raw_code: int | None = None
        self._scan_result_message: str | None = None
        self.finished_emitted_at: float | None = None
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

    def _set_final_kind(self, kind: CT400ScanResultKind) -> None:
        with self._state_lock:
            self._final_kind = kind

    @property
    def final_kind(self) -> CT400ScanResultKind | None:
        with self._state_lock:
            return self._final_kind

    def _report_cancelled(self, code: int | None = None, message: str = "Scan was cancelled by the user.") -> None:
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
            "returned_sample_count": self._returned_sample_count,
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

    def safety_issue(self) -> CT400SafetyIssue | None:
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
        return CT400SafetyIssue(
            device=self.ct400,
            laser_input=self.input_port,
            reason=reason,
            failed_stages=tuple(self._failed_stages),
            cleanup_failed=self._timing_cleanup_failed,
            source="scan",
        )

    def _issue_stop_once(self) -> bool:
        with self._state_lock:
            if not self._started or self._stop_requested or self._finished:
                return False
            self._stop_requested = True
        try:
            self.ct400.stop_scan()
        except Exception as exc:  # noqa: BLE001  # Preserve CT400 worker recovery and cleanup behavior.
            self._stop_failed = True
            self._failure_stage = "stop_scan"
            self._failure_type = type(exc).__name__
            self._failed_stages.append("stop_scan")
            message = f"CT400_ScanStop failed; scan remains active until ScanWaitEnd returns: {exc}"
            logger.error(message)
            self.stop_failed_signal.emit(message)
        return True

    @Slot()
    def do_scan(self) -> None:
        """Coordinate the CT400 scan phases, always attempting final laser disable."""
        worker_started_at = time.perf_counter()
        try:
            if self._prepare_scan():
                return
            result = self._start_scan_and_wait()
            self._process_scan_result(result)
        except CT400Error as exc:
            self._timing_outcome = "error"
            if self._failure_type is None:
                self._failure_type = type(exc).__name__
                self._failure_stage = "ct400_operation"
            logger.exception("ScanWorker: CT400 exception at stage %s (%s)", self._failure_stage, type(exc).__name__)
            self.error_signal.emit(InstrumentError(code=None, message=str(exc), source=self.__class__.__name__))
        except Exception as exc:
            self._timing_outcome = "error"
            if self._failure_type is None:
                self._failure_type = type(exc).__name__
                self._failure_stage = "application_processing"
            logger.exception(
                "ScanWorker: Unexpected exception at stage %s (%s)", self._failure_stage, type(exc).__name__
            )
            self.error_signal.emit(
                InstrumentError(
                    code=None,
                    message=f"An unexpected error occurred: {exc}",
                    source=self.__class__.__name__,
                )
            )
        finally:
            self._finalize_scan(worker_started_at)

    def _prepare_scan(self) -> bool:
        """Keep setup commands and cancellation gates in their original order."""
        if self._is_cancel_requested():
            logger.info("ScanWorker: Cancelled before scan setup.")
            self._report_cancelled()
            return True

        logger.info(
            "ScanWorker: Ensuring laser is disabled on input %s before starting scan operations.",
            self.input_port.name,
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
        logger.info("ScanWorker: Defensive laser disable command sent for input %s.", self.input_port.name)
        self._timed_call("stabilization_delay_observed_seconds", lambda: QThread.msleep(self._LASER_COMMAND_DELAY_MS))
        if self._is_cancel_requested():
            self._report_cancelled()
            return True

        logger.info(
            "ScanWorker: Setting up scan from %snm to %snm, Res: %spm, Power: %smW",
            self.start_wl,
            self.end_wl,
            self.resolution,
            self.laser_power,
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

        return self._timed_call("scan_wait_end_seconds", self.ct400.scan_wait_end)

    def _handle_non_data_scan_result(self, kind: CT400ScanResultKind, raw_code: int, error_msg: str) -> bool:
        if kind == CT400ScanResultKind.USER_CANCELLED:
            logger.info("ScanWorker: CT400 confirmed user cancellation (code 1).")
            self._report_cancelled(raw_code, error_msg or "Scan was cancelled by the user.")
            return True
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
            return True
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
            return True
        return False

    def _read_optional_power_channels(self, sample_count: int) -> tuple[np.ndarray | None, float | None]:
        laser_output_power_dbm: np.ndarray | None = None
        if sample_count:
            started_at = time.perf_counter()
            try:
                laser_output_power_dbm = self.ct400.get_output_power_resampled(sample_count)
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
        except Exception as exc:  # noqa: BLE001  # Preserve CT400 worker recovery and cleanup behavior.
            logger.warning("ScanWorker: Could not get final Pout: %s", exc)
        return laser_output_power_dbm, final_pout

    def _process_scan_result(self, result: ScanWaitResult) -> None:
        """Classify the vendor result and emit the same signals and measurement."""
        raw_code = int(result.raw_code)
        error_msg = result.error_message
        kind = result.kind
        self._scan_result_raw_code = raw_code
        self._scan_result_message = error_msg
        self._set_final_kind(kind)

        if self._handle_non_data_scan_result(kind, raw_code, error_msg):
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

        laser_output_power_dbm, final_pout = self._read_optional_power_channels(len(wavelengths))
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
        except Exception as exc:  # Preserve CT400 worker recovery and cleanup behavior.
            self._timing_cleanup_failed = True
            logger.exception(
                "ScanWorker: Laser cleanup failed at stage final_laser_disable_seconds (%s).", type(exc).__name__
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

    def stop(self) -> bool:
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

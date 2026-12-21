import logging
import threading
import time
from collections.abc import Callable
from types import TracebackType
from typing import Self, override

import numpy as np

from hardware._validation import (
    C_INT32_MAX,
    require_c_int32,
    require_c_uint32,
    require_enum_choice,
    require_finite_positive,
    require_finite_real,
    require_non_negative_int,
)
from hardware.ct400_types import (
    CT400ScanResultKind,
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    PowerData,
    ScanWaitResult,
    predicted_sample_count,
)
from hardware.interfaces import AbstractCT400

logger = logging.getLogger("LabApp.DummyCT400")


class DummyCT400(AbstractCT400):
    """A dummy implementation of the CT400 interface for testing and UI development."""

    def __init__(
        self,
        scan_duration: float = 5.0,
        scan_error: str | None = None,
        scan_result_code: int = 2,
        wait_gate: threading.Event | None = None,
        *,
        pre_sweep_pulses: int = 14,
        post_sweep_pulses: int = 3,
    ):
        if scan_duration < 0:
            raise ValueError("scan_duration must be non-negative")
        if type(pre_sweep_pulses) is not int or pre_sweep_pulses < 0:
            raise ValueError("pre_sweep_pulses must be a non-negative integer")
        if type(post_sweep_pulses) is not int or post_sweep_pulses < 0:
            raise ValueError("post_sweep_pulses must be a non-negative integer")
        logger.warning("=" * 50)
        logger.warning("CT400 HARDWARE NOT FOUND/CONFIGURED. USING DUMMY IMPLEMENTATION.")
        logger.warning("All hardware calls will be simulated.")
        logger.warning("=" * 50)
        self._is_connected = False
        self._is_scanning = False
        self._scan_start_time = 0.0
        self._scan_duration = scan_duration
        self._scan_error = scan_error
        self._scan_result_code = scan_result_code
        self._wait_gate = wait_gate
        self._stop_requested = threading.Event()
        self.stop_scan_calls = 0
        self._scan_min_wavelength = 1550.0
        self._scan_max_wavelength = 1560.0
        self._sampling_resolution_pm = 10
        self._scan_speed_nm_s = 10
        self._configured_laser_input = LaserInput.LI_1
        self._configured_gpib_address = 10
        self._configured_laser_type = LaserSource.LS_TunicsPlus
        self._configured_min_wavelength = 1500.0
        self._configured_max_wavelength = 1600.0
        self._laser_enabled = False
        self._external_synchronization_enabled = False
        self._scan_sync_enabled = False
        self._pre_sweep_pulses = pre_sweep_pulses
        self._post_sweep_pulses = post_sweep_pulses
        self._last_sync_text = ""
        self._last_sync_pulse_count = 0
        self._last_emitted_trigger_count = 0
        self._trigger_listener: Callable[[int], object] | None = None
        self.external_synchronization_calls: list[Enable] = []
        self.set_laser_calls: list[dict[str, object]] = []
        self.scan_wait_end_calls = 0
        self.get_data_points_calls = 0
        self.cmd_laser_calls = []

    @property
    @override
    def is_simulated(self) -> bool:
        return True

    @property
    def is_scanning(self) -> bool:
        """Whether a simulated scan is currently in progress."""
        return self._is_scanning

    @property
    def laser_enabled(self) -> bool:
        """Whether simulated laser emission is currently commanded enabled."""
        return self._laser_enabled

    @property
    def scan_speed_nm_s(self) -> int:
        """Most recently configured simulated CT400 sweep speed in nm/s."""
        return self._scan_speed_nm_s

    @property
    def external_synchronization_enabled(self) -> bool:
        """Whether simulated CT400 external trigger output is currently enabled."""
        return self._external_synchronization_enabled

    @property
    def last_sync_text(self) -> str:
        """Synthetic CT400 sync log produced by the last completed synchronized scan."""
        return self._last_sync_text

    @property
    def last_sync_pulse_count(self) -> int:
        """Number of sweep sync rows recorded during the last completed scan."""
        return self._last_sync_pulse_count

    @property
    def last_emitted_trigger_count(self) -> int:
        """Total simulated trigger pulses (pre + sweep + post) emitted in the last scan."""
        return self._last_emitted_trigger_count

    def set_trigger_listener(self, listener: Callable[[int], object] | None) -> None:
        """Attach or clear a simulation-only callback notified when triggers are emitted."""
        self._trigger_listener = listener

    @override
    def is_connected(self) -> bool:
        logger.debug(f"Dummy is_connected called. Returning: {self._is_connected}")
        return self._is_connected

    @override
    def set_laser(
        self,
        laser_input: LaserInput,
        enable: Enable,
        gpib_address: int,
        laser_type: LaserSource,
        min_wavelength: float,
        max_wavelength: float,
        speed: int,
    ) -> None:
        validated_input = require_enum_choice(laser_input, LaserInput, "laser_input")
        validated_enable = require_enum_choice(enable, Enable, "enable")
        validated_type = require_enum_choice(laser_type, LaserSource, "laser_type")
        validated_gpib = require_c_int32(gpib_address, "gpib_address", min_value=0)
        validated_speed = require_c_int32(speed, "speed", min_value=1)
        validated_min_wl = require_finite_positive(min_wavelength, "min_wavelength")
        validated_max_wl = require_finite_positive(max_wavelength, "max_wavelength")
        if validated_min_wl >= validated_max_wl:
            raise ValueError(
                f"min_wavelength ({validated_min_wl}) must be less than max_wavelength ({validated_max_wl})."
            )
        logger.info(
            "Dummy set_laser called for input %s with enable=%s, address=%s, type=%s, wavelength range=%s-%s, speed=%s",
            validated_input,
            validated_enable,
            validated_gpib,
            validated_type,
            validated_min_wl,
            validated_max_wl,
            validated_speed,
        )
        self._configured_laser_input = validated_input
        self._configured_gpib_address = validated_gpib
        self._configured_laser_type = validated_type
        self._configured_min_wavelength = validated_min_wl
        self._configured_max_wavelength = validated_max_wl
        self._scan_speed_nm_s = validated_speed
        self.set_laser_calls.append(
            {
                "laser_input": validated_input,
                "enable": validated_enable,
                "gpib_address": validated_gpib,
                "laser_type": validated_type,
                "min_wavelength": validated_min_wl,
                "max_wavelength": validated_max_wl,
                "speed": validated_speed,
            }
        )
        # In a dummy, we can consider 'set_laser' as connecting.
        self._is_connected = True

    @override
    def cmd_laser(self, laser_input: LaserInput, enable: Enable, wavelength: float, power: float) -> None:
        validated_input = require_enum_choice(laser_input, LaserInput, "laser_input")
        validated_enable = require_enum_choice(enable, Enable, "enable")
        validated_wl = require_finite_positive(wavelength, "wavelength")
        validated_power = require_finite_real(power, "power", min_value=0.0)
        logger.info(
            "Dummy cmd_laser called for input %s with enable=%s, wavelength=%s, power=%s",
            validated_input,
            validated_enable,
            validated_wl,
            validated_power,
        )
        named_args = {
            "laser_input": validated_input,
            "enable": validated_enable,
            "wavelength": validated_wl,
            "power": validated_power,
        }
        self.cmd_laser_calls.append(((), named_args))
        if validated_enable == Enable.DISABLE:
            self._laser_enabled = False
        elif validated_enable == Enable.ENABLE:
            self._laser_enabled = True

    @override
    def set_sampling_res(self, resolution_pm: int) -> None:
        validated_res = require_c_uint32(resolution_pm, "resolution_pm", min_value=1)
        logger.info("Dummy set_sampling_res called with resolution: %s pm", validated_res)
        self._sampling_resolution_pm = validated_res

    @override
    def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None:
        validated_det2 = require_enum_choice(det2, Enable, "det2")
        validated_det3 = require_enum_choice(det3, Enable, "det3")
        validated_det4 = require_enum_choice(det4, Enable, "det4")
        validated_ext = require_enum_choice(ext, Enable, "ext")
        logger.info(
            "Dummy set_detector_array called with det2=%s, det3=%s, det4=%s, ext=%s",
            validated_det2,
            validated_det3,
            validated_det4,
            validated_ext,
        )

    @override
    def set_external_synchronization(self, enable: Enable) -> None:
        """Record a simulated trigger-output setting; no pulses are generated."""
        validated_enable = require_enum_choice(enable, Enable, "enable")
        self._external_synchronization_enabled = validated_enable is Enable.ENABLE
        self.external_synchronization_calls.append(validated_enable)

    @override
    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        validated_power = require_finite_positive(laser_power, "laser_power")
        validated_min_wl = require_finite_positive(min_wavelength, "min_wavelength")
        validated_max_wl = require_finite_positive(max_wavelength, "max_wavelength")
        if validated_min_wl >= validated_max_wl:
            raise ValueError(
                f"min_wavelength ({validated_min_wl}) must be less than max_wavelength ({validated_max_wl})."
            )
        logger.info(
            "Dummy set_scan called from %s nm to %s nm at %s mW",
            validated_min_wl,
            validated_max_wl,
            validated_power,
        )
        self._scan_min_wavelength = validated_min_wl
        self._scan_max_wavelength = validated_max_wl

    @override
    def start_scan(self) -> None:
        logger.info("Dummy start_scan called. Simulating a scan start.")
        self._stop_requested.clear()
        self._scan_sync_enabled = self._external_synchronization_enabled
        self._last_sync_text = ""
        self._last_sync_pulse_count = 0
        self._last_emitted_trigger_count = 0
        self._is_scanning = True
        self._scan_start_time = time.monotonic()

    @override
    def stop_scan(self) -> None:
        logger.info("Dummy stop_scan called.")
        self.stop_scan_calls += 1
        if self._is_scanning:
            self._stop_requested.set()

    def _emit_simulated_sync_triggers(self) -> None:
        """Synthesize scan-coupled sync rows and notify any trigger listener if sync is enabled."""
        if not self._scan_sync_enabled:
            return
        point_count = predicted_sample_count(
            self._scan_min_wavelength,
            self._scan_max_wavelength,
            self._sampling_resolution_pm,
        )
        if point_count < 2:
            return
        step_nm = self._sampling_resolution_pm / 1000.0
        first_index = self._pre_sweep_pulses
        self._last_sync_text = "".join(
            f"{first_index + i} {self._scan_min_wavelength + i * step_nm:.9f}\n" for i in range(point_count)
        )
        self._last_sync_pulse_count = point_count
        self._last_emitted_trigger_count = first_index + point_count + self._post_sweep_pulses
        listener = self._trigger_listener
        if listener is not None:
            listener(self._last_emitted_trigger_count)

    @override
    def scan_wait_end(self) -> ScanWaitResult:
        """Block until completion or Stop, like the documented wait operation."""
        self.scan_wait_end_calls += 1
        if not self._is_scanning:
            return ScanWaitResult(0, "")

        if self._wait_gate is not None:
            while not self._wait_gate.is_set() and not self._stop_requested.wait(0.01):
                pass
        else:
            remaining = self._scan_duration - (time.monotonic() - self._scan_start_time)
            if remaining > 0:
                self._stop_requested.wait(remaining)

        self._is_scanning = False
        if self._stop_requested.is_set():
            return ScanWaitResult(1, "Measurement cancelled by user.")
        if self._scan_error is not None:
            result = ScanWaitResult(self._scan_result_code, self._scan_error)
            if result.kind in (CT400ScanResultKind.SUCCESS, CT400ScanResultKind.WARNING):
                self._emit_simulated_sync_triggers()
            return result
        self._emit_simulated_sync_triggers()
        logger.info("Dummy scan_wait_end: Scan finished.")
        return ScanWaitResult(0, "")

    @override
    def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]:
        logger.info("Dummy get_data_points called. Generating deterministic simulated data.")
        self.get_data_points_calls += 1
        sample_count = predicted_sample_count(
            self._scan_min_wavelength,
            self._scan_max_wavelength,
            self._sampling_resolution_pm,
        )
        step_nm = self._sampling_resolution_pm / 1000
        wavelengths = self._scan_min_wavelength + np.arange(sample_count) * step_nm
        peak_center = (self._scan_min_wavelength + self._scan_max_wavelength) / 2
        peak_width = (self._scan_max_wavelength - self._scan_min_wavelength) / 6
        powers = -10 * np.exp(-((wavelengths - peak_center) ** 2) / (2 * peak_width**2)) - 30

        # Stable enum-based offsets distinguish channels without modeling
        # physical CT400 calibration or channel support.
        power_array = np.empty((len(dets_used), len(wavelengths)), dtype=float)
        for row, detector in enumerate(dets_used):
            detector_offset = (detector.value - Detector.DE_1.value) * 0.5
            power_array[row, :] = powers + detector_offset
        return wavelengths, power_array

    @override
    def get_output_power_resampled(self, num_points: int) -> np.ndarray:
        """Synthetic dBm-labeled laser-path trace, distinct from detector traces."""
        count = require_non_negative_int(num_points, "num_points", max_value=C_INT32_MAX)
        return -0.25 + 0.01 * np.arange(count, dtype=float)

    @override
    def get_all_powers(self) -> PowerData:
        # Stable plausible readings keep simulated acquisition repeatable.
        pout = -20.0
        detectors = {
            Detector.DE_1: -35.0,
            Detector.DE_2: -45.0,
            Detector.DE_3: -80.0,  # Simulate a dead channel
            Detector.DE_4: -40.0,
        }
        return PowerData(pout=pout, detectors=detectors)

    @override
    def close(self) -> None:
        """Release simulated connection without altering commanded laser emission state."""
        logger.info("Dummy CT400 close called.")
        self._is_scanning = False
        self._is_connected = False

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Release simulated connection; context exit does not control laser state."""
        self.close()

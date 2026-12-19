import logging
import threading
import time
from collections.abc import Callable
from typing import override

import numpy as np

from hardware.ct400_types import (
    CT400ScanResultKind,
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    PowerData,
    ScanWaitResult,
)
from hardware.interfaces import AbstractCT400
from logic.ct400_calibration import predicted_sample_count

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
        logger.info(
            "Dummy set_laser called for input %s with enable=%s, address=%s, type=%s, wavelength range=%s-%s, speed=%s",
            laser_input,
            enable,
            gpib_address,
            laser_type,
            min_wavelength,
            max_wavelength,
            speed,
        )
        self._configured_laser_input = laser_input
        self._configured_gpib_address = int(gpib_address)
        self._configured_laser_type = laser_type
        self._configured_min_wavelength = float(min_wavelength)
        self._configured_max_wavelength = float(max_wavelength)
        self._scan_speed_nm_s = int(speed)
        self.set_laser_calls.append(
            {
                "laser_input": laser_input,
                "enable": enable,
                "gpib_address": int(gpib_address),
                "laser_type": laser_type,
                "min_wavelength": float(min_wavelength),
                "max_wavelength": float(max_wavelength),
                "speed": int(speed),
            }
        )
        # In a dummy, we can consider 'set_laser' as connecting.
        self._is_connected = True

    @override
    def cmd_laser(self, laser_input: LaserInput, enable: Enable, wavelength: float, power: float) -> None:
        logger.info(
            "Dummy cmd_laser called for input %s with enable=%s, wavelength=%s, power=%s",
            laser_input,
            enable,
            wavelength,
            power,
        )
        named_args = {
            "laser_input": laser_input,
            "enable": enable,
            "wavelength": wavelength,
            "power": power,
        }
        self.cmd_laser_calls.append(((), named_args))
        if enable == Enable.DISABLE:
            self._laser_enabled = False
        elif enable == Enable.ENABLE:
            self._laser_enabled = True

    @override
    def set_sampling_res(self, resolution_pm: int) -> None:
        logger.info("Dummy set_sampling_res called with resolution: %s pm", resolution_pm)
        if int(resolution_pm) <= 0:
            raise ValueError("resolution_pm must be positive")
        self._sampling_resolution_pm = int(resolution_pm)

    @override
    def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None:
        logger.info("Dummy set_detector_array called with det2=%s, det3=%s, det4=%s, ext=%s", det2, det3, det4, ext)

    @override
    def set_external_synchronization(self, enable: Enable) -> None:
        """Record a simulated trigger-output setting; no pulses are generated."""
        if not isinstance(enable, Enable):
            raise TypeError("enable must be Enable.ENABLE or Enable.DISABLE")
        self._external_synchronization_enabled = enable is Enable.ENABLE
        self.external_synchronization_calls.append(enable)

    @override
    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        logger.info("Dummy set_scan called from %s nm to %s nm at %s mW", min_wavelength, max_wavelength, laser_power)
        min_wavelength = float(min_wavelength)
        max_wavelength = float(max_wavelength)
        if min_wavelength >= max_wavelength:
            raise ValueError("min_wavelength must be less than max_wavelength")
        self._scan_min_wavelength = min_wavelength
        self._scan_max_wavelength = max_wavelength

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
        if num_points < 0:
            raise ValueError("num_points must be non-negative")
        return -0.25 + 0.01 * np.arange(num_points, dtype=float)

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
        logger.info("Dummy CT400 close called.")
        self._is_scanning = False
        self._laser_enabled = False
        self._is_connected = False

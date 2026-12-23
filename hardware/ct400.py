"""
Python wrapper for the Yenista CT400 Component Tester using CT400_lib.dll.
This module provides a high-level, Pythonic interface to control the CT400
device. It handles the low-level ctypes interactions, provides clear error
handling, and exposes the device's functionality through a well-documented class.
The `CT400` class is designed to be used as a context manager to ensure
that the connection to the device is properly closed, even if errors occur.
"""

import ctypes
import logging
from collections.abc import Callable
from ctypes import WinDLL, byref, c_double, c_int32, create_string_buffer
from pathlib import Path
from typing import Any, Unpack, override

import numpy as np

from hardware._validation import (
    C_INT32_MAX,
    require_c_uint32,
    require_enum_choice,
    require_finite_positive,
    require_finite_real,
    require_non_negative_int,
)
from hardware.ct400_abi import (
    CT400_ERROR_BUFFER_SIZE,
    CT400_SYNC_PATH_BUFFER_SIZE,
    configure_ct400_dll_signatures,
)
from hardware.ct400_types import (
    CT400CommunicationError,
    CT400Error,
    CT400InitializationError,
    CT400LaserConfig,
    CT400LaserConfigKwargs,
    Detector,
    Enable,
    LaserInput,
    PowerData,
    ScanWaitResult,
    Unit,
    resolve_ct400_laser_config,
)
from hardware.interfaces import AbstractCT400

__all__ = [
    "CT400",
    "CT400CommunicationError",
    "CT400Error",
    "CT400InitializationError",
]

logger = logging.getLogger("LabApp.CT400")


class CT400(AbstractCT400):
    """A Python wrapper for the CT400_lib.dll.

    Manages DLL loading, function signature configuration, communication, and
    resource cleanup. ``close()`` releases the native handle only and never
    commands laser state.
    """

    _ERROR_BUFFER_SIZE = CT400_ERROR_BUFFER_SIZE
    _SYNC_PATH_BUFFER_SIZE = CT400_SYNC_PATH_BUFFER_SIZE

    def __init__(self, dll_path: Path):
        if not dll_path.exists():
            logger.error("CT400 DLL not found at path: %s", dll_path)
            raise FileNotFoundError(f"CT400 DLL not found at: {dll_path}")
        try:
            self.dll = WinDLL(str(dll_path))
        except OSError as e:
            raise CT400InitializationError(
                f"Failed to load DLL from {dll_path}. Ensure it is a valid 64-bit or 32-bit DLL matching your Python interpreter. Error: {e}"
            ) from e
        self._configure_function_signatures()
        init_error = c_int32()
        self.handle: int | None = self.dll.CT400_Init(byref(init_error))
        if not self.handle:
            error_code = init_error.value
            user_guidance = (
                "This indicates a failure to communicate with the CT400 hardware.\n\n"
                "Please check the following:\n"
                "1. Is the CT400 device powered on and connected to the computer?\n"
                "2. Are the necessary hardware drivers (e.g., USB) installed correctly?\n"
                "3. Is another application (e.g., official Yenista software) currently using the device?"
            )
            raise CT400InitializationError(
                f"Failed to get a valid handle from CT400_Init (Error Code: {error_code}).\n\n{user_guidance}"
            )
        logger.info("CT400 Initialized successfully. Handle: %s", self.handle)

    def _configure_function_signatures(self) -> None:
        """Configure ctypes argument and return types for all 23 CT400_lib.dll entry points."""
        configure_ct400_dll_signatures(self.dll)

    def _require_handle(self, operation: str) -> int:
        """Ensure the native CT400 handle is initialized before any DLL call."""
        if self.handle is None:
            raise CT400CommunicationError(f"Cannot {operation} without an initialized CT400 handle.")
        return self.handle

    def _check_rc(self, return_code: int, error_message: str) -> None:
        """Reject any negative DLL return code defensively."""
        if return_code < 0:
            logger.error("CT400 API Error: %s (Return Code: %s)", error_message, return_code)
            raise CT400CommunicationError(f"{error_message} (return code: {return_code})")

    def _read_resampled_double_array(
        self,
        num_points: int,
        reader: Callable[[Any], int],
        *,
        error_message: str,
        label: str,
    ) -> np.ndarray:
        """Read a resampled double array into a fresh NaN-filled buffer and return an owned copy."""
        buffer = (c_double * num_points)()
        view = np.ctypeslib.as_array(buffer)
        view.fill(np.nan)
        result = int(reader(buffer))
        self._check_rc(result, error_message)
        # Gate Q1-D guardrail: accept 0 (success) or num_points (copied count)
        # until physical bench verification confirms CT400_lib.h semantics,
        # while rejecting genuine short reads (0 < rc < num_points) or overcounts.
        if result not in (0, num_points):
            raise CT400CommunicationError(f"{label} returned {result} points, expected {num_points}.")
        return view.copy()

    # --- Public API Methods ---
    @override
    def is_connected(self) -> bool:
        """Return True if the CT400 device is connected and responsive."""
        if self.handle is None:
            return False
        result = int(self.dll.CT400_CheckConnected(self.handle))
        if result < 0:
            logger.error("CT400_CheckConnected returned error code %s.", result)
            return False
        return result == 1

    def get_number_inputs(self) -> int:
        """Return the number of laser input ports available on the device."""
        handle = self._require_handle("get the number of available inputs")
        result = self.dll.CT400_GetNbInputs(handle)
        self._check_rc(result, "Failed to get the number of available inputs")
        return result

    def get_number_detectors(self) -> int:
        """Return the number of detector channels available on the device."""
        handle = self._require_handle("get the number of available detectors")
        result = self.dll.CT400_GetNbDetectors(handle)
        self._check_rc(result, "Failed to get the number of available detectors")
        return result

    def get_CT400_type(self) -> int:
        """Return the connected CT400 model identifier (0=SMF, 1=PM13, 2=PM15)."""
        handle = self._require_handle("get the CT400 device type")
        result = self.dll.CT400_GetCT400Type(handle)
        self._check_rc(result, "Failed to get the CT400 device type")
        return result

    @override
    def set_laser(
        self,
        *args: Any,
        config: CT400LaserConfig | None = None,
        **kwargs: Unpack[CT400LaserConfigKwargs],
    ) -> None:
        """Configure a laser connected to a specific input port of the CT400."""
        handle = self._require_handle("set laser configuration")
        cfg = resolve_ct400_laser_config(args, config, kwargs)
        result = self.dll.CT400_SetLaser(
            handle,
            cfg.laser_input.value,
            cfg.enable.value,
            cfg.gpib_address,
            cfg.laser_type.value,
            cfg.min_wavelength,
            cfg.max_wavelength,
            cfg.speed,
        )
        self._check_rc(result, f"Failed to set laser configuration for input {cfg.laser_input.name}")

    @override
    def cmd_laser(
        self,
        laser_input: LaserInput,
        enable: Enable,
        wavelength: float,
        power: float,
    ) -> None:
        """Send a command to a configured laser (enable/disable, wavelength, power)."""
        handle = self._require_handle("send command to laser")
        validated_input = require_enum_choice(laser_input, LaserInput, "laser_input")
        validated_enable = require_enum_choice(enable, Enable, "enable")
        validated_wl = require_finite_positive(wavelength, "wavelength")
        validated_power = require_finite_real(power, "power", min_value=0.0)
        logger.debug(
            "Executing CmdLaser: Input=%s, En=%s, WL=%s, P=%s",
            validated_input.name,
            validated_enable.name,
            validated_wl,
            validated_power,
        )
        result = self.dll.CT400_CmdLaser(
            handle,
            validated_input.value,
            validated_enable.value,
            validated_wl,
            validated_power,
        )
        self._check_rc(result, f"Failed to send command to laser on input {validated_input.name}")

    @override
    def set_sampling_res(self, resolution_pm: int) -> None:
        """Configure the sampling resolution for wavelength scans."""
        handle = self._require_handle("set sampling resolution")
        validated_res = require_c_uint32(resolution_pm, "resolution_pm", min_value=1)
        result = self.dll.CT400_SetSamplingResolution(handle, validated_res)
        self._check_rc(result, f"Failed to set sample resolution to {validated_res} pm")

    @override
    def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None:
        """Configure which detectors are active during a scan."""
        handle = self._require_handle("set detector array configuration")
        validated_det2 = require_enum_choice(det2, Enable, "det2")
        validated_det3 = require_enum_choice(det3, Enable, "det3")
        validated_det4 = require_enum_choice(det4, Enable, "det4")
        validated_ext = require_enum_choice(ext, Enable, "ext")
        result = self.dll.CT400_SetDetectorArray(
            handle,
            validated_det2.value,
            validated_det3.value,
            validated_det4.value,
            validated_ext.value,
        )
        self._check_rc(result, "Failed to set detector array configuration")

    def set_bnc(self, enable: Enable, alpha: float, beta: float, unit: Unit) -> None:
        """Configure the external BNC detector input, including scaling and units."""
        handle = self._require_handle("set external BNC detector configuration")
        validated_enable = require_enum_choice(enable, Enable, "enable")
        validated_unit = require_enum_choice(unit, Unit, "unit")
        validated_alpha = require_finite_real(alpha, "alpha")
        validated_beta = require_finite_real(beta, "beta")
        result = self.dll.CT400_SetBNC(
            handle, validated_enable.value, validated_alpha, validated_beta, validated_unit.value
        )
        self._check_rc(result, "Failed to set external BNC detector configuration")

    @override
    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        """Configure the primary parameters for a wavelength scan."""
        handle = self._require_handle("set scan configuration")
        validated_power = require_finite_positive(laser_power, "laser_power")
        validated_min_wl = require_finite_positive(min_wavelength, "min_wavelength")
        validated_max_wl = require_finite_positive(max_wavelength, "max_wavelength")
        if validated_min_wl >= validated_max_wl:
            raise ValueError(
                f"min_wavelength ({validated_min_wl}) must be less than max_wavelength ({validated_max_wl})."
            )
        logger.debug("Setting scan: P=%s, MinWL=%s, MaxWL=%s", validated_power, validated_min_wl, validated_max_wl)
        result = self.dll.CT400_SetScan(handle, validated_power, validated_min_wl, validated_max_wl)
        self._check_rc(result, "Failed to set scan configuration")

    @override
    def start_scan(self) -> None:
        """Start the pre-configured wavelength scan (non-blocking)."""
        handle = self._require_handle("start scan")
        logger.debug("Starting scan...")
        result = self.dll.CT400_ScanStart(handle)
        self._check_rc(result, "Failed to start scan")
        logger.info("Scan started successfully.")

    @override
    def stop_scan(self) -> None:
        """Request user cancellation through CT400_ScanStop."""
        handle = self._require_handle("stop scan")
        result = self.dll.CT400_ScanStop(handle)
        if result < 0:
            raise CT400CommunicationError(
                f"CT400_ScanStop failed (raw return code: {result}); cancellation was not confirmed."
            )
        if result != 0:
            raise CT400CommunicationError(
                f"CT400_ScanStop returned unexpected code {result}; cancellation was not confirmed."
            )

    @override
    def scan_wait_end(self) -> ScanWaitResult:
        """Block until the scan finishes and return its raw vendor code and decoded tcError."""
        handle = self._require_handle("wait for scan completion")
        error_buf = create_string_buffer(self._ERROR_BUFFER_SIZE)
        result = int(self.dll.CT400_ScanWaitEnd(handle, error_buf))
        try:
            error_msg = error_buf.value.decode("utf-8", errors="ignore").strip("\x00")
        except Exception as e:  # noqa: BLE001  # Preserve fallback for malformed native error buffers.
            logger.error("Failed to decode error buffer from CT400_ScanWaitEnd: %s", e)
            error_msg = "Could not decode error message from device."
        if result < 0:
            logger.error("CT400_ScanWaitEnd returned undocumented negative code %s: %s", result, error_msg)
        return ScanWaitResult(raw_code=result, error_message=error_msg)

    @override
    def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]:
        """Retrieve resampled wavelength and detector power arrays after scan completion."""
        handle = self._require_handle("retrieve scan data points")
        num_points = int(self.dll.CT400_GetNbDataPointsResampled(handle))
        self._check_rc(num_points, "Failed to get the number of resampled data points")
        if num_points == 0:
            logger.warning("Scan reported 0 resampled data points. Returning empty arrays.")
            return np.empty(0, dtype=float), np.empty((len(dets_used), 0), dtype=float)
        if num_points > C_INT32_MAX:
            raise CT400CommunicationError(f"CT400 reported invalid resampled point count: {num_points}.")
        logger.info("Retrieving %s resampled data points.", num_points)
        wavelengths = self._read_resampled_double_array(
            num_points,
            lambda buf: self.dll.CT400_ScanGetWavelengthResampledArray(handle, buf, num_points),
            error_message="Failed to retrieve resampled wavelength data",
            label="CT400_ScanGetWavelengthResampledArray",
        )
        det_pows = np.full((len(dets_used), num_points), np.nan, dtype=float)
        for i, det in enumerate(dets_used):
            det_pows[i, :] = self._read_resampled_double_array(
                num_points,
                lambda buf, det_val=det.value: self.dll.CT400_ScanGetDetectorResampledArray(
                    handle, det_val, buf, num_points
                ),
                error_message=f"Failed to get resampled data for detector {det.name}",
                label=f"CT400_ScanGetDetectorResampledArray({det.name})",
            )
        return wavelengths, det_pows

    @override
    def get_output_power_resampled(self, num_points: int) -> np.ndarray:
        """Retrieve the CT400's scan-resampled 'Power out' channel."""
        handle = self._require_handle("retrieve output power")
        count = require_non_negative_int(num_points, "num_points", max_value=C_INT32_MAX)
        if count == 0:
            return np.empty(0, dtype=float)
        return self._read_resampled_double_array(
            count,
            lambda buf: self.dll.CT400_ScanGetPowerResampledArray(handle, buf, count),
            error_message="Failed to retrieve resampled CT400 output power",
            label="CT400_ScanGetPowerResampledArray",
        )

    @override
    def get_all_powers(self) -> PowerData:
        """Read instantaneous power values from all configured detectors."""
        handle = self._require_handle("read instantaneous power from detectors")
        pout, p1, p2, p3, p4, vext = (c_double() for _ in range(6))
        result = self.dll.CT400_ReadPowerDetectors(
            handle,
            byref(pout),
            byref(p1),
            byref(p2),
            byref(p3),
            byref(p4),
            byref(vext),
        )
        self._check_rc(result, "Failed to read instantaneous power from detectors")
        detectors_dict = {
            Detector.DE_1: p1.value,
            Detector.DE_2: p2.value,
            Detector.DE_3: p3.value,
            Detector.DE_4: p4.value,
        }
        return PowerData(pout=pout.value, detectors=detectors_dict)

    def save_scan_wavelength_sync_file(self, path: str | Path) -> Path:
        """Save the scan wavelength sync file using the CT400 DLL."""
        handle = self._require_handle("save the wavelength sync file")
        resolved_path = Path(path).resolve()
        encoded_path = str(resolved_path).encode("utf-8")
        # Reserve the final byte for the mandatory C NUL terminator.
        if len(encoded_path) >= self._SYNC_PATH_BUFFER_SIZE:
            raise ValueError(
                f"Wavelength sync file path exceeds {self._SYNC_PATH_BUFFER_SIZE - 1}-byte buffer limit "
                f"({len(encoded_path)} bytes)."
            )
        logger.debug("Saving scan wavelength sync file to %s", resolved_path)
        path_buffer = ctypes.create_string_buffer(encoded_path, self._SYNC_PATH_BUFFER_SIZE)
        result = self.dll.CT400_ScanSaveWavelengthSyncFile(ctypes.c_uint64(handle), path_buffer)
        self._check_rc(result, "Failed to save scan wavelength sync file")
        saved_path = path_buffer.value.decode("utf-8")
        logger.debug("Scan wavelength sync file saved at %s", saved_path)
        return Path(saved_path)

    @override
    def set_external_synchronization(self, enable: Enable) -> None:
        """Configure the CT400 DLL's external synchronization output (not optical emission)."""
        validated_enable = require_enum_choice(enable, Enable, "enable")
        handle = self._require_handle("configure CT400 external synchronization")
        logger.info("Setting CT400 external synchronization to %s.", validated_enable.name)
        result = self.dll.CT400_SetExternalSynchronization(handle, validated_enable.value)
        if result != 0:
            raise CT400CommunicationError(
                f"CT400_SetExternalSynchronization({validated_enable.name}) failed (raw return code: {result})."
            )

    @override
    def close(self) -> None:
        """Close the native CT400 handle only; never commands laser state."""
        if self.handle is not None:
            logger.info("Closing connection to CT400 (Handle: %s)...", self.handle)
            try:
                result = self.dll.CT400_Close(self.handle)
                if result < 0:
                    logger.warning(
                        "CT400_Close failed with return code %s for handle %s; native resources may not be cleanly released.",
                        result,
                        self.handle,
                    )
                else:
                    logger.info("CT400 connection closed successfully.")
            except Exception:
                logger.exception("CT400_Close raised while releasing handle %s.", self.handle)
            finally:
                # Preserve the wrapper's existing ownership policy: do not
                # reuse the handle after a close attempt, even on failure.
                self.handle = None

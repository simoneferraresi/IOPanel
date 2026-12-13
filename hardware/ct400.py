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
import math
from ctypes import (
    POINTER,
    WinDLL,
    byref,
    c_char,
    c_double,
    c_int32,
    c_uint32,
    c_uint64,
    create_string_buffer,
)
from pathlib import Path
from typing import Self, override

import numpy as np

# Import the shared types from the new file
from hardware.ct400_types import (
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    PowerData,
    ScanWaitResult,
    Unit,
)

# Import the ABC for implementation
from hardware.interfaces import AbstractCT400

# Module-level logger
logger = logging.getLogger("LabApp.CT400")


# --- Custom Exceptions for Clear Error Reporting ---
class CT400Error(Exception):
    """Base exception class for all CT400-related errors."""


class CT400InitializationError(CT400Error):
    """Raised for errors during CT400 initialization or DLL loading."""


class CT400CommunicationError(CT400Error):
    """Raised for errors during communication with the CT400 device after successful initialization."""


class CT400(AbstractCT400):
    """A Python wrapper for the CT400_lib.dll.
    Provides an object-oriented interface to the CT400 hardware. This class
    manages DLL loading, function signature configuration, communication, and
    resource cleanup. It is recommended to use this class as a context
    manager (using a `with` statement) to ensure the connection is always
    closed properly.
    Args:
        dll_path (str): The absolute or relative path to the `CT400_lib.dll` file.
    Raises:
        FileNotFoundError: If the DLL file cannot be found at the specified path.
        CT400InitializationError: If the DLL fails to load or the device fails
                                  to initialize.
    """

    _ERROR_BUFFER_SIZE = 1024
    _SYNC_PATH_BUFFER_SIZE = 512
    _INT32_MIN = -(2**31)
    _INT32_MAX = 2**31 - 1
    _UINT32_MAX = 2**32 - 1

    def __init__(self, dll_path: Path):
        """
        Initializes the CT400 wrapper, loads the DLL, and connects to the device.
        Args:
            dll_path: The absolute or relative path to the `CT400_lib.dll` file.
                      If relative, it's resolved against the directory of this script.
        Raises:
            FileNotFoundError: If the DLL file cannot be found at the specified path.
            CT400InitializationError: If the DLL fails to load or the device fails
                                      to initialize.
        """
        if not dll_path.exists():
            logger.error(f"CT400 DLL not found at path: {dll_path}")
            raise FileNotFoundError(f"CT400 DLL not found at: {dll_path}")
        try:
            # WinDLL needs a string path, so we convert back at the last moment.
            self.dll = WinDLL(str(dll_path))
        except OSError as e:
            raise CT400InitializationError(
                f"Failed to load DLL from {dll_path}. Ensure it is a valid 64-bit or 32-bit DLL matching your Python interpreter. Error: {e}"
            ) from e
        self._configure_function_signatures()
        # The CT400_Init function uses a pointer to an integer to return an error code.
        init_error = c_int32()
        self.handle: int | None = self.dll.CT400_Init(byref(init_error))
        if not self.handle:
            # --- REVISED EXCEPTION ---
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
        logger.info(f"CT400 Initialized successfully. Handle: {self.handle}")

    def _configure_function_signatures(self):
        """
        Configures the argument and return types for all DLL functions.
        This is crucial for ctypes to correctly handle data types and prevent errors.
        This declarative list makes it easy to verify against the C header file.
        """
        # Function definitions: (function_name, return_type, [arg_types...])
        func_defs = [
            ("CT400_Init", c_uint64, [POINTER(c_int32)]),
            ("CT400_CheckConnected", c_int32, [c_uint64]),
            ("CT400_GetNbInputs", c_int32, [c_uint64]),
            ("CT400_GetNbDetectors", c_int32, [c_uint64]),
            ("CT400_GetCT400Type", c_int32, [c_uint64]),
            (
                "CT400_ReadPowerDetectors",
                c_int32,
                [
                    c_uint64,
                    POINTER(c_double),
                    POINTER(c_double),
                    POINTER(c_double),
                    POINTER(c_double),
                    POINTER(c_double),
                    POINTER(c_double),
                ],
            ),
            (
                "CT400_SetLaser",
                c_int32,
                [
                    c_uint64,
                    c_int32,
                    c_int32,
                    c_int32,
                    c_int32,
                    c_double,
                    c_double,
                    c_int32,
                ],
            ),
            (
                "CT400_CmdLaser",
                c_int32,
                [c_uint64, c_int32, c_int32, c_double, c_double],
            ),
            ("CT400_SetSamplingResolution", c_int32, [c_uint64, c_uint32]),
            (
                "CT400_SetDetectorArray",
                c_int32,
                [c_uint64, c_int32, c_int32, c_int32, c_int32],
            ),
            ("CT400_SetBNC", c_int32, [c_uint64, c_int32, c_double, c_double, c_int32]),
            ("CT400_SetScan", c_int32, [c_uint64, c_double, c_double, c_double]),
            ("CT400_ScanStart", c_int32, [c_uint64]),
            ("CT400_ScanStop", c_int32, [c_uint64]),
            ("CT400_ScanWaitEnd", c_int32, [c_uint64, c_char * self._ERROR_BUFFER_SIZE]),
            (
                "CT400_GetNbDataPoints",
                c_int32,
                [c_uint64, POINTER(c_int32), POINTER(c_int32)],
            ),
            ("CT400_GetNbDataPointsResampled", c_int32, [c_uint64]),
            (
                "CT400_ScanGetWavelengthResampledArray",
                c_int32,
                [c_uint64, POINTER(c_double), c_int32],
            ),
            (
                "CT400_ScanGetDetectorResampledArray",
                c_int32,
                [c_uint64, c_int32, POINTER(c_double), c_int32],
            ),
            (
                "CT400_ScanGetPowerResampledArray",
                c_int32,
                [c_uint64, POINTER(c_double), c_int32],
            ),
            ("CT400_Close", c_int32, [c_uint64]),
            (
                "CT400_ScanSaveWavelengthSyncFile",
                c_int32,
                [c_uint64, POINTER(c_char)],
            ),
            ("CT400_SetExternalSynchronization", c_int32, [c_uint64, c_int32]),
        ]
        for name, restype, argtypes in func_defs:
            try:
                func = getattr(self.dll, name)
            except AttributeError as exc:
                if name == "CT400_SetExternalSynchronization":
                    raise CT400InitializationError(
                        "CT400_lib.dll is incompatible: required entry point "
                        "CT400_SetExternalSynchronization is missing. "
                        "Use the laboratory-verified CT400 DLL."
                    ) from exc
                raise
            func.restype = restype
            func.argtypes = argtypes

    def _require_handle(self, operation: str) -> int:
        """Ensure the native CT400 handle is initialized before any DLL call."""
        if self.handle is None:
            raise CT400CommunicationError(f"Cannot {operation} without an initialized CT400 handle.")
        return self.handle

    @classmethod
    def _validate_c_int32(
        cls,
        value: int,
        name: str,
        *,
        min_value: int | None = None,
        max_value: int | None = None,
    ) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
            raise TypeError(f"{name} must be an integer, got {type(value).__name__}.")
        int_val = int(value)
        lower = cls._INT32_MIN if min_value is None else min_value
        upper = cls._INT32_MAX if max_value is None else max_value
        if int_val < lower or int_val > upper:
            raise ValueError(f"{name} must be between {lower} and {upper}, got {int_val}.")
        return int_val

    @classmethod
    def _validate_c_uint32(
        cls,
        value: int,
        name: str,
        *,
        min_value: int = 0,
        max_value: int | None = None,
    ) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
            raise TypeError(f"{name} must be an integer, got {type(value).__name__}.")
        int_val = int(value)
        upper = cls._UINT32_MAX if max_value is None else max_value
        if int_val < min_value or int_val > upper:
            raise ValueError(f"{name} must be between {min_value} and {upper}, got {int_val}.")
        return int_val

    @staticmethod
    def _validate_finite_float(
        value: float,
        name: str,
        *,
        min_exclusive: float | None = None,
        min_inclusive: float | None = None,
    ) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float, np.number)):
            raise TypeError(f"{name} must be a finite number, got {type(value).__name__}.")
        float_val = float(value)
        if not math.isfinite(float_val):
            raise ValueError(f"{name} must be finite, got {value!r}.")
        if min_exclusive is not None and float_val <= min_exclusive:
            raise ValueError(f"{name} must be greater than {min_exclusive:g}, got {float_val}.")
        if min_inclusive is not None and float_val < min_inclusive:
            raise ValueError(f"{name} must be at least {min_inclusive:g}, got {float_val}.")
        return float_val

    def _check_rc(self, return_code: int, error_message: str):
        """
        Private helper to check the return code of a DLL function.
        Rejects any negative return code defensively while avoiding breaking
        on 0 vs num_points before Gate Q1-D confirms vendor header semantics.
        Args:
            return_code: The integer return code from the DLL function.
            error_message: The base error message to include in the exception.
        Raises:
            CT400CommunicationError: If the return_code is negative.
        """
        if return_code < 0:
            logger.error(f"CT400 API Error: {error_message} (Return Code: {return_code})")
            raise CT400CommunicationError(f"{error_message} (return code: {return_code})")

    # --- Public API Methods ---
    @override
    def is_connected(self) -> bool:
        """
        Checks if the CT400 device is connected and responsive.
        Returns:
            True if the device is connected, False otherwise.
        """
        if self.handle is None:
            return False
        result = int(self.dll.CT400_CheckConnected(self.handle))
        if result < 0:
            logger.error("CT400_CheckConnected returned error code %s.", result)
            return False
        return result == 1

    def get_number_inputs(self) -> int:
        """
        Gets the number of laser input ports available on the device.
        Returns:
            The number of available inputs.
        Raises:
            CT400CommunicationError: If the query to the device fails.
        """
        handle = self._require_handle("get the number of available inputs")
        result = self.dll.CT400_GetNbInputs(handle)
        self._check_rc(result, "Failed to get the number of available inputs")
        return result

    def get_number_detectors(self) -> int:
        """
        Gets the number of detector channels available on the device.
        Returns:
            The number of available detectors.
        Raises:
            CT400CommunicationError: If the query to the device fails.
        """
        handle = self._require_handle("get the number of available detectors")
        result = self.dll.CT400_GetNbDetectors(handle)
        self._check_rc(result, "Failed to get the number of available detectors")
        return result

    def get_CT400_type(self) -> int:
        """
        Gets the specific type identifier of the connected CT400 model.
        According to the header: 0=SMF, 1=PM13, 2=PM15.
        Returns:
            An integer representing the device type.
        Raises:
            CT400CommunicationError: If the query to the device fails.
        """
        handle = self._require_handle("get the CT400 device type")
        result = self.dll.CT400_GetCT400Type(handle)
        self._check_rc(result, "Failed to get the CT400 device type")
        return result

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
        """Configures a laser connected to a specific input port of the CT400.
        Args:
            laser_input: The input port to configure (e.g., `LaserInput.LI_1`).
            enable: `Enable.ENABLE` or `Enable.DISABLE` this laser configuration.
            gpib_address: The GPIB address of the laser source.
            laser_type: The type of the laser source (e.g., `LaserSource.LS_TunicsT100s_HP`).
            min_wavelength: Minimum operating wavelength of the laser in nm.
            max_wavelength: Maximum operating wavelength of the laser in nm.
            speed: Operating speed parameter for the laser (units are laser-dependent).
        Raises:
            CT400CommunicationError: If setting the configuration fails.
        """
        handle = self._require_handle("set laser configuration")
        if not isinstance(laser_input, LaserInput):
            raise TypeError("laser_input must be a LaserInput enum member.")
        if not isinstance(enable, Enable):
            raise TypeError("enable must be Enable.ENABLE or Enable.DISABLE.")
        if not isinstance(laser_type, LaserSource):
            raise TypeError("laser_type must be a LaserSource enum member.")
        validated_gpib = self._validate_c_int32(gpib_address, "gpib_address", min_value=0)
        validated_speed = self._validate_c_int32(speed, "speed", min_value=1)
        validated_min_wl = self._validate_finite_float(min_wavelength, "min_wavelength", min_exclusive=0.0)
        validated_max_wl = self._validate_finite_float(max_wavelength, "max_wavelength", min_exclusive=0.0)
        if validated_min_wl >= validated_max_wl:
            raise ValueError(
                f"min_wavelength ({validated_min_wl}) must be less than max_wavelength ({validated_max_wl})."
            )
        result = self.dll.CT400_SetLaser(
            handle,
            laser_input.value,
            enable.value,
            validated_gpib,
            laser_type.value,
            validated_min_wl,
            validated_max_wl,
            validated_speed,
        )
        self._check_rc(result, f"Failed to set laser configuration for input {laser_input.name}")

    @override
    def cmd_laser(
        self,
        laser_input: LaserInput,
        enable: Enable,
        wavelength: float,
        power: float,
    ) -> None:
        """
        Sends a command to a configured laser, such as setting its wavelength and power.
        """
        handle = self._require_handle("send command to laser")
        if not isinstance(laser_input, LaserInput):
            raise TypeError("laser_input must be a LaserInput enum member.")
        if not isinstance(enable, Enable):
            raise TypeError("enable must be Enable.ENABLE or Enable.DISABLE.")
        validated_wl = self._validate_finite_float(wavelength, "wavelength", min_exclusive=0.0)
        validated_power = self._validate_finite_float(power, "power", min_inclusive=0.0)
        logger.debug(
            f"Executing CmdLaser: Input={laser_input.name}, En={enable.name}, WL={validated_wl}, P={validated_power}"
        )
        result = self.dll.CT400_CmdLaser(
            handle,
            laser_input.value,
            enable.value,
            validated_wl,
            validated_power,
        )
        self._check_rc(result, f"Failed to send command to laser on input {laser_input.name}")

    @override
    def set_sampling_res(self, resolution_pm: int) -> None:
        """
        Configures the sampling resolution for wavelength scans.
        """
        handle = self._require_handle("set sampling resolution")
        validated_res = self._validate_c_uint32(resolution_pm, "resolution_pm", min_value=1)
        result = self.dll.CT400_SetSamplingResolution(handle, validated_res)
        self._check_rc(result, f"Failed to set sample resolution to {validated_res} pm")

    @override
    def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None:
        """
        Configures which detectors are active during a scan.
        """
        handle = self._require_handle("set detector array configuration")
        for arg_name, arg_val in (("det2", det2), ("det3", det3), ("det4", det4), ("ext", ext)):
            if not isinstance(arg_val, Enable):
                raise TypeError(f"{arg_name} must be Enable.ENABLE or Enable.DISABLE.")
        result = self.dll.CT400_SetDetectorArray(handle, det2.value, det3.value, det4.value, ext.value)
        self._check_rc(result, "Failed to set detector array configuration")

    def set_bnc(self, enable: Enable, alpha: float, beta: float, unit: Unit) -> None:
        """
        Configures the external BNC detector input, including scaling and units.
        """
        handle = self._require_handle("set external BNC detector configuration")
        if not isinstance(enable, Enable):
            raise TypeError("enable must be Enable.ENABLE or Enable.DISABLE.")
        if not isinstance(unit, Unit):
            raise TypeError("unit must be a Unit enum member.")
        validated_alpha = self._validate_finite_float(alpha, "alpha")
        validated_beta = self._validate_finite_float(beta, "beta")
        result = self.dll.CT400_SetBNC(handle, enable.value, validated_alpha, validated_beta, unit.value)
        self._check_rc(result, "Failed to set external BNC detector configuration")

    @override
    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        """
        Configures the primary parameters for a wavelength scan.
        """
        handle = self._require_handle("set scan configuration")
        validated_power = self._validate_finite_float(laser_power, "laser_power", min_exclusive=0.0)
        validated_min_wl = self._validate_finite_float(min_wavelength, "min_wavelength", min_exclusive=0.0)
        validated_max_wl = self._validate_finite_float(max_wavelength, "max_wavelength", min_exclusive=0.0)
        if validated_min_wl >= validated_max_wl:
            raise ValueError(
                f"min_wavelength ({validated_min_wl}) must be less than max_wavelength ({validated_max_wl})."
            )
        logger.debug(f"Setting scan: P={validated_power}, MinWL={validated_min_wl}, MaxWL={validated_max_wl}")
        result = self.dll.CT400_SetScan(handle, validated_power, validated_min_wl, validated_max_wl)
        self._check_rc(result, "Failed to set scan configuration")

    @override
    def start_scan(self) -> None:
        """
        Starts the pre-configured wavelength scan. This is a non-blocking call.
        """
        handle = self._require_handle("start scan")
        logger.debug("Starting scan...")
        result = self.dll.CT400_ScanStart(handle)
        self._check_rc(result, "Failed to start scan")
        logger.info("Scan started successfully.")

    @override
    def stop_scan(self) -> None:
        """
        Requests user cancellation through CT400_ScanStop.

        The Programming Guide identifies this with the CT400 GUI Stop button.
        It does not state a general DLL thread-safety/reentrancy guarantee.
        """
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
        """
        Blocks until the scan finishes and returns its raw result and tcError.

        Per the CT400 Programming Guide, zero is success, positive values are
        documented errors/warnings, and negative values are not documented
        ScanWaitEnd outcomes. No running/polling state is implied.
        This implementation creates and manages the ctypes error buffer internally,
        preventing it from leaking into other application layers and mitigating
        the risk of buffer overflows by decoding safely.
        Returns:
            A `ScanWaitResult` containing the raw integer return code and the
            decoded vendor `tcError` string. Unknown return codes are preserved.
        """
        handle = self._require_handle("wait for scan completion")
        # Buffer is now an implementation detail, not part of the interface.
        error_buf = create_string_buffer(self._ERROR_BUFFER_SIZE)  # A reasonable size
        result = int(self.dll.CT400_ScanWaitEnd(handle, error_buf))
        # Safely decode the buffer.
        error_msg = ""
        try:
            # The value attribute is a bytes object, decode it.
            error_msg = error_buf.value.decode("utf-8", errors="ignore").strip("\x00")
        except Exception as e:  # noqa: BLE001  # Preserve fallback for malformed native error buffers.
            logger.error(f"Failed to decode error buffer from CT400_ScanWaitEnd: {e}")
            error_msg = "Could not decode error message from device."
        if result < 0:
            logger.error("CT400_ScanWaitEnd returned undocumented negative code %s: %s", result, error_msg)
        return ScanWaitResult(raw_code=result, error_message=error_msg)

    @override
    def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]:
        """
        Retrieves the resampled wavelength and power data after a scan has completed.
        """
        handle = self._require_handle("retrieve scan data points")
        # Get the number of resampled data points available.
        num_points = int(self.dll.CT400_GetNbDataPointsResampled(handle))
        self._check_rc(num_points, "Failed to get the number of resampled data points")
        if num_points == 0:
            logger.warning("Scan reported 0 resampled data points. Returning empty arrays.")
            return np.empty(0, dtype=float), np.empty((len(dets_used), 0), dtype=float)
        if num_points > self._INT32_MAX:
            raise CT400CommunicationError(f"CT400 reported invalid resampled point count: {num_points}.")
        logger.info(f"Retrieving {num_points} resampled data points.")
        # --- Retrieve Wavelength Data ---
        # Pre-fill with NaN so any short write cannot fabricate 0.0 nm samples,
        # and copy out so the returned NumPy array owns its memory.
        wl_buffer = (c_double * num_points)()
        wl_view = np.ctypeslib.as_array(wl_buffer)
        wl_view.fill(np.nan)
        result = int(self.dll.CT400_ScanGetWavelengthResampledArray(handle, wl_buffer, num_points))
        self._check_rc(result, "Failed to retrieve resampled wavelength data")
        # Gate Q1-D guardrail: accept 0 (success) or num_points (copied count)
        # until physical bench verification confirms CT400_lib.h semantics,
        # while rejecting genuine short reads (0 < rc < num_points) or overcounts.
        if result not in (0, num_points):
            raise CT400CommunicationError(
                f"CT400_ScanGetWavelengthResampledArray returned {result} points, expected {num_points}."
            )
        wavelengths = wl_view.copy()
        # --- Retrieve Power Data for Each Requested Detector ---
        det_pows = np.full((len(dets_used), num_points), np.nan, dtype=float)
        for i, det in enumerate(dets_used):
            # Allocate a fresh NaN-filled buffer per detector to prevent
            # cross-channel leakage on any short read.
            pow_buffer = (c_double * num_points)()
            pow_view = np.ctypeslib.as_array(pow_buffer)
            pow_view.fill(np.nan)
            result_det = int(
                self.dll.CT400_ScanGetDetectorResampledArray(
                    handle,
                    det.value,
                    pow_buffer,
                    num_points,
                )
            )
            self._check_rc(result_det, f"Failed to get resampled data for detector {det.name}")
            if result_det not in (0, num_points):
                raise CT400CommunicationError(
                    f"CT400_ScanGetDetectorResampledArray({det.name}) returned {result_det} points, expected {num_points}."
                )
            det_pows[i, :] = pow_view
        return wavelengths, det_pows

    @override
    def get_output_power_resampled(self, num_points: int) -> np.ndarray:
        """Retrieve the CT400's scan-resampled 'Power out' channel.

        The native values are returned unchanged. The current dBm label is
        provisional pending verification on the laboratory instrument.
        """
        handle = self._require_handle("retrieve output power")
        if isinstance(num_points, bool) or not isinstance(num_points, (int, np.integer)):
            raise TypeError(f"num_points must be an integer, got {type(num_points).__name__}.")
        count = int(num_points)
        if count < 0:
            raise ValueError("num_points must be non-negative")
        if count > self._INT32_MAX:
            raise ValueError(f"num_points must be at most {self._INT32_MAX}, got {count}.")
        if count == 0:
            return np.empty(0, dtype=float)
        buffer = (c_double * count)()
        buf_view = np.ctypeslib.as_array(buffer)
        buf_view.fill(np.nan)
        returned = int(self.dll.CT400_ScanGetPowerResampledArray(handle, buffer, count))
        self._check_rc(returned, "Failed to retrieve resampled CT400 output power")
        # Gate Q1-D guardrail: accept 0 (success) or count (copied count)
        # until physical bench verification confirms CT400_lib.h semantics,
        # while rejecting genuine short reads (0 < rc < count) or overcounts.
        if returned not in (0, count):
            raise CT400CommunicationError(
                f"CT400_ScanGetPowerResampledArray returned {returned} points, expected {count}."
            )
        return buf_view.copy()

    @override
    def get_all_powers(self) -> PowerData:
        """
        Reads the instantaneous power values from all configured detectors.
        """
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
        """
        Saves the scan wavelength sync file using the CT400 DLL.

        Parameters
        ----------
        path : str | Path
            The desired file path for the output file.

        Returns
        -------
        Path
            The actual file path written (may differ if the DLL modifies it).
        """
        handle = self._require_handle("save the wavelength sync file")

        resolved_path = Path(path).resolve()
        encoded_path = str(resolved_path).encode("utf-8")
        # Reserve the final byte for the mandatory C NUL terminator.
        if len(encoded_path) >= self._SYNC_PATH_BUFFER_SIZE:
            raise ValueError(
                f"Wavelength sync file path exceeds {self._SYNC_PATH_BUFFER_SIZE - 1}-byte buffer limit "
                f"({len(encoded_path)} bytes)."
            )
        logger.debug(f"Saving scan wavelength sync file to {resolved_path}")

        # Convert to mutable C buffer (in/out string) with guaranteed trailing NUL.
        path_buffer = ctypes.create_string_buffer(encoded_path, self._SYNC_PATH_BUFFER_SIZE)

        result = self.dll.CT400_ScanSaveWavelengthSyncFile(ctypes.c_uint64(handle), path_buffer)

        self._check_rc(result, "Failed to save scan wavelength sync file")

        # Extract possibly modified path
        saved_path = path_buffer.value.decode("utf-8")
        logger.debug(f"Scan wavelength sync file saved at {saved_path}")

        return Path(saved_path)

    @override
    def set_external_synchronization(self, enable: Enable) -> None:
        """Configure the CT400 DLL's external synchronization output.

        The uploaded legacy CT400 driver declares the vendor ABI as
        (uint64 handle, int32 Enable) -> int32. This controls the CT400
        synchronization output, NOT the laser or PM5020 input.

        Merely exposing this method does not enable any output. Trigger
        electrical/edge semantics still require a separate lab check.
        """
        if not isinstance(enable, Enable):
            raise TypeError("enable must be Enable.ENABLE or Enable.DISABLE")
        handle = self._require_handle("configure CT400 external synchronization")
        logger.info("Setting CT400 external synchronization to %s.", enable.name)
        result = self.dll.CT400_SetExternalSynchronization(handle, enable.value)
        if result != 0:
            raise CT400CommunicationError(
                f"CT400_SetExternalSynchronization({enable.name}) failed (raw return code: {result})."
            )

    @override
    def close(self) -> None:
        """
        Closes the native CT400 connection and releases its allocated resources.

        Callers are responsible for placing any commanded laser input into the
        desired state before calling close(). The vendor documentation does
        not describe CT400_Close as a laser-disable operation. This method is
        idempotent; it is safe to call multiple times.
        """
        if self.handle is not None:
            logger.info(f"Closing connection to CT400 (Handle: {self.handle})...")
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

        # Do not delete self.dll, just in case something calls after close.
        # Python's garbage collector will handle it when the object is destroyed.

    def __enter__(self) -> Self:
        """Allows the CT400 class to be used as a context manager."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Release native resources; context exit does not control laser state."""
        self.close()

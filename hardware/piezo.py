"""Thorlabs MDT69xB piezo controller wrapper with safety bounds and DLL locking."""

from __future__ import annotations

import logging
import math
from ctypes import POINTER, WinDLL, byref, c_char_p, c_double, c_int, create_string_buffer
from pathlib import Path
from threading import RLock
from typing import Any, ClassVar, override

import serial.tools.list_ports

from hardware.interfaces import AbstractPiezo

logger = logging.getLogger("LabApp.Piezo")

_VALID_AXES = frozenset({"x", "y", "z"})
_LIST_BUFFER_SIZE = 10240
_ID_BUFFER_SIZE = 256


class PiezoError(Exception):
    """Base error raised for piezo controller operations."""


class PiezoConnectionError(PiezoError):
    """Raised when piezo connection, identification, or disconnected access fails."""


def validate_piezo_axis(axis: str) -> str:
    """Validate and normalize a piezo axis name to 'x', 'y', or 'z'."""
    normalized = axis.strip().lower() if isinstance(axis, str) else ""
    if normalized not in _VALID_AXES:
        raise ValueError(f"Invalid piezo axis {axis!r}; expected one of 'x', 'y', or 'z'.")
    return normalized


def validate_finite_piezo_real(value: float, *, name: str) -> float:
    """Reject booleans, non-numbers, and NaN/Inf values before any hardware I/O."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite real number, got {value!r}.")
    return float(value)


def validate_piezo_connect_args(port: str, baud_rate: int = 115200, timeout: int = 3) -> tuple[str, int, int]:
    """Validate Piezo connect() arguments before acquiring locks or invoking DLL Open()."""
    if not isinstance(port, str) or not port.strip() or "\0" in port:
        raise ValueError(f"port must be a non-empty string without NUL characters, got {port!r}.")
    if isinstance(baud_rate, bool) or not isinstance(baud_rate, int) or baud_rate <= 0:
        raise ValueError(f"baud_rate must be a positive integer, got {baud_rate!r}.")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise ValueError(f"timeout must be a positive integer, got {timeout!r}.")
    return port, baud_rate, timeout


_validate_axis = validate_piezo_axis
_validate_finite_real = validate_finite_piezo_real


def _decode_id_buffer(buffer: Any) -> str:
    """Safely decode a bounded ctypes char buffer returned by MDT GetId()."""
    raw = bytes(buffer.value[:_ID_BUFFER_SIZE])
    return raw.decode("utf-8", errors="replace").strip()


class PiezoController(AbstractPiezo):
    _dll_cache: ClassVar[dict[Path, Any]] = {}
    _dll_io_lock: ClassVar[RLock] = RLock()
    _primed_dlls: ClassVar[dict[Path | None, Any]] = {}
    VOLTS_PER_NM: ClassVar[float] = 0.0037

    def __init__(self, dll_path: Path, volts_per_nm: float | None = None):
        if volts_per_nm is None:
            self.volts_per_nm: float = float(self.VOLTS_PER_NM)
        else:
            validated_scale = _validate_finite_real(volts_per_nm, name="volts_per_nm")
            if validated_scale <= 0.0:
                raise ValueError(f"volts_per_nm must be strictly positive, got {volts_per_nm!r}.")
            self.volts_per_nm = validated_scale

        resolved_path, dll = self._load_or_get_dll(dll_path)

        self._dll: Any = dll
        self._dll_path: Path | None = resolved_path
        self.hdl: int | None = None
        self.port: str | None = None
        self.device_id: str | None = None
        # Passive identity resolution selects this port without opening it.
        self.discovered_port: str | None = None

    @classmethod
    def _load_or_get_dll(cls, dll_path: Path) -> tuple[Path, Any]:
        resolved_path = Path(dll_path).resolve()
        with cls._dll_io_lock:
            dll = cls._dll_cache.get(resolved_path)
            if dll is None:
                if not resolved_path.is_file():
                    raise FileNotFoundError(f"Piezo DLL not found at: {dll_path}")
                try:
                    dll = WinDLL(str(resolved_path))
                    cls._configure_func_signatures(dll)
                except OSError as e:
                    raise PiezoError(f"Failed to load Piezo DLL from {dll_path}: {e}") from e
                cls._dll_cache[resolved_path] = dll
        return resolved_path, dll

    @staticmethod
    def _configure_func_signatures(dll: Any) -> None:
        if not getattr(dll, "signatures_configured", False):
            dll.List.argtypes = [c_char_p, c_int]
            dll.List.restype = c_int

            dll.Open.argtypes = [c_char_p, c_int, c_int]
            dll.Open.restype = c_int

            dll.Close.argtypes = [c_int]
            dll.Close.restype = c_int
            dll.GetId.argtypes = [c_int, c_char_p]
            dll.GetId.restype = c_int
            dll.GetXAxisMaxVoltage.argtypes = [c_int, POINTER(c_double)]
            dll.GetXAxisMaxVoltage.restype = c_int
            dll.GetYAxisMaxVoltage.argtypes = [c_int, POINTER(c_double)]
            dll.GetYAxisMaxVoltage.restype = c_int
            dll.GetZAxisMaxVoltage.argtypes = [c_int, POINTER(c_double)]
            dll.GetZAxisMaxVoltage.restype = c_int
            dll.GetXAxisMinVoltage.argtypes = [c_int, POINTER(c_double)]
            dll.GetXAxisMinVoltage.restype = c_int
            dll.GetYAxisMinVoltage.argtypes = [c_int, POINTER(c_double)]
            dll.GetYAxisMinVoltage.restype = c_int
            dll.GetZAxisMinVoltage.argtypes = [c_int, POINTER(c_double)]
            dll.GetZAxisMinVoltage.restype = c_int
            dll.GetXAxisVoltage.argtypes = [c_int, POINTER(c_double)]
            dll.GetXAxisVoltage.restype = c_int
            dll.SetXAxisVoltage.argtypes = [c_int, c_double]
            dll.SetXAxisVoltage.restype = c_int
            dll.GetYAxisVoltage.argtypes = [c_int, POINTER(c_double)]
            dll.GetYAxisVoltage.restype = c_int
            dll.SetYAxisVoltage.argtypes = [c_int, c_double]
            dll.SetYAxisVoltage.restype = c_int
            dll.GetZAxisVoltage.argtypes = [c_int, POINTER(c_double)]
            dll.GetZAxisVoltage.restype = c_int
            dll.SetZAxisVoltage.argtypes = [c_int, c_double]
            dll.SetZAxisVoltage.restype = c_int
            dll.signatures_configured = True

    def _read_axis_voltage(self, axis: str, *, dll_suffix: str, label: str) -> float:
        norm_axis = _validate_axis(axis)
        with PiezoController._dll_io_lock:
            if not self.is_connected():
                raise PiezoConnectionError("Not connected")
            voltage = c_double(0.0)
            func = getattr(self._dll, f"Get{norm_axis.upper()}Axis{dll_suffix}")
            rc = func(self.hdl, byref(voltage))
            if rc < 0:
                raise PiezoError(f"{label} failed for axis {norm_axis} with code {rc}")
            if not math.isfinite(voltage.value):
                raise PiezoError(f"{label} returned non-finite value {voltage.value!r} for axis {norm_axis}")
            return float(voltage.value)

    @override
    def get_max_voltage(self, axis: str) -> float:
        """Gets the maximum voltage for a specific axis ('x', 'y', or 'z')."""
        return self._read_axis_voltage(axis, dll_suffix="MaxVoltage", label="GetMaxVoltage")

    @override
    def get_min_voltage(self, axis: str) -> float:
        """Gets the minimum voltage for a specific axis ('x', 'y', or 'z')."""
        return self._read_axis_voltage(axis, dll_suffix="MinVoltage", label="GetMinVoltage")

    @staticmethod
    def find_devices(dll_path: Path) -> list[str]:
        """
        Legacy active COM-port prober (deprecated; prefer passive hardware.piezo_ports).
        Serialized under _dll_io_lock and keyed by resolved dll_path.
        """
        logger.warning(
            "PiezoController.find_devices() actively probes COM ports and is deprecated; "
            "prefer passive discovery via hardware.piezo_ports."
        )
        resolved_path = Path(dll_path).resolve()
        if resolved_path not in PiezoController._dll_cache and not resolved_path.is_file():
            logger.error("Cannot find devices; DLL not found at %s", dll_path)
            return []

        _, dll = PiezoController._load_or_get_dll(dll_path)

        with PiezoController._dll_io_lock:
            logger.info("Calling DLL's List function to prime the driver...")
            list_buffer = create_string_buffer(_LIST_BUFFER_SIZE)
            num_devices_from_list = dll.List(list_buffer, _LIST_BUFFER_SIZE)
            logger.info(
                "DLL List function returned %s devices with raw string: %s",
                num_devices_from_list,
                list_buffer.value.decode("utf-8", errors="replace"),
            )

            available_ports = [port.device for port in serial.tools.list_ports.comports()]
            logger.info("Scanning available system COM ports: %s", available_ports)

            found_devices: list[str] = []
            for port in available_ports:
                hdl = dll.Open(port.encode("utf-8"), 115200, 1)
                if hdl >= 0:
                    logger.info(
                        "Successfully opened device on %s with handle %d. This is a Piezo Controller.", port, hdl
                    )
                    found_devices.append(port)
                    close_rc = dll.Close(hdl)
                    if close_rc != 0:
                        logger.warning(
                            "Piezo Close() during find_devices failed on %s (handle %d) with code %d.",
                            port,
                            hdl,
                            close_rc,
                        )
                else:
                    logger.debug("Port %s is not a Piezo Controller. Open failed with code %d.", port, hdl)

        if not found_devices:
            logger.warning(
                "Could not open any COM ports via the DLL. This could be a driver issue or a permissions problem."
            )
        else:
            logger.info("Confirmed Piezo controllers on ports: %s", found_devices)

        return found_devices

    def _close_handle_best_effort(self, handle: int, port: str) -> None:
        """Close an already-opened handle during a failed connect() without masking the primary error."""
        try:
            close_rc = self._dll.Close(handle)
        except Exception:
            logger.exception("Piezo Close() raised while rolling back failed connect on %s (handle %d).", port, handle)
            return
        if close_rc != 0:
            logger.error(
                "Piezo Close() failed while rolling back failed connect on %s (handle %d) with code %d.",
                port,
                handle,
                close_rc,
            )

    @override
    def connect(self, port: str, baud_rate: int = 115200, timeout: int = 3) -> None:
        # Validate arguments before acquiring the shared DLL lock or calling Open().
        port, baud_rate, timeout = validate_piezo_connect_args(port, baud_rate, timeout)
        # Physical qualification on COM3: the vendor DLL's first Open returned
        # -1 without List, but List -> Open returned handle 0 (success). Keep
        # startup discovery passive and prime *only* on explicit Connect.
        # Both GUI piezo actions may run on separate QThreadPool workers;
        # serialize DLL initialization, handle acquisition, and GetId verification.
        with PiezoController._dll_io_lock:
            if self.is_connected():
                self.disconnect()

            cache_key = getattr(self, "_dll_path", None)
            if PiezoController._primed_dlls.get(cache_key) is not self._dll:
                buffer = create_string_buffer(_LIST_BUFFER_SIZE)
                count = self._dll.List(buffer, len(buffer))
                if count < 0:
                    raise PiezoConnectionError(f"Piezo DLL List failed before Connect with error code: {count}.")
                PiezoController._primed_dlls[cache_key] = self._dll
                logger.info("Piezo DLL initialized by explicit Connect; List reported %d device(s).", count)

            handle = self._dll.Open(port.encode("utf-8"), baud_rate, timeout)
            if handle < 0:
                raise PiezoConnectionError(f"Failed to connect to Piezo on {port}. DLL error code: {handle}.")

            id_buffer = create_string_buffer(_ID_BUFFER_SIZE)
            try:
                id_rc = self._dll.GetId(handle, id_buffer)
            except Exception as exc:
                self._close_handle_best_effort(handle, port)
                raise PiezoConnectionError(f"Piezo GetId verification failed on {port}: {exc}") from exc

            if id_rc < 0:
                self._close_handle_best_effort(handle, port)
                raise PiezoConnectionError(f"Piezo GetId verification failed on {port} with DLL error code: {id_rc}.")

            device_id = _decode_id_buffer(id_buffer)
            if not device_id or not any(ch.isalnum() for ch in device_id):
                self._close_handle_best_effort(handle, port)
                raise PiezoConnectionError(
                    f"Piezo GetId verification on {port} returned an invalid or empty device ID: {device_id!r}."
                )

            if "mdt" not in device_id.lower() and "thorlabs" not in device_id.lower():
                logger.warning("Piezo GetId on %s returned unexpected identity string: %r", port, device_id)

            self.port = port
            self.hdl = handle
            self.device_id = device_id
            logger.info("Successfully connected to Piezo on %s with handle %d (ID: %s)", port, handle, device_id)

    @override
    def disconnect(self) -> None:
        with PiezoController._dll_io_lock:
            hdl = self.hdl
            port = self.port
            if hdl is None:
                self.port = None
                self.device_id = None
                return

            logger.info("Disconnecting from Piezo on port %s...", port)
            try:
                rc = self._dll.Close(hdl)
            finally:
                self.hdl = None
                self.port = None
                self.device_id = None

            if rc != 0:
                logger.error("Piezo Close() failed on port %s (handle %d) with return code %d.", port, hdl, rc)
                raise PiezoError(f"Failed to close Piezo on {port} (handle {hdl}). DLL error code: {rc}")

    @override
    def is_connected(self) -> bool:
        return self.hdl is not None

    @override
    def get_id(self) -> str:
        with PiezoController._dll_io_lock:
            if not self.is_connected():
                raise PiezoConnectionError("Device not connected.")
            buffer = create_string_buffer(_ID_BUFFER_SIZE)
            rc = self._dll.GetId(self.hdl, buffer)
            if rc < 0:
                raise PiezoError(f"GetId failed with code {rc}")
            return _decode_id_buffer(buffer)

    @override
    def get_voltage(self, axis: str) -> float:
        return self._read_axis_voltage(axis, dll_suffix="Voltage", label="GetVoltage")

    @override
    def set_voltage(self, axis: str, voltage: float) -> None:
        norm_axis = _validate_axis(axis)
        voltage_f = _validate_finite_real(voltage, name=f"Voltage for axis '{norm_axis}'")
        with PiezoController._dll_io_lock:
            if not self.is_connected():
                raise PiezoConnectionError("Not connected")

            min_v = self.get_min_voltage(norm_axis)
            max_v = self.get_max_voltage(norm_axis)
            if min_v > max_v:
                raise PiezoError(f"Invalid voltage limits for axis {norm_axis}: [{min_v}, {max_v}]")

            clamped_voltage = max(min_v, min(max_v, voltage_f))
            if abs(clamped_voltage - voltage_f) > 1e-9:
                logger.warning(
                    "Voltage for axis %s out of range. Commanded: %.3fV, Clamped to: %.3fV",
                    norm_axis,
                    voltage_f,
                    clamped_voltage,
                )

            func = getattr(self._dll, f"Set{norm_axis.upper()}AxisVoltage")
            rc = func(self.hdl, c_double(clamped_voltage))
            if rc < 0:
                raise PiezoError(f"SetVoltage failed for axis {norm_axis} with code {rc}")

    @override
    def move_nm(self, axis: str, distance_nm: float) -> None:
        norm_axis = _validate_axis(axis)
        distance_f = _validate_finite_real(distance_nm, name=f"Distance (nm) for axis '{norm_axis}'")
        scale = getattr(self, "volts_per_nm", self.VOLTS_PER_NM)
        with PiezoController._dll_io_lock:
            current_voltage = self.get_voltage(norm_axis)
            new_voltage = current_voltage + (distance_f * scale)
            self.set_voltage(norm_axis, new_voltage)

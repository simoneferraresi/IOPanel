"""Deterministic, driver-free 3-axis piezo simulator matching PiezoController's contract."""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import ClassVar, TypedDict, Unpack, override

from hardware.interfaces import AbstractPiezo
from hardware.piezo import (
    PiezoConnectionError,
    PiezoError,
    validate_finite_piezo_real,
    validate_piezo_axis,
    validate_piezo_connect_args,
)

logger = logging.getLogger("LabApp.DummyPiezo")

_AXES: tuple[str, str, str] = ("x", "y", "z")


def _coerce_axis_map(
    values: float | Mapping[str, float],
    *,
    name: str,
    default_value: float | None = None,
) -> dict[str, float]:
    """Expand a scalar or axis mapping into validated finite float entries for x/y/z."""
    if isinstance(values, Mapping):
        result: dict[str, float] = {}
        for raw_axis, raw_value in values.items():
            axis = validate_piezo_axis(raw_axis)
            result[axis] = validate_finite_piezo_real(raw_value, name=f"{name}[{axis!r}]")
        for axis in _AXES:
            if axis not in result:
                if default_value is None:
                    raise ValueError(f"{name} mapping must provide axis {axis!r}.")
                result[axis] = default_value
        return result
    scalar = validate_finite_piezo_real(values, name=name)
    return {axis: scalar for axis in _AXES}


def _coerce_voltage_bounds(
    min_voltage: float | Mapping[str, float],
    max_voltage: float | Mapping[str, float],
) -> tuple[dict[str, float], dict[str, float]]:
    """Validate axis voltage limits and ensure min <= max on every axis."""
    min_map = _coerce_axis_map(min_voltage, name="min_voltage")
    max_map = _coerce_axis_map(max_voltage, name="max_voltage")
    for axis in _AXES:
        if min_map[axis] > max_map[axis]:
            raise ValueError(f"Invalid voltage limits for axis {axis!r}: min {min_map[axis]} > max {max_map[axis]}.")
    return min_map, max_map


def _coerce_initial_voltages(
    initial_voltage: float | Mapping[str, float],
    min_map: Mapping[str, float],
    max_map: Mapping[str, float],
) -> dict[str, float]:
    """Validate scalar or per-axis initial voltages against axis [min, max] bounds."""
    if isinstance(initial_voltage, Mapping):
        init_map: dict[str, float] = {}
        for raw_axis, raw_value in initial_voltage.items():
            axis = validate_piezo_axis(raw_axis)
            init_map[axis] = validate_finite_piezo_real(raw_value, name=f"initial_voltage[{axis!r}]")
        for axis in _AXES:
            init_map.setdefault(axis, 0.5 * (min_map[axis] + max_map[axis]))
    else:
        init_map = _coerce_axis_map(initial_voltage, name="initial_voltage")

    for axis in _AXES:
        if not (min_map[axis] <= init_map[axis] <= max_map[axis]):
            raise ValueError(
                f"initial_voltage for axis {axis!r} ({init_map[axis]}) must lie within "
                f"[{min_map[axis]}, {max_map[axis]}]."
            )
    return init_map


@dataclass(frozen=True, slots=True)
class DummyPiezoOptions:
    """Configuration options for ``DummyPiezo``."""

    min_voltage: float | Mapping[str, float] = 0.0
    max_voltage: float | Mapping[str, float] = 75.0
    initial_voltage: float | Mapping[str, float] = 37.5
    volts_per_nm: float | None = None
    device_id: str = "THORLABS MDT693B SIMULATED"
    fail_operations: Iterable[str] | None = None
    connected: bool = False
    port: str | None = None


class DummyPiezoKwargs(TypedDict, total=False):
    """Keyword arguments accepted by ``DummyPiezo.__init__``."""

    min_voltage: float | Mapping[str, float]
    max_voltage: float | Mapping[str, float]
    initial_voltage: float | Mapping[str, float]
    volts_per_nm: float | None
    device_id: str
    fail_operations: Iterable[str] | None
    connected: bool
    port: str | None


def _resolve_dummy_piezo_options(
    options: DummyPiezoOptions | None,
    kwargs: DummyPiezoKwargs,
) -> DummyPiezoOptions:
    if options is not None and kwargs:
        raise TypeError("Pass either options or keyword arguments, not both")
    return options if options is not None else DummyPiezoOptions(**kwargs)


class DummyPiezo(AbstractPiezo):
    """Repeatable, thread-safe 3-axis piezo simulator for offline use and tests.

    Mirrors :class:`hardware.piezo.PiezoController` validation order, error
    types (:class:`PiezoConnectionError`, :class:`PiezoError`, ``ValueError``),
    clamping warnings, and connection attributes (``hdl``, ``port``,
    ``device_id``, ``discovered_port``, ``volts_per_nm``) without loading any
    vendor DLL or opening COM ports.
    """

    VOLTS_PER_NM: ClassVar[float] = AbstractPiezo.VOLTS_PER_NM

    def __init__(
        self,
        *,
        options: DummyPiezoOptions | None = None,
        **kwargs: Unpack[DummyPiezoKwargs],
    ) -> None:
        opts = _resolve_dummy_piezo_options(options, kwargs)
        if opts.volts_per_nm is None:
            self.volts_per_nm: float = float(self.VOLTS_PER_NM)
        else:
            validated_scale = validate_finite_piezo_real(opts.volts_per_nm, name="volts_per_nm")
            if validated_scale <= 0.0:
                raise ValueError(f"volts_per_nm must be strictly positive, got {opts.volts_per_nm!r}.")
            self.volts_per_nm = validated_scale

        if (
            not isinstance(opts.device_id, str)
            or not opts.device_id.strip()
            or not any(ch.isalnum() for ch in opts.device_id)
        ):
            raise ValueError(f"device_id must be a non-empty alphanumeric string, got {opts.device_id!r}.")
        self._configured_device_id: str = opts.device_id.strip()

        min_map, max_map = _coerce_voltage_bounds(opts.min_voltage, opts.max_voltage)
        init_map = _coerce_initial_voltages(opts.initial_voltage, min_map, max_map)

        self._min_voltages: dict[str, float] = min_map
        self._max_voltages: dict[str, float] = max_map
        self._voltages: dict[str, float] = init_map
        self._fail_operations: set[str] = set(opts.fail_operations or ())
        self._lock = threading.RLock()
        self._next_handle: int = 0

        self.hdl: int | None = None
        self.port: str | None = None
        self.device_id: str | None = None
        self.discovered_port: str | None = None
        self.voltage_history: list[tuple[str, float, float]] = []

        if opts.connected:
            self.connect(opts.port if opts.port is not None else "SIM_PIEZO")

    @property
    @override
    def is_simulated(self) -> bool:
        return True

    def set_fail_operations(self, operations: Iterable[str]) -> None:
        """Simulator-only fault-injection configuration."""
        with self._lock:
            self._fail_operations = set(operations)

    def set_voltage_limits(self, axis: str, min_voltage: float, max_voltage: float) -> None:
        """Simulator-only axis limit override (including inverted limits for error tests)."""
        norm_axis = validate_piezo_axis(axis)
        min_v = validate_finite_piezo_real(min_voltage, name=f"min_voltage[{norm_axis!r}]")
        max_v = validate_finite_piezo_real(max_voltage, name=f"max_voltage[{norm_axis!r}]")
        with self._lock:
            self._min_voltages[norm_axis] = min_v
            self._max_voltages[norm_axis] = max_v

    @override
    def connect(self, port: str, baud_rate: int = 115200, timeout: int = 3) -> None:
        port, _, _ = validate_piezo_connect_args(port, baud_rate, timeout)

        with self._lock:
            if self.is_connected():
                self.disconnect()
            if "connect" in self._fail_operations or "open" in self._fail_operations:
                raise PiezoConnectionError(f"Simulated Piezo connect failure on {port}.")
            if "get_id" in self._fail_operations or "connect_get_id" in self._fail_operations:
                raise PiezoConnectionError(f"Simulated Piezo GetId verification failed on {port}.")

            handle = self._next_handle
            self._next_handle += 1
            self.hdl = handle
            self.port = port
            self.device_id = self._configured_device_id
            logger.info("Connected to deterministic DummyPiezo on %s (handle=%d, ID=%s).", port, handle, self.device_id)

    @override
    def disconnect(self) -> None:
        with self._lock:
            hdl = self.hdl
            port = self.port
            if hdl is None:
                self.port = None
                self.device_id = None
                return
            try:
                should_fail = "disconnect" in self._fail_operations or "close" in self._fail_operations
            finally:
                self.hdl = None
                self.port = None
                self.device_id = None
            if should_fail:
                raise PiezoError(f"Simulated Piezo close failure on {port} (handle {hdl}).")
            logger.info("Disconnected from DummyPiezo on %s.", port)

    @override
    def is_connected(self) -> bool:
        with self._lock:
            return self.hdl is not None

    @override
    def get_id(self) -> str:
        with self._lock:
            if not self.is_connected():
                raise PiezoConnectionError("Device not connected.")
            if "get_id" in self._fail_operations:
                raise PiezoError("Simulated Piezo GetId failure.")
            assert self.device_id is not None
            return self.device_id

    @override
    def get_min_voltage(self, axis: str) -> float:
        norm_axis = validate_piezo_axis(axis)
        with self._lock:
            if not self.is_connected():
                raise PiezoConnectionError("Not connected")
            if "get_min_voltage" in self._fail_operations:
                raise PiezoError(f"Simulated GetMinVoltage failure for axis {norm_axis}.")
            value = self._min_voltages[norm_axis]
            if not math.isfinite(value):
                raise PiezoError(f"GetMinVoltage returned non-finite value {value!r} for axis {norm_axis}")
            return float(value)

    @override
    def get_max_voltage(self, axis: str) -> float:
        norm_axis = validate_piezo_axis(axis)
        with self._lock:
            if not self.is_connected():
                raise PiezoConnectionError("Not connected")
            if "get_max_voltage" in self._fail_operations:
                raise PiezoError(f"Simulated GetMaxVoltage failure for axis {norm_axis}.")
            value = self._max_voltages[norm_axis]
            if not math.isfinite(value):
                raise PiezoError(f"GetMaxVoltage returned non-finite value {value!r} for axis {norm_axis}")
            return float(value)

    @override
    def get_voltage(self, axis: str) -> float:
        norm_axis = validate_piezo_axis(axis)
        with self._lock:
            if not self.is_connected():
                raise PiezoConnectionError("Not connected")
            if "get_voltage" in self._fail_operations:
                raise PiezoError(f"Simulated GetVoltage failure for axis {norm_axis}.")
            value = self._voltages[norm_axis]
            if not math.isfinite(value):
                raise PiezoError(f"GetVoltage returned non-finite value {value!r} for axis {norm_axis}")
            return float(value)

    @override
    def set_voltage(self, axis: str, voltage: float) -> None:
        norm_axis = validate_piezo_axis(axis)
        voltage_f = validate_finite_piezo_real(voltage, name=f"Voltage for axis '{norm_axis}'")
        with self._lock:
            if not self.is_connected():
                raise PiezoConnectionError("Not connected")

            min_v = self.get_min_voltage(norm_axis)
            max_v = self.get_max_voltage(norm_axis)
            if min_v > max_v:
                raise PiezoError(f"Invalid voltage limits for axis {norm_axis}: [{min_v}, {max_v}]")

            clamped_voltage = max(min_v, min(max_v, voltage_f))
            if abs(clamped_voltage - voltage_f) > 1e-9:
                logger.warning(
                    "Simulated voltage for axis %s out of range. Commanded: %.3fV, Clamped to: %.3fV",
                    norm_axis,
                    voltage_f,
                    clamped_voltage,
                )

            if "set_voltage" in self._fail_operations:
                raise PiezoError(f"Simulated SetVoltage failure for axis {norm_axis}.")

            self._voltages[norm_axis] = clamped_voltage
            self.voltage_history.append((norm_axis, voltage_f, clamped_voltage))

    @override
    def move_nm(self, axis: str, distance_nm: float) -> None:
        norm_axis = validate_piezo_axis(axis)
        distance_f = validate_finite_piezo_real(distance_nm, name=f"Distance (nm) for axis '{norm_axis}'")
        scale = getattr(self, "volts_per_nm", self.VOLTS_PER_NM)
        with self._lock:
            current_voltage = self.get_voltage(norm_axis)
            new_voltage = current_voltage + (distance_f * scale)
            self.set_voltage(norm_axis, new_voltage)

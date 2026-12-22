"""Deterministic, hardware-independent IPG EDFA simulator (read-only M1)."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Self, TypedDict, Unpack, override

from hardware.edfa_types import (
    CONFIGURATION_CONSISTENCY_BITS,
    LINEAR_DARK_OFFSET_FLOOR_MW,
    TELEMETRY_CONSISTENCY_BITS,
    EDFACommunicationError,
    EDFAConfiguration,
    EDFAOpticalPower,
    EDFAProtocolError,
    EDFAState,
    EDFAStateError,
    EDFAStatus,
    EDFATelemetry,
    PowerUnit,
)
from hardware.interfaces import AbstractEDFA

_DEFAULT_STATUS = (1 << 0) | (1 << 21) | (1 << 22)  # APC selected, monitors available; emission not inferred.


@dataclass(frozen=True, slots=True)
class DummyEDFAOptions:
    """Configuration options for ``DummyEDFA``."""

    status_word: int = _DEFAULT_STATUS
    fail_operations: set[str] | None = None
    identity: str = "IPG,EAD-2K-C,SIMULATED"
    output_off: bool = False
    input_dark_offset_mw: float | None = None
    mid_snapshot_status_word: int | None = None
    mid_snapshot_hook: Callable[[], None] | None = None


class DummyEDFAKwargs(TypedDict, total=False):
    """Keyword arguments accepted by ``DummyEDFA.__init__``."""

    status_word: int
    fail_operations: set[str] | None
    identity: str
    output_off: bool
    input_dark_offset_mw: float | None
    mid_snapshot_status_word: int | None
    mid_snapshot_hook: Callable[[], None] | None


class DummyEDFA(AbstractEDFA):
    """Simulates *queries* only; deliberately has no emission/setpoint API.

    set_status_word() supports deterministic fault injection in tests. A
    successful close only releases simulated resources, never proves optical
    emission stopped on a physical device.
    """

    def __init__(
        self,
        *,
        options: DummyEDFAOptions | None = None,
        **kwargs: Unpack[DummyEDFAKwargs],
    ) -> None:
        if options is not None and kwargs:
            raise TypeError("Pass either options or keyword arguments, not both")
        opts = options if options is not None else DummyEDFAOptions(**kwargs)
        if not isinstance(opts.output_off, bool):
            raise TypeError("output_off must be a bool")
        if opts.mid_snapshot_hook is not None and not callable(opts.mid_snapshot_hook):
            raise TypeError("mid_snapshot_hook must be callable or None")
        self._status = EDFAStatus(opts.status_word)
        self._fail_operations = set(opts.fail_operations or ())
        self._identity = opts.identity
        self._output_off = opts.output_off
        self._input_dark_offset_mw = self._validate_dark_offset(opts.input_dark_offset_mw)
        self._pending_mid_snapshot_status: EDFAStatus | None = (
            EDFAStatus(opts.mid_snapshot_status_word) if opts.mid_snapshot_status_word is not None else None
        )
        self._mid_snapshot_hook = opts.mid_snapshot_hook
        self._state = EDFAState.DISCONNECTED
        self._lock = threading.RLock()

    @staticmethod
    def _validate_dark_offset(offset_mw: float | None) -> float | None:
        if offset_mw is None:
            return None
        if type(offset_mw) is bool or not isinstance(offset_mw, (int, float)):
            raise TypeError("input_dark_offset_mw must be a finite negative float or None")
        value = float(offset_mw)
        if not math.isfinite(value) or value >= 0.0 or value < LINEAR_DARK_OFFSET_FLOOR_MW:
            raise ValueError(f"input_dark_offset_mw must be in [{LINEAR_DARK_OFFSET_FLOOR_MW}, 0.0); got {offset_mw!r}")
        return value

    @property
    @override
    def is_simulated(self) -> bool:
        return True

    @property
    @override
    def state(self) -> EDFAState:
        with self._lock:
            return self._state

    @override
    def is_connected(self) -> bool:
        return self.state is not EDFAState.DISCONNECTED

    @override
    def connect(self) -> None:
        with self._lock:
            if self._state is not EDFAState.DISCONNECTED:
                raise EDFAStateError("EDFA simulator must be disconnected before connecting")
            self._fail("connect")
            self._state = EDFAState.IDLE

    @override
    def identify(self) -> str:
        with self._lock:
            self._require_idle()
            self._fail("identify")
            return self._identity

    @override
    def read_telemetry(self) -> EDFATelemetry:
        with self._lock:
            self._require_idle()
            self._fail("read_telemetry")
            status = self._status
            unit = PowerUnit.DBM if status.logarithmic_power_units else PowerUnit.W
            input_unit = PowerUnit.DBM if status.logarithmic_power_units else PowerUnit.MW
            if self._output_off:
                output_power: EDFAOpticalPower | None = None
                output_non_numeric_reply: str | None = "Off"
            else:
                output_power = EDFAOpticalPower(-60.0 if unit is PowerUnit.DBM else 0.0, unit)
                output_non_numeric_reply = None
            if not status.input_monitor_available:
                input_power: EDFAOpticalPower | None = None
            elif input_unit is PowerUnit.MW and self._input_dark_offset_mw is not None:
                input_power = EDFAOpticalPower.from_measured_linear_or_dbm(self._input_dark_offset_mw, PowerUnit.MW)
            else:
                input_power = EDFAOpticalPower(0.0, input_unit)
            self._apply_mid_snapshot_check(
                start_status=status,
                consistency_bits=TELEMETRY_CONSISTENCY_BITS,
                message="EDFA power-unit or monitor-capability status changed during a multi-query snapshot",
            )
            return EDFATelemetry(
                status=status,
                output_power=output_power,
                output_power_non_numeric_reply=output_non_numeric_reply,
                diode_current_a=0.0,
                case_temperature_c=26.0,
                acquired_at_utc=datetime.now(UTC),
                input_power=input_power,
                minimum_input_power=(
                    EDFAOpticalPower(-3.0 if input_unit is PowerUnit.DBM else 0.5, input_unit)
                    if status.input_monitor_available
                    else None
                ),
                power_setpoint=EDFAOpticalPower(30.0 if unit is PowerUnit.DBM else 1.0, unit),
                back_reflection_percent_of_max=0.0 if status.back_reflection_monitor_available else None,
            )

    @override
    def read_configuration(self) -> EDFAConfiguration:
        with self._lock:
            self._require_idle()
            self._fail("read_configuration")
            status = self._status
            unit = PowerUnit.DBM if status.logarithmic_power_units else PowerUnit.W
            self._apply_mid_snapshot_check(
                start_status=status,
                consistency_bits=CONFIGURATION_CONSISTENCY_BITS,
                message="EDFA mode, units or capabilities changed during configuration readback",
            )
            return EDFAConfiguration(
                status=status,
                power_limit=EDFAOpticalPower(33.0 if unit is PowerUnit.DBM else 2.0, unit),
                diode_current_setpoint_a=0.25,
                diode_current_limit_a=1.0,
                gain_setpoint_db=15.0 if status.agc_available else None,
                gain_limit_db=30.0 if status.agc_available else None,
                acquired_at_utc=datetime.now(UTC),
            )

    def set_status_word(self, word: int) -> None:
        """Simulator-only input injection; not a hardware operation."""
        status = EDFAStatus(word)
        with self._lock:
            self._status = status

    def set_output_off(self, output_off: bool) -> None:
        """Simulator-only injection for the observed non-numeric 'Off' SOUR:POW? reply."""
        if not isinstance(output_off, bool):
            raise TypeError("output_off must be a bool")
        with self._lock:
            self._output_off = output_off

    def set_input_dark_offset_mw(self, offset_mw: float | None) -> None:
        """Simulator-only injection for small negative linear INP? photodiode dark offsets."""
        validated = self._validate_dark_offset(offset_mw)
        with self._lock:
            self._input_dark_offset_mw = validated

    def inject_mid_snapshot_status_word(self, word: int | None) -> None:
        """Simulator-only one-shot status change applied mid-snapshot during the next read."""
        next_status = EDFAStatus(word) if word is not None else None
        with self._lock:
            self._pending_mid_snapshot_status = next_status

    def set_fail_operations(self, operations: Iterable[str]) -> None:
        """Simulator-only replacement of fault-injection operation names (including 'close')."""
        with self._lock:
            self._fail_operations = set(operations)

    @override
    def close(self) -> None:
        with self._lock:
            if self._state is EDFAState.DISCONNECTED:
                return
            self._fail("close")
            self._state = EDFAState.DISCONNECTED

    @override
    def __enter__(self) -> Self:
        with self._lock:
            self._require_idle()
            return self

    def _apply_mid_snapshot_check(self, *, start_status: EDFAStatus, consistency_bits: int, message: str) -> None:
        if self._pending_mid_snapshot_status is not None:
            self._status = self._pending_mid_snapshot_status
            self._pending_mid_snapshot_status = None
        if self._mid_snapshot_hook is not None:
            self._mid_snapshot_hook()
        end_status = self._status
        if (start_status.raw_word ^ end_status.raw_word) & consistency_bits:
            self._state = EDFAState.ERROR
            raise EDFAProtocolError(message)

    def _require_idle(self) -> None:
        if self._state is not EDFAState.IDLE:
            raise EDFAStateError(f"EDFA simulator is not ready: {self._state.name}")

    def _fail(self, operation: str) -> None:
        if operation in self._fail_operations:
            if operation != "connect":
                self._state = EDFAState.ERROR
            raise EDFACommunicationError(f"Simulated EDFA communication failure during {operation}")

"""Deterministic, driver-free PM5020 simulator."""

from __future__ import annotations

import logging
import math
import threading
from datetime import UTC, datetime
from threading import Event
from types import TracebackType
from typing import Self, override

from hardware.interfaces import AbstractPM5020
from hardware.pm5020 import PM5020AcquisitionError, PM5020Cancelled, PM5020CommunicationError, PM5020StateError
from hardware.pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020State,
    PowerChannel,
    PowerReading,
    coerce_power_channel,
    resolve_burst_capacity,
    validate_burst_max_samples_arg,
)

logger = logging.getLogger("LabApp.DummyPM5020")


def _validate_resource_name(resource_name: str | None) -> str | None:
    if resource_name is None:
        return None
    if not isinstance(resource_name, str) or not resource_name.strip():
        raise ValueError("A non-empty USB/VISA resource name is required")
    normalized = resource_name.strip()
    if "\0" in normalized:
        raise ValueError("resource_name cannot contain a NUL character")
    try:
        normalized.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError("VISA resource names must contain only ASCII characters") from exc
    return normalized


class DummyPM5020(AbstractPM5020):
    """Repeatable PM5020 behavior for offline use and automated tests."""

    def __init__(
        self,
        *,
        power_levels_w: dict[PowerChannel, float] | None = None,
        burst_sample_count: int = 257,
        available_channels: set[PowerChannel] | None = None,
        fail_operations: set[str] | None = None,
        require_external_triggers: bool = False,
    ):
        if burst_sample_count < 0:
            raise ValueError("burst_sample_count must be non-negative")
        levels = {PowerChannel.CH1: 0.01, PowerChannel.CH2: 8e-7} if power_levels_w is None else power_levels_w
        self._power_levels = {coerce_power_channel(channel): float(value) for channel, value in levels.items()}
        if any(not math.isfinite(value) for value in self._power_levels.values()):
            raise ValueError("simulated power levels must be finite watts values")
        self._available_channels = {
            coerce_power_channel(channel)
            for channel in ((PowerChannel.CH1, PowerChannel.CH2) if available_channels is None else available_channels)
        }
        self._burst_sample_count = burst_sample_count
        self._require_external_triggers = bool(require_external_triggers)
        self._received_trigger_count: int | None = None
        self._fail_operations = set(fail_operations or ())
        self._connected = False
        self._state = PM5020State.DISCONNECTED
        self._channel_configs: dict[PowerChannel, ChannelConfig] = {}
        self._burst_config: BurstAcquisitionConfig | None = None
        self.resource_name: str | None = None
        self._state_lock = threading.Lock()
        self._io_lock = threading.Lock()

    @property
    def channel_configs(self) -> dict[PowerChannel, ChannelConfig]:
        """Read-only snapshot of configured simulated channel calibration settings."""
        with self._io_lock:
            return dict(self._channel_configs)

    @property
    def burst_config(self) -> BurstAcquisitionConfig | None:
        """Most recently configured burst acquisition settings, if any."""
        with self._io_lock:
            return self._burst_config

    def receive_simulated_triggers(self, pulse_count: int) -> int:
        """Deliver simulated external BNC triggers; dropped unless meter is ARMED."""
        if type(pulse_count) is not int or pulse_count < 0:
            raise ValueError("pulse_count must be a non-negative integer")
        with self._io_lock:
            if not self._connected or self.state is not PM5020State.ARMED:
                return 0
            self._received_trigger_count = (self._received_trigger_count or 0) + pulse_count
            return pulse_count

    @property
    @override
    def is_simulated(self) -> bool:
        return True

    @override
    def is_connected(self) -> bool:
        return self.state is not PM5020State.DISCONNECTED

    @property
    @override
    def state(self) -> PM5020State:
        with self._state_lock:
            return self._state

    def _set_state(self, state: PM5020State) -> None:
        with self._state_lock:
            self._state = state

    @override
    def connect(self, resource_name: str | None = None) -> None:
        normalized = _validate_resource_name(resource_name)
        with self._io_lock:
            if self._connected:
                raise PM5020StateError("PM5020 simulator is already connected")
            self._maybe_fail("connect")
            self._connected = True
            self._set_state(PM5020State.IDLE)
            self._channel_configs.clear()
            self._burst_config = None
            self._received_trigger_count = None
            self.resource_name = normalized
            logger.info("Connected to deterministic PM5020 simulator")

    @override
    def configure_channel(self, channel: PowerChannel, config: ChannelConfig) -> None:
        channel = coerce_power_channel(channel)
        with self._io_lock:
            self._require_idle()
            try:
                self._require_sensor(channel)
                self._maybe_fail("configure_channel")
            except PM5020CommunicationError:
                self._set_state(PM5020State.ERROR)
                raise
            self._channel_configs[channel] = config

    @override
    def read_power(self, channel: PowerChannel) -> PowerReading:
        channel = coerce_power_channel(channel)
        with self._io_lock:
            self._require_idle()
            try:
                self._require_sensor(channel)
                self._maybe_fail("read_power")
            except PM5020CommunicationError:
                self._set_state(PM5020State.ERROR)
                raise
            if channel not in self._channel_configs:
                self._channel_configs[channel] = ChannelConfig()
            return PowerReading(channel, self._power_levels[channel], datetime.now(UTC))

    def set_power_level(self, channel: PowerChannel, power_w: float) -> None:
        """Change a simulated optical input level, in watts."""
        channel = coerce_power_channel(channel)
        value = float(power_w)
        if not math.isfinite(value):
            raise ValueError("power_w must be finite")
        with self._io_lock:
            self._power_levels[channel] = value

    @override
    def configure_burst(self, config: BurstAcquisitionConfig) -> None:
        if set(config.channels) != {PowerChannel.CH1, PowerChannel.CH2}:
            raise ValueError("PM5020 burst acquisition must configure both CH1 and CH2")
        with self._io_lock:
            self._require_idle()
            try:
                for channel in config.channels:
                    self._require_sensor(channel)
                self._maybe_fail("configure_burst")
            except PM5020CommunicationError:
                self._set_state(PM5020State.ERROR)
                raise
            self._burst_config = config

    @override
    def start_burst(self) -> None:
        with self._io_lock:
            self._require_idle()
            if self._burst_config is None:
                raise PM5020StateError("Configure burst acquisition before arming it")
            try:
                self._maybe_fail("start_burst")
            except PM5020CommunicationError:
                self._set_state(PM5020State.ERROR)
                raise
            self._received_trigger_count = None
            self._set_state(PM5020State.ARMED)

    def _resolve_burst_sample_count(self, effective_capacity: int) -> int:
        if self._received_trigger_count is not None:
            sample_count = self._received_trigger_count
        elif self._require_external_triggers:
            sample_count = 0
        else:
            sample_count = self._burst_sample_count
        if sample_count == 0:
            raise PM5020AcquisitionError("PM5020 simulator has zero burst samples")
        if sample_count > effective_capacity:
            raise PM5020AcquisitionError(
                f"PM5020 simulator has {sample_count} samples, exceeding capacity {effective_capacity}"
            )
        return sample_count

    def _synthesize_burst_data(
        self,
        sample_count: int,
        chunk_size: int,
        cancel_event: Event | None,
    ) -> BurstPowerData:
        timestamps: list[int] = []
        ch1: list[float] = []
        ch2: list[float] = []
        for start in range(0, sample_count, chunk_size):
            if cancel_event is not None and cancel_event.is_set():
                raise PM5020Cancelled(f"PM5020 simulator retrieval cancelled after {len(timestamps)} samples")
            end = min(start + chunk_size, sample_count)
            for index in range(start, end):
                timestamps.append(index * 1000)
                modulation = 1.0 + 0.02 * math.sin(index / 13.0)
                ch1.append(self._power_levels[PowerChannel.CH1] * modulation)
                ch2.append(self._power_levels[PowerChannel.CH2] * (2.0 - modulation))
        return BurstPowerData(tuple(timestamps), tuple(ch1), tuple(ch2))

    @override
    def retrieve_burst(
        self,
        *,
        max_samples: int | None = None,
        cancel_event: Event | None = None,
    ) -> BurstPowerData:
        validated_max = validate_burst_max_samples_arg(max_samples)
        with self._io_lock:
            if not self._connected:
                raise PM5020StateError("PM5020 simulator is not connected")
            if self.state is not PM5020State.ARMED or self._burst_config is None:
                raise PM5020StateError("PM5020 simulator burst acquisition is not armed")
            config = self._burst_config
            effective_capacity = resolve_burst_capacity(config, validated_max)
            self._set_state(PM5020State.RETRIEVING)
            try:
                self._maybe_fail("retrieve_burst")
                if cancel_event is not None and cancel_event.is_set():
                    raise PM5020Cancelled("PM5020 simulator burst retrieval cancelled")
                sample_count = self._resolve_burst_sample_count(effective_capacity)
                result = self._synthesize_burst_data(sample_count, config.chunk_size, cancel_event)
            except (PM5020AcquisitionError, PM5020Cancelled, PM5020CommunicationError):
                self._received_trigger_count = None
                self._set_state(PM5020State.ERROR)
                raise
            self._received_trigger_count = None
            self._set_state(PM5020State.IDLE)
            return result

    @override
    def close(self) -> None:
        with self._io_lock:
            self._connected = False
            self._set_state(PM5020State.DISCONNECTED)
            self._burst_config = None
            self._received_trigger_count = None
            self._channel_configs.clear()
            self.resource_name = None

    def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None:
        """Release a simulated handle ONLY after explicit operator recovery confirmation."""
        if operator_confirmed is not True:
            raise PM5020StateError("Explicit operator recovery confirmation is required to discard an unclosed handle")
        with self._io_lock:
            self._connected = False
            self._set_state(PM5020State.DISCONNECTED)
            self._burst_config = None
            self._received_trigger_count = None
            self._channel_configs.clear()
            self.resource_name = None

    def __enter__(self) -> Self:
        if not self.is_connected():
            raise PM5020StateError("Connect PM5020 simulator before entering its context manager")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _require_idle(self) -> None:
        if not self._connected:
            raise PM5020StateError("PM5020 simulator is not connected")
        state = self.state
        if state is not PM5020State.IDLE:
            raise PM5020StateError(f"PM5020 simulator is busy or requires recovery (state: {state.name.lower()})")

    def _require_sensor(self, channel: PowerChannel) -> None:
        if channel not in self._available_channels:
            raise PM5020CommunicationError(f"No simulated sensor is connected to channel {channel.value}")
        if channel not in self._power_levels:
            raise PM5020CommunicationError(f"No simulated power level is configured for channel {channel.value}")

    def _maybe_fail(self, operation: str) -> None:
        if operation in self._fail_operations:
            self._fail_operations.remove(operation)
            raise PM5020CommunicationError(f"Simulated PM5020 {operation} failure")

"""Typed, unit-explicit values shared by the PM5020 implementations."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, IntEnum, auto
from numbers import Integral, Real
from typing import Literal, overload


class PM5020Error(RuntimeError):
    """Base error raised by the PM5020 backends."""


class PM5020DependencyError(PM5020Error):
    """The Thorlabs Python wrapper or native driver is unavailable."""


class PM5020StateError(PM5020Error):
    """The requested operation is not valid in the instrument's current state."""


class PM5020CommunicationError(PM5020Error):
    """A call to the Thorlabs wrapper failed."""


class PM5020AcquisitionError(PM5020Error):
    """Burst data were empty, incomplete, or exceeded the configured capacity."""


class PM5020Cancelled(PM5020Error):
    """Cancellation was observed between blocking vendor calls."""


@overload
def validate_visa_resource_name(resource_name: str | None, *, allow_none: Literal[False] = False) -> str: ...


@overload
def validate_visa_resource_name(resource_name: str | None, *, allow_none: Literal[True]) -> str | None: ...


def validate_visa_resource_name(resource_name: str | None, *, allow_none: bool = False) -> str | None:
    """Validate and normalize an ASCII USB/VISA resource name before any driver I/O."""
    if resource_name is None:
        if allow_none:
            return None
        raise ValueError("A non-empty USB/VISA resource name is required")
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


def _reject_bool_int(value: object, *, message: str) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise TypeError(message)
    return int(value)


def _reject_bool_float(value: object, *, message: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(message)
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(message)
    return result


def coerce_power_channel(value: object) -> PowerChannel:
    if isinstance(value, bool) or getattr(getattr(value, "dtype", None), "kind", None) == "b":
        raise TypeError("channel must be a PowerChannel or integer, not bool")
    if isinstance(value, PowerChannel):
        return value
    if isinstance(value, Integral):
        return PowerChannel(int(value))
    raise ValueError(f"{value!r} is not a valid PowerChannel")


_coerce_channel = coerce_power_channel


class PowerChannel(IntEnum):
    CH1 = 1
    CH2 = 2


class PM5020State(Enum):
    """Read-only operational state shared by physical and simulated meters."""

    DISCONNECTED = auto()
    IDLE = auto()
    ARMED = auto()
    RETRIEVING = auto()
    ERROR = auto()


@dataclass(frozen=True, slots=True)
class ChannelConfig:
    """Power measurement settings. Power ranges use watts; wavelength uses nm."""

    wavelength_nm: float | None = None
    auto_range: bool = True
    power_range_w: float | None = None
    frequency_mode: int = 0
    input_filter_enabled: bool = False

    def __post_init__(self) -> None:
        if self.wavelength_nm is not None:
            wavelength = _reject_bool_float(
                self.wavelength_nm,
                message="wavelength_nm must be a positive finite value",
            )
            if wavelength <= 0:
                raise ValueError("wavelength_nm must be a positive finite value")
        if self.power_range_w is not None:
            power_range = _reject_bool_float(
                self.power_range_w,
                message="power_range_w must be a positive finite value",
            )
            if power_range <= 0:
                raise ValueError("power_range_w must be a positive finite value")
        if not self.auto_range and self.power_range_w is None:
            raise ValueError("power_range_w is required when auto_range is disabled")
        freq_mode = _reject_bool_int(
            self.frequency_mode,
            message="Only the notebook-verified CW frequency mode (0) is supported",
        )
        if freq_mode != 0:
            raise ValueError("Only the notebook-verified CW frequency mode (0) is supported")


@dataclass(frozen=True, slots=True)
class BurstAcquisitionConfig:
    """External-triggered burst settings verified by the PM5020 reference notebook."""

    channels: tuple[PowerChannel, ...] = (PowerChannel.CH1, PowerChannel.CH2)
    trigger_source: int = 3
    initial_delay_counts: int = 0
    samples_per_trigger: int = 1
    averaging_count: int = 1
    max_samples: int = 15_000
    chunk_size: int = 100

    def __post_init__(self) -> None:
        channels = tuple(_coerce_channel(channel) for channel in self.channels)
        if not channels or len(set(channels)) != len(channels):
            raise ValueError("channels must contain one or more distinct PM5020 channels")
        object.__setattr__(self, "channels", channels)
        trigger_source = _reject_bool_int(
            self.trigger_source,
            message="trigger_source must fit an unsigned 32-bit value",
        )
        if not 0 <= trigger_source <= 0xFFFFFFFF:
            raise ValueError("trigger_source must fit an unsigned 32-bit value")
        initial_delay_counts = _reject_bool_int(
            self.initial_delay_counts,
            message="initial_delay_counts must fit an unsigned 32-bit value",
        )
        if not 0 <= initial_delay_counts <= 0xFFFFFFFF:
            raise ValueError("initial_delay_counts must fit an unsigned 32-bit value")
        samples_per_trigger = _reject_bool_int(
            self.samples_per_trigger,
            message="samples_per_trigger must be a positive unsigned 32-bit value",
        )
        if not 1 <= samples_per_trigger <= 0xFFFFFFFF:
            raise ValueError("samples_per_trigger must be a positive unsigned 32-bit value")
        averaging_count = _reject_bool_int(
            self.averaging_count,
            message="averaging_count must be a positive unsigned 32-bit value",
        )
        if not 1 <= averaging_count <= 0xFFFFFFFF:
            raise ValueError("averaging_count must be a positive unsigned 32-bit value")
        max_samples = _reject_bool_int(
            self.max_samples,
            message="max_samples must be between 1 and the notebook capacity of 15000",
        )
        if not 1 <= max_samples <= 15_000:
            raise ValueError("max_samples must be between 1 and the notebook capacity of 15000")
        chunk_size = _reject_bool_int(
            self.chunk_size,
            message="chunk_size must be between 1 and max_samples",
        )
        if not 1 <= chunk_size <= max_samples:
            raise ValueError("chunk_size must be between 1 and max_samples")


@dataclass(frozen=True, slots=True)
class PowerReading:
    channel: PowerChannel
    power_w: float
    acquired_at_utc: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "channel", _coerce_channel(self.channel))
        power = _reject_bool_float(self.power_w, message="power_w must be finite")
        object.__setattr__(self, "power_w", power)
        if self.acquired_at_utc.tzinfo is None:
            raise ValueError("acquired_at_utc must be timezone-aware")

    @classmethod
    def now(cls, channel: PowerChannel, power_w: float) -> PowerReading:
        validated_power = _reject_bool_float(power_w, message="power_w must be finite")
        return cls(_coerce_channel(channel), validated_power, datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class BurstPowerData:
    """Raw PM5020 burst data. Timestamps are unsigned instrument ticks.

    The notebook exposes timestamps as ``c_uint32`` but does not identify their
    scale or epoch, so this model deliberately does not convert them to seconds.
    """

    timestamps_ticks: tuple[int, ...]
    power_ch1_w: tuple[float, ...]
    power_ch2_w: tuple[float, ...]

    def __post_init__(self) -> None:
        times = tuple(
            _reject_bool_int(value, message="timestamps must fit unsigned 32-bit values")
            for value in self.timestamps_ticks
        )
        ch1 = tuple(
            _reject_bool_float(value, message="burst powers must be finite values in watts")
            for value in self.power_ch1_w
        )
        ch2 = tuple(
            _reject_bool_float(value, message="burst powers must be finite values in watts")
            for value in self.power_ch2_w
        )
        if not times:
            raise ValueError("burst data must contain at least one sample")
        if len(times) != len(ch1) or len(times) != len(ch2):
            raise ValueError("timestamp and channel sample counts must match")
        if any(value < 0 or value > 0xFFFFFFFF for value in times):
            raise ValueError("timestamps must fit unsigned 32-bit values")
        object.__setattr__(self, "timestamps_ticks", times)
        object.__setattr__(self, "power_ch1_w", ch1)
        object.__setattr__(self, "power_ch2_w", ch2)

    @property
    def sample_count(self) -> int:
        return len(self.timestamps_ticks)


def validate_burst_max_samples_arg(max_samples: object) -> int | None:
    """Validate optional ``retrieve_burst(max_samples=...)`` before lock/state checks.

    Raises ``ValueError`` (including for ``bool`` and ``float``) to preserve the
    PM5020 burst API contract across physical and simulated backends.
    """
    if max_samples is None:
        return None
    if isinstance(max_samples, bool) or not isinstance(max_samples, int) or not 1 <= max_samples <= 15_000:
        raise ValueError("max_samples must be between 1 and 15000")
    return max_samples


def resolve_burst_capacity(config: BurstAcquisitionConfig, max_samples: int | None) -> int:
    """Resolve effective burst capacity against *config*, rejecting requests above it."""
    effective_capacity = config.max_samples if max_samples is None else max_samples
    if effective_capacity > config.max_samples:
        raise ValueError("max_samples cannot exceed the configured burst capacity")
    return effective_capacity

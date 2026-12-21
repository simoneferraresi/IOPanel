"""Bounded zero-Qt columnar ring buffer for long-running PM5020 monitoring traces."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np

from hardware.pm5020_types import PowerChannel, PowerReading, coerce_power_channel
from logic.io.schemas import require_aware_utc

# Covers >8 hours continuous 8 Hz dual-channel polling (230,400 samples) with zero drops
# while staying under 6.5 MiB total NumPy backing memory (25 bytes/sample = 5.96 MiB @ 250k).
MAX_PM5020_TRACE_SAMPLES = 250_000
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def _utc_to_epoch_us(value: datetime) -> int:
    utc_value = require_aware_utc(value, field_name="Recording UTC times")
    delta = utc_value - _EPOCH_UTC
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _epoch_us_to_utc(epoch_us: int) -> datetime:
    return _EPOCH_UTC + timedelta(microseconds=int(epoch_us))


@dataclass(frozen=True, slots=True)
class PM5020TraceColumns:
    """Immutable chronological column snapshot of PM5020 trace readings."""

    elapsed_s: np.ndarray
    acquired_at_us: np.ndarray
    power_w: np.ndarray
    channel_ids: np.ndarray
    dropped_count: int = 0

    def __len__(self) -> int:
        return int(self.elapsed_s.size)

    @property
    def nbytes(self) -> int:
        return int(self.elapsed_s.nbytes + self.acquired_at_us.nbytes + self.power_w.nbytes + self.channel_ids.nbytes)


class PM5020TraceSampleBuffer:
    """Compact bounded NumPy ring buffer for PM5020 monitoring readings."""

    def __init__(self, maxlen: int = MAX_PM5020_TRACE_SAMPLES) -> None:
        if isinstance(maxlen, bool) or not isinstance(maxlen, int) or maxlen <= 0:
            raise ValueError("PM5020 trace buffer maxlen must be a positive integer")
        self._maxlen = maxlen
        self._capacity = 0
        self._size = 0
        self._head = 0
        self._dropped = 0
        self._elapsed_s = np.empty(0, dtype=np.float64)
        self._acquired_at_us = np.empty(0, dtype=np.int64)
        self._power_w = np.empty(0, dtype=np.float64)
        self._channel_ids = np.empty(0, dtype=np.int8)

    @property
    def maxlen(self) -> int:
        return self._maxlen

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def nbytes(self) -> int:
        return int(
            self._elapsed_s.nbytes + self._acquired_at_us.nbytes + self._power_w.nbytes + self._channel_ids.nbytes
        )

    @property
    def dropped_count(self) -> int:
        return self._dropped

    def __len__(self) -> int:
        return self._size

    def __bool__(self) -> bool:
        return self._size > 0

    def _grow(self) -> None:
        new_capacity = min(self._maxlen, max(256, self._capacity * 2))
        elapsed = np.empty(new_capacity, dtype=np.float64)
        acquired = np.empty(new_capacity, dtype=np.int64)
        power = np.empty(new_capacity, dtype=np.float64)
        channels = np.empty(new_capacity, dtype=np.int8)
        if self._size > 0:
            if self._head == 0:
                elapsed[: self._size] = self._elapsed_s[: self._size]
                acquired[: self._size] = self._acquired_at_us[: self._size]
                power[: self._size] = self._power_w[: self._size]
                channels[: self._size] = self._channel_ids[: self._size]
            else:
                old_elapsed, old_acquired, old_power, old_channels = self._ordered_slices()
                elapsed[: self._size] = old_elapsed
                acquired[: self._size] = old_acquired
                power[: self._size] = old_power
                channels[: self._size] = old_channels
        self._elapsed_s = elapsed
        self._acquired_at_us = acquired
        self._power_w = power
        self._channel_ids = channels
        self._capacity = new_capacity
        self._head = 0

    def append(self, item: tuple[PowerReading, float]) -> bool:
        """Append one ``(PowerReading, elapsed_s)`` pair; return True if an older sample was evicted."""
        reading, elapsed_s = item
        if not isinstance(reading, PowerReading):
            raise TypeError("PM5020 trace buffer requires PowerReading entries")
        acquired_us = _utc_to_epoch_us(reading.acquired_at_utc)
        elapsed_val = float(elapsed_s)
        power_val = float(reading.power_w)
        channel = reading.channel
        if isinstance(channel, PowerChannel):
            channel_val = int(channel.value)
        else:
            channel_val = int(coerce_power_channel(channel).value)
        evicted = False
        if self._size < self._capacity:
            write_idx = (self._head + self._size) % self._capacity
            self._size += 1
        elif self._capacity < self._maxlen:
            self._grow()
            write_idx = self._size
            self._size += 1
        else:
            write_idx = self._head
            self._head = (self._head + 1) % self._capacity
            self._dropped += 1
            evicted = True
        self._elapsed_s[write_idx] = elapsed_val
        self._acquired_at_us[write_idx] = acquired_us
        self._power_w[write_idx] = power_val
        self._channel_ids[write_idx] = channel_val
        return evicted

    def clear(self) -> None:
        """Discard all retained samples and release backing arrays."""
        self._capacity = 0
        self._size = 0
        self._head = 0
        self._dropped = 0
        self._elapsed_s = np.empty(0, dtype=np.float64)
        self._acquired_at_us = np.empty(0, dtype=np.int64)
        self._power_w = np.empty(0, dtype=np.float64)
        self._channel_ids = np.empty(0, dtype=np.int8)

    def _ordered_slices(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        if self._size == 0:
            return (
                np.empty(0, dtype=np.float64),
                np.empty(0, dtype=np.int64),
                np.empty(0, dtype=np.float64),
                np.empty(0, dtype=np.int8),
            )
        end = self._head + self._size
        if end <= self._capacity:
            return (
                self._elapsed_s[self._head : end].copy(),
                self._acquired_at_us[self._head : end].copy(),
                self._power_w[self._head : end].copy(),
                self._channel_ids[self._head : end].copy(),
            )
        tail = end - self._capacity
        return (
            np.concatenate((self._elapsed_s[self._head : self._capacity], self._elapsed_s[:tail])),
            np.concatenate((self._acquired_at_us[self._head : self._capacity], self._acquired_at_us[:tail])),
            np.concatenate((self._power_w[self._head : self._capacity], self._power_w[:tail])),
            np.concatenate((self._channel_ids[self._head : self._capacity], self._channel_ids[:tail])),
        )

    def has_channel(self, channel: PowerChannel) -> bool:
        if self._size == 0:
            return False
        end = self._head + self._size
        if end <= self._capacity:
            return bool(np.any(self._channel_ids[self._head : end] == channel.value))
        tail = end - self._capacity
        return bool(
            np.any(self._channel_ids[self._head : self._capacity] == channel.value)
            or np.any(self._channel_ids[:tail] == channel.value)
        )

    def remove_channel(self, channel: PowerChannel) -> int:
        """Remove all buffered samples for ``channel`` while preserving remaining chronological order."""
        if self._size == 0 or not self.has_channel(channel):
            return 0
        elapsed, acquired, power, channels = self._ordered_slices()
        keep = channels != channel.value
        remaining = int(np.count_nonzero(keep))
        removed = self._size - remaining
        if remaining == 0:
            self.clear()
            return removed
        self._elapsed_s = np.ascontiguousarray(elapsed[keep], dtype=np.float64)
        self._acquired_at_us = np.ascontiguousarray(acquired[keep], dtype=np.int64)
        self._power_w = np.ascontiguousarray(power[keep], dtype=np.float64)
        self._channel_ids = np.ascontiguousarray(channels[keep], dtype=np.int8)
        self._size = remaining
        self._capacity = remaining
        self._head = 0
        return removed

    def snapshot_columns(self) -> PM5020TraceColumns:
        """Create an immutable chronological column snapshot suitable for off-GUI export."""
        elapsed, acquired, power, channels = self._ordered_slices()
        elapsed.setflags(write=False)
        acquired.setflags(write=False)
        power.setflags(write=False)
        channels.setflags(write=False)
        return PM5020TraceColumns(
            elapsed_s=elapsed,
            acquired_at_us=acquired,
            power_w=power,
            channel_ids=channels,
            dropped_count=self._dropped,
        )

    def __iter__(self) -> Iterator[tuple[PowerReading, float]]:
        elapsed, acquired, power, channels = self._ordered_slices()
        for index in range(elapsed.size):
            yield (
                PowerReading(
                    PowerChannel(int(channels[index])),
                    float(power[index]),
                    _epoch_us_to_utc(int(acquired[index])),
                ),
                float(elapsed[index]),
            )

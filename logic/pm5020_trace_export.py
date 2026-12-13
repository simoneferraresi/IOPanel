"""Lossless, hardware-independent PM5020 monitoring trace snapshots and CSV/MAT exports.

Polling the PM5020 channels is sequential. Each row represents one actual
channel reading at its own acquisition time, not a fabricated simultaneous
pair. A NaN in the other channel's column means "not sampled at this time".
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

from hardware.pm5020_types import ChannelConfig, PowerChannel, PowerReading
from logic.export_file_io import derive_export_targets
from logic.power_monitor_export import PowerMonitorExportPayload

PM5020_TRACE_EXPORT_SCHEMA_VERSION = 1
MAX_PM5020_TRACE_SAMPLES = 50_000
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
PM5020_TRACE_CSV_COLUMNS = (
    "Elapsed_time_[s]",
    "Acquired_at_UNIX_[s]",
    "CH1_Power_[W]",
    "CH2_Power_[W]",
)


def _utc_to_epoch_us(value: datetime) -> int:
    if value.utcoffset() is None:
        raise ValueError("Recording UTC times must be timezone-aware")
    delta = value.astimezone(UTC) - _EPOCH_UTC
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
            elapsed[: self._size] = self._elapsed_s[: self._size]
            acquired[: self._size] = self._acquired_at_us[: self._size]
            power[: self._size] = self._power_w[: self._size]
            channels[: self._size] = self._channel_ids[: self._size]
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
        self._elapsed_s[write_idx] = float(elapsed_s)
        self._acquired_at_us[write_idx] = acquired_us
        self._power_w[write_idx] = float(reading.power_w)
        self._channel_ids[write_idx] = reading.channel.value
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


def validate_pm5020_trace_metadata(
    *,
    channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...],
    started_at_utc: datetime,
    completed_at_utc: datetime,
    backend: str,
    initial_poll_interval_ms: int,
    final_poll_interval_ms: int,
    wall_clock_step_detected: bool = False,
    wall_clock_step_warning: str | None = None,
    dropped_sample_count: int = 0,
) -> tuple[tuple[tuple[PowerChannel, ChannelConfig], ...], bool, str | None]:
    """Validate O(1) PM5020 session metadata and detect NTP backward wall-clock steps."""
    configurations = tuple(channel_configs)
    if not configurations or len({channel for channel, _ in configurations}) != len(configurations):
        raise ValueError("Recording requires unique configured channels")
    if any(
        not isinstance(channel, PowerChannel) or not isinstance(config, ChannelConfig)
        for channel, config in configurations
    ):
        raise ValueError("Invalid PM5020 channel configuration")
    if started_at_utc.utcoffset() is None or completed_at_utc.utcoffset() is None:
        raise ValueError("Recording UTC times must be timezone-aware")
    wall_clock_delta_s = (completed_at_utc - started_at_utc).total_seconds()
    step_detected = bool(wall_clock_step_detected) or wall_clock_delta_s < 0.0
    warning = wall_clock_step_warning
    if step_detected and not warning:
        if wall_clock_delta_s < 0.0:
            warning = (
                f"System wall clock stepped backward by {abs(wall_clock_delta_s):.6f} s "
                "during recording; monotonic elapsed_s remains authoritative."
            )
        else:
            warning = "System wall clock step detected during recording; monotonic elapsed_s remains authoritative."
    if initial_poll_interval_ms <= 0 or final_poll_interval_ms <= 0:
        raise ValueError("Polling intervals must be positive")
    if backend not in {"simulation", "physical"}:
        raise ValueError("Unknown PM5020 backend mode")
    if isinstance(dropped_sample_count, bool) or not isinstance(dropped_sample_count, int) or dropped_sample_count < 0:
        raise ValueError("Dropped sample count must be a non-negative integer")
    return configurations, step_detected, (warning if step_detected else None)


@dataclass(frozen=True, slots=True)
class PM5020TraceRecording:
    """Immutable full-session snapshot, independent of bounded plot history."""

    samples: tuple[tuple[PowerReading, float], ...]
    channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...]
    started_at_utc: datetime
    completed_at_utc: datetime
    backend: str
    initial_poll_interval_ms: int
    final_poll_interval_ms: int
    wall_clock_step_detected: bool = False
    wall_clock_step_warning: str | None = None
    dropped_sample_count: int = 0

    def __post_init__(self) -> None:
        samples = tuple(self.samples)
        configurations, step_detected, warning = validate_pm5020_trace_metadata(
            channel_configs=self.channel_configs,
            started_at_utc=self.started_at_utc,
            completed_at_utc=self.completed_at_utc,
            backend=self.backend,
            initial_poll_interval_ms=self.initial_poll_interval_ms,
            final_poll_interval_ms=self.final_poll_interval_ms,
            wall_clock_step_detected=self.wall_clock_step_detected,
            wall_clock_step_warning=self.wall_clock_step_warning,
            dropped_sample_count=self.dropped_sample_count,
        )
        selected = {channel for channel, _ in configurations}
        previous_elapsed = -1.0
        for reading, elapsed in samples:
            if not isinstance(reading, PowerReading) or reading.channel not in selected:
                raise ValueError("Reading channel is not part of this session")
            if not math.isfinite(elapsed) or elapsed < 0 or elapsed < previous_elapsed:
                raise ValueError("Elapsed times must be finite and monotonic")
            previous_elapsed = elapsed
        object.__setattr__(self, "samples", samples)
        object.__setattr__(self, "channel_configs", configurations)
        object.__setattr__(self, "wall_clock_step_detected", step_detected)
        object.__setattr__(self, "wall_clock_step_warning", warning)


def default_pm5020_trace_export_name(recording: PM5020TraceRecording | datetime) -> str:
    started_at = recording if isinstance(recording, datetime) else recording.started_at_utc
    return started_at.astimezone(UTC).strftime("pm5020_traces_%Y%m%dT%H%M%SZ")


def derive_pm5020_trace_export_targets(
    selected_path: str | Path, *, include_csv: bool, include_mat: bool
) -> dict[str, Path]:
    return derive_export_targets(
        selected_path,
        formats={"CSV": include_csv, "MAT": include_mat},
        recognized_suffixes=frozenset({".csv", ".mat"}),
    )


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _assemble_pm5020_trace_payload(
    *,
    csv_data: np.ndarray,
    channel_ids: np.ndarray,
    channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...],
    started_at_utc: datetime,
    completed_at_utc: datetime,
    backend: str,
    initial_poll_interval_ms: int,
    final_poll_interval_ms: int,
    wall_clock_step_detected: bool,
    wall_clock_step_warning: str | None,
    dropped_sample_count: int,
    comment: str,
) -> PowerMonitorExportPayload:
    """Build CSV header and zero-copy contiguous MAT column views from read-only Fortran-order arrays."""
    count = int(csv_data.shape[0])
    csv_data.setflags(write=False)
    channel_ids.setflags(write=False)

    configurations = {
        f"CH{channel.value}": {
            "wavelength_nm": config.wavelength_nm,
            "auto_range": config.auto_range,
            "power_range_w": config.power_range_w,
            "frequency_mode": config.frequency_mode,
            "input_filter_enabled": config.input_filter_enabled,
        }
        for channel, config in channel_configs
    }
    normalized_comment = str(comment).replace("\r\n", "\n").replace("\r", "\n")
    samples_per_channel = {
        f"CH{channel.value}": int(np.count_nonzero(channel_ids == channel.value)) for channel, _ in channel_configs
    }
    started = _utc(started_at_utc)
    completed = _utc(completed_at_utc)
    configs_json = json.dumps(configurations, ensure_ascii=False, sort_keys=True)
    counts_json = json.dumps(samples_per_channel, sort_keys=True)
    metadata = [
        "# MeasurementType: PM5020ChannelTraces",
        f"# SchemaVersion: {PM5020_TRACE_EXPORT_SCHEMA_VERSION}",
        f"# StartedAtUTC: {started}",
        f"# CompletedAtUTC: {completed}",
        f"# SampleCount: {count}",
        f"# ChannelSampleCounts: {counts_json}",
        f"# ActiveChannels: {','.join(configurations)}",
        f"# Backend: {backend}",
        f"# Simulated: {backend == 'simulation'}",
        f"# InitialPollInterval_ms: {initial_poll_interval_ms}",
        f"# FinalPollInterval_ms: {final_poll_interval_ms}",
        "# Polling: sequential per-channel; each row is one acquisition; NaN means not sampled",
        "# PowerUnit: W (original instrument readings, not plot display units)",
        "# TimeBases: elapsed = worker monotonic clock; acquired = UTC UNIX seconds",
        f"# ChannelConfiguration: {configs_json}",
    ]
    if dropped_sample_count > 0:
        metadata.append(f"# DroppedSampleCount: {dropped_sample_count}")
    if wall_clock_step_detected:
        metadata.append("# WallClockStepDetected: True")
        if wall_clock_step_warning:
            metadata.append(f"# WallClockStepWarning: {json.dumps(wall_clock_step_warning, ensure_ascii=False)}")
    metadata.extend(
        (
            f"# Comment: {json.dumps(normalized_comment, ensure_ascii=False)}",
            "# " + ", ".join(PM5020_TRACE_CSV_COLUMNS),
        )
    )
    # Fortran-order csv_data guarantees every column view is C-contiguous and
    # read-only, avoiding 5x full-array .copy() spikes during MAT serialization.
    mat_data: dict[str, object] = {
        "measurement_type": "PM5020ChannelTraces",
        "schema_version": PM5020_TRACE_EXPORT_SCHEMA_VERSION,
        "elapsed_s": csv_data[:, 0],
        "acquired_at_unix_s": csv_data[:, 1],
        "sample_channel_id": channel_ids,
        "power_ch1_w": csv_data[:, 2],
        "power_ch2_w": csv_data[:, 3],
        "started_at_utc": started,
        "completed_at_utc": completed,
        "sample_count": count,
        "channel_sample_counts_json": counts_json,
        "channel_configuration_json": configs_json,
        "initial_poll_interval_ms": initial_poll_interval_ms,
        "final_poll_interval_ms": final_poll_interval_ms,
        "backend": backend,
        "simulated": backend == "simulation",
        "wall_clock_step_detected": wall_clock_step_detected,
        "comment": normalized_comment,
    }
    if dropped_sample_count > 0:
        mat_data["dropped_sample_count"] = dropped_sample_count
    if wall_clock_step_detected and wall_clock_step_warning:
        mat_data["wall_clock_step_warning"] = wall_clock_step_warning
    return PowerMonitorExportPayload(csv_data=csv_data, csv_header="\n".join(metadata), mat_data=mat_data)


def build_pm5020_trace_export_from_columns(
    columns: PM5020TraceColumns,
    *,
    channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...],
    started_at_utc: datetime,
    completed_at_utc: datetime,
    backend: str,
    initial_poll_interval_ms: int,
    final_poll_interval_ms: int,
    comment: str = "",
) -> PowerMonitorExportPayload:
    """Validate and serialize a compact PM5020 column snapshot using vectorized NumPy."""
    configurations, step_detected, warning = validate_pm5020_trace_metadata(
        channel_configs=channel_configs,
        started_at_utc=started_at_utc,
        completed_at_utc=completed_at_utc,
        backend=backend,
        initial_poll_interval_ms=initial_poll_interval_ms,
        final_poll_interval_ms=final_poll_interval_ms,
        dropped_sample_count=columns.dropped_count,
    )
    count = len(columns)
    if count == 0:
        raise ValueError("This recording has no PM5020 samples to export.")
    if columns.acquired_at_us.size != count or columns.power_w.size != count or columns.channel_ids.size != count:
        raise ValueError("PM5020 trace column lengths do not match")
    selected_ids = np.asarray([channel.value for channel, _ in configurations], dtype=np.int8)
    if not np.all(np.isin(columns.channel_ids, selected_ids)):
        raise ValueError("Reading channel is not part of this session")
    if not np.all(np.isfinite(columns.elapsed_s)) or bool(np.any(columns.elapsed_s < 0.0)):
        raise ValueError("Elapsed times must be finite and monotonic")
    if count > 1 and bool(np.any(np.diff(columns.elapsed_s) < 0.0)):
        raise ValueError("Elapsed times must be finite and monotonic")
    if not np.all(np.isfinite(columns.power_w)):
        raise ValueError("Power readings must be finite")

    csv_data = np.full((count, len(PM5020_TRACE_CSV_COLUMNS)), np.nan, dtype=np.float64, order="F")
    csv_data[:, 0] = columns.elapsed_s
    csv_data[:, 1] = columns.acquired_at_us.astype(np.float64) / 1_000_000.0
    ch1_mask = columns.channel_ids == PowerChannel.CH1.value
    ch2_mask = columns.channel_ids == PowerChannel.CH2.value
    if np.any(ch1_mask):
        csv_data[ch1_mask, 2] = columns.power_w[ch1_mask]
    if np.any(ch2_mask):
        csv_data[ch2_mask, 3] = columns.power_w[ch2_mask]
    channel_ids = np.ascontiguousarray(columns.channel_ids, dtype=np.int8)
    return _assemble_pm5020_trace_payload(
        csv_data=csv_data,
        channel_ids=channel_ids,
        channel_configs=configurations,
        started_at_utc=started_at_utc,
        completed_at_utc=completed_at_utc,
        backend=backend,
        initial_poll_interval_ms=initial_poll_interval_ms,
        final_poll_interval_ms=final_poll_interval_ms,
        wall_clock_step_detected=step_detected,
        wall_clock_step_warning=warning,
        dropped_sample_count=columns.dropped_count,
        comment=comment,
    )


def build_pm5020_trace_export_v1(recording: PM5020TraceRecording, *, comment: str = "") -> PowerMonitorExportPayload:
    """Create a numeric sparse-wide CSV and a MATLAB representation.

    Original power readings stay in W; display-unit changes never modify them.
    UNIX seconds are written as float64 at sub-microsecond resolution near the
    present epoch. The original Python datetime precision is microseconds.
    """
    if not recording.samples:
        raise ValueError("This recording has no PM5020 samples to export.")
    count = len(recording.samples)
    csv_data = np.full((count, len(PM5020_TRACE_CSV_COLUMNS)), np.nan, dtype=np.float64, order="F")
    channel_ids = np.empty(count, dtype=np.int8)
    for index, (reading, elapsed) in enumerate(recording.samples):
        csv_data[index, 0] = elapsed
        csv_data[index, 1] = reading.acquired_at_utc.timestamp()
        csv_data[index, reading.channel.value + 1] = reading.power_w
        channel_ids[index] = reading.channel.value
    return _assemble_pm5020_trace_payload(
        csv_data=csv_data,
        channel_ids=channel_ids,
        channel_configs=recording.channel_configs,
        started_at_utc=recording.started_at_utc,
        completed_at_utc=recording.completed_at_utc,
        backend=recording.backend,
        initial_poll_interval_ms=recording.initial_poll_interval_ms,
        final_poll_interval_ms=recording.final_poll_interval_ms,
        wall_clock_step_detected=recording.wall_clock_step_detected,
        wall_clock_step_warning=recording.wall_clock_step_warning,
        dropped_sample_count=recording.dropped_sample_count,
        comment=comment,
    )

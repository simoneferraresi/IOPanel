"""Lossless, hardware-independent PM5020 monitoring trace snapshots and CSV/MAT exports.

Polling the PM5020 channels is sequential. Each row represents one actual
channel reading at its own acquisition time, not a fabricated simultaneous
pair. A NaN in the other channel's column means "not sampled at this time".
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict, Unpack

import numpy as np

from hardware.pm5020_types import ChannelConfig, PowerChannel, PowerReading
from logic.export_file_io import derive_export_targets
from logic.io.encoding import encode_csv_header_json, format_utc_iso, sanitize_header_text
from logic.io.schemas import require_aware_utc, resolve_wall_clock_step
from logic.pm5020_trace_buffer import (
    MAX_PM5020_TRACE_SAMPLES,
    PM5020TraceColumns,
    PM5020TraceSampleBuffer,
)
from logic.power_monitor_export import PowerMonitorExportPayload

__all__ = [
    "MAX_PM5020_TRACE_SAMPLES",
    "PM5020_TRACE_CSV_COLUMNS",
    "PM5020_TRACE_EXPORT_SCHEMA_VERSION",
    "PM5020TraceColumns",
    "PM5020TraceMetadata",
    "PM5020TraceMetadataKwargs",
    "PM5020TraceRecording",
    "PM5020TraceRequiredMetadataKwargs",
    "PM5020TraceSampleBuffer",
    "build_pm5020_trace_export_from_columns",
    "build_pm5020_trace_export_v1",
    "default_pm5020_trace_export_name",
    "derive_pm5020_trace_export_targets",
    "validate_pm5020_trace_metadata",
]

PM5020_TRACE_EXPORT_SCHEMA_VERSION = 1
PM5020_TRACE_CSV_COLUMNS = (
    "Elapsed_time_[s]",
    "Acquired_at_UNIX_[s]",
    "CH1_Power_[W]",
    "CH2_Power_[W]",
)


@dataclass(frozen=True, slots=True)
class PM5020TraceMetadata:
    """Session-level O(1) metadata for PM5020 trace validation and payload assembly."""

    channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...]
    started_at_utc: datetime
    completed_at_utc: datetime
    backend: str
    initial_poll_interval_ms: int
    final_poll_interval_ms: int
    wall_clock_step_detected: bool = False
    wall_clock_step_warning: str | None = None
    dropped_sample_count: int = 0


class PM5020TraceRequiredMetadataKwargs(TypedDict):
    """Required session metadata keyword arguments for PM5020 trace export helpers."""

    channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...]
    started_at_utc: datetime
    completed_at_utc: datetime
    backend: str
    initial_poll_interval_ms: int
    final_poll_interval_ms: int


_REQUIRED_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "channel_configs",
        "started_at_utc",
        "completed_at_utc",
        "backend",
        "initial_poll_interval_ms",
        "final_poll_interval_ms",
    }
)


class PM5020TraceMetadataKwargs(PM5020TraceRequiredMetadataKwargs, total=False):
    """Optional session metadata keyword arguments for ``validate_pm5020_trace_metadata``."""

    wall_clock_step_detected: bool
    wall_clock_step_warning: str | None
    dropped_sample_count: int


def _validate_trace_metadata(
    metadata: PM5020TraceMetadata,
) -> tuple[tuple[tuple[PowerChannel, ChannelConfig], ...], bool, str | None]:
    configurations = tuple(metadata.channel_configs)
    if not configurations or len({channel for channel, _ in configurations}) != len(configurations):
        raise ValueError("Recording requires unique configured channels")
    if any(
        not isinstance(channel, PowerChannel) or not isinstance(config, ChannelConfig)
        for channel, config in configurations
    ):
        raise ValueError("Invalid PM5020 channel configuration")
    require_aware_utc(metadata.started_at_utc, field_name="Recording UTC times")
    require_aware_utc(metadata.completed_at_utc, field_name="Recording UTC times")
    step_detected, warning = resolve_wall_clock_step(
        metadata.started_at_utc,
        metadata.completed_at_utc,
        detected=metadata.wall_clock_step_detected,
        warning=metadata.wall_clock_step_warning,
        authoritative_fields="monotonic elapsed_s remains authoritative.",
    )
    if metadata.initial_poll_interval_ms <= 0 or metadata.final_poll_interval_ms <= 0:
        raise ValueError("Polling intervals must be positive")
    if metadata.backend not in {"simulation", "physical"}:
        raise ValueError("Unknown PM5020 backend mode")
    dropped = metadata.dropped_sample_count
    if isinstance(dropped, bool) or not isinstance(dropped, int) or dropped < 0:
        raise ValueError("Dropped sample count must be a non-negative integer")
    return configurations, step_detected, warning


def validate_pm5020_trace_metadata(
    **kwargs: Unpack[PM5020TraceMetadataKwargs],
) -> tuple[tuple[tuple[PowerChannel, ChannelConfig], ...], bool, str | None]:
    """Validate O(1) PM5020 session metadata and detect NTP backward wall-clock steps."""
    return _validate_trace_metadata(PM5020TraceMetadata(**kwargs))


@dataclass(frozen=True, slots=True)
class PM5020TraceRecording:
    """Immutable full-session snapshot compatibility API, independent of bounded plot history."""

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


def _assemble_pm5020_trace_payload(
    *,
    csv_data: np.ndarray,
    channel_ids: np.ndarray,
    metadata: PM5020TraceMetadata,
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
        for channel, config in metadata.channel_configs
    }
    normalized_comment = str(comment).replace("\r\n", "\n").replace("\r", "\n")
    samples_per_channel = {
        f"CH{channel.value}": int(np.count_nonzero(channel_ids == channel.value))
        for channel, _ in metadata.channel_configs
    }
    started = format_utc_iso(metadata.started_at_utc, timespec="microseconds", use_z_suffix=True)
    completed = format_utc_iso(metadata.completed_at_utc, timespec="microseconds", use_z_suffix=True)
    configs_json = encode_csv_header_json(configurations, sort_keys=True, compact=False)
    counts_json = encode_csv_header_json(samples_per_channel, sort_keys=True, compact=False)
    safe_backend = sanitize_header_text(metadata.backend)
    header_lines = [
        "# MeasurementType: PM5020ChannelTraces",
        f"# SchemaVersion: {PM5020_TRACE_EXPORT_SCHEMA_VERSION}",
        f"# StartedAtUTC: {started}",
        f"# CompletedAtUTC: {completed}",
        f"# SampleCount: {count}",
        f"# ChannelSampleCounts: {counts_json}",
        f"# ActiveChannels: {','.join(configurations)}",
        f"# Backend: {safe_backend}",
        f"# Simulated: {metadata.backend == 'simulation'}",
        f"# InitialPollInterval_ms: {metadata.initial_poll_interval_ms}",
        f"# FinalPollInterval_ms: {metadata.final_poll_interval_ms}",
        "# Polling: sequential per-channel; each row is one acquisition; NaN means not sampled",
        "# PowerUnit: W (original instrument readings, not plot display units)",
        "# TimeBases: elapsed = worker monotonic clock; acquired = UTC UNIX seconds",
        f"# ChannelConfiguration: {configs_json}",
    ]
    if metadata.dropped_sample_count > 0:
        header_lines.append(f"# DroppedSampleCount: {metadata.dropped_sample_count}")
    if metadata.wall_clock_step_detected:
        header_lines.append("# WallClockStepDetected: True")
        if metadata.wall_clock_step_warning:
            header_lines.append(f"# WallClockStepWarning: {encode_csv_header_json(metadata.wall_clock_step_warning)}")
    header_lines.extend(
        (
            f"# Comment: {encode_csv_header_json(normalized_comment)}",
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
        "initial_poll_interval_ms": metadata.initial_poll_interval_ms,
        "final_poll_interval_ms": metadata.final_poll_interval_ms,
        "backend": metadata.backend,
        "simulated": metadata.backend == "simulation",
        "wall_clock_step_detected": metadata.wall_clock_step_detected,
        "comment": normalized_comment,
    }
    if metadata.dropped_sample_count > 0:
        mat_data["dropped_sample_count"] = metadata.dropped_sample_count
    if metadata.wall_clock_step_detected and metadata.wall_clock_step_warning:
        mat_data["wall_clock_step_warning"] = metadata.wall_clock_step_warning
    return PowerMonitorExportPayload(csv_data=csv_data, csv_header="\n".join(header_lines), mat_data=mat_data)


def _validate_pm5020_columns(
    columns: PM5020TraceColumns,
    configurations: tuple[tuple[PowerChannel, ChannelConfig], ...],
) -> int:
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
    return count


def build_pm5020_trace_export_from_columns(
    columns: PM5020TraceColumns,
    *,
    comment: str = "",
    **kwargs: Unpack[PM5020TraceRequiredMetadataKwargs],
) -> PowerMonitorExportPayload:
    """Validate and serialize a compact PM5020 column snapshot using vectorized NumPy."""
    extra = set(kwargs) - _REQUIRED_METADATA_KEYS
    if extra:
        unexpected = ", ".join(repr(key) for key in sorted(extra))
        raise TypeError(f"build_pm5020_trace_export_from_columns() got unexpected keyword argument(s): {unexpected}")
    configurations, step_detected, warning = validate_pm5020_trace_metadata(
        **kwargs,
        dropped_sample_count=columns.dropped_count,
    )
    count = _validate_pm5020_columns(columns, configurations)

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
    metadata = PM5020TraceMetadata(
        channel_configs=configurations,
        started_at_utc=kwargs["started_at_utc"],
        completed_at_utc=kwargs["completed_at_utc"],
        backend=kwargs["backend"],
        initial_poll_interval_ms=kwargs["initial_poll_interval_ms"],
        final_poll_interval_ms=kwargs["final_poll_interval_ms"],
        wall_clock_step_detected=step_detected,
        wall_clock_step_warning=warning,
        dropped_sample_count=columns.dropped_count,
    )
    return _assemble_pm5020_trace_payload(
        csv_data=csv_data,
        channel_ids=channel_ids,
        metadata=metadata,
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
    metadata = PM5020TraceMetadata(
        channel_configs=recording.channel_configs,
        started_at_utc=recording.started_at_utc,
        completed_at_utc=recording.completed_at_utc,
        backend=recording.backend,
        initial_poll_interval_ms=recording.initial_poll_interval_ms,
        final_poll_interval_ms=recording.final_poll_interval_ms,
        wall_clock_step_detected=recording.wall_clock_step_detected,
        wall_clock_step_warning=recording.wall_clock_step_warning,
        dropped_sample_count=recording.dropped_sample_count,
    )
    return _assemble_pm5020_trace_payload(
        csv_data=csv_data,
        channel_ids=channel_ids,
        metadata=metadata,
        comment=comment,
    )

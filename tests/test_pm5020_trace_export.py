"""Hardware-free PM5020 full-session export contracts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from hardware.pm5020_types import ChannelConfig, PowerChannel, PowerReading
from logic.pm5020_trace_export import (
    MAX_PM5020_TRACE_SAMPLES,
    PM5020TraceColumns,
    PM5020TraceRecording,
    PM5020TraceSampleBuffer,
    build_pm5020_trace_export_from_columns,
    build_pm5020_trace_export_v1,
    default_pm5020_trace_export_name,
    derive_pm5020_trace_export_targets,
)


def _recording(**overrides):
    start = datetime(2026, 10, 29, 10, 0, tzinfo=UTC)
    defaults = {
        "samples": (
            (PowerReading(PowerChannel.CH1, 1e-3, start + timedelta(milliseconds=10)), 0.01),
            (PowerReading(PowerChannel.CH2, 2e-9, start + timedelta(milliseconds=23)), 0.023),
            (PowerReading(PowerChannel.CH1, 0.0, start + timedelta(milliseconds=260)), 0.26),
        ),
        "channel_configs": (
            (PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0, input_filter_enabled=True)),
            (PowerChannel.CH2, ChannelConfig(wavelength_nm=775.0)),
        ),
        "started_at_utc": start,
        "completed_at_utc": start + timedelta(seconds=1),
        "backend": "simulation",
        "initial_poll_interval_ms": 250,
        "final_poll_interval_ms": 500,
    }
    return PM5020TraceRecording(**{**defaults, **overrides})


def test_export_preserves_original_units_and_asynchronous_channel_times():
    recording = _recording()
    payload = build_pm5020_trace_export_v1(recording, comment="SHG test\r\nSecond line")
    data = payload.csv_data
    assert data.shape == (3, 4)
    np.testing.assert_allclose(data[:, 0], (0.01, 0.023, 0.26))
    np.testing.assert_allclose(
        data[:, 1],
        [sample.acquired_at_utc.timestamp() for sample, _elapsed in recording.samples],
    )
    np.testing.assert_allclose(data[[0, 2], 2], (1e-3, 0.0))
    assert np.isnan(data[1, 2]) and np.isnan(data[0, 3]) and np.isnan(data[2, 3])
    assert data[1, 3] == 2e-9
    assert "# SampleCount: 3" in payload.csv_header
    assert '# ChannelSampleCounts: {"CH1": 2, "CH2": 1}' in payload.csv_header
    assert '"wavelength_nm": 1550.0' in payload.csv_header and '"input_filter_enabled": true' in payload.csv_header
    assert "SHG test\\nSecond line" in payload.csv_header and "sequential per-channel" in payload.csv_header
    np.testing.assert_array_equal(payload.mat_data["sample_channel_id"], [1, 2, 1])
    assert (payload.mat_data["initial_poll_interval_ms"], payload.mat_data["final_poll_interval_ms"]) == (250, 500)
    assert not data.flags.writeable


def test_snapshot_is_not_an_alias_of_mutable_live_sample_list():
    recording = _recording()
    live = list(recording.samples)
    frozen = _recording(samples=tuple(live), initial_poll_interval_ms=250, final_poll_interval_ms=250)
    live.clear()
    assert len(frozen.samples) == 3
    assert len(build_pm5020_trace_export_v1(frozen).csv_data) == 3


def test_export_uses_separate_directory_targets_and_utc_name(tmp_path):
    recording = _recording()
    assert default_pm5020_trace_export_name(recording) == "pm5020_traces_20261029T100000Z"
    assert derive_pm5020_trace_export_targets(tmp_path / "trace.CSV", include_csv=True, include_mat=True) == {
        "CSV": tmp_path / "trace.csv",
        "MAT": tmp_path / "trace.mat",
    }


def test_export_rejects_empty_samples():
    with pytest.raises(ValueError, match="no PM5020 samples"):
        build_pm5020_trace_export_v1(_recording(samples=(), backend="physical"))


@pytest.mark.parametrize(
    ("samples_fn", "configs_slice", "match"),
    [(lambda s: s, slice(0, 1), "not part of this session"), (lambda s: tuple(reversed(s)), slice(None), "monotonic")],
)
def test_model_rejects_readings_from_unconfigured_channels_and_nonmonotonic_time(samples_fn, configs_slice, match):
    source = _recording()
    with pytest.raises(ValueError, match=match):
        _recording(samples=samples_fn(source.samples), channel_configs=source.channel_configs[configs_slice])


@pytest.mark.parametrize("backward_step", [timedelta(milliseconds=50), timedelta(seconds=2)])
def test_pm5020_trace_recording_and_export_survive_backward_ntp_step(tmp_path, backward_step):
    from scipy.io import loadmat, savemat

    source = _recording()
    recording = PM5020TraceRecording(
        samples=source.samples,
        channel_configs=source.channel_configs,
        started_at_utc=source.started_at_utc,
        completed_at_utc=source.started_at_utc - backward_step,
        backend="simulation",
        initial_poll_interval_ms=250,
        final_poll_interval_ms=500,
    )

    assert recording.wall_clock_step_detected is True
    assert recording.wall_clock_step_warning is not None
    assert "backward" in recording.wall_clock_step_warning.lower()

    payload = build_pm5020_trace_export_v1(recording)
    assert "# WallClockStepDetected: True" in payload.csv_header
    assert "# WallClockStepWarning: " in payload.csv_header
    assert payload.mat_data["wall_clock_step_detected"] is True
    assert "wall_clock_step_warning" in payload.mat_data
    assert all(len(key) <= 31 for key in payload.mat_data)
    np.testing.assert_allclose(payload.csv_data[:, 0], (0.01, 0.023, 0.26))
    mat_path = tmp_path / "pm5020-ntp-backward.mat"
    savemat(mat_path, payload.mat_data, do_compression=True)
    round_trip = loadmat(mat_path, simplify_cells=True)
    assert bool(round_trip["wall_clock_step_detected"]) is True
    assert "backward" in str(round_trip["wall_clock_step_warning"]).lower()


def test_pm5020_trace_recording_still_rejects_naive_utc_timestamps():
    source = _recording()
    with pytest.raises(ValueError, match="timezone-aware"):
        PM5020TraceRecording(
            samples=source.samples,
            channel_configs=source.channel_configs,
            started_at_utc=source.started_at_utc.replace(tzinfo=None),
            completed_at_utc=source.completed_at_utc,
            backend="simulation",
            initial_poll_interval_ms=250,
            final_poll_interval_ms=250,
        )


def test_trace_sample_buffer_bounds_capacity_preserves_order_and_channel_removal():
    assert MAX_PM5020_TRACE_SAMPLES >= 10_000
    buf = PM5020TraceSampleBuffer(maxlen=5)
    t0 = datetime(2026, 10, 29, 10, 0, 0, 123456, tzinfo=UTC)
    evicted_flags = []
    for index in range(8):
        ch = PowerChannel.CH1 if index % 2 == 0 else PowerChannel.CH2
        evicted_flags.append(
            buf.append((PowerReading(ch, (index + 1) * 1e-3, t0 + timedelta(milliseconds=10 * index)), index * 0.01))
        )

    assert evicted_flags == [False, False, False, False, False, True, True, True]
    assert len(buf) == 5
    assert buf.dropped_count == 3
    materialized = tuple(buf)
    assert [elapsed for _r, elapsed in materialized] == pytest.approx([0.03, 0.04, 0.05, 0.06, 0.07])
    assert materialized[0][0].acquired_at_utc == t0 + timedelta(milliseconds=30)
    assert [reading.channel for reading, _e in materialized] == [
        PowerChannel.CH2,
        PowerChannel.CH1,
        PowerChannel.CH2,
        PowerChannel.CH1,
        PowerChannel.CH2,
    ]

    # Column snapshot is immutable and decoupled from later mutations.
    snap = buf.snapshot_columns()
    assert len(snap) == 5
    assert snap.dropped_count == 3
    assert not snap.elapsed_s.flags.writeable
    assert not snap.acquired_at_us.flags.writeable
    assert not snap.power_w.flags.writeable
    assert not snap.channel_ids.flags.writeable

    # Removing CH1 preserves CH2 chronological order; removing CH2 empties and releases backing arrays.
    assert buf.has_channel(PowerChannel.CH1)
    assert buf.remove_channel(PowerChannel.CH1) == 2
    assert not buf.has_channel(PowerChannel.CH1)
    assert len(buf) == 3
    assert [elapsed for _r, elapsed in buf] == pytest.approx([0.03, 0.05, 0.07])
    assert buf.remove_channel(PowerChannel.CH2) == 3
    assert len(buf) == 0
    assert not buf
    # Original snapshot remains intact.
    assert len(snap) == 5


def test_trace_export_uses_zero_copy_mat_views_and_matches_column_builder(tmp_path):
    from scipy.io import loadmat, savemat

    recording = _recording()
    buf = PM5020TraceSampleBuffer(maxlen=16)
    for item in recording.samples:
        buf.append(item)

    payload_from_rec = build_pm5020_trace_export_v1(recording, comment="parity\r\ncheck")
    payload_from_cols = build_pm5020_trace_export_from_columns(
        buf.snapshot_columns(),
        channel_configs=recording.channel_configs,
        started_at_utc=recording.started_at_utc,
        completed_at_utc=recording.completed_at_utc,
        backend=recording.backend,
        initial_poll_interval_ms=recording.initial_poll_interval_ms,
        final_poll_interval_ms=recording.final_poll_interval_ms,
        comment="parity\r\ncheck",
    )

    assert payload_from_cols.csv_header == payload_from_rec.csv_header
    np.testing.assert_allclose(payload_from_cols.csv_data, payload_from_rec.csv_data, equal_nan=True)
    for payload in (payload_from_rec, payload_from_cols):
        for key in ("elapsed_s", "acquired_at_unix_s", "power_ch1_w", "power_ch2_w"):
            col = payload.mat_data[key]
            assert isinstance(col, np.ndarray)
            assert np.shares_memory(col, payload.csv_data)
            assert col.flags.c_contiguous
            assert not col.flags.writeable
        ch_ids = payload.mat_data["sample_channel_id"]
        assert isinstance(ch_ids, np.ndarray)
        assert not ch_ids.flags.writeable
        mat_path = tmp_path / f"zero_copy_{id(payload)}.mat"
        savemat(mat_path, payload.mat_data, do_compression=True)
        loaded = loadmat(mat_path, simplify_cells=True)
        np.testing.assert_allclose(loaded["elapsed_s"], (0.01, 0.023, 0.26))
        np.testing.assert_array_equal(loaded["sample_channel_id"], [1, 2, 1])


def test_column_export_records_dropped_samples_with_ntp_step_and_rejects_invalid():
    source = _recording()
    buf = PM5020TraceSampleBuffer(maxlen=2)
    for item in source.samples:
        buf.append(item)
    cols = buf.snapshot_columns()
    assert cols.dropped_count == 1

    payload = build_pm5020_trace_export_from_columns(
        cols,
        channel_configs=source.channel_configs,
        started_at_utc=source.started_at_utc,
        completed_at_utc=source.started_at_utc - timedelta(seconds=1),
        backend="simulation",
        initial_poll_interval_ms=250,
        final_poll_interval_ms=500,
    )
    assert "# DroppedSampleCount: 1" in payload.csv_header
    assert "# WallClockStepDetected: True" in payload.csv_header
    assert payload.mat_data["dropped_sample_count"] == 1
    assert payload.mat_data["wall_clock_step_detected"] is True
    assert all(len(key) <= 31 for key in payload.mat_data)

    bad_cols = PM5020TraceColumns(
        elapsed_s=np.array([0.5, 0.1], dtype=np.float64),
        acquired_at_us=np.array([1_000_000, 2_000_000], dtype=np.int64),
        power_w=np.array([1e-3, 1e-3], dtype=np.float64),
        channel_ids=np.array([1, 1], dtype=np.int8),
    )
    with pytest.raises(ValueError, match="monotonic"):
        build_pm5020_trace_export_from_columns(
            bad_cols,
            channel_configs=source.channel_configs,
            started_at_utc=source.started_at_utc,
            completed_at_utc=source.completed_at_utc,
            backend="simulation",
            initial_poll_interval_ms=250,
            final_poll_interval_ms=250,
        )

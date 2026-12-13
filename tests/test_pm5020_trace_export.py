"""Hardware-free PM5020 full-session export contracts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from hardware.pm5020_types import ChannelConfig, PowerChannel, PowerReading
from logic.pm5020_trace_export import (
    PM5020TraceRecording,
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

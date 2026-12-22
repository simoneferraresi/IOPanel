"""Zero-Qt Power Monitor recording, display downsampling, CSV/MAT v1 export, and PM5020 trace export tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pytest

from hardware.ct400_types import Detector, LaserInput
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
from logic.power_monitor_display import DEFAULT_DISPLAY_POINT_LIMIT, PowerMonitorDisplayHistory
from logic.power_monitor_export import (
    POWER_MONITOR_CSV_COLUMNS,
    POWER_MONITOR_EXPORT_SCHEMA_VERSION,
    build_power_monitor_export_v1,
    default_power_monitor_export_name,
    derive_power_monitor_export_targets,
)
from logic.power_monitor_recording import PowerMonitorRecordingSample
from tests.pure_helpers import make_pm_acquisition_settings, make_pm_recording

# =============================================================================
# 1. PowerMonitorRecording & Sample Immutability / Validation
# =============================================================================


def test_recording_copies_arrays_preserves_detector_order_enforces_dbm_and_is_read_only():
    elapsed, pout, detector_data = np.array([0.25, 0.63]), np.array([1.0, 2.0]), np.array([[3.0, 4.0], [5.0, 6.0]])
    recording = make_pm_recording(elapsed_s=elapsed, pout_data=pout, detector_data=detector_data)
    elapsed[0] = pout[0] = detector_data[0, 0] = 99
    assert recording.detectors == (Detector.DE_1, Detector.DE_3) and recording.detector_data.shape == (2, 2)
    assert recording.detector_unit == "dBm" and recording.pout_unit == "dBm"
    assert recording.wall_clock_step_detected is False and recording.wall_clock_step_warning is None
    np.testing.assert_array_equal(recording.elapsed_s, [0.25, 0.63])
    np.testing.assert_array_equal(recording.pout_data, [1.0, 2.0])
    for array in (recording.elapsed_s, recording.pout_data, recording.detector_data):
        assert not array.flags.writeable
        with pytest.raises(ValueError):
            array.flat[0] = 0
    with pytest.raises(ValueError, match="must use dBm"):
        make_pm_recording(detector_unit=None)


def test_empty_recording_and_empty_detector_selection_are_valid():
    recording = make_pm_recording(
        settings=make_pm_acquisition_settings(()),
        detectors=(),
        elapsed_s=[],
        pout_data=[],
        detector_data=np.empty((0, 0)),
        duration_s=0,
    )
    assert recording.detector_data.shape == (0, 0)


@pytest.mark.parametrize("detectors", [(Detector.DE_1, Detector.DE_1), (Detector.POUT,), (Detector.DE_5,), ("DE1",)])
def test_settings_and_sample_reject_invalid_detector_rows(detectors):
    with pytest.raises((TypeError, ValueError)):
        make_pm_acquisition_settings(detectors)
    with pytest.raises((TypeError, ValueError)):
        PowerMonitorRecordingSample(0.25, 1.0, detectors, (1.0,) * len(detectors))


@pytest.mark.parametrize(
    "updates",
    [
        {"elapsed_s": np.array([[0.0]])},
        {"pout_data": np.array([[0.0]])},
        {"pout_data": np.array([0.0])},
        {"detector_data": np.array([1.0, 2.0])},
        {"detector_data": np.zeros((1, 2))},
        {"detectors": (Detector.DE_3, Detector.DE_1)},
        {"elapsed_s": np.array([0.2, 0.1])},
        {"elapsed_s": np.array([-0.1, 0.2])},
        {"elapsed_s": np.array([np.nan, 0.2])},
        {"duration_s": -1.0},
        {"duration_s": np.nan},
        {"duration_s": 0.2},
    ],
)
def test_recording_rejects_invalid_shape_and_time_contracts(updates):
    with pytest.raises(ValueError):
        make_pm_recording(settings=make_pm_acquisition_settings(), **updates)


def test_recording_validation_poll_interval_naive_timestamps_and_backward_ntp():
    with pytest.raises(ValueError, match="greater than zero"):
        make_pm_acquisition_settings((), requested_poll_interval_ms=0)
    started = datetime(2026, 12, 5, 12, 0, 10, 500000, tzinfo=UTC)
    for kw in ({"started_at_utc": started.replace(tzinfo=None)}, {"completed_at_utc": started.replace(tzinfo=None)}):
        with pytest.raises(ValueError, match="timezone-aware"):
            make_pm_recording(**kw)
    for backward_step in (timedelta(milliseconds=50), timedelta(seconds=2)):
        completed = started - backward_step
        rec = make_pm_recording(started_at_utc=started, completed_at_utc=completed, duration_s=1.25)
        assert rec.started_at_utc == started and rec.completed_at_utc == completed and rec.duration_s == 1.25
        assert rec.wall_clock_step_detected is True and rec.wall_clock_step_warning is not None
        assert "backward" in rec.wall_clock_step_warning.lower()
        assert all(not arr.flags.writeable for arr in (rec.elapsed_s, rec.pout_data, rec.detector_data))


def test_recording_sample_nonfinite_and_invalid_inputs():
    sample = PowerMonitorRecordingSample(
        0.63, float("inf"), (Detector.DE_3, Detector.DE_1), (float("nan"), float("-inf"))
    )
    assert sample.elapsed_s == 0.63 and sample.detectors == (Detector.DE_3, Detector.DE_1)
    assert np.isnan(sample.detector_values[0]) and sample.detector_values[1] == float("-inf")
    assert sample.pout == float("inf")
    for args, match in (
        ((0.25, 1.0, (Detector.DE_1, Detector.DE_2), (2.0,)), "length must match"),
        ((-0.1, 1.0, (), ()), "elapsed_s"),
        ((np.nan, 1.0, (), ()), "elapsed_s"),
        ((np.inf, 1.0, (), ()), "elapsed_s"),
        ((-np.inf, 1.0, (), ()), "elapsed_s"),
    ):
        with pytest.raises(ValueError, match=match):
            PowerMonitorRecordingSample(*args)


# =============================================================================
# 2. Bounded Display History Downsampling (Extrema + NaN Gaps)
# =============================================================================

_TEST_POINT_LIMIT = 500


def _display(raw, channels, point_limit=_TEST_POINT_LIMIT):
    display = PowerMonitorDisplayHistory(len(channels), point_limit)
    raw_channels = [[] for _ in channels]
    display.bind_raw_values(raw_channels)
    for row in range(raw):
        for channel, values in zip(raw_channels, channels, strict=True):
            channel.append(values[row])
        display.append(tuple(channel[row] for channel in channels))
    return display


def test_short_history_is_full_resolution_and_zero_detector_history_is_valid():
    channels = [[float(i) for i in range(50)], [-float(i) for i in range(50)]]
    history = _display(50, channels, point_limit=DEFAULT_DISPLAY_POINT_LIMIT)
    np.testing.assert_array_equal(history.indices(0), np.arange(50))
    np.testing.assert_array_equal(history.indices(1), np.arange(50))
    empty = PowerMonitorDisplayHistory(0)
    for _ in range(25):
        empty.append(())


def test_long_history_is_bounded_keeps_latest_and_preserves_narrow_extrema_per_channel():
    count = 1_200
    channels = [np.sin(np.arange(count) / (30 + channel * 5)).tolist() for channel in range(4)]
    spikes = {
        0: ((422, np.nan), (421, 80.0), (423, -80.0), (384, np.nan), (385, 456.0), (386, -123.0)),
        1: ((246, 90.0), (864, -90.0)),
        2: ((135, 70.0), (900, -70.0)),
        3: ((310, 60.0), (912, -60.0)),
    }
    for ch, pairs in spikes.items():
        for idx, val in pairs:
            channels[ch][idx] = val
    channels[0][320:352] = [np.nan] * 32
    history = _display(count, channels)
    assert max(len(bucket.indices[0]) for bucket in history._buckets) <= 5
    for ch in range(4):
        indices = history.indices(ch)
        assert len(indices) <= _TEST_POINT_LIMIT and indices[0] == 0 and indices[-1] == count - 1
        idx_set = set(indices.tolist())
        assert set(range(count - 256, count)).issubset(idx_set) and set(
            range(0, count, history._bucket_width)
        ).issubset(idx_set)
        finite_values = np.asarray(channels[ch])[indices]
        assert np.nanmax(finite_values) == np.nanmax(channels[ch]) and np.nanmin(finite_values) == np.nanmin(
            channels[ch]
        )
    for ch, expected in ((0, (421, 422, 423, 385, 386)), (1, (246, 864)), (2, (135, 900)), (3, (310, 912))):
        assert set(expected).issubset(set(history.indices(ch).tolist()))
    assert np.isnan(np.asarray(channels[0])[history.indices(0)]).any()


def test_all_nonfinite_buckets_are_safe_and_rebuild_matches_incremental_indices():
    count = 1_200
    channels = [np.sin(np.arange(count) / (40 + channel * 5)).tolist() for channel in range(3)]
    channels[0][320:352] = [np.nan, np.inf, -np.inf, np.nan, np.inf, -np.inf, np.nan, np.inf] * 4
    channels[0][384], channels[0][385], channels[0][386] = np.nan, 200.0, -200.0
    channels[2][505], channels[2][506] = 500.0, -500.0

    incremental = _display(count, channels)
    rebuilt = PowerMonitorDisplayHistory(len(channels), point_limit=_TEST_POINT_LIMIT)
    rebuilt.bind_raw_values(channels)
    rebuilt.rebuild_from_raw()

    for channel in range(len(channels)):
        np.testing.assert_array_equal(incremental.indices(channel), rebuilt.indices(channel))
        assert len(incremental.indices(channel)) <= _TEST_POINT_LIMIT
    np.testing.assert_array_equal(incremental.indices(0)[-256:], np.arange(count - 256, count))
    ch0 = set(incremental.indices(0).tolist())
    assert ch0.intersection(range(320, 352)) and {352, 385, 386}.issubset(ch0)
    assert {505, 506}.issubset(set(incremental.indices(2).tolist()))


def test_display_downsampling_does_not_change_recording_or_export_samples():
    count = 1_200
    elapsed = np.arange(count, dtype=float) * 0.25
    pout = np.arange(count, dtype=float) / 10
    detector_data = np.vstack((np.sin(elapsed), np.cos(elapsed)))
    detector_data[0, 422] = np.nan
    recording = make_pm_recording(
        elapsed_s=elapsed, pout_data=pout, detector_data=detector_data, duration_s=float(elapsed[-1]), backend="test"
    )
    history = _display(count, [recording.detector_data[row].tolist() for row in range(2)])
    payload = build_power_monitor_export_v1(recording)
    assert len(history.indices(0)) <= _TEST_POINT_LIMIT and len(recording.elapsed_s) == len(payload.csv_data) == count
    for col, expected in ((0, elapsed), (1, pout), (2, detector_data[0]), (4, detector_data[1])):
        np.testing.assert_array_equal(payload.csv_data[:, col], expected)
    assert np.isnan(recording.detector_data[0, 422]) and np.isnan(payload.csv_data[422, 2])


def test_rebuilds_are_infrequent_and_clear_resets_display_indices():
    channels, history = [[], []], PowerMonitorDisplayHistory(2, point_limit=100)
    history.bind_raw_values(channels)
    previous_width, rebuilds = history._bucket_width, 0
    for index in range(2_000):
        channels[0].append(float(index))
        channels[1].append(float(-index))
        history.append((float(index), float(-index)))
        if history._bucket_width != previous_width:
            rebuilds, previous_width = rebuilds + 1, history._bucket_width
    assert 5 <= rebuilds < 20 and max(len(history.indices(0)), len(history.indices(1))) <= 100
    history.bind_raw_values([[], []])
    history.clear()
    assert history.indices(0).size == 0


# =============================================================================
# 3. Power Monitor CSV/MAT v1 Export Payload & Target Derivation
# =============================================================================


def _export_recording(
    detectors=(Detector.DE_3, Detector.DE_1), elapsed=None, detector_data=None, pout=None, **overrides
):
    started = overrides.pop("started_at_utc", datetime(2026, 10, 5, 13, 20, 15, 123456, tzinfo=UTC))
    settings = make_pm_acquisition_settings(
        detectors,
        wavelength_nm=1550.5,
        entered_laser_power="1.25",
        entered_laser_power_unit="mW",
        laser_power_mw=1.25,
        laser_input=LaserInput.LI_2,
        requested_poll_interval_ms=237,
    )
    return make_pm_recording(
        settings=settings,
        detectors=detectors,
        elapsed_s=[0.0, 0.27, 0.66, 1.41] if elapsed is None else elapsed,
        pout_data=[-5, -4, -3, -2] if pout is None else pout,
        detector_data=[[30, 31, 32, 33], [10, 11, 12, 13]] if detector_data is None else detector_data,
        started_at_utc=started,
        completed_at_utc=overrides.pop("completed_at_utc", started + timedelta(seconds=2)),
        duration_s=overrides.pop("duration_s", 2.0),
        backend="hardware.ct400.CT400",
        simulated=False,
        **overrides,
    )


def test_export_maps_detector_rows_and_preserves_nonfinite_and_zero_detector_recordings():
    recording = _export_recording()
    payload = build_power_monitor_export_v1(recording)
    assert POWER_MONITOR_EXPORT_SCHEMA_VERSION == 1 and "# SchemaVersion: 1" in payload.csv_header
    assert payload.csv_header.endswith("# " + ", ".join(POWER_MONITOR_CSV_COLUMNS))
    for col, expected in (
        (0, [0.0, 0.27, 0.66, 1.41]),
        (1, recording.pout_data),
        (2, [10, 11, 12, 13]),
        (4, [30, 31, 32, 33]),
    ):
        np.testing.assert_array_equal(payload.csv_data[:, col], expected)
    assert np.isnan(payload.csv_data[:, 3]).all() and np.isnan(payload.csv_data[:, 5]).all()
    assert payload.mat_data["detector_unit"] == "dBm" and payload.mat_data["pout_unit"] == "dBm"

    zero_rec = _export_recording(detectors=(), detector_data=np.empty((0, 4)), pout=[np.nan, np.inf, -np.inf, 0.0])
    zero_payload = build_power_monitor_export_v1(zero_rec)
    np.testing.assert_array_equal(zero_payload.csv_data[:, 0], zero_rec.elapsed_s)
    np.testing.assert_array_equal(zero_payload.csv_data[:, 1], zero_rec.pout_data)
    assert np.isnan(zero_payload.csv_data[:, 2:]).all() and np.isnan(zero_payload.mat_data["power_det_1_dBm"]).all()
    assert zero_payload.mat_data["active_detector_count"] == 0 and zero_payload.mat_data["active_detectors"] == ""
    assert zero_payload.mat_data["optical_detector_mask_de1_de4"].tolist() == [0, 0, 0, 0]

    values = np.asarray([[np.nan, np.inf, -np.inf, 0.0]])
    de2_payload = build_power_monitor_export_v1(_export_recording(detectors=(Detector.DE_2,), detector_data=values))
    np.testing.assert_array_equal(de2_payload.csv_data[:, 3], values[0])
    assert np.isnan(de2_payload.csv_data[:, 2]).all()
    np.testing.assert_array_equal(de2_payload.mat_data["power_det_2_dBm"], values[0])


def test_export_metadata_comment_normalization_mat_round_trip_and_immutability(tmp_path):
    from scipy.io import loadmat, savemat

    recording = _export_recording()
    before_arrays = {
        "elapsed_s": recording.elapsed_s.copy(),
        "pout_data": recording.pout_data.copy(),
        "detector_data": recording.detector_data.copy(),
    }
    comment = 'line one\r\nline two\rquoted "text" # µ'
    normalized = 'line one\nline two\nquoted "text" # µ'

    payload = build_power_monitor_export_v1(recording, comment=comment)
    for key in (
        "MeasurementType",
        "SchemaVersion",
        "StartedAtUTC",
        "CompletedAtUTC",
        "Duration_s",
        "SampleCount",
        "Wavelength_nm",
        "RequestedPollInterval_ms",
        "EnteredLaserPower",
        "EnteredLaserPowerUnit",
        "LaserPower_mW",
        "LaserInput",
        "ActiveDetectorCount",
        "ActiveDetectors",
        "OpticalDetectorMask(DE1-DE4)",
        "Backend",
        "Simulated",
        "StopReason",
        "DetectorUnit",
        "PoutUnit",
        "Comment",
    ):
        assert f"# {key}:" in payload.csv_header
    assert "# StartedAtUTC: 2026-10-05T13:20:15.123456Z" in payload.csv_header
    assert "# RequestedPollInterval_ms: 237" in payload.csv_header
    assert '"Comment": "' not in payload.csv_header and normalized in payload.mat_data["comment"]
    comment_line = next(line for line in payload.csv_header.splitlines() if line.startswith("# Comment: "))
    assert json.loads(comment_line.removeprefix("# Comment: ")) == normalized
    expected_mat = {
        "sample_count": 4,
        "active_detectors": "DE_3,DE_1",
        "wavelength_nm": 1550.5,
        "requested_poll_interval_ms": 237,
        "entered_laser_power": "1.25",
        "entered_laser_power_unit": "mW",
        "laser_power_mw": 1.25,
        "laser_input": "LI_2",
        "duration_s": 2.0,
        "simulated": False,
        "stop_reason": "USER_STOPPED",
    }
    for k, v in expected_mat.items():
        assert payload.mat_data[k] == v
    assert payload.mat_data["optical_detector_mask_de1_de4"].tolist() == [1, 0, 1, 0]

    mat_path = tmp_path / "roundtrip.mat"
    savemat(mat_path, payload.mat_data, do_compression=True)
    round_trip = loadmat(mat_path, simplify_cells=True)
    assert round_trip["comment"] == normalized and round_trip["detector_unit"] == "dBm"
    for attr, before in before_arrays.items():
        np.testing.assert_array_equal(getattr(recording, attr), before)
    assert recording.settings.detectors == (Detector.DE_3, Detector.DE_1)


def test_export_rejects_zero_samples_and_formats_targets():
    with pytest.raises(ValueError, match="no captured samples"):
        build_power_monitor_export_v1(
            _export_recording(elapsed=[], detector_data=np.empty((2, 0)), pout=[], duration_s=0.0)
        )
    recording = _export_recording(started_at_utc=datetime(2026, 10, 5, 13, 20, 15, tzinfo=UTC))
    assert default_power_monitor_export_name(recording) == "power_monitor_20261005T132015Z"
    for selected, include_csv, include_mat, expected in (
        ("recording", True, False, {"CSV": "recording.csv"}),
        ("recording.csv", True, True, {"CSV": "recording.csv", "MAT": "recording.mat"}),
        ("recording.mat", False, True, {"MAT": "recording.mat"}),
        ("recording.CSV", True, True, {"CSV": "recording.csv", "MAT": "recording.mat"}),
        ("recording.MAT", True, True, {"CSV": "recording.csv", "MAT": "recording.mat"}),
    ):
        targets = derive_power_monitor_export_targets(selected, include_csv=include_csv, include_mat=include_mat)
        assert {key: value.name for key, value in targets.items()} == expected
        assert all(path.suffix.lower() in {".csv", ".mat"} for path in targets.values())


def test_export_preserves_backward_ntp_recording_with_warning_metadata(tmp_path):
    from scipy.io import loadmat, savemat

    started = datetime(2026, 12, 5, 12, 0, 10, 500000, tzinfo=UTC)
    payload = None
    for backward_step in (timedelta(milliseconds=50), timedelta(seconds=2)):
        recording = _export_recording(started_at_utc=started, completed_at_utc=started - backward_step, duration_s=2.0)
        payload = build_power_monitor_export_v1(recording)
        assert payload.csv_header.endswith("# " + ", ".join(POWER_MONITOR_CSV_COLUMNS))
        assert "# WallClockStepDetected: True" in payload.csv_header
        assert "# WallClockStepWarning: " in payload.csv_header
        assert payload.mat_data["wall_clock_step_detected"] is True and "wall_clock_step_warning" in payload.mat_data
        assert all(len(key) <= 31 for key in payload.mat_data)
    assert payload is not None
    mat_path = tmp_path / "ntp-backward.mat"
    savemat(mat_path, payload.mat_data, do_compression=True)
    round_trip = loadmat(mat_path, simplify_cells=True)
    assert bool(round_trip["wall_clock_step_detected"]) is True
    assert "backward" in str(round_trip["wall_clock_step_warning"]).lower()


# =============================================================================
# 4. PM5020 Full-Session Trace Export & Bounded Column Buffer
# =============================================================================


def _pm5020_trace_recording(**overrides):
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


def test_pm5020_trace_export_units_async_times_snapshot_and_targets(tmp_path):
    recording = _pm5020_trace_recording()
    payload = build_pm5020_trace_export_v1(recording, comment="SHG test\r\nSecond line")
    data = payload.csv_data
    assert data.shape == (3, 4) and not data.flags.writeable
    np.testing.assert_allclose(data[:, 0], (0.01, 0.023, 0.26))
    np.testing.assert_allclose(data[:, 1], [s.acquired_at_utc.timestamp() for s, _e in recording.samples])
    np.testing.assert_allclose(data[[0, 2], 2], (1e-3, 0.0))
    assert np.isnan(data[1, 2]) and np.isnan(data[0, 3]) and np.isnan(data[2, 3]) and data[1, 3] == 2e-9
    assert "# SampleCount: 3" in payload.csv_header
    assert '# ChannelSampleCounts: {"CH1": 2, "CH2": 1}' in payload.csv_header
    assert '"wavelength_nm": 1550.0' in payload.csv_header and '"input_filter_enabled": true' in payload.csv_header
    assert "SHG test\\nSecond line" in payload.csv_header and "sequential per-channel" in payload.csv_header
    np.testing.assert_array_equal(payload.mat_data["sample_channel_id"], [1, 2, 1])
    assert (payload.mat_data["initial_poll_interval_ms"], payload.mat_data["final_poll_interval_ms"]) == (250, 500)

    # Snapshot is independent of live list mutation; target/name helpers format cleanly.
    live = list(recording.samples)
    frozen = _pm5020_trace_recording(samples=tuple(live), initial_poll_interval_ms=250, final_poll_interval_ms=250)
    live.clear()
    assert len(frozen.samples) == 3 and len(build_pm5020_trace_export_v1(frozen).csv_data) == 3
    assert default_pm5020_trace_export_name(recording) == "pm5020_traces_20261029T100000Z"
    assert derive_pm5020_trace_export_targets(tmp_path / "trace.CSV", include_csv=True, include_mat=True) == {
        "CSV": tmp_path / "trace.csv",
        "MAT": tmp_path / "trace.mat",
    }


def test_pm5020_trace_model_rejects_empty_unconfigured_nonmonotonic_and_naive():
    source = _pm5020_trace_recording()
    with pytest.raises(ValueError, match="no PM5020 samples"):
        build_pm5020_trace_export_v1(_pm5020_trace_recording(samples=(), backend="physical"))
    with pytest.raises(ValueError, match="not part of this session"):
        _pm5020_trace_recording(channel_configs=source.channel_configs[:1])
    with pytest.raises(ValueError, match="monotonic"):
        _pm5020_trace_recording(samples=tuple(reversed(source.samples)))
    with pytest.raises(ValueError, match="timezone-aware"):
        _pm5020_trace_recording(started_at_utc=source.started_at_utc.replace(tzinfo=None))


def test_pm5020_trace_recording_and_export_survive_backward_ntp_step(tmp_path):
    from scipy.io import loadmat, savemat

    source = _pm5020_trace_recording()
    payload = None
    for backward_step in (timedelta(milliseconds=50), timedelta(seconds=2)):
        rec = _pm5020_trace_recording(completed_at_utc=source.started_at_utc - backward_step)
        assert rec.wall_clock_step_detected is True and rec.wall_clock_step_warning is not None
        assert "backward" in rec.wall_clock_step_warning.lower()
        payload = build_pm5020_trace_export_v1(rec)
        assert (
            "# WallClockStepDetected: True" in payload.csv_header and "# WallClockStepWarning: " in payload.csv_header
        )
        assert payload.mat_data["wall_clock_step_detected"] is True and "wall_clock_step_warning" in payload.mat_data
        assert all(len(key) <= 31 for key in payload.mat_data)
        np.testing.assert_allclose(payload.csv_data[:, 0], (0.01, 0.023, 0.26))
    assert payload is not None
    mat_path = tmp_path / "pm5020-ntp-backward.mat"
    savemat(mat_path, payload.mat_data, do_compression=True)
    round_trip = loadmat(mat_path, simplify_cells=True)
    assert bool(round_trip["wall_clock_step_detected"]) is True
    assert "backward" in str(round_trip["wall_clock_step_warning"]).lower()


def test_trace_sample_buffer_bounds_capacity_preserves_order_and_channel_removal():
    assert MAX_PM5020_TRACE_SAMPLES >= 10_000
    buf = PM5020TraceSampleBuffer(maxlen=5)
    t0 = datetime(2026, 10, 29, 10, 0, 0, 123456, tzinfo=UTC)
    evicted = [
        buf.append(
            (
                PowerReading(
                    PowerChannel.CH1 if i % 2 == 0 else PowerChannel.CH2,
                    (i + 1) * 1e-3,
                    t0 + timedelta(milliseconds=10 * i),
                ),
                i * 0.01,
            )
        )
        for i in range(8)
    ]
    assert evicted == [False, False, False, False, False, True, True, True]
    assert len(buf) == 5 and buf.dropped_count == 3
    materialized = tuple(buf)
    assert [e for _r, e in materialized] == pytest.approx([0.03, 0.04, 0.05, 0.06, 0.07])
    assert materialized[0][0].acquired_at_utc == t0 + timedelta(milliseconds=30)
    assert [r.channel for r, _e in materialized] == [
        PowerChannel.CH2,
        PowerChannel.CH1,
        PowerChannel.CH2,
        PowerChannel.CH1,
        PowerChannel.CH2,
    ]

    snap = buf.snapshot_columns()
    assert len(snap) == 5 and snap.dropped_count == 3
    assert all(not a.flags.writeable for a in (snap.elapsed_s, snap.acquired_at_us, snap.power_w, snap.channel_ids))

    assert buf.has_channel(PowerChannel.CH1) and buf.remove_channel(PowerChannel.CH1) == 2
    assert not buf.has_channel(PowerChannel.CH1) and len(buf) == 3
    assert [e for _r, e in buf] == pytest.approx([0.03, 0.05, 0.07])
    assert buf.remove_channel(PowerChannel.CH2) == 3 and len(buf) == 0 and not buf and len(snap) == 5


def test_trace_export_zero_copy_mat_views_column_parity_dropped_samples_and_invalid_columns(tmp_path):
    from scipy.io import loadmat, savemat

    recording = _pm5020_trace_recording()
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
            assert isinstance(col, np.ndarray) and np.shares_memory(col, payload.csv_data)
            assert col.flags.c_contiguous and not col.flags.writeable
        ch_ids = payload.mat_data["sample_channel_id"]
        assert isinstance(ch_ids, np.ndarray) and not ch_ids.flags.writeable
    mat_path = tmp_path / "zero_copy.mat"
    savemat(mat_path, payload_from_cols.mat_data, do_compression=True)
    loaded = loadmat(mat_path, simplify_cells=True)
    np.testing.assert_allclose(loaded["elapsed_s"], (0.01, 0.023, 0.26))
    np.testing.assert_array_equal(loaded["sample_channel_id"], [1, 2, 1])

    # Bounded buffer drop count + backward NTP step + non-monotonic column rejection.
    small = PM5020TraceSampleBuffer(maxlen=2)
    for item in recording.samples:
        small.append(item)
    cols = small.snapshot_columns()
    assert cols.dropped_count == 1
    drop_payload = build_pm5020_trace_export_from_columns(
        cols,
        channel_configs=recording.channel_configs,
        started_at_utc=recording.started_at_utc,
        completed_at_utc=recording.started_at_utc - timedelta(seconds=1),
        backend="simulation",
        initial_poll_interval_ms=250,
        final_poll_interval_ms=500,
    )
    assert (
        "# DroppedSampleCount: 1" in drop_payload.csv_header
        and "# WallClockStepDetected: True" in drop_payload.csv_header
    )
    assert (
        drop_payload.mat_data["dropped_sample_count"] == 1 and drop_payload.mat_data["wall_clock_step_detected"] is True
    )
    assert all(len(key) <= 31 for key in drop_payload.mat_data)

    bad_cols = PM5020TraceColumns(
        elapsed_s=np.array([0.5, 0.1], dtype=np.float64),
        acquired_at_us=np.array([1_000_000, 2_000_000], dtype=np.int64),
        power_w=np.array([1e-3, 1e-3], dtype=np.float64),
        channel_ids=np.array([1, 1], dtype=np.int8),
    )
    with pytest.raises(ValueError, match="monotonic"):
        build_pm5020_trace_export_from_columns(
            bad_cols,
            channel_configs=recording.channel_configs,
            started_at_utc=recording.started_at_utc,
            completed_at_utc=recording.completed_at_utc,
            backend="simulation",
            initial_poll_interval_ms=250,
            final_poll_interval_ms=250,
        )

    export_from_columns_any: Any = build_pm5020_trace_export_from_columns
    with pytest.raises(TypeError, match="wall_clock_step_detected"):
        export_from_columns_any(
            cols,
            channel_configs=recording.channel_configs,
            started_at_utc=recording.started_at_utc,
            completed_at_utc=recording.completed_at_utc,
            backend="simulation",
            initial_poll_interval_ms=250,
            final_poll_interval_ms=250,
            wall_clock_step_detected=True,
        )


def _reference_display_indices(raw_channels: list[list[float]], point_limit: int, channel: int) -> np.ndarray:
    """Exact O(N) specification oracle for PowerMonitorDisplayHistory.indices(channel)."""
    count = len(raw_channels[0]) if raw_channels else 0
    if count <= point_limit:
        return np.arange(count, dtype=np.int64)
    recent_points = min(256, max(0, point_limit - 5))
    bucket_limit = max(1, (point_limit - recent_points) // 5)
    bucket_width = 1
    while (count + bucket_width - 1) // bucket_width > bucket_limit:
        bucket_width *= 2
    recent_start = max(0, count - recent_points)
    retained: set[int] = set()
    values = np.asarray(raw_channels[channel], dtype=np.float64)
    for start in range(0, count, bucket_width):
        stop = min(count, start + bucket_width)
        segment = values[start:stop]
        finite_mask = np.isfinite(segment)
        finite_pos = np.flatnonzero(finite_mask)
        candidates = [start, stop - 1]
        if finite_pos.size:
            finite_vals = segment[finite_pos]
            candidates.append(start + int(finite_pos[int(np.argmin(finite_vals))]))
            candidates.append(start + int(finite_pos[int(np.argmax(finite_vals))]))
        nonfinite_pos = np.flatnonzero(~finite_mask)
        if nonfinite_pos.size:
            candidates.append(start + int(nonfinite_pos[0]))
        for idx in candidates:
            if idx < recent_start:
                retained.add(idx)
    retained.update(range(recent_start, count))
    return np.fromiter(sorted(retained), dtype=np.int64, count=len(retained))


def test_perf_a4_display_history_differential_fuzz_ob_work_cache_and_memory() -> None:
    """PERF-A4: differential fuzzing vs O(N) oracle, O(B) pair-merge stats, read-only cache, and 115.2k RAM budget."""
    import tracemalloc

    rng = np.random.default_rng(20261221)
    edge_pool = np.array([0.0, -0.0, 1.0, -1.0, 5.0, 5.0, -5.0, np.nan, np.inf, -np.inf], dtype=np.float64)

    # Covers B=1 (limit=5, 10), odd B (B=3, 5, 7), even B (B=6, 10), ties, -0.0/+0.0, NaN/Inf, and 0..4 detectors.
    for point_limit, n_det, n_samples in (
        (5, 2, 40),
        (10, 3, 60),
        (271, 2, 520),  # B = 3 (odd)
        (281, 4, 640),  # B = 5 (odd)
        (286, 3, 640),  # B = 6 (even)
        (291, 2, 680),  # B = 7 (odd)
        (306, 2, 720),  # B = 10 (even)
    ):
        recent = min(256, max(0, point_limit - 5))
        bucket_limit = max(1, (point_limit - recent) // 5)
        history = PowerMonitorDisplayHistory(n_det, point_limit=point_limit)
        raw_channels: list[list[float]] = [[] for _ in range(n_det)]
        history.bind_raw_values(raw_channels)
        prev_rebuilds = 0
        check_steps = {1, bucket_limit, bucket_limit + 1, 2 * bucket_limit, 2 * bucket_limit + 1, n_samples}

        for step in range(1, n_samples + 1):
            row: list[float] = []
            for ch in range(n_det):
                if 20 <= step <= 45 and ch == 0:
                    val = float("nan")
                elif step % 7 == 0:
                    val = float(edge_pool[int(rng.integers(0, edge_pool.size))])
                else:
                    val = float(np.round(rng.normal(0.0, 10.0), 1))
                raw_channels[ch].append(val)
                row.append(val)
            history.append(tuple(row))
            stats = history.rebuild_stats
            if stats.rebuild_count > prev_rebuilds:
                assert stats.rebuild_count == prev_rebuilds + 1
                assert stats.last_rebuild_raw_reads == 0
                assert stats.last_rebuild_bucket_ops <= 2 * bucket_limit
                prev_rebuilds = stats.rebuild_count
            if step in check_steps:
                for ch in range(n_det):
                    expected = _reference_display_indices(raw_channels, point_limit, ch)
                    np.testing.assert_array_equal(history.indices(ch), expected)

        # Cached read-only identity & invalidation across bind/rebuild_from_raw/clear.
        first_view = history.indices(0)
        assert not first_view.flags.writeable
        assert history.indices(0) is first_view

        history.rebuild_from_raw()
        assert history.rebuild_stats.last_rebuild_raw_reads == n_samples * n_det
        rebuilt_view = history.indices(0)
        assert rebuilt_view is not first_view
        np.testing.assert_array_equal(rebuilt_view, first_view)

        history.bind_raw_values(raw_channels)
        assert history.indices(0) is not rebuilt_view

        history.clear()
        assert history.rebuild_stats.rebuild_count == 0
        assert history.indices(0).size == 0

    # 115.2k x 4ch contiguous float64 memory budget <= 5.0 MiB (including elapsed + 4 raw channels + display history).
    n_8h = 115_200
    tracemalloc.start()
    try:
        elapsed = np.arange(n_8h, dtype=np.float64) * 0.25
        raw_arrays = [np.sin(elapsed + ch).astype(np.float64) for ch in range(4)]
        hist_8h = PowerMonitorDisplayHistory(4, point_limit=DEFAULT_DISPLAY_POINT_LIMIT)
        hist_8h.bind_raw_values(raw_arrays)
        hist_8h.rebuild_from_raw()
        for ch in range(4):
            idx = hist_8h.indices(ch)
            assert len(idx) <= DEFAULT_DISPLAY_POINT_LIMIT and not idx.flags.writeable
        current_bytes, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert current_bytes <= 5 * 1024 * 1024

    # Verify zero-copy Fortran-order read-only views in PowerMonitorExportPayload and D5 isolation on recording.
    backing = np.array([0.0, 0.25, 0.5], dtype=np.float64)
    ro_view = backing.view()
    ro_view.setflags(write=False)
    rec = make_pm_recording(
        elapsed_s=ro_view, pout_data=[1.0, 2.0, 3.0], detector_data=[[4.0, 5.0, 6.0], [7.0, 8.0, 9.0]]
    )
    backing[0] = 99.0
    np.testing.assert_array_equal(rec.elapsed_s, [0.0, 0.25, 0.5])

    export_payload = build_power_monitor_export_v1(rec)
    for key in ("elapsed_s", "pout_dBm", "power_det_1_dBm", "power_det_2_dBm", "power_det_3_dBm", "power_det_4_dBm"):
        col = export_payload.mat_data[key]
        assert isinstance(col, np.ndarray) and np.shares_memory(col, export_payload.csv_data)
        assert col.flags.c_contiguous and not col.flags.writeable

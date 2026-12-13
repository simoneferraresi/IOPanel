"""Zero-Qt Power Monitor recording model, bounded display downsampling, and CSV/MAT v1 export tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from scipy.io import loadmat, savemat

from hardware.ct400_types import Detector, LaserInput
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
def test_settings_reject_invalid_detector_rows(detectors):
    with pytest.raises((TypeError, ValueError)):
        make_pm_acquisition_settings(detectors)


def test_settings_reject_nonpositive_poll_interval():
    with pytest.raises(ValueError, match="greater than zero"):
        make_pm_acquisition_settings((), requested_poll_interval_ms=0)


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


def test_recording_rejects_naive_utc_timestamps():
    started = datetime.now(UTC)
    with pytest.raises(ValueError, match="timezone-aware"):
        make_pm_recording(started_at_utc=started.replace(tzinfo=None))
    with pytest.raises(ValueError, match="timezone-aware"):
        make_pm_recording(completed_at_utc=started.replace(tzinfo=None))


@pytest.mark.parametrize("backward_step", [timedelta(milliseconds=50), timedelta(seconds=2)])
def test_recording_survives_backward_ntp_wall_clock_step(backward_step):
    started = datetime(2026, 12, 5, 12, 0, 10, 500000, tzinfo=UTC)
    completed = started - backward_step
    recording = make_pm_recording(started_at_utc=started, completed_at_utc=completed, duration_s=1.25)

    assert recording.started_at_utc == started
    assert recording.completed_at_utc == completed
    assert recording.duration_s == 1.25
    assert recording.wall_clock_step_detected is True
    assert recording.wall_clock_step_warning is not None
    assert "backward" in recording.wall_clock_step_warning.lower()
    for array in (recording.elapsed_s, recording.pout_data, recording.detector_data):
        assert not array.flags.writeable


def test_recording_normal_wall_clock_has_no_step_warning():
    recording = make_pm_recording()
    assert recording.wall_clock_step_detected is False
    assert recording.wall_clock_step_warning is None


def test_recording_sample_preserves_irregular_time_detector_order_and_nonfinite_values():
    sample = PowerMonitorRecordingSample(
        0.63, float("inf"), (Detector.DE_3, Detector.DE_1), (float("nan"), float("-inf"))
    )
    assert sample.elapsed_s == 0.63 and sample.detectors == (Detector.DE_3, Detector.DE_1)
    assert (
        np.isnan(sample.detector_values[0])
        and sample.detector_values[1] == float("-inf")
        and sample.pout == float("inf")
    )


@pytest.mark.parametrize(
    ("args", "match"),
    [
        ((0.25, 1.0, (Detector.DE_1, Detector.DE_2), (2.0,)), "length must match"),
        ((-0.1, 1.0, (), ()), "elapsed_s"),
        ((np.nan, 1.0, (), ()), "elapsed_s"),
        ((np.inf, 1.0, (), ()), "elapsed_s"),
        ((-np.inf, 1.0, (), ()), "elapsed_s"),
    ],
)
def test_recording_sample_rejects_invalid_inputs(args, match):
    with pytest.raises(ValueError, match=match):
        PowerMonitorRecordingSample(*args)


@pytest.mark.parametrize("detectors", [(Detector.POUT,), (Detector.DE_5,), (Detector.DE_1, Detector.DE_1), ("DE1",)])
def test_recording_sample_rejects_invalid_detector_rows(detectors):
    with pytest.raises((TypeError, ValueError)):
        PowerMonitorRecordingSample(0.25, 1.0, detectors, (1.0,) * len(detectors))


# =============================================================================
# 2. Bounded Display History Downsampling (Extrema + NaN Gaps, ~3.2k Samples)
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
    recording = _export_recording()
    elapsed_before = recording.elapsed_s.copy()
    pout_before = recording.pout_data.copy()
    detector_before = recording.detector_data.copy()
    comment = 'line one\r\nline two\rquoted "text" # µ'
    normalized = 'line one\nline two\nquoted "text" # µ'

    payload = build_power_monitor_export_v1(recording, comment=comment)
    keys = (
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
    )
    for key in keys:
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
    for attr, before in (("elapsed_s", elapsed_before), ("pout_data", pout_before), ("detector_data", detector_before)):
        np.testing.assert_array_equal(getattr(recording, attr), before)
    assert recording.settings.detectors == (Detector.DE_3, Detector.DE_1)


def test_export_rejects_zero_samples_and_formats_targets():
    with pytest.raises(ValueError, match="no captured samples"):
        build_power_monitor_export_v1(
            _export_recording(elapsed=[], detector_data=np.empty((2, 0)), pout=[], duration_s=0.0)
        )
    recording = _export_recording(started_at_utc=datetime(2026, 10, 5, 13, 20, 15, tzinfo=UTC))
    assert default_power_monitor_export_name(recording) == "power_monitor_20261005T132015Z"


@pytest.mark.parametrize(
    ("selected", "include_csv", "include_mat", "expected"),
    [
        ("recording", True, False, {"CSV": "recording.csv"}),
        ("recording.csv", True, True, {"CSV": "recording.csv", "MAT": "recording.mat"}),
        ("recording.mat", False, True, {"MAT": "recording.mat"}),
        ("recording.CSV", True, True, {"CSV": "recording.csv", "MAT": "recording.mat"}),
        ("recording.MAT", True, True, {"CSV": "recording.csv", "MAT": "recording.mat"}),
    ],
)
def test_export_target_derivation_is_format_specific(selected, include_csv, include_mat, expected):
    targets = derive_power_monitor_export_targets(selected, include_csv=include_csv, include_mat=include_mat)
    assert {key: value.name for key, value in targets.items()} == expected
    assert all(path.suffix.lower() in {".csv", ".mat"} for path in targets.values())


@pytest.mark.parametrize("backward_step", [timedelta(milliseconds=50), timedelta(seconds=2)])
def test_export_preserves_backward_ntp_recording_with_warning_metadata(tmp_path, backward_step):
    started = datetime(2026, 12, 5, 12, 0, 10, 500000, tzinfo=UTC)
    recording = _export_recording(started_at_utc=started, completed_at_utc=started - backward_step, duration_s=2.0)

    payload = build_power_monitor_export_v1(recording)

    assert payload.csv_header.endswith("# " + ", ".join(POWER_MONITOR_CSV_COLUMNS))
    assert "# WallClockStepDetected: True" in payload.csv_header
    assert "# WallClockStepWarning: " in payload.csv_header
    assert payload.mat_data["wall_clock_step_detected"] is True
    assert "wall_clock_step_warning" in payload.mat_data
    assert all(len(key) <= 31 for key in payload.mat_data)
    mat_path = tmp_path / "ntp-backward.mat"
    savemat(mat_path, payload.mat_data, do_compression=True)
    round_trip = loadmat(mat_path, simplify_cells=True)
    assert bool(round_trip["wall_clock_step_detected"]) is True
    assert "backward" in str(round_trip["wall_clock_step_warning"]).lower()

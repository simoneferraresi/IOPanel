import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import numpy as np
import pytest

from hardware.ct400_types import Detector
from logic.scan_export import CSV_COLUMNS, SCAN_EXPORT_SCHEMA_VERSION, build_scan_export_v2
from tests.pure_helpers import make_scan_measurement


def _measurement(
    detectors,
    rows,
    *,
    completed_at=None,
    final_pout=-20.0,
    requested_speed_nm_s="7",
    configured_speed_nm_s=None,
    backend="hardware.dummy_ct400.DummyCT400",
    wavelengths=None,
    detector_unit=None,
    laser_output_power_dbm=None,
):
    wl = np.array([1510.0, 1515.0, 1520.0]) if wavelengths is None else np.asarray(wavelengths, dtype=float)
    base = make_scan_measurement(
        wl,
        rows,
        detectors,
        final_pout=final_pout,
        laser_output_power_dbm=laser_output_power_dbm,
        backend=backend,
        completed_at_utc=completed_at or datetime(2026, 9, 29, 12, 34, 56, tzinfo=UTC),
        speed_nm_s=requested_speed_nm_s,
    )
    return replace(base, detector_unit=detector_unit, configured_speed_nm_s=configured_speed_nm_s)


def test_schema_v2_maps_noncontiguous_acquisition_order_by_detector_identity():
    payload = build_scan_export_v2(_measurement((Detector.DE_3, Detector.DE_1), [[30, 31, 32], [10, 11, 12]]))
    assert payload.csv_header.endswith("# " + ", ".join(CSV_COLUMNS))
    assert "# InactiveDetectorFill: NaN" in payload.csv_header
    assert payload.mat_data["inactive_detector_fill"] == "NaN"
    assert payload.csv_data is not None
    np.testing.assert_array_equal(payload.csv_data[:, 1], [10, 11, 12])
    assert np.all(np.isnan(payload.csv_data[:, 2]))
    np.testing.assert_array_equal(payload.csv_data[:, 3], [30, 31, 32])
    assert np.all(np.isnan(payload.csv_data[:, 4]))
    np.testing.assert_array_equal(payload.mat_data["transfer_function_det_1_dB"], [10, 11, 12])
    assert np.all(np.isnan(payload.mat_data["transfer_function_det_2_dB"]))
    np.testing.assert_array_equal(payload.mat_data["transfer_function_det_3_dB"], [30, 31, 32])
    assert np.all(np.isnan(payload.mat_data["transfer_function_det_4_dB"]))


def test_schema_v2_fixed_arrays_do_not_depend_on_acquisition_row_order():
    first = build_scan_export_v2(_measurement((Detector.DE_3, Detector.DE_1), [[30, 31, 32], [10, 11, 12]]))
    second = build_scan_export_v2(_measurement((Detector.DE_1, Detector.DE_3), [[10, 11, 12], [30, 31, 32]]))

    np.testing.assert_array_equal(first.csv_data, second.csv_data)
    assert first.mat_data["active_detector_ids"].tolist() == [3, 1]
    assert second.mat_data["active_detector_ids"].tolist() == [1, 3]


def test_schema_v2_preserves_nonfinite_acquired_values_and_timestamp():
    timestamp = datetime(2026, 9, 29, 14, 34, 56, tzinfo=timezone(timedelta(hours=2)))
    payload = build_scan_export_v2(
        _measurement((Detector.DE_2,), [[np.nan, np.inf, -np.inf]], completed_at=timestamp, final_pout=None)
    )
    de2 = payload.mat_data["transfer_function_det_2_dB"]
    assert np.isnan(de2[0]) and np.isposinf(de2[1]) and np.isneginf(de2[2])
    assert "# CompletedAtUTC: 2026-09-29T12:34:56Z" in payload.csv_header
    assert payload.mat_data["completed_at_utc"] == "2026-09-29T12:34:56Z"
    assert "Pout(dBm)" not in payload.csv_header and "pout_dBm" not in payload.mat_data


def test_schema_v2_contains_version_active_metadata_and_scalar_pout():
    payload = build_scan_export_v2(_measurement((Detector.DE_3, Detector.DE_1), [[30, 31, 32], [10, 11, 12]]))

    assert SCAN_EXPORT_SCHEMA_VERSION == 2
    assert "# SchemaVersion: 2" in payload.csv_header and "# ActiveDetectorCount: 2" in payload.csv_header
    assert "# ActiveDetectors: DE_3,DE_1" in payload.csv_header
    assert "# OpticalDetectorMask(DE1-DE4): 1,0,1,0" in payload.csv_header
    assert payload.mat_data["active_detector_count"] == 2 and payload.mat_data["pout_dBm"] == -20.0
    assert payload.mat_data["active_detector_ids"].tolist() == [3, 1]
    assert payload.mat_data["active_detector_mask"].tolist() == [1, 0, 1, 0]
    assert payload.csv_header.count("Pout(dBm)") == 1
    assert all(bad not in payload.csv_header for bad in ("Pout_[dBm]", "Power_Det1_[dB]", "Power_Det_1_[dB]"))


@pytest.mark.parametrize(
    ("comment", "expected"),
    [
        ("Device thermally stabilized before scan.", "Device thermally stabilized before scan."),
        (
            'First pass, TE mode.\r\nChanged "polarization" #2.\rSecond pass:\nstable → yes',
            'First pass, TE mode.\nChanged "polarization" #2.\nSecond pass:\nstable → yes',
        ),
        ("", ""),
        ("café 測定 🧪", "café 測定 🧪"),
    ],
)
def test_schema_v2_comment_csv_and_mat_round_trip(tmp_path, comment, expected):
    import scipy.io as sio

    payload = build_scan_export_v2(_measurement((Detector.DE_1,), [[10, 11, 12]]), comment=comment)
    comment_lines = [line for line in payload.csv_header.splitlines() if line.startswith("# Comment: ")]
    assert len(comment_lines) == 1 and json.loads(comment_lines[0].removeprefix("# Comment: ")) == expected
    assert payload.mat_data["comment"] == expected and payload.mat_data["schema_version"] == 2
    assert SCAN_EXPORT_SCHEMA_VERSION == 2

    mat_path = tmp_path / "comment.mat"
    sio.savemat(mat_path, payload.mat_data, do_compression=True)
    loaded = sio.loadmat(mat_path)["comment"]
    assert "".join(np.asarray(loaded).astype(str).ravel().tolist()) == expected


def test_export_comment_does_not_mutate_measurement():
    measurement = _measurement((Detector.DE_1,), [[10, 11, 12]])
    settings, wavelengths, detector_data = (
        measurement.settings,
        measurement.wavelengths_nm.copy(),
        measurement.detector_data.copy(),
    )
    attrs = (
        "detectors",
        "final_pout",
        "result_kind",
        "raw_result_code",
        "result_message",
        "backend",
        "simulated",
        "completed_at_utc",
    )
    before = tuple(getattr(measurement, a) for a in attrs)
    build_scan_export_v2(measurement, comment="saved with notes")
    assert measurement.settings is settings
    np.testing.assert_array_equal(measurement.wavelengths_nm, wavelengths)
    np.testing.assert_array_equal(measurement.detector_data, detector_data)
    assert tuple(getattr(measurement, a) for a in attrs) == before


@pytest.mark.parametrize(
    ("detectors", "rows", "message"),
    [
        ((Detector.DE_5,), [[1, 2, 3]], "External/BNC"),
        ((), np.empty((0, 3)), "no wavelength-resolved detector data"),
    ],
)
def test_schema_v2_rejects_unsafe_or_empty_detector_exports(detectors, rows, message):
    with pytest.raises(ValueError, match=message):
        build_scan_export_v2(_measurement(detectors, rows, final_pout=None))


def test_schema_v2_rejects_zero_sample_scans():
    measurement = _measurement((Detector.DE_1,), np.empty((1, 0)), wavelengths=[], final_pout=None)
    with pytest.raises(ValueError, match="no wavelength samples"):
        build_scan_export_v2(measurement)


def test_schema_v2_exports_configured_speed_and_rejects_nonpositive_speed():
    measurement = _measurement(
        (Detector.DE_1,),
        [[10, 11, 12]],
        requested_speed_nm_s="7",
        configured_speed_nm_s=25.0,
    )
    payload = build_scan_export_v2(measurement)
    assert "# Speed(nm/s): 25" in payload.csv_header
    assert payload.mat_data["speed_nms"] == "25"

    for bad_speed in ("", "0", "-5", "nan", "inf"):
        bad = _measurement((Detector.DE_1,), [[10, 11, 12]], requested_speed_nm_s=bad_speed)
        with pytest.raises(ValueError, match="speed"):
            build_scan_export_v2(bad)


def test_schema_v2_formats_final_pout_precisely_and_omits_nonfinite_pout():
    precise = -12.34567890123456
    payload = build_scan_export_v2(_measurement((Detector.DE_1,), [[10, 11, 12]], final_pout=precise))
    assert f"# Pout(dBm): {precise:.17g}" in payload.csv_header
    assert payload.mat_data["pout_dBm"] == precise

    for nonfinite in (float("nan"), float("inf"), float("-inf")):
        omitted = build_scan_export_v2(_measurement((Detector.DE_1,), [[10, 11, 12]], final_pout=nonfinite))
        assert "Pout(dBm)" not in omitted.csv_header
        assert "pout_dBm" not in omitted.mat_data


def test_schema_v2_escapes_csv_header_newlines_and_line_separators():
    measurement = _measurement(
        (Detector.DE_1,),
        [[10, 11, 12]],
        backend="lab.backend\n# Injected: true\r\u2028tail\u2029",
    )
    payload = build_scan_export_v2(measurement, comment="first\u2028second\u2029third")
    header_lines = payload.csv_header.splitlines()
    assert all(line.startswith("# ") for line in header_lines)
    assert not any(line == "# Injected: true" for line in header_lines)
    assert "\u2028" not in payload.csv_header
    assert "\u2029" not in payload.csv_header
    comment_line = next(line for line in header_lines if line.startswith("# Comment: "))
    assert json.loads(comment_line.removeprefix("# Comment: ")) == "first\u2028second\u2029third"


def test_schema_v2_skips_csv_stacking_for_mat_only_exports(monkeypatch):
    import logic.scan_export as scan_export_module

    def fail_column_stack(*_args, **_kwargs):
        pytest.fail("MAT-only export must not stack CSV columns")

    monkeypatch.setattr(scan_export_module.np, "column_stack", fail_column_stack)
    payload = build_scan_export_v2(
        _measurement((Detector.DE_1,), [[10, 11, 12]]),
        include_csv=False,
        include_mat=True,
    )
    assert payload.csv_header == ""
    assert payload.csv_data is None
    np.testing.assert_array_equal(payload.mat_data["transfer_function_det_1_dB"], [10, 11, 12])


def test_schema_v2_exports_provisional_unit_provenance_and_valid_mat_keys():
    measurement = _measurement(
        (Detector.DE_1,),
        [[10, 11, 12]],
        detector_unit=None,
        laser_output_power_dbm=np.array([0.1, 0.2, 0.3]),
    )
    payload = build_scan_export_v2(measurement)
    assert "# DetectorUnit: dB" in payload.csv_header
    assert "# DetectorUnitStatus: provisional_unverified_pending_Q1E" in payload.csv_header
    assert "# OutputPowerUnit: dBm" in payload.csv_header
    assert "# OutputPowerUnitStatus: provisional_unverified_pending_Q1E" in payload.csv_header
    assert payload.mat_data["detector_unit"] == "dB"
    assert payload.mat_data["detector_unit_status"] == "provisional_unverified_pending_Q1E"
    assert payload.mat_data["output_power_unit"] == "dBm"
    assert payload.mat_data["output_power_unit_status"] == "provisional_unverified_pending_Q1E"
    # MATLAB MAT-v5 enforces a 31-character variable-name limit.
    assert all(len(key) <= 31 for key in payload.mat_data)

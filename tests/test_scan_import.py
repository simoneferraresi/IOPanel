"""Pure-Python schema-v2 CSV/MAT scan import validation and fast-parser tests."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest
from scipy.io import savemat

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput
from logic.scan_export import build_scan_export_v2
from logic.scan_import import ImportedScan, ScanImportError, load_scan
from tests.pure_helpers import make_scan_measurement, write_scan_csv


def _measurement():
    return make_scan_measurement(
        [1500.123456, 1501.0, 1502.0],
        [[3.25, np.nan, np.inf], [-1.5, 2.0, -np.inf]],
        (Detector.DE_3, Detector.DE_1),
        start_wavelength_nm=1500,
        end_wavelength_nm=1502,
        resolution_pm=20,
        speed_nm_s="5",
        entered_laser_power="2.5",
        entered_laser_power_unit="mW",
        laser_power_mw=2.5,
        result_message="not exported",
        backend="fixture.backend",
        completed_at_utc=datetime(2026, 10, 1, 12, 30, tzinfo=UTC),
    )


@pytest.mark.parametrize("format", ["csv", "mat"])
def test_schema_v2_export_import_round_trip_preserves_order_values_and_metadata(tmp_path, format):
    payload = build_scan_export_v2(_measurement(), comment="café, 測定\nsecond line")
    path = tmp_path / f"scan.{format}"
    if format == "csv":
        write_scan_csv(path, payload)
    else:
        savemat(path, payload.mat_data, do_compression=True)

    scan = load_scan(path)

    assert isinstance(scan, ImportedScan) and scan.detectors == (Detector.DE_3, Detector.DE_1)
    assert scan.detector_data.shape == (2, 3)
    assert (scan.source_path, scan.source_format, scan.completed_at_utc) == (
        path.resolve(),
        format.upper(),
        datetime(2026, 10, 1, 12, 30, tzinfo=UTC),
    )
    assert (scan.resolution_pm, scan.speed_nm_s, scan.laser_power, scan.laser_power_unit, scan.laser_input) == (
        20,
        5,
        2.5,
        "mW",
        LaserInput.LI_2,
    )
    assert scan.comment == "café, 測定\nsecond line" and scan.backend == "fixture.backend" and scan.simulated is True
    assert scan.result_kind is CT400ScanResultKind.SUCCESS and scan.raw_result_code == 0 and scan.final_pout is None
    assert not scan.wavelengths_nm.flags.writeable and not scan.detector_data.flags.writeable
    if format == "csv":
        np.testing.assert_allclose(scan.wavelengths_nm, [1500.123456, 1501, 1502])
        assert np.isnan(scan.detector_data[0, 1]) and np.isposinf(scan.detector_data[0, 2])
        assert np.isneginf(scan.detector_data[1, 2])
    else:
        np.testing.assert_equal(scan.wavelengths_nm, _measurement().wavelengths_nm)
        np.testing.assert_equal(scan.detector_data, _measurement().detector_data)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("# SchemaVersion: 2", "# SchemaVersion: 9", "Unsupported scan schema version"),
        ("# ActiveDetectors: DE_3,DE_1", "# ActiveDetectors: ", "Active detector count"),
        ("# OpticalDetectorMask(DE1-DE4): 1,0,1,0", "# OpticalDetectorMask(DE1-DE4): 1,0,0,0", "mask is inconsistent"),
        ("# OpticalDetectorMask(DE1-DE4): 1,0,1,0", "# OpticalDetectorMask(DE1-DE4): 1,2,1,0", "four 0/1 values"),
        ("# CompletedAtUTC: 2026-10-01T12:30:00Z", "# CompletedAtUTC: yesterday", "valid ISO-8601"),
        ("# ActiveDetectorCount: 2", "# ActiveDetectorCount: 0", "Active detector count"),
        ("# ActiveDetectors: DE_3,DE_1", "# ActiveDetectors: DE_3,DE_3", "contain duplicates"),
        ("# Backend: fixture.backend\n", "", "Missing required metadata: Backend"),
        ("WL_[nm]", "wavelength", "wavelength data column"),
    ],
)
def test_csv_rejects_invalid_metadata(tmp_path, old, new, message):
    payload = build_scan_export_v2(_measurement())
    text = payload.csv_header.replace(old, new)
    body = "" if old == "WL_[nm]" else "\n".join(",".join(map(str, row)) for row in payload.csv_data)
    path = tmp_path / "bad.csv"
    path.write_text(text + "\n" + body, encoding="utf-8")
    with pytest.raises(ScanImportError, match=message):
        load_scan(path)


def test_csv_streaming_parser_ignores_blank_records_and_rejects_no_samples(tmp_path):
    payload = build_scan_export_v2(_measurement())
    path = tmp_path / "blank-records.csv"
    data = "\n".join(",".join(map(str, row)) for row in payload.csv_data)
    path.write_text("\ufeff" + payload.csv_header + "\n\n" + data + "\n, , , ,\n", encoding="utf-8")
    assert load_scan(path).wavelengths_nm.size == 3
    path.write_text(payload.csv_header + "\n\n, , , ,\n", encoding="utf-8")
    with pytest.raises(ScanImportError, match="no wavelength samples"):
        load_scan(path)


def test_mat_rejects_ambiguous_dimensions_corrupt_files_and_length_mismatch(tmp_path):
    payload = build_scan_export_v2(_measurement())
    malformed = {**payload.mat_data, "wl_nm": np.ones((2, 2))}
    path = tmp_path / "bad.mat"
    savemat(path, malformed)
    with pytest.raises(ScanImportError, match="must be a vector"):
        load_scan(path)
    malformed_len = {**payload.mat_data, "transfer_function_det_3_dB": np.array([1.0, 2.0])}
    savemat(path, malformed_len)
    with pytest.raises(ScanImportError, match="exactly one sample per wavelength"):
        load_scan(path)
    path.write_bytes(b"not a MAT file")
    with pytest.raises(ScanImportError):
        load_scan(path)


@pytest.mark.parametrize("contents,suffix", [(b"", ".csv"), (b"x", ".txt"), (b"bad", ".mat")])
def test_import_rejects_empty_or_unsupported_inputs(tmp_path, contents, suffix):
    path = tmp_path / f"input{suffix}"
    path.write_bytes(contents)
    with pytest.raises(ScanImportError):
        load_scan(path)


def test_import_rejects_excessive_input_size(tmp_path, monkeypatch):
    from logic import scan_import

    path = tmp_path / "large.csv"
    path.write_bytes(b"0123456789")
    monkeypatch.setattr(scan_import, "MAX_SCAN_FILE_BYTES", 5)
    with pytest.raises(ScanImportError, match="exceeds the 32 MiB import limit"):
        load_scan(path)


def test_csv_uses_fast_numeric_parser_for_standard_schema_v2_data(tmp_path, monkeypatch):
    from logic import scan_import

    payload = build_scan_export_v2(_measurement())
    path = tmp_path / "fast-import.csv"
    path.write_text(
        payload.csv_header
        + "\n1500.1234567890123,1.2345678901234567,0,-1e-300,inf"
        + "\n1500.1234567890125,nan,-inf,3.141592653589793,0\n",
        encoding="utf-8",
    )

    def unexpected_csv_fallback(*_args, **_kwargs):
        pytest.fail("Normal numeric schema-v2 files must use the NumPy fast path")

    monkeypatch.setattr(scan_import.csv, "reader", unexpected_csv_fallback)
    imported = load_scan(path)

    np.testing.assert_array_equal(imported.wavelengths_nm, [1500.1234567890123, 1500.1234567890125])
    np.testing.assert_array_equal(imported.detector_data[0], [-1e-300, 3.141592653589793])
    np.testing.assert_array_equal(imported.detector_data[1], [1.2345678901234567, np.nan])
    assert imported.detectors == (Detector.DE_3, Detector.DE_1)
    assert not imported.detector_data.flags.writeable


@pytest.mark.parametrize(
    ("body", "expected_error"),
    [
        ("1500,1\n", "unexpected number of columns"),
        ("1500,1,2,3,4,5\n", "unexpected number of columns"),
        ("1500,invalid,2,3,4\n", "invalid numeric scan data"),
        ("1500,1,2,3,4\n# unexpected row\n", "unexpected number of columns"),
        ("\n\n", "no wavelength samples"),
    ],
)
def test_csv_fast_parser_fallback_preserves_original_validation(tmp_path, body, expected_error):
    path = tmp_path / "invalid-data.csv"
    payload = build_scan_export_v2(_measurement())
    path.write_text(payload.csv_header + "\n" + body, encoding="utf-8")
    with pytest.raises(ScanImportError, match=expected_error):
        load_scan(path)


def test_csv_fallback_preserves_blank_comma_records_and_quoted_multiline_values(tmp_path):
    payload = build_scan_export_v2(_measurement())
    path = tmp_path / "unusual-valid.csv"
    path.write_text(
        payload.csv_header + '\n"1500\n",1,2,3,4\n, , , ,\n1501,2,3,4,5\n',
        encoding="utf-8",
    )
    imported = load_scan(path)
    np.testing.assert_array_equal(imported.wavelengths_nm, [1500.0, 1501.0])
    np.testing.assert_array_equal(imported.detector_data, [[3.0, 4.0], [1.0, 2.0]])

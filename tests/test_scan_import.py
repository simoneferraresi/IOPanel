"""Pure-Python schema-v2 CSV/MAT scan import validation and fast-parser tests."""

from __future__ import annotations

import io
from datetime import UTC, datetime

import numpy as np
import pytest
from scipy.io import savemat

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput
from logic.scan_export import build_scan_export_v2
from logic.scan_import import ImportedScan, ScanImportError, load_scan
from logic.scan_measurement import ScanMeasurement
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

    assert scan_import.MAX_SCAN_FILE_BYTES == 64 * 1024 * 1024

    path = tmp_path / "large.csv"
    path.write_bytes(b"0123456789")
    monkeypatch.setattr(scan_import, "MAX_SCAN_FILE_BYTES", 5)
    with pytest.raises(ScanImportError, match="exceeds the 5 bytes import limit"):
        load_scan(path)

    monkeypatch.setattr(scan_import, "MAX_SCAN_FILE_BYTES", 1024 * 1024)
    big_stub = tmp_path / "over_one_mib.csv"
    big_stub.write_bytes(b"0" * (1024 * 1024 + 1))
    with pytest.raises(ScanImportError, match="exceeds the 1 MiB import limit"):
        load_scan(big_stub)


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


def test_mat_whosmat_rejects_decompression_bomb_before_loadmat(tmp_path, monkeypatch):
    import scipy.io as sio

    from logic import scan_import

    bomb_path = tmp_path / "compressed_bomb.mat"
    savemat(bomb_path, {"wl_nm": np.zeros(50_000, dtype=np.float64)}, do_compression=True)
    assert bomb_path.stat().st_size < 10_000

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run when whosmat exceeds uncompressed budget"),
    )

    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(bomb_path)


@pytest.mark.parametrize("fmt", ["csv", "mat"])
def test_comment_leading_and_trailing_whitespace_survives_round_trip(tmp_path, fmt):
    comment = "  leading spaces\n\tindented line  "
    payload = build_scan_export_v2(_measurement(), comment=comment)
    path = tmp_path / f"whitespace.{fmt}"
    if fmt == "csv":
        write_scan_csv(path, payload)
    else:
        savemat(path, payload.mat_data, do_compression=True)

    imported = load_scan(path)
    assert imported.comment == comment


@pytest.mark.parametrize("fmt", ["csv", "mat"])
def test_import_preserves_optical_dropout_nonfinite_detector_values_and_rejects_bad_wavelengths(tmp_path, fmt):
    # Guardrail: detector_data NaN/+Inf/-Inf represent optical dropouts and must be preserved.
    payload = build_scan_export_v2(_measurement())
    path = tmp_path / f"dropouts.{fmt}"
    if fmt == "csv":
        write_scan_csv(path, payload)
    else:
        savemat(path, payload.mat_data, do_compression=True)

    imported = load_scan(path)
    assert np.isnan(imported.detector_data[0, 1])
    assert np.isposinf(imported.detector_data[0, 2])
    assert np.isneginf(imported.detector_data[1, 2])

    # Non-finite or non-positive wavelengths must be rejected.
    for bad_wl in (float("nan"), float("inf"), 0.0, -1550.0):
        bad_path = tmp_path / f"bad_wl_{bad_wl}.{fmt}"
        if fmt == "csv":
            bad_rows = payload.csv_data.copy()
            bad_rows[0, 0] = bad_wl
            buffer = io.StringIO()
            np.savetxt(buffer, bad_rows, delimiter=",", header=payload.csv_header, comments="", fmt="%.6f")
            bad_path.write_text(buffer.getvalue(), encoding="utf-8")
        else:
            bad_mat = dict(payload.mat_data)
            bad_wl_arr = bad_mat["wl_nm"].copy()
            bad_wl_arr[0] = bad_wl
            bad_mat["wl_nm"] = bad_wl_arr
            savemat(bad_path, bad_mat, do_compression=True)
        with pytest.raises(ScanImportError, match="(?i)wavelength"):
            load_scan(bad_path)


def test_import_stays_backward_compatible_with_legacy_v2_zero_fill_and_nonfinite_pout(tmp_path):
    payload = build_scan_export_v2(_measurement())
    legacy_header_lines = [
        line
        for line in payload.csv_header.splitlines()
        if not line.startswith(("# DetectorUnit", "# InactiveDetectorFill"))
    ]
    legacy_header_lines.insert(2, "# Pout(dBm): nan")
    legacy_rows = np.where(np.isnan(payload.csv_data), 0.0, payload.csv_data)
    # Keep active detector optical dropout NaN in DE_3 column (column 3)
    legacy_rows[1, 3] = np.nan

    csv_path = tmp_path / "legacy_v2.csv"
    buffer = io.StringIO()
    np.savetxt(buffer, legacy_rows, delimiter=",", header="\n".join(legacy_header_lines), comments="", fmt="%.6f")
    csv_path.write_text(buffer.getvalue(), encoding="utf-8")

    imported_csv = load_scan(csv_path)
    assert imported_csv.final_pout is None
    assert imported_csv.detector_unit == "dB"
    assert np.isnan(imported_csv.detector_data[0, 1])

    legacy_mat = dict(payload.mat_data)
    legacy_mat.pop("detector_unit", None)
    legacy_mat.pop("detector_unit_status", None)
    legacy_mat.pop("inactive_detector_fill", None)
    legacy_mat["pout_dBm"] = np.float64(np.nan)
    legacy_mat["transfer_function_det_2_dB"] = np.zeros(3, dtype=float)
    legacy_mat["transfer_function_det_4_dB"] = np.zeros(3, dtype=float)
    mat_path = tmp_path / "legacy_v2.mat"
    savemat(mat_path, legacy_mat, do_compression=True)

    imported_mat = load_scan(mat_path)
    assert imported_mat.final_pout is None
    assert imported_mat.detector_unit == "dB"
    assert np.isnan(imported_mat.detector_data[0, 1])


def test_mat_streaming_precheck_rejects_compressed_extra_struct_bomb_before_whosmat(tmp_path, monkeypatch):
    """W2-01: compressed extra_struct bomb must be rejected by streaming pre-check before whosmat() or loadmat()."""
    import scipy.io as sio

    from logic import scan_import

    payload = build_scan_export_v2(_measurement())
    bomb_data = dict(payload.mat_data)
    bomb_data["extra_struct"] = {"payload": np.zeros(50_000, dtype=np.float64)}
    bomb_path = tmp_path / "extra_struct_bomb.mat"
    savemat(bomb_path, bomb_data, do_compression=True)
    assert bomb_path.stat().st_size < 10_000

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    monkeypatch.setattr(
        sio,
        "whosmat",
        lambda *_args, **_kwargs: pytest.fail("whosmat must not run when MAT-v5 stream exceeds budget"),
    )
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run when MAT-v5 stream exceeds budget"),
    )

    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(bomb_path)


def test_mat_whosmat_rejects_comment_as_struct_bomb_before_loadmat(tmp_path, monkeypatch):
    """W2-01: allowed field disguised as a MATLAB struct must be rejected before loadmat() runs."""
    import scipy.io as sio

    from logic import scan_import

    payload = build_scan_export_v2(_measurement())

    # 1) Small under-budget comment-as-struct: caught by allowed_fields class whitelist before loadmat().
    small_bomb = dict(payload.mat_data)
    small_bomb["comment"] = {"nested": np.zeros(16, dtype=np.float64)}
    small_path = tmp_path / "comment_struct_small.mat"
    savemat(small_path, small_bomb, do_compression=True)

    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for unsupported struct class in allowed field"),
    )
    with pytest.raises(ScanImportError, match="unsupported MATLAB class 'struct'"):
        load_scan(small_path)

    # 2) Large compressed comment-as-struct: caught by streaming pre-check before whosmat() or loadmat().
    large_bomb = dict(payload.mat_data)
    large_bomb["comment"] = {"nested": np.zeros(50_000, dtype=np.float64)}
    large_path = tmp_path / "comment_struct_large.mat"
    savemat(large_path, large_bomb, do_compression=True)
    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    monkeypatch.setattr(
        sio,
        "whosmat",
        lambda *_args, **_kwargs: pytest.fail("whosmat must not run when compressed struct exceeds budget"),
    )
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(large_path)


def test_mat_load_restricts_variable_names_and_preserves_valid_v2_and_dropouts(tmp_path, monkeypatch):
    """W2-01: loadmat receives only allowed variable_names, ignores benign extras, and preserves NaN/Inf dropouts."""
    import scipy.io as sio

    payload = build_scan_export_v2(_measurement(), comment="ok")
    mat_with_extra = dict(payload.mat_data)
    mat_with_extra["benign_extra_struct"] = {"note": "ignored"}
    path = tmp_path / "valid_with_extra.mat"
    savemat(path, mat_with_extra, do_compression=True)

    observed_var_names: list[object] = []
    real_loadmat = sio.loadmat

    def spy_loadmat(file_name, *args, **kwargs):
        observed_var_names.append(kwargs.get("variable_names"))
        return real_loadmat(file_name, *args, **kwargs)

    monkeypatch.setattr(sio, "loadmat", spy_loadmat)
    imported = load_scan(path)

    assert len(observed_var_names) == 1
    assert isinstance(observed_var_names[0], list)
    assert "benign_extra_struct" not in observed_var_names[0]
    assert "wl_nm" in observed_var_names[0]
    assert imported.comment == "ok"
    assert np.isnan(imported.detector_data[0, 1])
    assert np.isposinf(imported.detector_data[0, 2])
    assert np.isneginf(imported.detector_data[1, 2])

    # Complex numeric array in a trace field is rejected cleanly.
    complex_mat = dict(payload.mat_data)
    complex_mat["transfer_function_det_1_dB"] = np.array([1.0 + 2.0j, 3.0 + 0.0j, 4.0 - 1.0j])
    complex_path = tmp_path / "complex_trace.mat"
    savemat(complex_path, complex_mat, do_compression=True)
    with pytest.raises(ScanImportError, match="real numeric"):
        load_scan(complex_path)


def test_mat_v5_stream_precheck_scipy_parity_bombs_and_valid_mat_v4(tmp_path, monkeypatch):
    """W2-01 Round 2: catch padding-desync, 0x0101, malformed endian bombs, and allow valid MAT-v4."""
    import struct

    import scipy.io as sio

    from logic import scan_import

    # Construct a valid 57-byte (non-8-byte-aligned) uncompressed miMATRIX element that
    # SciPy MatFile5Reader.read_var_header() advances over by exact num_bytes (no 8-byte padding).
    flags = struct.pack("<IIII", 6, 8, 6, 0)  # 16 bytes: miUINT32, 8 bytes, mxDOUBLE_CLASS
    dims = struct.pack("<IIII", 5, 8, 1, 9)  # 16 bytes: miINT32, 8 bytes, shape (1, 9)
    name = struct.pack("<II", (1 << 16) | 1, ord("x"))  # 8 bytes: small miINT8 "x"
    body = struct.pack("<II", 2, 9) + b"\x00" * 9  # 17 bytes: miUINT8, 9 bytes -> total 57 bytes
    raw_57_elem = struct.pack("<II", 14, len(flags + dims + name + body)) + flags + dims + name + body
    assert len(flags + dims + name + body) == 57

    bomb_buf = io.BytesIO()
    savemat(bomb_buf, {"extra_struct": {"payload": np.zeros(50_000, dtype=np.float64)}}, do_compression=True)
    bomb_elem = bomb_buf.getvalue()[128:]

    valid_payload = build_scan_export_v2(_measurement(), comment="v2 trailing")
    valid_v5_buf = io.BytesIO()
    savemat(valid_v5_buf, valid_payload.mat_data, do_compression=True)
    valid_v5_elems = valid_v5_buf.getvalue()[128:]

    hdr_prefix = b"MATLAB 5.0 MAT-file".ljust(124, b" ")

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    monkeypatch.setattr(
        sio,
        "whosmat",
        lambda *_args, **_kwargs: pytest.fail("whosmat must not run for MAT-v5 bombs or malformed headers"),
    )
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for MAT-v5 bombs or malformed headers"),
    )

    # 1a) Standard 0x0100/IM 57-byte padding-desync bomb (bomb only).
    desync_bomb = tmp_path / "desync_57_bomb.mat"
    desync_bomb.write_bytes(hdr_prefix + b"\x00\x01IM" + raw_57_elem + bomb_elem)
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(desync_bomb)

    # 1b) Standard 0x0100/IM 57-byte padding-desync bomb with valid schema-v2 trailing variables.
    desync_v2_bomb = tmp_path / "desync_57_v2_bomb.mat"
    desync_v2_bomb.write_bytes(hdr_prefix + b"\x00\x01IM" + raw_57_elem + bomb_elem + valid_v5_elems)
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(desync_v2_bomb)

    # 2) version=0x0101 bomb (major version 1 -> still stream-scanned and rejected).
    v0101_bomb = tmp_path / "v0101_bomb.mat"
    v0101_bomb.write_bytes(hdr_prefix + b"\x01\x01IM" + bomb_elem)
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(v0101_bomb)

    # 3) b"\x01\x00XX" malformed endian indicator -> fail closed before whosmat().
    xx_bomb = tmp_path / "endian_xx_bomb.mat"
    xx_bomb.write_bytes(hdr_prefix + b"\x01\x00XX" + bomb_elem)
    with pytest.raises(ScanImportError, match="endian indicator"):
        load_scan(xx_bomb)

    # 4) b"\x00\x01IX" malformed endian indicator -> fail closed before whosmat().
    ix_bomb = tmp_path / "endian_ix_bomb.mat"
    ix_bomb.write_bytes(hdr_prefix + b"\x00\x01IX" + bomb_elem)
    with pytest.raises(ScanImportError, match="endian indicator"):
        load_scan(ix_bomb)

    # All-zero 128-byte header -> rejected explicitly with ScanImportError.
    zero_header = tmp_path / "zero_header.mat"
    zero_header.write_bytes(b"\x00" * 128 + bomb_elem)
    with pytest.raises(ScanImportError, match="all zero bytes"):
        load_scan(zero_header)

    # 5) Valid MAT-v4 file containing b"\x00\x01IM" at bytes 124..128 must load cleanly.
    monkeypatch.undo()
    marker_float = struct.unpack("<d", b"\x00\x00\x01IM\x00\x00\x00")[0]
    pad_array = np.zeros(20, dtype=np.float64)
    pad_array[12] = marker_float
    mat_v4_dict = {"pad_v4": pad_array, **valid_payload.mat_data}
    mat_v4_path = tmp_path / "valid_mat_v4_with_im_marker.mat"
    savemat(mat_v4_path, mat_v4_dict, format="4")
    mat_v4_bytes = mat_v4_path.read_bytes()
    assert 0 in mat_v4_bytes[:4]
    assert mat_v4_bytes[124:128] == b"\x00\x01IM"

    imported_v4 = load_scan(mat_v4_path)
    assert imported_v4.source_format == "MAT"
    assert imported_v4.comment == "v2 trailing"
    assert imported_v4.detectors == (Detector.DE_3, Detector.DE_1)
    assert np.isnan(imported_v4.detector_data[0, 1])
    assert np.isposinf(imported_v4.detector_data[0, 2])
    assert np.isneginf(imported_v4.detector_data[1, 2])


def _write_mat_v4_var(buf: io.BytesIO, name: str, value: object, *, endian: str = "<") -> None:
    import struct

    order_prefix = 0 if endian == "<" else 1000
    name_bytes = name.encode("latin1") + b"\x00"
    if isinstance(value, str):
        raw = value.encode("latin1")
        dims = (1, len(raw)) if raw else (0, 0)
        mopt = order_prefix + 50 + 1  # P=5 (miUINT8), T=1 (mxCHAR_CLASS)
        data = raw
    else:
        arr = np.atleast_2d(np.asarray(value, dtype=np.dtype(f"{endian}f8")))
        dims = arr.shape
        mopt = order_prefix  # P=0 (miDOUBLE), T=0 (mxFULL_CLASS)
        data = arr.tobytes(order="F")
    buf.write(struct.pack(f"{endian}5i", mopt, dims[0], dims[1], 0, len(name_bytes)))
    buf.write(name_bytes)
    buf.write(data)


def _build_schema_v2_mat_v4(
    *,
    endian: str,
    comment: str,
    marker_bytes_124_128: bytes | None = None,
) -> bytes:
    import struct

    payload = build_scan_export_v2(_measurement(), comment=comment)
    buf = io.BytesIO()
    if marker_bytes_124_128 is not None:
        assert len(marker_bytes_124_128) == 4
        marker_val = struct.unpack(f"{endian}d", b"\x00" + marker_bytes_124_128 + b"\x00\x00\x00")[0]
        pad_arr = np.zeros(20, dtype=np.dtype(f"{endian}f8"))
        pad_arr[12] = marker_val
        _write_mat_v4_var(buf, "pad_v4", pad_arr, endian=endian)
    for key, val in payload.mat_data.items():
        _write_mat_v4_var(buf, key, val, endian=endian)
    raw = buf.getvalue()
    if marker_bytes_124_128 is not None:
        assert raw[124:128] == marker_bytes_124_128
    return raw


@pytest.mark.parametrize(
    ("case_name", "endian", "mopt", "mrows", "ncols", "imagf", "namlen", "tail_bytes"),
    [
        # Negative mrows/ncols across LE & BE, full/char/sparse/uint8, real & complex.
        ("neg_mrows_le_full_real", "<", 0, -1, 3, 0, 4, b"var\x00" + b"\x00" * 32),
        ("neg_ncols_le_full_real", "<", 0, 3, -1, 0, 4, b"var\x00" + b"\x00" * 32),
        ("neg_mrows_be_full_real", ">", 1000, -1, 3, 0, 4, b"var\x00" + b"\x00" * 32),
        ("neg_ncols_be_full_complex", ">", 1000, 1, -2, 1, 4, b"var\x00" + b"\x00" * 32),
        ("neg_dims_le_char_uint8", "<", 51, 1, -24, 0, 4, b"var\x00" + b"\x00" * 32),
        ("neg_dims_be_char_uint8", ">", 1051, -24, 1, 0, 4, b"var\x00" + b"\x00" * 32),
        ("neg_dims_le_sparse", "<", 2, -4, 3, 0, 4, b"var\x00" + b"\x00" * 32),
        ("neg_dims_be_sparse_complex", ">", 1002, 3, -4, 1, 4, b"var\x00" + b"\x00" * 32),
        ("neg_dims_le_uint8_complex", "<", 50, -1, 12, 1, 4, b"var\x00" + b"\x00" * 32),
        # Negative namlen (LE & BE).
        ("neg_namlen_le", "<", 0, 1, 1, 0, -1, b"\x00" * 16),
        ("neg_namlen_be", ">", 1000, 1, 1, 0, -5, b"\x00" * 16),
        # Strictly positive int32 dims that wrap np.int64 to -32 (SciPy infinite loop DoS!).
        ("pos_int64_overflow_le_real", "<", 0, 2147483644, 1073741826, 0, 12, b"loop_real_x\x00"),
        ("pos_int64_overflow_be_real", ">", 1000, 2147483644, 1073741826, 0, 12, b"loop_real_x\x00"),
        ("pos_int64_overflow_le_complex", "<", 0, 1073741822, 1073741826, 1, 12, b"loop_cmplx_\x00"),
        ("pos_int64_overflow_be_complex", ">", 1000, 1073741822, 1073741826, 1, 12, b"loop_cmplx_\x00"),
        # Unsupported / invalid mopt codes and imagf flags.
        ("mopt_5000_keyerror", "<", 5000, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("mopt_2000_vax_d", "<", 2000, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("mopt_3000_vax_g", "<", 3000, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("mopt_4000_cray", "<", 4000, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("mopt_invalid_O", "<", 100, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("mopt_invalid_P", "<", 60, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("mopt_invalid_T", "<", 3, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("invalid_imagf_2", "<", 0, 1, 1, 2, 4, b"var\x00" + b"\x00" * 16),
        ("invalid_imagf_neg", "<", 0, 1, 1, -1, 4, b"var\x00" + b"\x00" * 16),
        # Truncated data extent (next_pos > file_size).
        ("truncated_extent_le", "<", 0, 10, 10, 0, 4, b"var\x00" + b"\x00" * 16),
        ("truncated_extent_be", ">", 1000, 10, 10, 0, 4, b"var\x00" + b"\x00" * 16),
    ],
)
def test_mat_v4_stream_precheck_rejects_malformed_and_overflow_headers_before_whosmat(
    tmp_path, monkeypatch, case_name, endian, mopt, mrows, ncols, imagf, namlen, tail_bytes
):
    """W2-01-R3: MAT-v4 pre-check must reject negative/overflow/invalid headers instantaneously before whosmat()."""
    import struct

    import scipy.io as sio

    path = tmp_path / f"{case_name}.mat"
    raw = struct.pack(f"{endian}5i", mopt, mrows, ncols, imagf, namlen) + tail_bytes
    assert 0 in raw[:4]
    path.write_bytes(raw)

    monkeypatch.setattr(
        sio,
        "whosmat",
        lambda *_args, **_kwargs: pytest.fail(f"whosmat must not run for malformed MAT-v4 case {case_name}"),
    )
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail(f"loadmat must not run for malformed MAT-v4 case {case_name}"),
    )

    with pytest.raises(ScanImportError):
        load_scan(path)


@pytest.mark.parametrize("endian", ["<", ">"])
@pytest.mark.parametrize("marker", [b"\x00\x01IM", b"\x00\x01MI"])
def test_valid_mat_v4_le_and_be_with_v5_marker_at_bytes_124_128_loads_cleanly(tmp_path, endian, marker):
    """W2-01-R3: valid LE and BE MAT-v4 files containing b'\\x00\\x01IM' or b'\\x00\\x01MI' at 124..128 load cleanly."""
    path = tmp_path / f"v4_{'le' if endian == '<' else 'be'}_{marker[2:].decode('ascii')}.mat"
    raw = _build_schema_v2_mat_v4(endian=endian, comment="v4 valid", marker_bytes_124_128=marker)
    assert 0 in raw[:4]
    assert raw[124:128] == marker
    path.write_bytes(raw)

    imported = load_scan(path)
    assert imported.source_format == "MAT"
    assert imported.comment == "v4 valid"
    assert imported.detectors == (Detector.DE_3, Detector.DE_1)
    assert np.isnan(imported.detector_data[0, 1])
    assert np.isposinf(imported.detector_data[0, 2])
    assert np.isneginf(imported.detector_data[1, 2])


def test_mat_whosmat_chars_as_strings_false_catches_char_budget_and_negative_trailing_dim(tmp_path, monkeypatch):
    """W2-01-R3b: whosmat(chars_as_strings=False) preserves full char shape for budget and negative-dim checks."""
    import struct

    import scipy.io as sio

    from logic import scan_import

    # (a1) Oversized MAT-v5 mxCHAR_CLASS comment ("C" * 58_000 -> 232 KiB in U1 > 64 KiB budget).
    big_comment = "C" * 58_000
    payload_big = build_scan_export_v2(_measurement(), comment=big_comment)
    v5_big_path = tmp_path / "v5_big_comment.mat"
    savemat(v5_big_path, payload_big.mat_data, do_compression=True)

    # (a2) Oversized MAT-v4 mxCHAR_CLASS comment (58 KB on disk <= 64 KiB, but 232 KiB in U1 > 64 KiB budget).
    v4_big_path = tmp_path / "v4_big_comment.mat"
    v4_big_path.write_bytes(_build_schema_v2_mat_v4(endian="<", comment=big_comment))

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run when mxCHAR_CLASS exceeds budget or has neg dim"),
    )

    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(v5_big_path)
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(v4_big_path)

    # (b) MAT-v5 mxCHAR_CLASS with negative trailing dimension (1, -5) must be rejected before loadmat().
    flags = struct.pack("<IIII", 6, 8, 4, 0)  # mxCHAR_CLASS = 4
    dims = struct.pack("<IIii", 5, 8, 1, -5)  # shape (1, -5)
    name = struct.pack("<II", 1, 7) + b"comment\x00"
    data = struct.pack("<II", 2, 0)
    body = flags + dims + name + data
    neg_char_path = tmp_path / "v5_neg_char_dim.mat"
    neg_char_path.write_bytes(
        b"MATLAB 5.0 MAT-file".ljust(124, b" ") + b"\x00\x01IM" + struct.pack("<II", 14, len(body)) + body
    )
    with pytest.raises(ScanImportError, match="negative dimensions"):
        load_scan(neg_char_path)

    # (c) Valid empty-comment and non-empty-comment schema-v2 MAT-v5 and MAT-v4 files still load cleanly.
    monkeypatch.undo()
    for comment_text in ("", "non-empty comment"):
        p_v5 = tmp_path / f"v5_ok_{len(comment_text)}.mat"
        savemat(p_v5, build_scan_export_v2(_measurement(), comment=comment_text).mat_data, do_compression=True)
        imp_v5 = load_scan(p_v5)
        assert imp_v5.comment == comment_text

        p_v4 = tmp_path / f"v4_ok_{len(comment_text)}.mat"
        p_v4.write_bytes(_build_schema_v2_mat_v4(endian="<", comment=comment_text))
        imp_v4 = load_scan(p_v4)
        assert imp_v4.comment == comment_text


def _pad8(data: bytes) -> bytes:
    rem = len(data) % 8
    return data if rem == 0 else data + b"\x00" * (8 - rem)


def _build_mat_v5_subelement(mdtype: int, payload: bytes, *, endian: str = "<") -> bytes:
    import struct

    return struct.pack(f"{endian}II", mdtype, len(payload)) + _pad8(payload)


def _build_mat_v5_matrix_element(
    *,
    name: str,
    flags_class: int,
    dims: tuple[int, ...],
    data_subelement: bytes,
    endian: str = "<",
    compressed: bool = False,
) -> bytes:
    import struct
    import zlib

    flags = _build_mat_v5_subelement(6, struct.pack(f"{endian}2I", flags_class, 0), endian=endian)
    dims_payload = struct.pack(f"{endian}{len(dims)}i", *dims) if dims else b""
    dims_sub = _build_mat_v5_subelement(5, dims_payload, endian=endian)
    name_sub = _build_mat_v5_subelement(1, name.encode("latin1"), endian=endian)
    body = flags + dims_sub + name_sub + data_subelement
    matrix = struct.pack(f"{endian}II", 14, len(body)) + body
    if compressed:
        comp = zlib.compress(matrix)
        return struct.pack(f"{endian}II", 15, len(comp)) + comp
    return matrix


def _wrap_mat_v5_file(elements: bytes, *, endian: str = "<") -> bytes:
    import struct

    ver_endian = struct.pack(f"{endian}H", 0x0100) + (b"IM" if endian == "<" else b"MI")
    return b"MATLAB 5.0 MAT-file".ljust(124, b" ") + ver_endian + elements


@pytest.mark.parametrize("endian", ["<", ">"])
@pytest.mark.parametrize("compressed", [False, True])
def test_mat_v5_rejects_zero_dim_char_before_loadmat(tmp_path, monkeypatch, endian, compressed):
    """W2-01-R4: 0-D mxCHAR_CLASS (shape == ()) must be rejected before loadmat() to prevent 0xC0000005."""
    import scipy.io as sio

    data_sub = _build_mat_v5_subelement(16, b"", endian=endian)
    elem = _build_mat_v5_matrix_element(
        name="comment",
        flags_class=4,  # mxCHAR_CLASS
        dims=(),
        data_subelement=data_sub,
        endian=endian,
        compressed=compressed,
    )
    path = tmp_path / f"zero_dim_char_{'le' if endian == '<' else 'be'}_{compressed}.mat"
    path.write_bytes(_wrap_mat_v5_file(elem, endian=endian))

    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for 0-D mxCHAR_CLASS"),
    )
    with pytest.raises(ScanImportError, match="empty dimensions"):
        load_scan(path)


def test_mat_v5_rejects_is_logical_disguised_nonprimitive_and_char_bombs_before_loadmat(tmp_path, monkeypatch):
    """W2-01-R4b: is_logical (0x0200) must never mask true mclass for cell/struct/object/sparse/unknown/char."""
    import scipy.io as sio

    from logic import scan_import

    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for is_logical-disguised invalid/oversized fields"),
    )

    # 1) mxCELL_CLASS | is_logical (0x0201) outer (1, 1) carrying nested 40 MB char AND nested 0-D char.
    nested_0d_char = _build_mat_v5_matrix_element(
        name="",
        flags_class=4,
        dims=(),
        data_subelement=_build_mat_v5_subelement(16, b""),
    )
    cell_0d_elem = _build_mat_v5_matrix_element(
        name="comment",
        flags_class=0x0201,
        dims=(1, 1),
        data_subelement=nested_0d_char,
        compressed=True,
    )
    cell_0d_path = tmp_path / "cell_logical_nested_0d.mat"
    cell_0d_path.write_bytes(_wrap_mat_v5_file(cell_0d_elem))
    with pytest.raises(ScanImportError, match="unsupported MATLAB class 'cell'"):
        load_scan(cell_0d_path)

    nested_40mb_char = _build_mat_v5_matrix_element(
        name="",
        flags_class=4,
        dims=(1, 10_000_000),
        data_subelement=_build_mat_v5_subelement(16, b"A" * 10_000_000),
    )
    cell_40mb_elem = _build_mat_v5_matrix_element(
        name="comment",
        flags_class=0x0201,
        dims=(1, 1),
        data_subelement=nested_40mb_char,
        compressed=True,
    )
    cell_40mb_path = tmp_path / "cell_logical_nested_40mb.mat"
    cell_40mb_path.write_bytes(_wrap_mat_v5_file(cell_40mb_elem))
    with pytest.raises(ScanImportError, match="unsupported MATLAB class 'cell'"):
        load_scan(cell_40mb_path)

    # 2) mxSTRUCT/mxOBJECT/mxSPARSE/unknown(99) OR'd with is_logical (0x0200).
    for flags_class, expected_label in (
        (0x0202, "struct"),
        (0x0203, "object"),
        (0x0205, "sparse"),
        (0x0200 | 99, "code 99"),
    ):
        elem = _build_mat_v5_matrix_element(
            name="comment",
            flags_class=flags_class,
            dims=(1, 1),
            data_subelement=_build_mat_v5_subelement(2, b"\x00"),
            compressed=True,
        )
        path = tmp_path / f"logical_mask_{flags_class:x}.mat"
        path.write_bytes(_wrap_mat_v5_file(elem))
        with pytest.raises(ScanImportError, match=f"unsupported MATLAB class '{expected_label}'"):
            load_scan(path)

    # 3) mxCHAR_CLASS | is_logical (0x0204): must budget at 4 B/char (true mclass=4), not 1 B/char.
    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    char_58k_elem = _build_mat_v5_matrix_element(
        name="comment",
        flags_class=0x0204,
        dims=(1, 58_000),
        data_subelement=_build_mat_v5_subelement(16, b"C" * 58_000),
        compressed=True,
    )
    char_58k_path = tmp_path / "char_logical_58k.mat"
    char_58k_path.write_bytes(_wrap_mat_v5_file(char_58k_elem))
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(char_58k_path)

    # 4) 64-byte empty-tag mxCHAR_CLASS | is_logical (0x0204) claiming dims=(1, 100_000).
    char_empty_tag_elem = _build_mat_v5_matrix_element(
        name="comment",
        flags_class=0x0204,
        dims=(1, 100_000),
        data_subelement=_build_mat_v5_subelement(16, b""),
        compressed=False,
    )
    char_empty_tag_path = tmp_path / "char_logical_empty_tag.mat"
    char_empty_tag_path.write_bytes(_wrap_mat_v5_file(char_empty_tag_elem))
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(char_empty_tag_path)


def test_mat_rejects_complex_allowed_fields_in_mat_v5_and_mat_v4_before_loadmat(tmp_path, monkeypatch):
    """W2-01-R4c: complex allowed fields (MAT-v5 0x0809 uint8 and MAT-v4 imagf=1) rejected before loadmat()."""
    import struct

    import scipy.io as sio

    from logic import scan_import

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for complex allowed MAT fields"),
    )

    # 1) MAT-v5 mxUINT8_CLASS | is_complex (0x0809) with N=30_000 (60 KB stream <= 64 KiB, but 480 KB complex128).
    n = 30_000
    real_sub = _build_mat_v5_subelement(2, b"\x01" * n)
    imag_sub = _build_mat_v5_subelement(2, b"\x02" * n)
    v5_complex_elem = _build_mat_v5_matrix_element(
        name="wl_nm",
        flags_class=0x0809,
        dims=(1, n),
        data_subelement=real_sub + imag_sub,
        compressed=True,
    )
    v5_path = tmp_path / "v5_complex_uint8.mat"
    v5_path.write_bytes(_wrap_mat_v5_file(v5_complex_elem))
    with pytest.raises(ScanImportError, match="real numeric"):
        load_scan(v5_path)

    # 2) MAT-v4 complex allowed field (imagf=1).
    name_bytes = b"wl_nm\x00"
    v4_complex = (
        struct.pack("<5i", 0, 1, 3, 1, len(name_bytes))
        + name_bytes
        + np.array([1550.0, 1551.0, 1552.0], dtype="<f8").tobytes()
        + np.array([0.1, 0.2, 0.3], dtype="<f8").tobytes()
    )
    v4_path = tmp_path / "v4_complex_wl.mat"
    v4_path.write_bytes(v4_complex)
    with pytest.raises(ScanImportError, match="real numeric"):
        load_scan(v4_path)


@pytest.mark.parametrize("mclass", [4, 6])  # mxCHAR_CLASS, mxDOUBLE_CLASS
@pytest.mark.parametrize("bad_mdtype", [0, 14, 15, 19])
def test_mat_v5_rejects_invalid_data_subelement_mdtype_before_loadmat(tmp_path, monkeypatch, mclass, bad_mdtype):
    """W2-01-R4 bonus: invalid data-subelement mdtype must raise ScanImportError before Cython loadmat()."""
    import scipy.io as sio

    field_name = "comment" if mclass == 4 else "wl_nm"
    elem = _build_mat_v5_matrix_element(
        name=field_name,
        flags_class=mclass,
        dims=(1, 1),
        data_subelement=_build_mat_v5_subelement(bad_mdtype, b"\x00" * 8),
        compressed=False,
    )
    path = tmp_path / f"bad_mdtype_{mclass}_{bad_mdtype}.mat"
    path.write_bytes(_wrap_mat_v5_file(elem))

    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for invalid data-subelement mdtype"),
    )
    with pytest.raises(ScanImportError, match=f"unsupported element data type {bad_mdtype}"):
        load_scan(path)


def test_mat_v5_allows_valid_logical_simulated_flag_and_benign_non_allowed_extras(tmp_path):
    """W2-01-R4 regression guard: valid simulated=True/False (0x0209), benign extra structs/complex, and dropouts pass."""
    for sim_flag in (True, False):
        meas = _measurement()
        meas = ScanMeasurement(
            settings=meas.settings,
            wavelengths_nm=meas.wavelengths_nm,
            detector_data=meas.detector_data,
            detectors=meas.detectors,
            final_pout=meas.final_pout,
            result_kind=meas.result_kind,
            raw_result_code=meas.raw_result_code,
            result_message=meas.result_message,
            backend=meas.backend,
            simulated=sim_flag,
            completed_at_utc=meas.completed_at_utc,
        )
        payload = build_scan_export_v2(meas, comment="r4 ok")
        mat_dict = dict(payload.mat_data)
        mat_dict["benign_extra_struct"] = {"info": "ignored"}
        mat_dict["benign_extra_complex"] = np.array([1.0 + 2.0j, 3.0 - 4.0j])
        path = tmp_path / f"valid_sim_{sim_flag}.mat"
        savemat(path, mat_dict, do_compression=True)

        imported = load_scan(path)
        assert imported.simulated is sim_flag
        assert imported.comment == "r4 ok"
        assert np.isnan(imported.detector_data[0, 1])
        assert np.isposinf(imported.detector_data[0, 2])
        assert np.isneginf(imported.detector_data[1, 2])


@pytest.mark.parametrize("name_nbytes", [257, 0x7FFFFFFF])
@pytest.mark.parametrize(("endian", "compressed"), [("<", False), (">", True)])
def test_mat_v5_r5a_rejects_oversized_name_nbytes_before_whosmat(
    tmp_path, monkeypatch, name_nbytes, endian, compressed
):
    """W2-01-R5a: name_nbytes exceeding enclosing miMATRIX must be rejected before whosmat()."""
    import struct
    import zlib

    import scipy.io as sio

    flags = _build_mat_v5_subelement(6, struct.pack(f"{endian}2I", 6, 0), endian=endian)
    dims = _build_mat_v5_subelement(5, struct.pack(f"{endian}2i", 1, 1), endian=endian)
    # Truncated name tag claiming name_nbytes with 0 payload bytes.
    bad_name_tag = struct.pack(f"{endian}II", 1, name_nbytes)
    body = flags + dims + bad_name_tag
    matrix = struct.pack(f"{endian}II", 14, len(body)) + body
    if compressed:
        comp = zlib.compress(matrix)
        elem = struct.pack(f"{endian}II", 15, len(comp)) + comp
    else:
        elem = matrix
    path = tmp_path / f"r5a_name_{name_nbytes}_{'le' if endian == '<' else 'be'}_{compressed}.mat"
    path.write_bytes(_wrap_mat_v5_file(elem, endian=endian))

    monkeypatch.setattr(
        sio,
        "whosmat",
        lambda *_args, **_kwargs: pytest.fail("whosmat must not run for truncated oversized name_nbytes"),
    )
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for truncated oversized name_nbytes"),
    )
    with pytest.raises(ScanImportError, match="truncated"):
        load_scan(path)


@pytest.mark.parametrize("data_nbytes", [0x7FFFFFFF, 0x08000000])
@pytest.mark.parametrize("mclass", [4, 6, 9])
@pytest.mark.parametrize("compressed", [False, True])
def test_mat_v5_r5b_rejects_oversized_data_nbytes_before_loadmat(
    tmp_path, monkeypatch, data_nbytes, mclass, compressed
):
    """W2-01-R5b: data_nbytes exceeding enclosing miMATRIX must be rejected before loadmat()."""
    import struct

    import scipy.io as sio

    field_name = "comment" if mclass == 4 else "wl_nm"
    data_mdtype = 16 if mclass == 4 else (9 if mclass == 6 else 2)
    # Data tag declares huge data_nbytes with only 8 bytes of payload.
    truncated_data_sub = struct.pack("<II", data_mdtype, data_nbytes) + b"\x00" * 8
    elem = _build_mat_v5_matrix_element(
        name=field_name,
        flags_class=mclass,
        dims=(1, 1),
        data_subelement=truncated_data_sub,
        compressed=compressed,
    )
    path = tmp_path / f"r5b_data_{data_nbytes}_{mclass}_{compressed}.mat"
    path.write_bytes(_wrap_mat_v5_file(elem))

    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for truncated oversized data_nbytes"),
    )
    with pytest.raises(ScanImportError, match="truncated"):
        load_scan(path)


@pytest.mark.parametrize(
    ("data_mdtype", "payload_kind"),
    [
        (16, "utf8_emoji_ascii"),
        (17, "utf16_emoji_ascii"),
        (2, "uint8_ascii"),
    ],
)
def test_mat_v5_r5c_budgets_char_data_nbytes_even_with_1x1_dims(tmp_path, monkeypatch, data_mdtype, payload_kind):
    """W2-01-R5c: mxCHAR_CLASS dims=(1, 1) with large data_nbytes must be budgeted by decoded UCS-4 size."""
    import scipy.io as sio

    from logic import scan_import

    if payload_kind == "utf8_emoji_ascii":
        payload_bytes = "😀".encode() + b"a" * (58_000 - 4)
    elif payload_kind == "utf16_emoji_ascii":
        payload_bytes = "😀".encode("utf-16-le") + ("a" * 28_998).encode("utf-16-le")
    else:
        payload_bytes = b"A" * 58_000
    assert len(payload_bytes) == 58_000
    elem = _build_mat_v5_matrix_element(
        name="comment",
        flags_class=4,
        dims=(1, 1),
        data_subelement=_build_mat_v5_subelement(data_mdtype, payload_bytes),
        compressed=True,
    )
    path = tmp_path / f"r5c_char_md{data_mdtype}.mat"
    path.write_bytes(_wrap_mat_v5_file(elem))

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run when mxCHAR_CLASS data_nbytes exceeds budget"),
    )
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(path)


@pytest.mark.parametrize("bad_char_mdtype", [3, 5, 6])
def test_mat_v5_r5c_rejects_non_char_mdtype_on_mxchar_class(tmp_path, monkeypatch, bad_char_mdtype):
    """W2-01-R5c: mxCHAR_CLASS only permits {1, 2, 4, 16, 17, 18}; reject 3/5/6 before loadmat()."""
    import scipy.io as sio

    elem = _build_mat_v5_matrix_element(
        name="comment",
        flags_class=4,
        dims=(1, 2),
        data_subelement=_build_mat_v5_subelement(bad_char_mdtype, b"\x00" * 8),
        compressed=False,
    )
    path = tmp_path / f"r5c_bad_char_md{bad_char_mdtype}.mat"
    path.write_bytes(_wrap_mat_v5_file(elem))

    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for invalid mxCHAR_CLASS mdtype"),
    )
    with pytest.raises(ScanImportError, match=f"unsupported element data type {bad_char_mdtype}"):
        load_scan(path)


@pytest.mark.parametrize("field_name", ["active_detector_ids", "active_detector_mask"])
@pytest.mark.parametrize("dtype", [np.uint8, np.float64])
def test_r5d_rejects_oversized_detector_id_and_mask_vectors_before_loadmat_and_vector(
    tmp_path, monkeypatch, field_name, dtype
):
    """W2-01-R5d: oversized active_detector_ids/mask rejected before loadmat() and before _vector()."""
    import scipy.io as sio

    from logic import scan_import

    payload = build_scan_export_v2(_measurement())
    mat_dict = dict(payload.mat_data)
    mat_dict[field_name] = np.ones(100_000, dtype=dtype)
    path = tmp_path / f"r5d_{field_name}_{dtype.__name__}.mat"
    savemat(path, mat_dict, do_compression=True)

    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for oversized detector ID/mask vector"),
    )
    monkeypatch.setattr(
        scan_import,
        "_vector",
        lambda *_args, **_kwargs: pytest.fail("_vector must not run for oversized detector ID/mask vector"),
    )
    with pytest.raises(ScanImportError):
        load_scan(path)


def test_r5d_csv_rejects_huge_active_detectors_list_fast(tmp_path):
    """W2-01-R5d: CSV header with >4 ActiveDetectors entries fails fast via bounded split."""
    payload = build_scan_export_v2(_measurement())
    huge_active = "# ActiveDetectors: " + ",".join(["DE_1"] * 20_000)
    bad_header = payload.csv_header.replace("# ActiveDetectors: DE_3,DE_1", huge_active)
    path = tmp_path / "r5d_huge_active.csv"
    buffer = io.StringIO()
    np.savetxt(buffer, payload.csv_data, delimiter=",", header=bad_header, comments="", fmt="%.6f")
    path.write_text(buffer.getvalue().replace(payload.csv_header, bad_header), encoding="utf-8")

    with pytest.raises(ScanImportError, match="Active detector count"):
        load_scan(path)


def test_r5e_budgets_narrow_uint8_traces_at_decoded_float64_size_mat_v5_and_v4(tmp_path, monkeypatch):
    """W2-01-R5e: 5 uint8 trace arrays (10 KB raw) promote to 80 KB float64 -> rejected under 64 KiB budget."""
    import struct

    import scipy.io as sio

    from logic import scan_import

    n = 2_000
    payload = build_scan_export_v2(_measurement())
    v5_dict = dict(payload.mat_data)
    for key in ("wl_nm", *(f"transfer_function_det_{i}_dB" for i in range(1, 5))):
        v5_dict[key] = np.ones(n, dtype=np.uint8)
    v5_path = tmp_path / "r5e_uint8_v5.mat"
    savemat(v5_path, v5_dict, do_compression=True)

    # MAT-v4 with 5 uint8 (P=5, T=0) trace arrays: raw 10 KB <= 64 KiB, decoded float64 80 KB > 64 KiB.
    v4_buf = io.BytesIO()
    for key in ("wl_nm", *(f"transfer_function_det_{i}_dB" for i in range(1, 5))):
        nb = key.encode("latin1") + b"\x00"
        v4_buf.write(struct.pack("<5i", 50, 1, n, 0, len(nb)))  # M=0, O=0, P=5 (uint8), T=0 (full)
        v4_buf.write(nb)
        v4_buf.write(b"\x01" * n)
    v4_path = tmp_path / "r5e_uint8_v4.mat"
    v4_path.write_bytes(v4_buf.getvalue())

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run when float64 trace budget is exceeded"),
    )
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(v5_path)
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(v4_path)


def test_r5_valid_regressions_unpadded_57byte_and_unicode_control_comment_roundtrip(tmp_path):
    """W2-01-R5: 57-byte unpadded miMATRIX and unicode/control-char comments survive round-trip cleanly."""
    import struct

    # 1) Valid schema-v2 MAT-v5 with unicode + control char comment ("  café\n\x01  ") and empty comment ("").
    for comment_text in ("", "  café\n\x01  "):
        payload = build_scan_export_v2(_measurement(), comment=comment_text)
        p = tmp_path / f"r5_comment_{len(comment_text)}.mat"
        savemat(p, payload.mat_data, do_compression=True)
        imported = load_scan(p)
        assert imported.comment == comment_text
        assert np.isnan(imported.detector_data[0, 1])
        assert np.isposinf(imported.detector_data[0, 2])
        assert np.isneginf(imported.detector_data[1, 2])

    # 2) Valid schema-v2 MAT-v5 containing a benign 57-byte unpadded miMATRIX element alongside valid v2 vars.
    flags = struct.pack("<IIII", 6, 8, 6, 0)
    dims = struct.pack("<IIII", 5, 8, 1, 9)
    name = struct.pack("<II", (1 << 16) | 1, ord("x"))
    body = struct.pack("<II", 2, 9) + b"\x00" * 9
    raw_57 = struct.pack("<II", 14, len(flags + dims + name + body)) + flags + dims + name + body
    assert len(flags + dims + name + body) == 57

    valid_payload = build_scan_export_v2(_measurement(), comment="  café\n\x01  ")
    v5_buf = io.BytesIO()
    savemat(v5_buf, valid_payload.mat_data, do_compression=True)
    v5_elems = v5_buf.getvalue()[128:]
    path_57 = tmp_path / "r5_valid_with_57byte_unpadded.mat"
    path_57.write_bytes(_wrap_mat_v5_file(raw_57 + v5_elems))

    imported_57 = load_scan(path_57)
    assert imported_57.comment == "  café\n\x01  "
    assert imported_57.detectors == (Detector.DE_3, Detector.DE_1)


@pytest.mark.parametrize("shape_id", ["4000x1", "2000x2", "4000x1x1"])
@pytest.mark.parametrize("field_name", ["comment", "speed_nms"])
def test_r6a_rejects_multirow_mxchar_mat_v5_before_loadmat(tmp_path, monkeypatch, shape_id, field_name):
    """W2-01-R6a: multi-row mxCHAR_CLASS in MAT-v5 is rejected before loadmat()."""
    import math

    import scipy.io as sio

    dims_map = {
        "4000x1": (4000, 1),
        "2000x2": (2000, 2),
        "4000x1x1": (4000, 1, 1),
    }
    dims = dims_map[shape_id]
    elem = _build_mat_v5_matrix_element(
        name=field_name,
        flags_class=4,
        dims=dims,
        data_subelement=_build_mat_v5_subelement(2, b"a" * math.prod(dims)),
        compressed=True,
    )
    path = tmp_path / f"r6a_v5_{field_name}_{shape_id}.mat"
    path.write_bytes(_wrap_mat_v5_file(elem))

    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for multi-row mxCHAR_CLASS"),
    )
    with pytest.raises(ScanImportError, match="scalar string"):
        load_scan(path)


@pytest.mark.parametrize(("mrows", "ncols"), [(4000, 1), (2000, 2)])
@pytest.mark.parametrize("field_name", ["comment", "speed_nms"])
def test_r6a_rejects_multirow_mxchar_mat_v4_before_loadmat(tmp_path, monkeypatch, mrows, ncols, field_name):
    """W2-01-R6a: multi-row text matrix (T=1, mrows>1) in MAT-v4 is rejected before loadmat()."""
    import struct

    import scipy.io as sio

    nb = field_name.encode("latin1") + b"\x00"
    # M=0 (IEEE LE), O=0, P=5 (uint8), T=1 (text) -> mopt = 51
    hdr = struct.pack("<5i", 51, mrows, ncols, 0, len(nb))
    path = tmp_path / f"r6a_v4_{field_name}_{mrows}x{ncols}.mat"
    path.write_bytes(hdr + nb + b"a" * (mrows * ncols))

    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run for multi-row MAT-v4 char matrix"),
    )
    with pytest.raises(ScanImportError, match="scalar string"):
        load_scan(path)


def test_r6a_low2_mat_string_and_valid_char_roundtrip_return_plain_str(tmp_path):
    """W2-01-R6a / W2-01-R6-low2: valid single-row and empty char arrays yield plain str; multi-row fails."""
    from logic.scan_import import _mat_string

    assert _mat_string(np.array([], dtype="<U1"), "comment") == ""
    assert type(_mat_string(np.array([], dtype="<U1"), "comment")) is str
    assert _mat_string(np.array(["  hi  "], dtype="<U6"), "comment", strip=True) == "hi"
    assert type(_mat_string(np.array(["  hi  "], dtype="<U6"), "comment", strip=True)) is str
    assert _mat_string(np.array(["  hi  "], dtype="<U6"), "comment", strip=False) == "  hi  "
    assert type(_mat_string(np.array(["  hi  "], dtype="<U6"), "comment", strip=False)) is str

    with pytest.raises(ScanImportError, match="scalar string"):
        _mat_string(np.array(["a", "b"], dtype="<U1"), "comment")
    with pytest.raises(ScanImportError, match="scalar string"):
        _mat_string(np.array([], dtype=np.float64), "comment")

    for comment_text in ("", "  single row comment  "):
        payload = build_scan_export_v2(_measurement(), comment=comment_text)
        path = tmp_path / f"r6a_valid_{len(comment_text)}.mat"
        savemat(path, payload.mat_data, do_compression=True)
        imported = load_scan(path)
        assert imported.comment == comment_text
        assert type(imported.comment) is str
        assert type(imported.backend) is str
        assert type(imported.laser_power_unit) is str
        assert type(imported.detector_unit) is str
        assert type(imported.detector_unit_status) is str


def test_r6d_rejects_excessive_mat_variables_and_accounts_v4_headers_before_whosmat(tmp_path, monkeypatch):
    """W2-01-R6d: >4096 MAT-v4/v5 variables and MAT-v4 20-byte header totals fail before whosmat()."""
    import struct

    import scipy.io as sio

    from logic import scan_import

    monkeypatch.setattr(
        sio,
        "whosmat",
        lambda *_args, **_kwargs: pytest.fail("whosmat must not run when MAT variable count or header budget fails"),
    )

    # 1) MAT-v4 with 4097 empty 20-byte variables (> MAX_MAT_VARIABLES = 4096).
    empty_v4_var = struct.pack("<5i", 50, 0, 0, 0, 0)
    v4_many = tmp_path / "r6d_v4_4097.mat"
    v4_many.write_bytes(empty_v4_var * 4097)
    with pytest.raises(ScanImportError, match="4096"):
        load_scan(v4_many)

    # 2) MAT-v5 uncompressed with 4097 tiny variables.
    tiny_v5_uncomp = _build_mat_v5_matrix_element(
        name="x",
        flags_class=6,
        dims=(1, 1),
        data_subelement=_build_mat_v5_subelement(9, struct.pack("<d", 1.0)),
        compressed=False,
    )
    v5_uncomp_many = tmp_path / "r6d_v5_uncomp_4097.mat"
    v5_uncomp_many.write_bytes(_wrap_mat_v5_file(tiny_v5_uncomp * 4097))
    with pytest.raises(ScanImportError, match="4096"):
        load_scan(v5_uncomp_many)

    # 3) MAT-v5 compressed with 4097 tiny variables.
    tiny_v5_comp = _build_mat_v5_matrix_element(
        name="x",
        flags_class=6,
        dims=(1, 1),
        data_subelement=_build_mat_v5_subelement(9, struct.pack("<d", 1.0)),
        compressed=True,
    )
    v5_comp_many = tmp_path / "r6d_v5_comp_4097.mat"
    v5_comp_many.write_bytes(_wrap_mat_v5_file(tiny_v5_comp * 4097))
    with pytest.raises(ScanImportError, match="4096"):
        load_scan(v5_comp_many)

    # 4) MAT-v4 20-byte headers count toward uncompressed budget (3277 * 20 = 65540 > 65536, <= 4096 vars).
    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    v4_hdr_budget = tmp_path / "r6d_v4_hdr_budget.mat"
    v4_hdr_budget.write_bytes(empty_v4_var * 3277)
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(v4_hdr_budget)


@pytest.mark.parametrize(
    "flood_kind", ["header_commas", "data_text_commas", "data_blank_commas", "data_numeric_commas", "long_line"]
)
def test_r6b_csv_rejects_comma_floods_and_oversized_lines(tmp_path, flood_kind):
    """W2-01-R6b: CSV header and data comma floods / huge lines fail fast with ScanImportError."""
    payload = build_scan_export_v2(_measurement())
    header = payload.csv_header
    body = "1500.0,1.0,2.0,nan,nan\n"

    if flood_kind == "header_commas":
        header_lines = header.splitlines()
        header_lines[-1] = "# WL_[nm]," + "," * 10_000
        header = "\n".join(header_lines)
    elif flood_kind == "data_text_commas":
        body = "ab," * 10_000 + "\n"
    elif flood_kind == "data_blank_commas":
        body = "," * 10_000 + "\n"
    elif flood_kind == "data_numeric_commas":
        body = "1," * 10_000 + "1\n"
    else:
        body = "1" * 5_000 + ",1.0,2.0,nan,nan\n"

    path = tmp_path / f"r6b_{flood_kind}.csv"
    path.write_text(f"{header}\n{body}", encoding="utf-8")
    with pytest.raises(ScanImportError):
        load_scan(path)


def test_r6b_csv_preserves_valid_short_blank_comma_rows_and_quoted_multiline_rows(tmp_path):
    """W2-01-R6b: valid short blank comma rows and quoted multiline rows continue to parse."""
    payload = build_scan_export_v2(_measurement())
    path = tmp_path / "r6b_valid_fallback.csv"
    path.write_text(
        f'{payload.csv_header}\n, , , ,\n"1500.5\n",-2.5,nan,1.25,nan\n1501.5,-1.0,nan,2.0,nan\n',
        encoding="utf-8",
    )
    imported = load_scan(path)
    np.testing.assert_allclose(imported.wavelengths_nm, [1500.5, 1501.5])
    np.testing.assert_allclose(imported.detector_data[0], [1.25, 2.0], equal_nan=True)
    np.testing.assert_allclose(imported.detector_data[1], [-2.5, -1.0], equal_nan=True)


@pytest.mark.parametrize("payload_kind", ["object_array", "nested_lists", "number"])
def test_r6c_csv_rejects_non_string_json_comment_before_json_loads(tmp_path, monkeypatch, payload_kind):
    """W2-01-R6c: non-string Comment metadata fails before json.loads() can allocate containers."""
    from logic import scan_import

    if payload_kind == "object_array":
        bad_comment = "[" + "{}," * 5_000 + "{}]"
    elif payload_kind == "nested_lists":
        bad_comment = "[" * 500 + "]" * 500
    else:
        bad_comment = "12345"

    payload = build_scan_export_v2(_measurement())
    bad_header = payload.csv_header.replace('# Comment: ""', f"# Comment: {bad_comment}")
    assert bad_header != payload.csv_header
    path = tmp_path / f"r6c_{payload_kind}.csv"
    path.write_text(f"{bad_header}\n1500.0,1.0,2.0,nan,nan\n", encoding="utf-8")

    monkeypatch.setattr(
        scan_import.json,
        "loads",
        lambda *_args, **_kwargs: pytest.fail("json.loads must not run for non-string Comment metadata"),
    )
    with pytest.raises(ScanImportError, match="Comment metadata must encode a string"):
        load_scan(path)


def test_r6e_csv_rejects_excessive_header_comment_lines(tmp_path):
    """W2-01-R6e: CSV files with more than MAX_CSV_HEADER_LINES comment lines fail cleanly."""
    payload = build_scan_export_v2(_measurement())
    extra_headers = "\n".join(f"# UnknownKey_{idx}: v" for idx in range(1025))
    path = tmp_path / "r6e_header_flood.csv"
    path.write_text(f"{extra_headers}\n{payload.csv_header}\n1500.0,1.0,2.0,nan,nan\n", encoding="utf-8")

    with pytest.raises(ScanImportError, match="1024"):
        load_scan(path)


def test_r6_low1_mat_v5_compressed_trailing_junk_stops_at_zlib_eof(tmp_path, monkeypatch):
    """W2-01-R6-low1: miCOMPRESSED stops feeding zlib once eof is reached and seeks to next element."""
    import struct
    import zlib

    from logic import scan_import

    # Build a valid miMATRIX inner payload, compress it, and pad 512 KiB of trailing junk inside num_bytes.
    raw_elem = _build_mat_v5_matrix_element(
        name="extra_var",
        flags_class=6,
        dims=(1, 1),
        data_subelement=_build_mat_v5_subelement(9, struct.pack("<d", 42.0)),
        compressed=False,
    )
    comp_with_junk = zlib.compress(raw_elem) + (b"\x00" * (512 * 1024))
    comp_elem = struct.pack("<II", 15, len(comp_with_junk)) + comp_with_junk

    # Append a valid schema-v2 MAT-v5 stream after the junk-padded compressed element.
    valid_payload = build_scan_export_v2(_measurement(), comment="after_junk")
    v5_buf = io.BytesIO()
    savemat(v5_buf, valid_payload.mat_data, do_compression=True)
    path = tmp_path / "r6_low1_trailing_junk.mat"
    path.write_bytes(_wrap_mat_v5_file(comp_elem + v5_buf.getvalue()[128:]))

    # Even with a 64 KiB uncompressed budget, the 512 KiB trailing junk after zlib EOF is skipped cleanly.
    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    imported = load_scan(path)
    assert imported.comment == "after_junk"


def test_r6_low3_mat_v5_char_on_float64_trace_field_budgets_at_8_bytes(tmp_path, monkeypatch):
    """W2-01-R6-low3: mxCHAR_CLASS on a float64 trace field budgets at max(itemsize, 8) = 8 bytes/elem."""
    import scipy.io as sio

    from logic import scan_import

    # 10,000 uint8 chars: raw=10 KB, UCS-4=40 KB (<= 64 KiB), float64 trace decoded=80 KB (> 64 KiB).
    elem = _build_mat_v5_matrix_element(
        name="wl_nm",
        flags_class=4,
        dims=(1, 10_000),
        data_subelement=_build_mat_v5_subelement(2, b"A" * 10_000),
        compressed=True,
    )
    path = tmp_path / "r6_low3_char_trace.mat"
    path.write_bytes(_wrap_mat_v5_file(elem))

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 64 * 1024)
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda *_args, **_kwargs: pytest.fail("loadmat must not run when float64 trace char budget is exceeded"),
    )
    with pytest.raises(ScanImportError, match="uncompressed"):
        load_scan(path)


@pytest.mark.parametrize("variant", ["lf", "crlf", "bom_lf", "bom_crlf", "nonbmp_lf", "nonbmp_crlf"])
def test_r7a_csv_header_line_char_boundary_lf_crlf_bom_and_nonbmp(tmp_path, variant):
    """W2-01-R7a: exact MAX_CSV_HEADER_LINE_CHARS accepted; +1 rejected across LF/CRLF/BOM/non-BMP."""
    from logic.scan_import import MAX_CSV_HEADER_LINE_CHARS

    payload = build_scan_export_v2(_measurement())
    other_header_lines = [line for line in payload.csv_header.splitlines() if not line.startswith("# Comment:")]
    newline = "\r\n" if variant.endswith("crlf") else "\n"
    bom = b"\xef\xbb\xbf" if variant.startswith("bom_") else b""
    prefix = '# Comment: "😀' if variant.startswith("nonbmp_") else '# Comment: "'
    suffix = '"'
    # Exact boundary: total content length on line 1 (excluding BOM and line ending) == 131_072 vs 131_073.
    exact_fill = MAX_CSV_HEADER_LINE_CHARS - len(prefix) - len(suffix)
    ok_comment_line = f"{prefix}{'a' * exact_fill}{suffix}"
    bad_comment_line = f"{prefix}{'a' * (exact_fill + 1)}{suffix}"
    assert len(ok_comment_line) == MAX_CSV_HEADER_LINE_CHARS
    assert len(bad_comment_line) == MAX_CSV_HEADER_LINE_CHARS + 1

    # Put Comment on line 1 so BOM + exact MAX_CSV_HEADER_LINE_CHARS boundary is exercised directly.
    body = "1500.0,-2.5,nan,1.25,nan"
    ok_text = newline.join([ok_comment_line, *other_header_lines, body]) + newline
    bad_text = newline.join([bad_comment_line, *other_header_lines, body]) + newline

    ok_path = tmp_path / f"r7a_ok_{variant}.csv"
    ok_path.write_bytes(bom + ok_text.encode("utf-8"))
    imported = load_scan(ok_path)
    expected_comment = ("😀" if variant.startswith("nonbmp_") else "") + ("a" * exact_fill)
    assert imported.comment == expected_comment

    bad_path = tmp_path / f"r7a_bad_{variant}.csv"
    bad_path.write_bytes(bom + bad_text.encode("utf-8"))
    with pytest.raises(ScanImportError, match=str(MAX_CSV_HEADER_LINE_CHARS)):
        load_scan(bad_path)


def test_r7a_csv_header_line_char_boundary_eof_without_newline(tmp_path):
    """W2-01-R7a: EOF without trailing newline accepts 131_072 chars and rejects 131_073 chars."""
    from logic.scan_import import MAX_CSV_HEADER_LINE_CHARS

    prefix = "# X: "
    exact_line = prefix + ("a" * (MAX_CSV_HEADER_LINE_CHARS - len(prefix)))
    assert len(exact_line) == MAX_CSV_HEADER_LINE_CHARS

    ok_eof = tmp_path / "r7a_eof_ok.csv"
    ok_eof.write_bytes(exact_line.encode("utf-8"))
    with pytest.raises(ScanImportError, match="Missing required wavelength data column header"):
        load_scan(ok_eof)

    bad_eof = tmp_path / "r7a_eof_bad.csv"
    bad_eof.write_bytes((exact_line + "a").encode("utf-8"))
    with pytest.raises(ScanImportError, match=str(MAX_CSV_HEADER_LINE_CHARS)):
        load_scan(bad_eof)


@pytest.mark.parametrize("attack_kind", ["wl_commas", "comment_string", "comment_json_array", "unknown_key"])
def test_r7a_csv_rejects_oversized_nonbmp_header_lines_fast(tmp_path, attack_kind):
    """W2-01-R7a: oversized non-BMP CSV header lines fail before strip/split/json.loads."""
    from logic.scan_import import MAX_CSV_HEADER_LINE_CHARS

    payload = build_scan_export_v2(_measurement())
    header_lines = payload.csv_header.splitlines()

    if attack_kind == "wl_commas":
        header_lines[-1] = "# WL_[nm],😀" + ("," * 150_000)
    elif attack_kind == "comment_string":
        header_lines = [
            ('# Comment: "😀' + ("a" * 150_000) + '"') if line.startswith("# Comment:") else line
            for line in header_lines
        ]
    elif attack_kind == "comment_json_array":
        header_lines = [
            ("# Comment: 😀[" + ("{}," * 50_000) + "{}]") if line.startswith("# Comment:") else line
            for line in header_lines
        ]
    else:
        header_lines.insert(0, "# X: 😀" + ("a" * 150_000))

    path = tmp_path / f"r7a_attack_{attack_kind}.csv"
    path.write_text("\n".join(header_lines) + "\n1500.0,-2.5,nan,1.25,nan\n", encoding="utf-8")
    with pytest.raises(ScanImportError, match=str(MAX_CSV_HEADER_LINE_CHARS)):
        load_scan(path)


def test_r7a_csv_rejects_multi_line_nonbmp_header_total_char_flood(tmp_path):
    """W2-01-R7a: multiple under-limit non-BMP header lines still fail MAX_CSV_HEADER_TOTAL_CHARS."""
    from logic.scan_import import MAX_CSV_HEADER_TOTAL_CHARS

    payload = build_scan_export_v2(_measurement())
    big_lines = [f"# Extra_{idx}: 😀" + ("a" * 100_000) for idx in range(3)]
    path = tmp_path / "r7a_multiline_total_flood.csv"
    path.write_text("\n".join(big_lines) + "\n" + payload.csv_header + "\n1500.0,-2.5,nan,1.25,nan\n", encoding="utf-8")
    with pytest.raises(ScanImportError, match=str(MAX_CSV_HEADER_TOTAL_CHARS)):
        load_scan(path)


def test_r7_low1_csv_counts_blank_lines_before_header_against_line_limit(tmp_path):
    """W2-01-R7-low1: blank lines before # WL_[nm] count toward MAX_CSV_HEADER_LINES."""
    from logic.scan_import import MAX_CSV_HEADER_LINES

    payload = build_scan_export_v2(_measurement())
    header_count = len(payload.csv_header.splitlines())
    max_blank_prefix = MAX_CSV_HEADER_LINES - header_count

    ok_path = tmp_path / "r7_low1_exact_blank_prefix.csv"
    ok_path.write_text(
        ("\n" * max_blank_prefix) + payload.csv_header + "\n1500.0,-2.5,nan,1.25,nan\n",
        encoding="utf-8",
    )
    imported = load_scan(ok_path)
    np.testing.assert_allclose(imported.wavelengths_nm, [1500.0])

    bad_path = tmp_path / "r7_low1_1025_blank_lines.csv"
    bad_path.write_text(
        ("\n" * (MAX_CSV_HEADER_LINES + 1)) + payload.csv_header + "\n1500.0,-2.5,nan,1.25,nan\n",
        encoding="utf-8",
    )
    with pytest.raises(ScanImportError, match=str(MAX_CSV_HEADER_LINES)):
        load_scan(bad_path)


@pytest.mark.parametrize("quote_kind", ["ascii_unclosed", "nonbmp_unclosed"])
def test_r8a_csv_rejects_unclosed_multiline_quote_fast(tmp_path, quote_kind):
    """W2-01-R8a: unclosed quotes never trigger unbounded np.loadtxt or csv.reader buffering."""
    payload = build_scan_export_v2(_measurement())
    if quote_kind == "ascii_unclosed":
        body = '"1500.0\n' + ("1,2,3,4\n" * 20_000)
    else:
        body = '"1500.0\n' + (("😀" + ("a" * 3_000) + "\n") * 100)

    path = tmp_path / f"r8a_{quote_kind}.csv"
    path.write_text(payload.csv_header + "\n" + body, encoding="utf-8")
    with pytest.raises(ScanImportError, match="unterminated or oversized quoted field"):
        load_scan(path)


@pytest.mark.parametrize("bad_row", ["0\n", "0,0,0,0,0,0\n"])
def test_r8b_csv_rejects_wrong_column_count_on_row0_before_loadtxt_parse(tmp_path, monkeypatch, bad_row):
    """W2-01-R8b: 1-col and 6-col-on-5-col rows reject on row 0 before np.loadtxt stores a row."""
    from logic import scan_import

    payload = build_scan_export_v2(_measurement())
    path = tmp_path / f"r8b_{bad_row.count(',')}.csv"
    path.write_text(payload.csv_header + "\n" + (bad_row * 10_000), encoding="utf-8")

    yielded_rows = 0
    real_loadtxt = scan_import.np.loadtxt

    def counting_loadtxt(fname, *args, **kwargs):
        def spy_iter():
            nonlocal yielded_rows
            for item in fname:
                yielded_rows += 1
                yield item

        return real_loadtxt(spy_iter(), *args, **kwargs)

    monkeypatch.setattr(scan_import.np, "loadtxt", counting_loadtxt)
    monkeypatch.setattr(
        scan_import.csv,
        "reader",
        lambda *_args, **_kwargs: pytest.fail("csv.reader must not run for unquoted wrong-column rows"),
    )
    with pytest.raises(ScanImportError, match="unexpected number of columns"):
        load_scan(path)
    assert yielded_rows == 0


def test_r8c_csv_enforces_max_data_rows_on_fast_path_and_quoted_fallback(tmp_path, monkeypatch):
    """W2-01-R8c: MAX_CSV_DATA_ROWS caps both the np.loadtxt fast path and csv.reader fallback."""
    from logic import scan_import

    assert scan_import.MAX_CSV_DATA_ROWS == 2_000_000
    monkeypatch.setattr(scan_import, "MAX_CSV_DATA_ROWS", 100)
    payload = build_scan_export_v2(_measurement())
    valid_row = "1500.0,-2.5,nan,1.25,nan\n"
    quoted_row = '"1500.0",-2.5,nan,1.25,nan\n'

    fast_ok = tmp_path / "r8c_fast_ok.csv"
    fast_ok.write_text(payload.csv_header + "\n" + (valid_row * 100), encoding="utf-8")
    assert load_scan(fast_ok).wavelengths_nm.size == 100

    fast_bad = tmp_path / "r8c_fast_bad.csv"
    fast_bad.write_text(payload.csv_header + "\n" + (valid_row * 101), encoding="utf-8")
    with pytest.raises(ScanImportError, match="100 sample import limit"):
        load_scan(fast_bad)

    quoted_ok = tmp_path / "r8c_quoted_ok.csv"
    quoted_ok.write_text(payload.csv_header + "\n" + quoted_row + (valid_row * 99), encoding="utf-8")
    assert load_scan(quoted_ok).wavelengths_nm.size == 100

    quoted_bad = tmp_path / "r8c_quoted_bad.csv"
    quoted_bad.write_text(payload.csv_header + "\n" + quoted_row + (valid_row * 100), encoding="utf-8")
    with pytest.raises(ScanImportError, match="100 sample import limit"):
        load_scan(quoted_bad)


def test_r8c_csv_rejects_zero_wavelength_early_and_unquoted_nonnumeric_without_fallback(tmp_path, monkeypatch):
    """W2-01-R8c: 0-wavelength floods fail on row 0; unquoted numeric errors never trigger csv.reader."""
    from logic import scan_import

    payload = build_scan_export_v2(_measurement())
    yielded_rows = 0
    real_loadtxt = scan_import.np.loadtxt

    def counting_loadtxt(fname, *args, **kwargs):
        def spy_iter():
            nonlocal yielded_rows
            for item in fname:
                yielded_rows += 1
                yield item

        return real_loadtxt(spy_iter(), *args, **kwargs)

    monkeypatch.setattr(scan_import.np, "loadtxt", counting_loadtxt)
    monkeypatch.setattr(
        scan_import.csv,
        "reader",
        lambda *_args, **_kwargs: pytest.fail("csv.reader must not run for unquoted invalid data"),
    )

    zero_row0 = tmp_path / "r8c_zero_row0.csv"
    zero_row0.write_text(payload.csv_header + "\n" + ("0,0,0,0,0\n" * 10_000), encoding="utf-8")
    with pytest.raises(ScanImportError, match="finite and positive"):
        load_scan(zero_row0)
    assert yielded_rows == 0

    zero_row1 = tmp_path / "r8c_zero_row1.csv"
    zero_row1.write_text(
        payload.csv_header + "\n1500.0,-2.5,nan,1.25,nan\n" + ("0,0,0,0,0\n" * 10_000),
        encoding="utf-8",
    )
    with pytest.raises(ScanImportError, match="finite and positive"):
        load_scan(zero_row1)
    assert yielded_rows == 1

    late_bad = tmp_path / "r8c_late_bad.csv"
    late_bad.write_text(
        payload.csv_header + "\n" + ("1500.0,-2.5,nan,1.25,nan\n" * 50) + "bad,0,0,0,0\n",
        encoding="utf-8",
    )
    with pytest.raises(ScanImportError, match="invalid numeric scan data"):
        load_scan(late_bad)


def test_r8c_csv_quoted_fallback_rejects_nonpositive_wavelength_immediately(tmp_path):
    """W2-01-R8c: quoted csv.reader fallback rejects non-positive wavelengths inline."""
    payload = build_scan_export_v2(_measurement())
    path = tmp_path / "r8c_quoted_zero_wl.csv"
    path.write_text(payload.csv_header + '\n"0",-2.5,nan,1.25,nan\n', encoding="utf-8")
    with pytest.raises(ScanImportError, match="finite and positive"):
        load_scan(path)


@pytest.mark.parametrize("blank_kind", ["newlines", "commas", "mixed_quoted"])
def test_r8_low2_csv_rejects_excessive_blank_data_lines_fast(tmp_path, monkeypatch, blank_kind):
    """W2-01-R8-low2: blank newline and blank comma data lines are capped by MAX_CSV_BLANK_LINES."""
    from logic import scan_import

    assert scan_import.MAX_CSV_BLANK_LINES == 10_000
    monkeypatch.setattr(scan_import, "MAX_CSV_BLANK_LINES", 50)
    payload = build_scan_export_v2(_measurement())
    valid_row = "1500.0,-2.5,nan,1.25,nan\n"

    if blank_kind == "newlines":
        ok_body = ("\n" * 50) + valid_row
        bad_body = ("\n" * 51) + valid_row
    elif blank_kind == "commas":
        ok_body = (",,,,\n" * 50) + valid_row
        bad_body = (",,,,\n" * 51) + valid_row
    else:
        ok_body = '"1500.0",-2.5,nan,1.25,nan\n' + ("\n" * 25) + (",,,,\n" * 25)
        bad_body = '"1500.0",-2.5,nan,1.25,nan\n' + ("\n" * 26) + (",,,,\n" * 25)

    ok_path = tmp_path / f"r8_low2_ok_{blank_kind}.csv"
    ok_path.write_text(payload.csv_header + "\n" + ok_body, encoding="utf-8")
    assert load_scan(ok_path).wavelengths_nm.size == 1

    bad_path = tmp_path / f"r8_low2_bad_{blank_kind}.csv"
    bad_path.write_text(payload.csv_header + "\n" + bad_body, encoding="utf-8")
    with pytest.raises(ScanImportError, match="50 blank line limit"):
        load_scan(bad_path)


@pytest.mark.parametrize(
    "desync_kind", ["mid_field_quote", "leading_space_quote", "after_quote_char", "escaped_then_char"]
)
@pytest.mark.parametrize("tail_kind", ["alpha_open", "alpha_closed", "digits_open", "commas_closed"])
def test_r9a_csv_rejects_quote_desync_bombs_immediately_on_line1(tmp_path, monkeypatch, desync_kind, tail_kind):
    """W2-01-R9a: RFC-4180 DFA rejects quote-desync bombs on line 1 before any tail lines are yielded."""
    from logic import scan_import

    desync_line = {
        "mid_field_quote": '1",",\n',
        "leading_space_quote": ' ",",\n',
        "after_quote_char": '"1"1",",\n',
        "escaped_then_char": '""""1",",\n',
    }[desync_kind]
    tail = {
        "alpha_open": ('",' + ("α," * 500) + '"\n') * 20,
        "alpha_closed": ('",' + ("α," * 500) + '"\n') * 20 + '"\n',
        "digits_open": ('",' + ("12," * 500) + '"\n') * 20,
        "commas_closed": ('"' + ("," * 500) + '"\n') * 20 + '"\n',
    }[tail_kind]

    payload = build_scan_export_v2(_measurement())
    path = tmp_path / f"r9a_{desync_kind}_{tail_kind}.csv"
    path.write_text(payload.csv_header + "\n" + desync_line + tail, encoding="utf-8")

    lines_yielded_to_reader = 0
    real_reader = scan_import.csv.reader

    def spy_reader(line_iter, *args, **kwargs):
        def counting_iter():
            nonlocal lines_yielded_to_reader
            for item in line_iter:
                lines_yielded_to_reader += 1
                yield item

        return real_reader(counting_iter(), *args, **kwargs)

    monkeypatch.setattr(scan_import.csv, "reader", spy_reader)
    with pytest.raises(ScanImportError, match="invalid numeric scan data"):
        load_scan(path)
    assert lines_yielded_to_reader == 0


@pytest.mark.parametrize("body_kind", ["trailing_lone_quote", "unclosed_last_field"])
def test_r9_low1_csv_rejects_short_unclosed_quotes_at_eof(tmp_path, body_kind):
    """W2-01-R9-low1: short unclosed quotes reaching EOF are rejected cleanly."""
    payload = build_scan_export_v2(_measurement())
    body = '1500.0,-2.5,nan,1.25,nan\n"\n' if body_kind == "trailing_lone_quote" else '1500.0,-2.5,nan,1.25,"nan\n'
    path = tmp_path / f"r9_low1_{body_kind}.csv"
    path.write_text(payload.csv_header + "\n" + body, encoding="utf-8")
    with pytest.raises(ScanImportError, match="unterminated or oversized quoted field"):
        load_scan(path)


@pytest.mark.parametrize(
    "variant",
    ["lf", "crlf", "bare_cr", "blank_inside_quote", "empty_quoted_blank_row", "bom_large_nonbmp_header"],
)
def test_r9a_valid_multiline_quoted_csv_variants_survive_dfa(tmp_path, variant):
    """W2-01-R9a: valid LF/CRLF/bare-CR/blank-in-quotes/empty-quoted/>8KiB BOM non-BMP CSVs pass."""
    payload = build_scan_export_v2(_measurement())
    header = payload.csv_header
    bom = b""
    sep = "\n"

    if variant == "lf":
        body = '"1500.5\n",-2.5,nan,1.25,nan\n1501.5,-1.0,nan,2.0,nan\n'
    elif variant == "crlf":
        sep = "\r\n"
        header = sep.join(header.splitlines())
        body = '"1500.5\r\n",-2.5,nan,1.25,nan\r\n1501.5,-1.0,nan,2.0,nan\r\n'
    elif variant == "bare_cr":
        sep = "\r"
        header = sep.join(header.splitlines())
        body = '"1500.5\r",-2.5,nan,1.25,nan\r1501.5,-1.0,nan,2.0,nan\r'
    elif variant == "blank_inside_quote":
        body = '"1500.5\n\n",-2.5,nan,1.25,nan\n1501.5,-1.0,nan,2.0,nan\n'
    elif variant == "empty_quoted_blank_row":
        body = '"","","","",""\n"1500.5",-2.5,nan,1.25,nan\n1501.5,-1.0,nan,2.0,nan\n'
    else:
        bom = b"\xef\xbb\xbf"
        big_comment = "😀" + ("a" * 12_000)
        header = build_scan_export_v2(_measurement(), comment=big_comment).csv_header
        body = '"1500.5\n",-2.5,nan,1.25,nan\n1501.5,-1.0,nan,2.0,nan\n'

    path = tmp_path / f"r9a_valid_{variant}.csv"
    path.write_bytes(bom + (header + sep + body).encode("utf-8"))
    imported = load_scan(path)
    np.testing.assert_allclose(imported.wavelengths_nm, [1500.5, 1501.5])
    np.testing.assert_allclose(imported.detector_data[0], [1.25, 2.0], equal_nan=True)
    np.testing.assert_allclose(imported.detector_data[1], [-2.5, -1.0], equal_nan=True)


def test_r9a_escaped_quote_inside_quoted_numeric_cell_rejected_cleanly(tmp_path):
    """W2-01-R9a: RFC-4180 escaped quotes inside a quoted field pass DFA and fail numeric conversion."""
    payload = build_scan_export_v2(_measurement())
    path = tmp_path / "r9a_escaped_quote.csv"
    path.write_text(payload.csv_header + '\n"1500""5",-2.5,nan,1.25,nan\n', encoding="utf-8")
    with pytest.raises(ScanImportError, match="invalid numeric scan data"):
        load_scan(path)


def test_r9_info1_quoted_row_at_max_data_rows_plus_one_rejects_without_fallback(tmp_path, monkeypatch):
    """W2-01-R9-info1: quoted row beyond MAX_CSV_DATA_ROWS rejects without csv.reader re-parse."""
    from logic import scan_import

    monkeypatch.setattr(scan_import, "MAX_CSV_DATA_ROWS", 10)
    monkeypatch.setattr(
        scan_import.csv,
        "reader",
        lambda *_args, **_kwargs: pytest.fail("csv.reader must not re-parse after MAX_CSV_DATA_ROWS is reached"),
    )
    payload = build_scan_export_v2(_measurement())
    valid_rows = "1500.0,-2.5,nan,1.25,nan\n" * 10

    ok_trailing_blank = tmp_path / "r9_info1_trailing_blank.csv"
    ok_trailing_blank.write_text(payload.csv_header + "\n" + valid_rows + ", , , ,\n", encoding="utf-8")
    assert load_scan(ok_trailing_blank).wavelengths_nm.size == 10

    bad_quoted_overflow = tmp_path / "r9_info1_quoted_overflow.csv"
    bad_quoted_overflow.write_text(
        payload.csv_header + "\n" + valid_rows + '"1501.0",-2.5,nan,1.25,nan\n',
        encoding="utf-8",
    )
    with pytest.raises(ScanImportError, match="10 sample import limit"):
        load_scan(bad_quoted_overflow)

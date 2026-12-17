"""Pure-Python schema-v2 CSV/MAT scan import validation and fast-parser tests."""

from __future__ import annotations

import functools
import io
import math
import struct
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput
from logic import scan_import
from logic.scan_export import ScanExportPayload, build_scan_export_v2
from logic.scan_import import ImportedScan, ScanImportError, _mat_string, load_scan
from logic.scan_measurement import ScanMeasurement
from tests.pure_helpers import make_scan_measurement, mat_bytes_from_dict, write_scan_csv

_MAT_V5_HEADER_PREFIX = b"MATLAB 5.0 MAT-file".ljust(124, b" ")
_VALID_CSV_ROW = "1500.0,-2.5,nan,1.25,nan\n"


def _measurement(*, simulated: bool = True) -> ScanMeasurement:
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
        simulated=simulated,
        completed_at_utc=datetime(2026, 10, 1, 12, 30, tzinfo=UTC),
    )


@functools.cache
def _base() -> tuple[ScanMeasurement, ScanExportPayload, str, str, bytes, bytes]:
    m = _measurement()
    payload = build_scan_export_v2(m)
    assert payload.csv_data is not None
    csv_rows = "\n".join(",".join(map(str, row)) for row in payload.csv_data)
    mat_bytes = mat_bytes_from_dict(payload.mat_data)
    bomb_elem = mat_bytes_from_dict({"extra_struct": {"payload": np.zeros(1_024, dtype=np.float64)}})[128:]
    return m, payload, payload.csv_header, csv_rows, mat_bytes, bomb_elem


def _forbid_scipy(
    monkeypatch: pytest.MonkeyPatch, *, whosmat: bool = False, loadmat: bool = True, message: str
) -> None:
    import scipy.io as sio

    if whosmat:
        monkeypatch.setattr(sio, "whosmat", lambda *_a, **_kw: pytest.fail(f"whosmat must not run: {message}"))
    if loadmat:
        monkeypatch.setattr(sio, "loadmat", lambda *_a, **_kw: pytest.fail(f"loadmat must not run: {message}"))


def _assert_valid_dropouts(imported: ImportedScan) -> None:
    assert np.isnan(imported.detector_data[0, 1]) and np.isposinf(imported.detector_data[0, 2])
    assert np.isneginf(imported.detector_data[1, 2])


def _reject_bytes(path: Path, raw: bytes, match: str | None = None) -> None:
    path.write_bytes(raw)
    with pytest.raises(ScanImportError, match=match):
        load_scan(path)


def _reject_text(path: Path, text: str, match: str | None = None) -> None:
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ScanImportError, match=match):
        load_scan(path)


def _write_mat(path: Path, data: dict[str, Any], *, do_compression: bool = True) -> Path:
    path.write_bytes(mat_bytes_from_dict(data, do_compression=do_compression))
    return path


def _reject_mat(path: Path, data: dict[str, Any], match: str | None = None, *, do_compression: bool = True) -> None:
    _reject_bytes(path, mat_bytes_from_dict(data, do_compression=do_compression), match)


def _mat_v5_sub(mdtype: int, payload: bytes, *, endian: str = "<") -> bytes:
    pad = (-len(payload)) % 8
    return struct.pack(f"{endian}II", mdtype, len(payload)) + payload + (b"\x00" * pad)


def _mat_v5_elem(
    *,
    name: str,
    flags_class: int,
    dims: tuple[int, ...],
    data_sub: bytes,
    endian: str = "<",
    compressed: bool = False,
) -> bytes:
    body = (
        _mat_v5_sub(6, struct.pack(f"{endian}2I", flags_class, 0), endian=endian)
        + _mat_v5_sub(5, struct.pack(f"{endian}{len(dims)}i", *dims) if dims else b"", endian=endian)
        + _mat_v5_sub(1, name.encode("latin1"), endian=endian)
        + data_sub
    )
    matrix = struct.pack(f"{endian}II", 14, len(body)) + body
    if compressed:
        comp = zlib.compress(matrix)
        return struct.pack(f"{endian}II", 15, len(comp)) + comp
    return matrix


def _wrap_mat_v5(elements: bytes, *, endian: str = "<") -> bytes:
    return _MAT_V5_HEADER_PREFIX + struct.pack(f"{endian}H", 0x0100) + (b"IM" if endian == "<" else b"MI") + elements


def _raw_57byte_unpadded_elem() -> bytes:
    inner = (
        struct.pack("<IIII", 6, 8, 6, 0)
        + struct.pack("<IIII", 5, 8, 1, 9)
        + struct.pack("<II", (1 << 16) | 1, ord("x"))
        + struct.pack("<II", 2, 9)
        + b"\x00" * 9
    )
    assert len(inner) == 57
    return struct.pack("<II", 14, len(inner)) + inner


def _write_mat_v4_var(buf: io.BytesIO, name: str, value: object, *, endian: str = "<") -> None:
    prefix, name_bytes = (0 if endian == "<" else 1000), name.encode("latin1") + b"\x00"
    if isinstance(value, str):
        raw = value.encode("latin1")
        dims, mopt, data = ((1, len(raw)) if raw else (0, 0)), prefix + 51, raw
    else:
        arr = np.atleast_2d(np.asarray(value, dtype=np.dtype(f"{endian}f8")))
        dims, mopt, data = arr.shape, prefix, arr.tobytes(order="F")
    buf.write(struct.pack(f"{endian}5i", mopt, dims[0], dims[1], 0, len(name_bytes)) + name_bytes + data)


def _build_schema_v2_mat_v4(*, endian: str, comment: str, marker_bytes_124_128: bytes | None = None) -> bytes:
    m, base_payload, *_ = _base()
    payload = base_payload if comment == "" else build_scan_export_v2(m, comment=comment)
    buf = io.BytesIO()
    if marker_bytes_124_128 is not None:
        pad_arr = np.zeros(20, dtype=np.dtype(f"{endian}f8"))
        pad_arr[12] = struct.unpack(f"{endian}d", b"\x00" + marker_bytes_124_128 + b"\x00\x00\x00")[0]
        _write_mat_v4_var(buf, "pad_v4", pad_arr, endian=endian)
    for key, val in payload.mat_data.items():
        _write_mat_v4_var(buf, key, val, endian=endian)
    raw = buf.getvalue()
    assert marker_bytes_124_128 is None or raw[124:128] == marker_bytes_124_128
    return raw


def _spy_iter_fn(monkeypatch: pytest.MonkeyPatch, target: Any, attr: str) -> list[int]:
    yielded = [0]
    real_fn = getattr(target, attr)

    def wrapped(stream: Any, *args: Any, **kwargs: Any) -> Any:
        def spy() -> Any:
            for item in stream:
                yielded[0] += 1
                yield item

        return real_fn(spy(), *args, **kwargs)

    monkeypatch.setattr(target, attr, wrapped)
    return yielded


def test_production_import_limit_constants() -> None:
    assert (
        scan_import.MAX_SCAN_FILE_BYTES,
        scan_import.MAX_MAT_UNCOMPRESSED_BYTES,
        scan_import.MAX_MAT_VARIABLES,
        scan_import.MAX_CSV_HEADER_LINES,
        scan_import.MAX_CSV_HEADER_LINE_CHARS,
        scan_import.MAX_CSV_HEADER_TOTAL_CHARS,
        scan_import.MAX_CSV_DATA_LINE_CHARS,
        scan_import.MAX_CSV_DATA_ROWS,
        scan_import.MAX_CSV_BLANK_LINES,
    ) == (64 * 1024 * 1024, 256 * 1024 * 1024, 4096, 1024, 128 * 1024, 256 * 1024, 4096, 2_000_000, 10_000)


@pytest.mark.parametrize("fmt", ["csv", "mat"])
def test_schema_v2_round_trip_preserves_order_metadata_whitespace_and_dropouts(tmp_path: Path, fmt: str) -> None:
    m, *_ = _base()
    comment = "  café, 測定\n\tsecond line  "
    payload = build_scan_export_v2(m, comment=comment)
    path = tmp_path / f"scan.{fmt}"
    write_scan_csv(path, payload) if fmt == "csv" else _write_mat(path, payload.mat_data)

    scan = load_scan(path)
    assert isinstance(scan, ImportedScan) and scan.detectors == (Detector.DE_3, Detector.DE_1)
    assert scan.detector_data.shape == (2, 3)
    assert (scan.source_path, scan.source_format, scan.completed_at_utc) == (
        path.resolve(),
        fmt.upper(),
        datetime(2026, 10, 1, 12, 30, tzinfo=UTC),
    )
    assert (scan.resolution_pm, scan.speed_nm_s, scan.laser_power, scan.laser_power_unit, scan.laser_input) == (
        20,
        5,
        2.5,
        "mW",
        LaserInput.LI_2,
    )
    assert scan.comment == comment and scan.backend == "fixture.backend" and scan.simulated is True
    assert scan.result_kind is CT400ScanResultKind.SUCCESS and scan.raw_result_code == 0 and scan.final_pout is None
    assert not scan.wavelengths_nm.flags.writeable and not scan.detector_data.flags.writeable
    _assert_valid_dropouts(scan)
    if fmt == "csv":
        np.testing.assert_allclose(scan.wavelengths_nm, [1500.123456, 1501, 1502])
    else:
        np.testing.assert_equal(scan.wavelengths_nm, m.wavelengths_nm)
        np.testing.assert_equal(scan.detector_data, m.detector_data)


def test_csv_metadata_blank_records_and_basic_input_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, base_payload, base_hdr, base_rows, *_ = _base()
    for idx, (old, new, msg) in enumerate(
        (
            ("# SchemaVersion: 2", "# SchemaVersion: 9", "Unsupported scan schema version"),
            ("# ActiveDetectors: DE_3,DE_1", "# ActiveDetectors: ", "Active detector count"),
            ("# OpticalDetectorMask(DE1-DE4): 1,0,1,0", "# OpticalDetectorMask(DE1-DE4): 1,0,0,0", "inconsistent"),
            ("# OpticalDetectorMask(DE1-DE4): 1,0,1,0", "# OpticalDetectorMask(DE1-DE4): 1,2,1,0", "four 0/1 values"),
            ("# CompletedAtUTC: 2026-10-01T12:30:00Z", "# CompletedAtUTC: yesterday", "valid ISO-8601"),
            ("# ActiveDetectorCount: 2", "# ActiveDetectorCount: 0", "Active detector count"),
            ("# ActiveDetectors: DE_3,DE_1", "# ActiveDetectors: DE_3,DE_3", "contain duplicates"),
            ("# Backend: fixture.backend\n", "", "Missing required metadata: Backend"),
            ("WL_[nm]", "wavelength", "wavelength data column"),
        )
    ):
        _reject_text(
            tmp_path / f"bad_meta_{idx}.csv",
            base_hdr.replace(old, new) + "\n" + ("" if old == "WL_[nm]" else base_rows),
            msg,
        )

    blank = tmp_path / "blank-records.csv"
    blank.write_text("\ufeff" + base_hdr + "\n\n" + base_rows + "\n, , , ,\n", encoding="utf-8")
    assert load_scan(blank).wavelengths_nm.size == 3
    _reject_text(blank, base_hdr + "\n\n, , , ,\n", "no wavelength samples")

    _reject_mat(
        tmp_path / "bad1.mat",
        {**base_payload.mat_data, "wl_nm": np.ones((2, 2))},
        "must be a vector",
        do_compression=False,
    )
    _reject_mat(
        tmp_path / "bad2.mat",
        {**base_payload.mat_data, "transfer_function_det_3_dB": np.array([1.0, 2.0])},
        "exactly one sample per wavelength",
        do_compression=False,
    )
    for contents, suffix in ((b"", ".csv"), (b"x", ".txt"), (b"not a MAT file", ".mat")):
        _reject_bytes(tmp_path / f"input{suffix}", contents)

    monkeypatch.setattr(scan_import, "MAX_SCAN_FILE_BYTES", 5)
    _reject_bytes(tmp_path / "large.csv", b"0123456789", "exceeds the 5 bytes import limit")
    monkeypatch.setattr(scan_import, "MAX_SCAN_FILE_BYTES", 1024 * 1024)
    sparse = tmp_path / "over_one_mib.csv"
    with sparse.open("wb") as stream:
        stream.truncate(1024 * 1024 + 1)
    with pytest.raises(ScanImportError, match="exceeds the 1 MiB import limit"):
        load_scan(sparse)


def test_csv_fast_numeric_parser_and_fallback_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, base_hdr, *_ = _base()
    fast_path = tmp_path / "fast-import.csv"
    fast_path.write_text(
        base_hdr
        + "\n1500.1234567890123,1.2345678901234567,0,-1e-300,inf"
        + "\n1500.1234567890125,nan,-inf,3.141592653589793,0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        scan_import.csv,
        "reader",
        lambda *_a, **_kw: pytest.fail("Normal numeric schema-v2 files must use NumPy fast path"),
    )
    imported = load_scan(fast_path)
    np.testing.assert_array_equal(imported.wavelengths_nm, [1500.1234567890123, 1500.1234567890125])
    np.testing.assert_array_equal(imported.detector_data[0], [-1e-300, 3.141592653589793])
    np.testing.assert_array_equal(imported.detector_data[1], [1.2345678901234567, np.nan])
    assert imported.detectors == (Detector.DE_3, Detector.DE_1) and not imported.detector_data.flags.writeable

    monkeypatch.undo()
    for idx, (body, expected_error) in enumerate(
        (
            ("1500,1\n", "unexpected number of columns"),
            ("1500,1,2,3,4,5\n", "unexpected number of columns"),
            ("1500,invalid,2,3,4\n", "invalid numeric scan data"),
            ("1500,1,2,3,4\n# unexpected row\n", "unexpected number of columns"),
            ("\n\n", "no wavelength samples"),
        )
    ):
        _reject_text(tmp_path / f"invalid_{idx}.csv", base_hdr + "\n" + body, expected_error)


def test_import_rejects_bad_wavelengths_and_stays_legacy_v2_compatible(tmp_path: Path) -> None:
    _, base_payload, base_hdr, *_ = _base()
    assert base_payload.csv_data is not None

    for bad_wl in (float("nan"), float("inf"), 0.0, -1550.0):
        bad_rows = base_payload.csv_data.copy()
        bad_rows[0, 0] = bad_wl
        buf = io.StringIO()
        np.savetxt(buf, bad_rows, delimiter=",", header=base_hdr, comments="", fmt="%.6f")
        _reject_text(tmp_path / f"bad_wl_{bad_wl}.csv", buf.getvalue(), "(?i)wavelength")
        bad_wl_arr = base_payload.mat_data["wl_nm"].copy()
        bad_wl_arr[0] = bad_wl
        _reject_mat(tmp_path / f"bad_wl_{bad_wl}.mat", {**base_payload.mat_data, "wl_nm": bad_wl_arr}, "(?i)wavelength")

    legacy_hdr = [ln for ln in base_hdr.splitlines() if not ln.startswith(("# DetectorUnit", "# InactiveDetectorFill"))]
    legacy_hdr.insert(2, "# Pout(dBm): nan")
    legacy_rows = np.where(np.isnan(base_payload.csv_data), 0.0, base_payload.csv_data)
    legacy_rows[1, 3] = np.nan
    buf = io.StringIO()
    np.savetxt(buf, legacy_rows, delimiter=",", header="\n".join(legacy_hdr), comments="", fmt="%.6f")
    csv_path = tmp_path / "legacy_v2.csv"
    csv_path.write_text(buf.getvalue(), encoding="utf-8")

    legacy_mat = {
        k: v
        for k, v in base_payload.mat_data.items()
        if k not in ("detector_unit", "detector_unit_status", "inactive_detector_fill")
    }
    legacy_mat.update(
        pout_dBm=np.float64(np.nan),
        transfer_function_det_2_dB=np.zeros(3, dtype=float),
        transfer_function_det_4_dB=np.zeros(3, dtype=float),
    )
    for imported in (load_scan(csv_path), load_scan(_write_mat(tmp_path / "legacy_v2.mat", legacy_mat))):
        assert imported.final_pout is None and imported.detector_unit == "dB" and np.isnan(imported.detector_data[0, 1])


def test_mat_budget_struct_bombs_variable_filtering_and_logical_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-01: budget/struct bombs rejected before SciPy; loadmat filters variable_names and preserves dropouts."""
    import scipy.io as sio

    _, base_payload, _, _, base_mat_bytes, bomb_elem = _base()

    _forbid_scipy(monkeypatch, message="unsupported struct class in allowed field")
    _reject_mat(
        tmp_path / "comment_struct_small.mat",
        {**base_payload.mat_data, "comment": {"nested": np.zeros(8, dtype=np.float64)}},
        "unsupported MATLAB class 'struct'",
    )

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 4096)
    _forbid_scipy(monkeypatch, whosmat=True, message="MAT-v5 stream exceeds budget")
    for name, raw in (
        ("wl_bomb.mat", mat_bytes_from_dict({"wl_nm": np.zeros(1_024, dtype=np.float64)})),
        ("extra_struct_bomb.mat", base_mat_bytes + bomb_elem),
        ("comment_large.mat", mat_bytes_from_dict({**base_payload.mat_data, "comment": {"n": np.zeros(1_024)}})),
    ):
        _reject_bytes(tmp_path / name, raw, "uncompressed")

    monkeypatch.undo()
    observed_var_names: list[object] = []
    real_loadmat = sio.loadmat
    monkeypatch.setattr(
        sio,
        "loadmat",
        lambda fn, *a, **kw: (observed_var_names.append(kw.get("variable_names")), real_loadmat(fn, *a, **kw))[1],
    )
    for sim_flag in (True, False):
        payload = build_scan_export_v2(_measurement(simulated=sim_flag), comment="ok")
        p = _write_mat(
            tmp_path / f"valid_sim_{sim_flag}.mat",
            {
                **payload.mat_data,
                "benign_extra_struct": {"note": "ignored"},
                "benign_extra_complex": np.array([1.0 + 2.0j, 3.0 - 4.0j]),
            },
        )
        imported = load_scan(p)
        assert imported.simulated is sim_flag and imported.comment == "ok"
        _assert_valid_dropouts(imported)
    assert len(observed_var_names) == 2 and all(
        isinstance(v, list) and "benign_extra_struct" not in v and "wl_nm" in v for v in observed_var_names
    )

    _reject_mat(
        tmp_path / "complex_trace.mat",
        {**base_payload.mat_data, "transfer_function_det_1_dB": np.array([1.0 + 2.0j, 3.0, 4.0 - 1.0j])},
        "real numeric",
    )


def test_mat_v5_parity_bombs_and_valid_mat_v4_with_v5_markers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W2-01-R2/R3: catch padding-desync, 0x0101, malformed endian/zero headers; allow valid LE/BE MAT-v4."""
    _, _, _, _, base_mat_bytes, bomb_elem = _base()
    raw_57 = _raw_57byte_unpadded_elem()

    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 4096)
    _forbid_scipy(monkeypatch, whosmat=True, message="MAT-v5 bombs or malformed headers")
    for name, raw_bytes, err in (
        ("desync_57.mat", _MAT_V5_HEADER_PREFIX + b"\x00\x01IM" + raw_57 + bomb_elem, "uncompressed"),
        (
            "desync_57_v2.mat",
            _MAT_V5_HEADER_PREFIX + b"\x00\x01IM" + raw_57 + bomb_elem + base_mat_bytes[128:],
            "uncompressed",
        ),
        ("v0101.mat", _MAT_V5_HEADER_PREFIX + b"\x01\x01IM" + bomb_elem, "uncompressed"),
        ("endian_xx.mat", _MAT_V5_HEADER_PREFIX + b"\x01\x00XX" + bomb_elem, "endian indicator"),
        ("endian_ix.mat", _MAT_V5_HEADER_PREFIX + b"\x00\x01IX" + bomb_elem, "endian indicator"),
        ("zero_hdr.mat", b"\x00" * 128 + bomb_elem, "all zero bytes"),
    ):
        _reject_bytes(tmp_path / name, raw_bytes, err)

    monkeypatch.undo()
    for endian in ("<", ">"):
        for marker in (b"\x00\x01IM", b"\x00\x01MI"):
            raw = _build_schema_v2_mat_v4(endian=endian, comment="v4 valid", marker_bytes_124_128=marker)
            assert 0 in raw[:4] and raw[124:128] == marker
            p = tmp_path / f"v4_{'le' if endian == '<' else 'be'}_{marker[2:].decode('ascii')}.mat"
            p.write_bytes(raw)
            imported = load_scan(p)
            assert imported.source_format == "MAT" and imported.comment == "v4 valid"
            assert imported.detectors == (Detector.DE_3, Detector.DE_1)
            _assert_valid_dropouts(imported)


def test_mat_v4_stream_precheck_rejects_malformed_and_overflow_headers_before_whosmat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-01-R3: MAT-v4 pre-check rejects negative/overflow/invalid/truncated headers before whosmat()."""
    _forbid_scipy(monkeypatch, whosmat=True, message="malformed MAT-v4 header")
    cases = (
        ("<", 0, -1, 3, 0, 4, b"var\x00" + b"\x00" * 32),
        (">", 1000, 1, -2, 1, 4, b"var\x00" + b"\x00" * 32),
        ("<", 51, 1, -24, 0, 4, b"var\x00" + b"\x00" * 32),
        (">", 1002, 3, -4, 1, 4, b"var\x00" + b"\x00" * 32),
        ("<", 0, 1, 1, 0, -1, b"\x00" * 16),
        (">", 1000, 1, 1, 0, -5, b"\x00" * 16),
        ("<", 0, 2147483644, 1073741826, 0, 12, b"loop_real_x\x00"),
        (">", 1000, 2147483644, 1073741826, 0, 12, b"loop_real_x\x00"),
        ("<", 0, 1073741822, 1073741826, 1, 12, b"loop_cmplx_\x00"),
        ("<", 5000, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("<", 2000, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("<", 100, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("<", 60, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("<", 3, 1, 1, 0, 4, b"var\x00" + b"\x00" * 8),
        ("<", 0, 1, 1, 2, 4, b"var\x00" + b"\x00" * 16),
        ("<", 0, 1, 1, -1, 4, b"var\x00" + b"\x00" * 16),
        ("<", 0, 10, 10, 0, 4, b"var\x00" + b"\x00" * 16),
        (">", 1000, 10, 10, 0, 4, b"var\x00" + b"\x00" * 16),
    )
    for idx, (endian, mopt, mrows, ncols, imagf, namlen, tail) in enumerate(cases):
        raw = struct.pack(f"{endian}5i", mopt, mrows, ncols, imagf, namlen) + tail
        assert 0 in raw[:4]
        _reject_bytes(tmp_path / f"v4_bad_{idx}.mat", raw)


def test_mat_r3b_r4_char_dims_is_logical_masking_and_complex_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-01-R3b/R4/R4b/R4c: char budget, neg/0-D dims, is_logical class masking, and complex allowed fields."""
    m, *_ = _base()
    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 4096)
    _forbid_scipy(monkeypatch, message="R3b/R4 invalid MAT fields")

    big_comment = "C" * 1_500
    _reject_mat(tmp_path / "v5_big_comment.mat", build_scan_export_v2(m, comment=big_comment).mat_data, "uncompressed")
    _reject_bytes(
        tmp_path / "v4_big_comment.mat", _build_schema_v2_mat_v4(endian="<", comment=big_comment), "uncompressed"
    )

    neg_body = (
        struct.pack("<IIII", 6, 8, 4, 0)
        + struct.pack("<IIii", 5, 8, 1, -5)
        + struct.pack("<II", 1, 7)
        + b"comment\x00"
        + struct.pack("<II", 2, 0)
    )
    _reject_bytes(
        tmp_path / "v5_neg_char.mat",
        _MAT_V5_HEADER_PREFIX + b"\x00\x01IM" + struct.pack("<II", 14, len(neg_body)) + neg_body,
        "negative dimensions",
    )

    for endian in ("<", ">"):
        for comp in (False, True):
            elem = _mat_v5_elem(
                name="comment",
                flags_class=4,
                dims=(),
                data_sub=_mat_v5_sub(16, b"", endian=endian),
                endian=endian,
                compressed=comp,
            )
            _reject_bytes(
                tmp_path / f"zero_dim_{'le' if endian == '<' else 'be'}_{comp}.mat",
                _wrap_mat_v5(elem, endian=endian),
                "empty dimensions",
            )

    nested_0d = _mat_v5_elem(name="", flags_class=4, dims=(), data_sub=_mat_v5_sub(16, b""))
    for fc, label, dsub in (
        (0x0201, "cell", nested_0d),
        (0x0202, "struct", _mat_v5_sub(2, b"\x00")),
        (0x0203, "object", _mat_v5_sub(2, b"\x00")),
        (0x0205, "sparse", _mat_v5_sub(2, b"\x00")),
        (0x0200 | 99, "code 99", _mat_v5_sub(2, b"\x00")),
    ):
        elem = _mat_v5_elem(name="comment", flags_class=fc, dims=(1, 1), data_sub=dsub, compressed=True)
        _reject_bytes(tmp_path / f"logical_{fc:x}.mat", _wrap_mat_v5(elem), f"unsupported MATLAB class '{label}'")

    for name, dims, raw_bytes, comp in (
        ("char_log_comp.mat", (1, 1_500), b"C" * 1_500, True),
        ("char_log_empty.mat", (1, 2_000), b"", False),
    ):
        elem = _mat_v5_elem(
            name="comment", flags_class=0x0204, dims=dims, data_sub=_mat_v5_sub(16, raw_bytes), compressed=comp
        )
        _reject_bytes(tmp_path / name, _wrap_mat_v5(elem), "uncompressed")

    v5_cx = _mat_v5_elem(
        name="wl_nm",
        flags_class=0x0809,
        dims=(1, 500),
        data_sub=_mat_v5_sub(2, b"\x01" * 500) + _mat_v5_sub(2, b"\x02" * 500),
        compressed=True,
    )
    _reject_bytes(tmp_path / "v5_cx.mat", _wrap_mat_v5(v5_cx), "real numeric")
    nb = b"wl_nm\x00"
    _reject_bytes(
        tmp_path / "v4_cx.mat",
        struct.pack("<5i", 0, 1, 3, 1, len(nb))
        + nb
        + np.array([1550.0, 1551.0, 1552.0], dtype="<f8").tobytes()
        + np.array([0.1, 0.2, 0.3], dtype="<f8").tobytes(),
        "real numeric",
    )


def test_mat_r5_bounds_mdtypes_char_nbytes_cardinality_and_trace_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-01-R4/R5a/R5b/R5c/R5d/R5e/R6-low3: subelement bounds, mdtypes, cardinality, and float64 trace budgets."""
    _, base_payload, base_hdr, base_rows, *_ = _base()
    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 4096)

    _forbid_scipy(monkeypatch, whosmat=True, message="R5a oversized name_nbytes")
    for name_nbytes in (257, 0x7FFFFFFF):
        for endian, comp in (("<", False), (">", True)):
            body = (
                _mat_v5_sub(6, struct.pack(f"{endian}2I", 6, 0), endian=endian)
                + _mat_v5_sub(5, struct.pack(f"{endian}2i", 1, 1), endian=endian)
                + struct.pack(f"{endian}II", 1, name_nbytes)
            )
            matrix = struct.pack(f"{endian}II", 14, len(body)) + body
            elem = (
                struct.pack(f"{endian}II", 15, len(zlib.compress(matrix))) + zlib.compress(matrix) if comp else matrix
            )
            _reject_bytes(
                tmp_path / f"r5a_{name_nbytes}_{'le' if endian == '<' else 'be'}_{comp}.mat",
                _wrap_mat_v5(elem, endian=endian),
                "truncated",
            )

    monkeypatch.undo()
    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 4096)
    _forbid_scipy(monkeypatch, message="R5b/R5c/R5d/R5e")
    for data_nbytes, mclass, comp in (
        (0x7FFFFFFF, 4, False),
        (0x7FFFFFFF, 6, True),
        (0x08000000, 9, False),
        (0x08000000, 4, True),
    ):
        mdtype = 16 if mclass == 4 else (9 if mclass == 6 else 2)
        elem = _mat_v5_elem(
            name="comment" if mclass == 4 else "wl_nm",
            flags_class=mclass,
            dims=(1, 1),
            data_sub=struct.pack("<II", mdtype, data_nbytes) + b"\x00" * 8,
            compressed=comp,
        )
        _reject_bytes(tmp_path / f"r5b_{data_nbytes}_{mclass}_{comp}.mat", _wrap_mat_v5(elem), "truncated")

    for mclass, bad_mdtypes in ((4, (0, 3, 5, 6, 14)), (6, (0, 14, 15, 19))):
        for bad_md in bad_mdtypes:
            elem = _mat_v5_elem(
                name="comment" if mclass == 4 else "wl_nm",
                flags_class=mclass,
                dims=(1, 2),
                data_sub=_mat_v5_sub(bad_md, b"\x00" * 8),
            )
            _reject_bytes(
                tmp_path / f"bad_md_{mclass}_{bad_md}.mat",
                _wrap_mat_v5(elem),
                f"unsupported element data type {bad_md}",
            )

    for mdtype, payload_bytes in (
        (16, "😀".encode() + b"a" * 1_496),
        (17, "😀".encode("utf-16-le") + ("a" * 1_498).encode("utf-16-le")),
        (2, b"A" * 1_500),
    ):
        elem = _mat_v5_elem(
            name="comment", flags_class=4, dims=(1, 1), data_sub=_mat_v5_sub(mdtype, payload_bytes), compressed=True
        )
        _reject_bytes(tmp_path / f"r5c_char_{mdtype}.mat", _wrap_mat_v5(elem), "uncompressed")

    monkeypatch.setattr(scan_import, "_vector", lambda *_a, **_kw: pytest.fail("_vector must not run"))
    for field_name in ("active_detector_ids", "active_detector_mask"):
        for dtype in (np.uint8, np.float64):
            _reject_mat(
                tmp_path / f"r5d_{field_name}_{dtype.__name__}.mat",
                {**base_payload.mat_data, field_name: np.ones(5, dtype=dtype)},
            )
    _reject_text(
        tmp_path / "r5d_csv_active.csv",
        base_hdr.replace("# ActiveDetectors: DE_3,DE_1", "# ActiveDetectors: " + ",".join(["DE_1"] * 50))
        + "\n"
        + base_rows
        + "\n",
        "Active detector count",
    )

    n = 120
    trace_keys = ("wl_nm", *(f"transfer_function_det_{i}_dB" for i in range(1, 5)))
    _reject_mat(
        tmp_path / "r5e_v5.mat",
        {**base_payload.mat_data, **{k: np.ones(n, dtype=np.uint8) for k in trace_keys}},
        "uncompressed",
    )
    v4_raw = b"".join(
        struct.pack("<5i", 50, 1, n, 0, len(k) + 1) + k.encode("latin1") + b"\x00" + b"\x01" * n for k in trace_keys
    )
    _reject_bytes(tmp_path / "r5e_v4.mat", v4_raw, "uncompressed")
    char_trace = _mat_v5_elem(
        name="wl_nm", flags_class=4, dims=(1, 600), data_sub=_mat_v5_sub(2, b"A" * 600), compressed=True
    )
    _reject_bytes(tmp_path / "r6_low3_char_trace.mat", _wrap_mat_v5(char_trace), "uncompressed")


def test_mat_r6_multirow_char_variable_limit_trailing_junk_and_unpadded_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2-01-R5/R6a/R6d/R6-low1/low2: multi-row chars, var-count limit, trailing junk, plain str, 57B unpadded."""
    m, _, _, _, base_mat_bytes, _ = _base()

    _forbid_scipy(monkeypatch, message="multi-row mxCHAR_CLASS")
    for field_name in ("comment", "speed_nms"):
        for dims in ((4, 1), (2, 2), (4, 1, 1)):
            elem = _mat_v5_elem(
                name=field_name,
                flags_class=4,
                dims=dims,
                data_sub=_mat_v5_sub(2, b"a" * math.prod(dims)),
                compressed=True,
            )
            _reject_bytes(tmp_path / f"r6a_v5_{field_name}_{dims}.mat", _wrap_mat_v5(elem), "scalar string")
        nb = field_name.encode("latin1") + b"\x00"
        for mrows, ncols in ((4, 1), (2, 2)):
            raw = struct.pack("<5i", 51, mrows, ncols, 0, len(nb)) + nb + b"a" * (mrows * ncols)
            _reject_bytes(tmp_path / f"r6a_v4_{field_name}_{mrows}x{ncols}.mat", raw, "scalar string")

    monkeypatch.undo()
    monkeypatch.setattr(scan_import, "MAX_MAT_VARIABLES", 8)
    _forbid_scipy(monkeypatch, whosmat=True, loadmat=False, message="R6d variable count or header budget")
    empty_v4 = struct.pack("<5i", 50, 0, 0, 0, 0)
    _reject_bytes(tmp_path / "r6d_v4_9.mat", empty_v4 * 9, "8")
    for comp, fname in ((False, "r6d_v5_uncomp.mat"), (True, "r6d_v5_comp.mat")):
        tiny = _mat_v5_elem(
            name="x", flags_class=6, dims=(1, 1), data_sub=_mat_v5_sub(9, struct.pack("<d", 1.0)), compressed=comp
        )
        _reject_bytes(tmp_path / fname, _wrap_mat_v5(tiny * 9), "8")
    monkeypatch.setattr(scan_import, "MAX_MAT_VARIABLES", 20)
    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 256)
    _reject_bytes(tmp_path / "r6d_v4_hdr_budget.mat", empty_v4 * 13, "uncompressed")

    monkeypatch.undo()
    raw_elem = _mat_v5_elem(
        name="extra_var", flags_class=6, dims=(1, 1), data_sub=_mat_v5_sub(9, struct.pack("<d", 42))
    )
    comp_junk = zlib.compress(raw_elem) + (b"\x00" * 8192)
    comp_elem = struct.pack("<II", 15, len(comp_junk)) + comp_junk
    v5_after = mat_bytes_from_dict(build_scan_export_v2(m, comment="after_junk").mat_data)[128:]
    junk_path = tmp_path / "r6_low1_junk.mat"
    junk_path.write_bytes(_wrap_mat_v5(comp_elem + v5_after))
    monkeypatch.setattr(scan_import, "MAX_MAT_UNCOMPRESSED_BYTES", 4096)
    assert load_scan(junk_path).comment == "after_junk"

    monkeypatch.undo()
    for arr, strip, expected in (
        (np.array([], dtype="<U1"), True, ""),
        (np.array(["  hi  "], dtype="<U6"), True, "hi"),
        (np.array(["  hi  "], dtype="<U6"), False, "  hi  "),
    ):
        val = _mat_string(arr, "comment", strip=strip)
        assert val == expected and type(val) is str
    for bad_arr in (np.array(["a", "b"], dtype="<U1"), np.array([], dtype=np.float64)):
        with pytest.raises(ScanImportError, match="scalar string"):
            _mat_string(bad_arr, "comment")

    for comment_text in ("", "  café\n\x01  "):
        p_v5 = tmp_path / f"ok_v5_{len(comment_text)}.mat"
        p_v5.write_bytes(base_mat_bytes) if comment_text == "" else _write_mat(
            p_v5, build_scan_export_v2(m, comment=comment_text).mat_data
        )
        imp = load_scan(p_v5)
        assert imp.comment == comment_text and all(
            type(v) is str
            for v in (imp.comment, imp.backend, imp.laser_power_unit, imp.detector_unit, imp.detector_unit_status)
        )
        _assert_valid_dropouts(imp)
        p_v4 = tmp_path / f"ok_v4_{len(comment_text)}.mat"
        p_v4.write_bytes(_build_schema_v2_mat_v4(endian="<", comment=comment_text))
        assert load_scan(p_v4).comment == comment_text

    v5_ctrl = mat_bytes_from_dict(build_scan_export_v2(m, comment="  café\n\x01  ").mat_data)[128:]
    p57 = tmp_path / "r5_valid_57byte_unpadded.mat"
    p57.write_bytes(_wrap_mat_v5(_raw_57byte_unpadded_elem() + v5_ctrl))
    imp57 = load_scan(p57)
    assert imp57.comment == "  café\n\x01  " and imp57.detectors == (Detector.DE_3, Detector.DE_1)


def test_csv_r6_r7_floods_comment_guard_and_header_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W2-01-R6b/R6c/R6e/R7a/R7-low1: CSV comma floods, non-string Comment, header line/char/total limits."""
    _, _, base_hdr, *_ = _base()
    hdr_lines = base_hdr.splitlines()

    for kind, header, body in (
        ("header_commas", "\n".join([*hdr_lines[:-1], "# WL_[nm]," + "," * 100]), _VALID_CSV_ROW),
        ("data_text_commas", base_hdr, "ab," * 50 + "\n"),
        ("data_blank_commas", base_hdr, "," * 50 + "\n"),
        ("data_numeric_commas", base_hdr, "1," * 50 + "1\n"),
        ("long_line", base_hdr, "1" * 4_200 + ",1.0,2.0,nan,nan\n"),
    ):
        _reject_text(tmp_path / f"r6b_{kind}.csv", f"{header}\n{body}")

    monkeypatch.setattr(
        scan_import.json, "loads", lambda *_a, **_kw: pytest.fail("json.loads must not run for non-string Comment")
    )
    for idx, bad_comment in enumerate(("[{},{}]", "[[[]]]", "12345")):
        bad_hdr = base_hdr.replace('# Comment: ""', f"# Comment: {bad_comment}")
        assert bad_hdr != base_hdr
        _reject_text(
            tmp_path / f"r6c_{idx}.csv", f"{bad_hdr}\n{_VALID_CSV_ROW}", "Comment metadata must encode a string"
        )

    monkeypatch.undo()
    limit_lines = len(hdr_lines) + 5
    monkeypatch.setattr(scan_import, "MAX_CSV_HEADER_LINES", limit_lines)
    extra_hdr = "\n".join(f"# Unknown_{i}: v" for i in range(6))
    _reject_text(tmp_path / "r6e_extra.csv", f"{extra_hdr}\n{base_hdr}\n{_VALID_CSV_ROW}", str(limit_lines))
    p_blank_ok = tmp_path / "r7_blank_ok.csv"
    p_blank_ok.write_text(("\n" * 5) + base_hdr + "\n" + _VALID_CSV_ROW, encoding="utf-8")
    np.testing.assert_allclose(load_scan(p_blank_ok).wavelengths_nm, [1500.0])
    _reject_text(tmp_path / "r7_blank_bad.csv", ("\n" * 6) + base_hdr + "\n" + _VALID_CSV_ROW, str(limit_lines))

    monkeypatch.undo()
    line_cap = 256
    monkeypatch.setattr(scan_import, "MAX_CSV_HEADER_LINE_CHARS", line_cap)
    other_lines = [ln for ln in hdr_lines if not ln.startswith("# Comment:")]
    for variant in ("lf", "crlf", "bom_lf", "bom_crlf", "nonbmp_lf", "nonbmp_crlf"):
        nl = "\r\n" if variant.endswith("crlf") else "\n"
        bom = b"\xef\xbb\xbf" if variant.startswith("bom_") else b""
        prefix = '# Comment: "😀' if variant.startswith("nonbmp_") else '# Comment: "'
        fill = line_cap - len(prefix) - 1
        ok_line, bad_line = f'{prefix}{"a" * fill}"', f'{prefix}{"a" * (fill + 1)}"'
        assert len(ok_line) == line_cap and len(bad_line) == line_cap + 1
        p_ok = tmp_path / f"r7a_ok_{variant}.csv"
        p_ok.write_bytes(bom + (nl.join([ok_line, *other_lines, _VALID_CSV_ROW.strip()]) + nl).encode("utf-8"))
        assert load_scan(p_ok).comment == ("😀" if variant.startswith("nonbmp_") else "") + ("a" * fill)
        _reject_bytes(
            tmp_path / f"r7a_bad_{variant}.csv",
            bom + (nl.join([bad_line, *other_lines, _VALID_CSV_ROW.strip()]) + nl).encode("utf-8"),
            str(line_cap),
        )

    exact_eof = "# X: " + ("a" * (line_cap - 5))
    _reject_bytes(
        tmp_path / "r7a_eof_ok.csv", exact_eof.encode("utf-8"), "Missing required wavelength data column header"
    )
    _reject_bytes(tmp_path / "r7a_eof_bad.csv", (exact_eof + "a").encode("utf-8"), str(line_cap))

    for attack, lines in (
        ("wl_commas", [*hdr_lines[:-1], "# WL_[nm],😀" + ("," * 260)]),
        (
            "comment_str",
            [('# Comment: "😀' + ("a" * 260) + '"') if ln.startswith("# Comment:") else ln for ln in hdr_lines],
        ),
        (
            "comment_arr",
            [("# Comment: 😀[" + ("{}," * 90) + "{}]") if ln.startswith("# Comment:") else ln for ln in hdr_lines],
        ),
        ("unknown_key", ["# X: 😀" + ("a" * 260), *hdr_lines]),
    ):
        _reject_text(tmp_path / f"r7a_atk_{attack}.csv", "\n".join(lines) + "\n" + _VALID_CSV_ROW, str(line_cap))

    monkeypatch.setattr(scan_import, "MAX_CSV_HEADER_TOTAL_CHARS", 500)
    _reject_text(
        tmp_path / "r7a_total.csv",
        "\n".join(f"# E_{i}: 😀" + ("a" * 170) for i in range(3)) + "\n" + base_hdr + "\n" + _VALID_CSV_ROW,
        "500",
    )


def test_csv_r8_r9_data_limits_early_reject_and_quoted_dfa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W2-01-R8a/R8b/R8c/R8-low2/R9a/R9-low1/R9-info1: unclosed quotes, row-0 reject, row/blank caps, RFC-4180 DFA."""
    m, _, base_hdr, *_ = _base()

    for name, body in (
        ("r8a_ascii", '"1500.0\n' + ("1,2,3,4\n" * 600)),
        ("r8a_nonbmp", '"1500.0\n' + (("😀" + ("a" * 1_500) + "\n") * 4)),
        ("r9_lone", _VALID_CSV_ROW + '"\n'),
        ("r9_last", '1500.0,-2.5,nan,1.25,"nan\n'),
    ):
        _reject_text(tmp_path / f"{name}.csv", base_hdr + "\n" + body, "unterminated or oversized quoted field")

    yielded = _spy_iter_fn(monkeypatch, scan_import.np, "loadtxt")
    monkeypatch.setattr(
        scan_import.csv, "reader", lambda *_a, **_kw: pytest.fail("csv.reader must not run for unquoted invalid data")
    )
    for name, body, match, expected_yield in (
        ("r8b_1", "0\n" * 10, "unexpected number of columns", 0),
        ("r8b_6", "0,0,0,0,0,0\n" * 10, "unexpected number of columns", 0),
        ("r8c_z0", "0,0,0,0,0\n" * 10, "finite and positive", 0),
        ("r8c_z1", _VALID_CSV_ROW + ("0,0,0,0,0\n" * 10), "finite and positive", 1),
    ):
        yielded[0] = 0
        _reject_text(tmp_path / f"{name}.csv", base_hdr + "\n" + body, match)
        assert yielded[0] == expected_yield
    _reject_text(
        tmp_path / "r8c_late.csv", base_hdr + "\n" + (_VALID_CSV_ROW * 5) + "bad,0,0,0,0\n", "invalid numeric scan data"
    )

    monkeypatch.setattr(scan_import, "MAX_CSV_DATA_ROWS", 10)
    p_ok_blank = tmp_path / "r9_info1_ok.csv"
    p_ok_blank.write_text(base_hdr + "\n" + (_VALID_CSV_ROW * 10) + ", , , ,\n", encoding="utf-8")
    assert load_scan(p_ok_blank).wavelengths_nm.size == 10
    _reject_text(
        tmp_path / "r9_info1_bad.csv",
        base_hdr + "\n" + (_VALID_CSV_ROW * 10) + '"1501.0",-2.5,nan,1.25,nan\n',
        "10 sample import limit",
    )

    monkeypatch.undo()
    monkeypatch.setattr(scan_import, "MAX_CSV_DATA_ROWS", 10)
    quoted_row = '"1500.0",-2.5,nan,1.25,nan\n'
    for tag, ok_body, bad_body in (
        ("fast", _VALID_CSV_ROW * 10, _VALID_CSV_ROW * 11),
        ("quoted", quoted_row + (_VALID_CSV_ROW * 9), quoted_row + (_VALID_CSV_ROW * 10)),
    ):
        p_ok = tmp_path / f"r8c_{tag}_ok.csv"
        p_ok.write_text(base_hdr + "\n" + ok_body, encoding="utf-8")
        assert load_scan(p_ok).wavelengths_nm.size == 10
        _reject_text(tmp_path / f"r8c_{tag}_bad.csv", base_hdr + "\n" + bad_body, "10 sample import limit")
    _reject_text(tmp_path / "r8c_q_zero.csv", base_hdr + '\n"0",-2.5,nan,1.25,nan\n', "finite and positive")

    monkeypatch.setattr(scan_import, "MAX_CSV_BLANK_LINES", 10)
    for kind, ok_body, bad_body in (
        ("newlines", ("\n" * 10) + _VALID_CSV_ROW, ("\n" * 11) + _VALID_CSV_ROW),
        ("commas", (",,,,\n" * 10) + _VALID_CSV_ROW, (",,,,\n" * 11) + _VALID_CSV_ROW),
        ("mixed", quoted_row + ("\n" * 5) + (",,,,\n" * 5), quoted_row + ("\n" * 6) + (",,,,\n" * 5)),
    ):
        p_ok = tmp_path / f"r8l2_{kind}_ok.csv"
        p_ok.write_text(base_hdr + "\n" + ok_body, encoding="utf-8")
        assert load_scan(p_ok).wavelengths_nm.size == 1
        _reject_text(tmp_path / f"r8l2_{kind}_bad.csv", base_hdr + "\n" + bad_body, "10 blank line limit")

    monkeypatch.undo()
    lines_yielded = _spy_iter_fn(monkeypatch, scan_import.csv, "reader")
    for tag, desync_line, tail in (
        ("mid_field", '1",",\n', ('",' + ("α," * 20) + '"\n') * 3),
        ("lead_space", ' ",",\n', ('",' + ("α," * 20) + '"\n') * 3 + '"\n'),
        ("after_quote", '"1"1",",\n', ('",' + ("12," * 20) + '"\n') * 3),
        ("escaped_char", '""""1",",\n', ('"' + ("," * 20) + '"\n') * 3 + '"\n'),
    ):
        lines_yielded[0] = 0
        _reject_text(tmp_path / f"r9a_{tag}.csv", base_hdr + "\n" + desync_line + tail, "invalid numeric scan data")
        assert lines_yielded[0] == 0

    monkeypatch.undo()
    for variant, sep, bom, hdr, body in (
        ("lf", "\n", b"", base_hdr, ', , , ,\n"1500.5\n",-2.5,nan,1.25,nan\n1501.5,-1.0,nan,2.0,nan\n'),
        (
            "crlf",
            "\r\n",
            b"",
            "\r\n".join(base_hdr.splitlines()),
            '"1500.5\r\n",-2.5,nan,1.25,nan\r\n1501.5,-1.0,nan,2.0,nan\r\n',
        ),
        (
            "bare_cr",
            "\r",
            b"",
            "\r".join(base_hdr.splitlines()),
            '"1500.5\r",-2.5,nan,1.25,nan\r1501.5,-1.0,nan,2.0,nan\r',
        ),
        ("blank_in_q", "\n", b"", base_hdr, '"1500.5\n\n",-2.5,nan,1.25,nan\n1501.5,-1.0,nan,2.0,nan\n'),
        ("empty_q_blank", "\n", b"", base_hdr, '"","","","",""\n"1500.5",-2.5,nan,1.25,nan\n1501.5,-1.0,nan,2.0,nan\n'),
        (
            "bom_nonbmp",
            "\n",
            b"\xef\xbb\xbf",
            build_scan_export_v2(m, comment="😀" + ("a" * 12_000)).csv_header,
            '"1500.5\n",-2.5,nan,1.25,nan\n1501.5,-1.0,nan,2.0,nan\n',
        ),
    ):
        p = tmp_path / f"r9a_valid_{variant}.csv"
        p.write_bytes(bom + (hdr + sep + body).encode("utf-8"))
        imp = load_scan(p)
        np.testing.assert_allclose(imp.wavelengths_nm, [1500.5, 1501.5])
        np.testing.assert_allclose(imp.detector_data[0], [1.25, 2.0], equal_nan=True)
        np.testing.assert_allclose(imp.detector_data[1], [-2.5, -1.0], equal_nan=True)

    _reject_text(
        tmp_path / "r9a_escaped_quote.csv", base_hdr + '\n"1500""5",-2.5,nan,1.25,nan\n', "invalid numeric scan data"
    )

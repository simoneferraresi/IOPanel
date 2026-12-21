"""Pure-Python schema-v2 scan export and atomic staged CSV/MAT file-I/O contracts."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tracemalloc
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from hardware.ct400_types import Detector
from hardware.pm5020_types import ChannelConfig, PowerChannel, PowerReading
from logic import export_file_io
from logic import scan_export as scan_export_module
from logic.export_file_io import derive_export_targets, write_csv_chunks, write_staged_csv_mat
from logic.io.atomic_io import (
    StreamingSha256Writer,
    atomic_write_bytes,
    staged_external_file,
    strip_recognized_suffixes,
    validate_windows_export_filename,
)
from logic.pm5020_trace_export import PM5020TraceRecording, build_pm5020_trace_export_v1
from logic.power_monitor_export import build_power_monitor_export_v1, derive_power_monitor_export_targets
from logic.scan_export import CSV_COLUMNS, SCAN_EXPORT_SCHEMA_VERSION, build_scan_export_v2
from tests.pure_helpers import make_pm_recording, make_scan_measurement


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


def test_schema_v2_identity_mapping_metadata_and_row_order_invariance():
    first = build_scan_export_v2(_measurement((Detector.DE_3, Detector.DE_1), [[30, 31, 32], [10, 11, 12]]))
    second = build_scan_export_v2(_measurement((Detector.DE_1, Detector.DE_3), [[10, 11, 12], [30, 31, 32]]))

    assert SCAN_EXPORT_SCHEMA_VERSION == 2
    assert first.csv_header.endswith("# " + ", ".join(CSV_COLUMNS))
    assert "# SchemaVersion: 2" in first.csv_header and "# ActiveDetectorCount: 2" in first.csv_header
    assert "# ActiveDetectors: DE_3,DE_1" in first.csv_header
    assert "# OpticalDetectorMask(DE1-DE4): 1,0,1,0" in first.csv_header
    assert "# InactiveDetectorFill: NaN" in first.csv_header and first.mat_data["inactive_detector_fill"] == "NaN"
    assert first.csv_header.count("Pout(dBm)") == 1
    assert all(bad not in first.csv_header for bad in ("Pout_[dBm]", "Power_Det1_[dB]", "Power_Det_1_[dB]"))
    assert first.mat_data["active_detector_count"] == 2 and first.mat_data["pout_dBm"] == -20.0
    assert first.mat_data["active_detector_ids"].tolist() == [3, 1]
    assert second.mat_data["active_detector_ids"].tolist() == [1, 3]
    assert first.mat_data["active_detector_mask"].tolist() == [1, 0, 1, 0]

    assert first.csv_data is not None and second.csv_data is not None
    np.testing.assert_array_equal(first.csv_data, second.csv_data)
    np.testing.assert_array_equal(first.csv_data[:, 1], [10, 11, 12])
    assert np.all(np.isnan(first.csv_data[:, 2])) and np.all(np.isnan(first.csv_data[:, 4]))
    np.testing.assert_array_equal(first.csv_data[:, 3], [30, 31, 32])
    np.testing.assert_array_equal(first.mat_data["transfer_function_det_1_dB"], [10, 11, 12])
    assert np.all(np.isnan(first.mat_data["transfer_function_det_2_dB"]))
    np.testing.assert_array_equal(first.mat_data["transfer_function_det_3_dB"], [30, 31, 32])
    assert np.all(np.isnan(first.mat_data["transfer_function_det_4_dB"]))


def test_schema_v2_preserves_nonfinite_values_utc_comments_and_immutability(tmp_path: Path):
    import scipy.io as sio

    ts = datetime(2026, 9, 29, 14, 34, 56, tzinfo=timezone(timedelta(hours=2)))
    payload = build_scan_export_v2(
        _measurement((Detector.DE_2,), [[np.nan, np.inf, -np.inf]], completed_at=ts, final_pout=None)
    )
    de2 = payload.mat_data["transfer_function_det_2_dB"]
    assert np.isnan(de2[0]) and np.isposinf(de2[1]) and np.isneginf(de2[2])
    assert "# CompletedAtUTC: 2026-09-29T12:34:56Z" in payload.csv_header
    assert payload.mat_data["completed_at_utc"] == "2026-09-29T12:34:56Z"
    assert "Pout(dBm)" not in payload.csv_header and "pout_dBm" not in payload.mat_data

    base = _measurement((Detector.DE_1,), [[10, 11, 12]])
    before_wl, before_data = base.wavelengths_nm.copy(), base.detector_data.copy()
    for raw_comment, expected in (
        ("Device thermally stabilized before scan.", "Device thermally stabilized before scan."),
        (
            'First pass, TE mode.\r\nChanged "polarization" #2.\rSecond pass:\nstable → café 測定 🧪',
            'First pass, TE mode.\nChanged "polarization" #2.\nSecond pass:\nstable → café 測定 🧪',
        ),
        ("", ""),
    ):
        p = build_scan_export_v2(base, comment=raw_comment)
        comment_lines = [line for line in p.csv_header.splitlines() if line.startswith("# Comment: ")]
        assert len(comment_lines) == 1 and json.loads(comment_lines[0].removeprefix("# Comment: ")) == expected
        assert p.mat_data["comment"] == expected and p.mat_data["schema_version"] == 2
        if raw_comment in (
            "",
            'First pass, TE mode.\r\nChanged "polarization" #2.\rSecond pass:\nstable → café 測定 🧪',
        ):
            mat_path = tmp_path / f"comment_{len(raw_comment)}.mat"
            sio.savemat(mat_path, p.mat_data, do_compression=True)
            assert "".join(np.asarray(sio.loadmat(mat_path)["comment"]).astype(str).ravel().tolist()) == expected
    np.testing.assert_array_equal(base.wavelengths_nm, before_wl)
    np.testing.assert_array_equal(base.detector_data, before_data)


def test_schema_v2_validation_speed_pout_header_escaping_mat_only_and_units(monkeypatch: pytest.MonkeyPatch):
    for detectors, rows, wl, message in (
        ((Detector.DE_5,), [[1, 2, 3]], None, "External/BNC"),
        ((), np.empty((0, 3)), None, "no wavelength-resolved detector data"),
        ((Detector.DE_1,), np.empty((1, 0)), [], "no wavelength samples"),
    ):
        with pytest.raises(ValueError, match=message):
            build_scan_export_v2(_measurement(detectors, rows, wavelengths=wl, final_pout=None))

    configured = build_scan_export_v2(
        _measurement((Detector.DE_1,), [[10, 11, 12]], requested_speed_nm_s="7", configured_speed_nm_s=25.0)
    )
    assert "# Speed(nm/s): 25" in configured.csv_header and configured.mat_data["speed_nms"] == "25"
    for bad_speed in ("", "0", "-5", "nan", "inf"):
        with pytest.raises(ValueError, match="speed"):
            build_scan_export_v2(_measurement((Detector.DE_1,), [[10, 11, 12]], requested_speed_nm_s=bad_speed))

    precise = -12.34567890123456
    pout_payload = build_scan_export_v2(_measurement((Detector.DE_1,), [[10, 11, 12]], final_pout=precise))
    assert f"# Pout(dBm): {precise:.17g}" in pout_payload.csv_header and pout_payload.mat_data["pout_dBm"] == precise
    for nonfinite in (float("nan"), float("inf"), float("-inf")):
        omitted = build_scan_export_v2(_measurement((Detector.DE_1,), [[10, 11, 12]], final_pout=nonfinite))
        assert "Pout(dBm)" not in omitted.csv_header and "pout_dBm" not in omitted.mat_data

    escaped = build_scan_export_v2(
        _measurement((Detector.DE_1,), [[10, 11, 12]], backend="lab.backend\n# Injected: true\r\u2028tail\u2029"),
        comment="first\u2028second\u2029third",
    )
    header_lines = escaped.csv_header.splitlines()
    assert all(line.startswith("# ") for line in header_lines)
    assert (
        "# Injected: true" not in header_lines
        and "\u2028" not in escaped.csv_header
        and "\u2029" not in escaped.csv_header
    )
    comment_line = next(line for line in header_lines if line.startswith("# Comment: "))
    assert json.loads(comment_line.removeprefix("# Comment: ")) == "first\u2028second\u2029third"

    provenance = build_scan_export_v2(
        _measurement(
            (Detector.DE_1,), [[10, 11, 12]], detector_unit=None, laser_output_power_dbm=np.array([0.1, 0.2, 0.3])
        )
    )
    assert "# DetectorUnit: dB" in provenance.csv_header
    assert "# DetectorUnitStatus: provisional_unverified_pending_Q1E" in provenance.csv_header
    assert "# OutputPowerUnit: dBm" in provenance.csv_header
    assert "# OutputPowerUnitStatus: provisional_unverified_pending_Q1E" in provenance.csv_header
    assert provenance.mat_data["detector_unit"] == "dB"
    assert provenance.mat_data["detector_unit_status"] == "provisional_unverified_pending_Q1E"
    assert provenance.mat_data["output_power_unit"] == "dBm"
    assert provenance.mat_data["output_power_unit_status"] == "provisional_unverified_pending_Q1E"
    assert all(len(key) <= 31 for key in provenance.mat_data)

    monkeypatch.setattr(
        scan_export_module.np,
        "column_stack",
        lambda *_a, **_kw: pytest.fail("MAT-only export must not stack CSV columns"),
    )
    mat_only = build_scan_export_v2(_measurement((Detector.DE_1,), [[10, 11, 12]]), include_csv=False, include_mat=True)
    assert mat_only.csv_header == "" and mat_only.csv_data is None
    np.testing.assert_array_equal(mat_only.mat_data["transfer_function_det_1_dB"], [10, 11, 12])


# --- Atomic staged CSV/MAT file I/O (logic/export_file_io.py) ---


def _io_payload() -> SimpleNamespace:
    values = np.array(
        [
            [np.nextafter(1550.0, np.inf), np.nextafter(-12.5, -np.inf)],
            [1550.1234567890123, -12.345678901234567],
            [np.nextafter(0.1, 1.0), -0.0000009],
            [np.nan, np.inf],
        ],
        dtype=np.float64,
    )
    return SimpleNamespace(
        csv_data=values,
        csv_header='# SchemaVersion: 42\n# Comment: "optical test µ"',
        mat_data={"measurements": values, "comment": "optical test µ"},
    )


def _write_csv_mat(fmt: str, destination: Path, payload: SimpleNamespace, *, overwrite: bool = False) -> None:
    write_staged_csv_mat(
        fmt,
        destination,
        payload,
        overwrite_confirmed=overwrite,
        temp_prefix=".iopanel-monitor-" if fmt == "MAT" else ".iopanel-scan-",
        error_context="Power Monitor" if fmt == "MAT" else "scan",
    )


def test_staged_csv_mat_archival_roundtrip_and_failure_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scipy.io import loadmat

    payload, csv_dest, mat_dest = _io_payload(), tmp_path / "record.csv", tmp_path / "record.mat"
    expected = io.StringIO(newline="")
    np.savetxt(expected, payload.csv_data, delimiter=",", header=payload.csv_header, comments="", fmt="%.17g")
    _write_csv_mat("CSV", csv_dest, payload)
    assert csv_dest.read_bytes() == expected.getvalue().encode("utf-8")
    loaded = np.loadtxt(csv_dest, delimiter=",", comments="#")
    np.testing.assert_array_equal(loaded[:-1], payload.csv_data[:-1])
    assert np.isnan(loaded[-1, 0]) and np.isposinf(loaded[-1, 1])

    _write_csv_mat("MAT", mat_dest, payload)
    result = loadmat(mat_dest, simplify_cells=True)
    np.testing.assert_array_equal(result["measurements"], payload.mat_data["measurements"])
    assert result["comment"] == "optical test µ"
    assert set(tmp_path.iterdir()) == {csv_dest, mat_dest}

    with pytest.raises(ValueError, match="Unsupported scan export format"):
        _write_csv_mat("PNG", tmp_path / "not-created.png", payload)
    assert not (tmp_path / "not-created.png").exists()

    existing = tmp_path / "existing.csv"
    existing.write_bytes(b"original-content")
    monkeypatch.setattr(
        export_file_io, "write_csv_chunks", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full"))
    )
    with pytest.raises(OSError, match="disk full"):
        _write_csv_mat("CSV", existing, payload, overwrite=True)
    assert existing.read_bytes() == b"original-content"
    assert not list(tmp_path.glob(".iopanel-*"))


def test_target_derivation_suffix_policies_and_order() -> None:
    for name, expected_csv in (
        ("measurement", "measurement.csv"),
        ("measurement.MAT", "measurement.csv"),
        ("measurement.fig", "measurement.fig.csv"),
        ("measurement.txt", "measurement.txt.csv"),
    ):
        monitor = derive_power_monitor_export_targets(name, include_csv=True, include_mat=False)
        assert monitor["CSV"].name == expected_csv and list(monitor) == ["CSV"]

    scan_like = derive_export_targets(
        "scan.csv",
        formats={"CSV": False, "MAT": True, "FIG": True},
        recognized_suffixes=frozenset({".csv", ".mat", ".fig"}),
    )
    assert {k: v.name for k, v in scan_like.items()} == {"MAT": "scan.mat", "FIG": "scan.fig"}
    assert list(scan_like) == ["MAT", "FIG"]
    assert derive_export_targets("scan.csv", formats={}, recognized_suffixes=frozenset({".csv"})) == {}


def _emulate_virtual_windows_drive(monkeypatch: pytest.MonkeyPatch, *, before_rename=None) -> list[str]:
    real_os = export_file_io.os
    calls: list[str] = []

    def rename(stage: Path, destination: Path) -> None:
        calls.append("rename")
        if before_rename is not None:
            before_rename(stage, destination)
        if destination.exists():
            raise FileExistsError(f"Destination was created during export: {destination}")
        real_os.rename(stage, destination)

    def replace(stage: Path, destination: Path) -> None:
        calls.append("replace")
        real_os.replace(stage, destination)

    def link(_stage: Path, _destination: Path) -> None:
        raise OSError(1, "Incorrect function: hard links unsupported")

    monkeypatch.setattr(
        export_file_io,
        "os",
        SimpleNamespace(
            name="nt", fdopen=real_os.fdopen, fsync=real_os.fsync, rename=rename, replace=replace, link=link
        ),
    )
    return calls


def test_virtual_windows_drive_exports_races_overwrite_and_native_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scipy.io import loadmat

    payload = _io_payload()
    for fmt in ("CSV", "MAT"):
        sub = tmp_path / fmt.lower()
        sub.mkdir()
        calls = _emulate_virtual_windows_drive(monkeypatch)
        dest = sub / f"measurement.{fmt.lower()}"
        _write_csv_mat(fmt, dest, payload)
        assert calls == ["rename"] and list(sub.iterdir()) == [dest]
        if fmt == "CSV":
            np.testing.assert_array_equal(np.loadtxt(dest, delimiter=",", comments="#")[:-1], payload.csv_data[:-1])
        else:
            np.testing.assert_array_equal(
                loadmat(dest, simplify_cells=True)["measurements"], payload.mat_data["measurements"]
            )

    calls = _emulate_virtual_windows_drive(
        monkeypatch, before_rename=lambda _s, d: d.write_bytes(b"created by another process")
    )
    raced = tmp_path / "raced.csv"
    with pytest.raises(FileExistsError):
        _write_csv_mat("CSV", raced, payload)
    assert calls == ["rename"] and raced.read_bytes() == b"created by another process"

    calls_replace = _emulate_virtual_windows_drive(monkeypatch)
    _write_csv_mat("CSV", raced, payload, overwrite=True)
    assert calls_replace == ["replace"] and raced.read_bytes() != b"created by another process"

    calls_fail = _emulate_virtual_windows_drive(
        monkeypatch,
        before_rename=lambda _s, _d: (_ for _ in ()).throw(OSError(1, "Incorrect function: rename unsupported")),
    )
    failed = tmp_path / "failed.csv"
    with pytest.raises(OSError, match="rename unsupported"):
        _write_csv_mat("CSV", failed, payload)
    assert calls_fail == ["rename"] and not failed.exists() and not list(tmp_path.glob(".iopanel-scan-*"))

    monkeypatch.undo()
    if os.name == "nt":
        stage, destination = tmp_path / "stage.tmp", tmp_path / "measurement.csv"
        stage.write_bytes(b"new measurement")
        destination.write_bytes(b"existing measurement")
        with pytest.raises(FileExistsError):
            export_file_io._publish_staged_file(stage, destination, overwrite_confirmed=False)
        assert destination.read_bytes() == b"existing measurement" and stage.read_bytes() == b"new measurement"


def test_perf_a7_chunked_csv_parity_sha256_memory_compression_and_d6_headers(tmp_path: Path) -> None:
    """PERF-A7 + D6 + D13: byte-exact CSV parity, inline SHA-256, bounded RAM, compressed MAT, and header safety."""
    from scipy.io import savemat

    # 1. Byte-exact CSV parity vs np.savetxt across all 4 edge cases, IEEE-754 edge floats, and multi-chunking.
    ieee_edge = np.array(
        [
            [0.0, -0.0, np.nan],
            [np.inf, -np.inf, 5e-324],
            [1.7976931348623157e308, np.nextafter(1550.0, np.inf), np.nextafter(-12.5, -np.inf)],
            [1e-4, 1e-5, 1e16],
            [1e17, -1e-5, 1550.1234567890123],
        ],
        dtype=np.float64,
    )
    from logic.io.schemas import DEFAULT_WRITE_CHUNK_ROWS

    assert DEFAULT_WRITE_CHUNK_ROWS == 8192
    cases = (
        (ieee_edge, "", 2),
        (ieee_edge, "# Header1\n# WL,D1,D2", 2),
        (ieee_edge, "# TrailingNewline\n", 2),
        (np.asfortranarray(ieee_edge), "# FortranOrder", 2),
        (np.empty((0, 3), dtype=np.float64), "", 4),
        (np.empty((0, 3), dtype=np.float64), "# Empty", 4),
        (np.empty((3, 0), dtype=np.float64), "# ZeroCol", 2),
        (np.array([1.0, -0.0, np.nan, np.inf, 1e-5], dtype=np.float64), "# 1D", 2),
        (np.array([[1.0], [2.5], [-3.25], [np.nan], [0.0]], dtype=np.float64), "", 2),
        (np.arange(15, dtype=np.int32).reshape(5, 3), "# Int32", 2),
        (np.linspace(1530.0, 1565.0, 25 * 4, dtype=np.float64).reshape(25, 4), "# MultiChunk", 7),
    )
    for arr, header, chunk_rows in cases:
        ref = io.StringIO(newline="")
        np.savetxt(ref, arr, delimiter=",", header=header, comments="", fmt="%.17g")
        expected_bytes = ref.getvalue().encode("utf-8")

        buf = io.BytesIO()
        writer = StreamingSha256Writer(buf)
        write_csv_chunks(writer, arr, header=header, chunk_rows=chunk_rows)
        assert buf.getvalue() == expected_bytes
        assert writer.hexdigest == hashlib.sha256(expected_bytes).hexdigest()
        assert writer.bytes_written == len(expected_bytes)

    with pytest.raises(ValueError, match="1D or 2D"):
        write_csv_chunks(StreamingSha256Writer(io.BytesIO()), np.zeros((2, 2, 2)))
    with pytest.raises(ValueError, match="chunk_rows"):
        write_csv_chunks(StreamingSha256Writer(io.BytesIO()), ieee_edge, chunk_rows=0)

    # 2. Inline CSV SHA-256 == hashlib.file_digest and MAT returns None + preserves do_compression=True.
    n_pts = 10_000
    wl = np.linspace(1530.0, 1565.0, n_pts, dtype=np.float64)
    det = np.zeros((1, n_pts), dtype=np.float64)
    scan_payload = build_scan_export_v2(_measurement((Detector.DE_1,), det, wavelengths=wl), comment="perf-a7")
    assert scan_payload.mat_data["transfer_function_det_2_dB"] is scan_payload.mat_data["transfer_function_det_3_dB"]
    assert scan_payload.mat_data["transfer_function_det_3_dB"] is scan_payload.mat_data["transfer_function_det_4_dB"]
    assert not scan_payload.mat_data["transfer_function_det_2_dB"].flags.writeable

    csv_path = tmp_path / "scan_10k.csv"
    tracemalloc.start()
    try:
        csv_sha = write_staged_csv_mat(
            "CSV",
            csv_path,
            scan_payload,
            overwrite_confirmed=False,
            temp_prefix=".iopanel-scan-",
            error_context="scan",
        )
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert csv_sha is not None
    with csv_path.open("rb") as handle:
        assert csv_sha == hashlib.file_digest(handle, "sha256").hexdigest()
    assert peak_bytes <= 8 * 1024 * 1024

    mat_compressed = tmp_path / "scan_10k.mat"
    mat_uncompressed = tmp_path / "scan_10k_uncompressed.mat"
    mat_sha = write_staged_csv_mat(
        "MAT",
        mat_compressed,
        scan_payload,
        overwrite_confirmed=False,
        temp_prefix=".iopanel-scan-",
        error_context="scan",
    )
    assert mat_sha is None
    savemat(mat_uncompressed, scan_payload.mat_data, do_compression=False)
    assert mat_compressed.stat().st_size < mat_uncompressed.stat().st_size * 0.5

    # 3. D6 header injection defense across all 3 CSV exporters (\r, \n, \u2028, \u2029).
    poison = "alpha\r\n# Fake: 1\rbeta\u2028# Fake2: 2\u2029gamma"
    scan_d6 = build_scan_export_v2(
        _measurement((Detector.DE_1,), [[1.0, 2.0, 3.0]], backend=poison, detector_unit="dB\u2028# Evil"),
        comment=poison,
    )
    pm_rec = replace(
        make_pm_recording(backend=poison),
        wall_clock_step_detected=True,
        wall_clock_step_warning=poison,
    )
    pm_d6 = build_power_monitor_export_v1(pm_rec, comment=poison)
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    trace_rec = PM5020TraceRecording(
        samples=((PowerReading(PowerChannel.CH1, 1e-3, t0), 0.0),),
        channel_configs=((PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0)),),
        started_at_utc=t0,
        completed_at_utc=t0 + timedelta(seconds=1),
        backend="simulation",
        initial_poll_interval_ms=250,
        final_poll_interval_ms=250,
        wall_clock_step_detected=True,
        wall_clock_step_warning=poison,
    )
    trace_d6 = build_pm5020_trace_export_v1(trace_rec, comment=poison)
    for hdr in (scan_d6.csv_header, pm_d6.csv_header, trace_d6.csv_header):
        assert "\u2028" not in hdr and "\u2029" not in hdr and "\r" not in hdr
        lines = hdr.splitlines()
        assert all(line.startswith("# ") for line in lines)
        assert "# Fake: 1" not in lines and "# Fake2: 2" not in lines
        comment_line = next(line for line in lines if line.startswith("# Comment: "))
        assert json.loads(comment_line.removeprefix("# Comment: ")) == poison.replace("\r\n", "\n").replace("\r", "\n")

    # 4. Shared Windows filename validator parity + atomic_write_bytes BaseException fd-safe cleanup (D13).
    suffixes = frozenset({".csv", ".mat", ".fig"})
    assert strip_recognized_suffixes("scan.CSV.mat", suffixes) == "scan"
    assert validate_windows_export_filename("valid_scan_01.csv", recognized_suffixes=suffixes) is None
    for bad_name, expected_fragment in (
        ("   ", "Enter a base filename"),
        ("sub/scan", "path separators"),
        ("sub\\scan", "path separators"),
        ("bad:name", "Windows-forbidden"),
        ("bad\x01name", "Windows-forbidden"),
        ("trailing.", "dot or space"),
        ("trailing ", "dot or space"),
        ("..", "dot or space"),
        ("CON", "reserved Windows device"),
        ("nul.csv", "reserved Windows device"),
        ("COM1.mat", "reserved Windows device"),
        (".csv", "Enter a base filename"),
    ):
        err = validate_windows_export_filename(bad_name, recognized_suffixes=suffixes)
        assert err is not None and expected_fragment in err

    closed_fds: list[int] = []
    real_close = os.close

    def _boom_fdopen(_fd: int, *_a, **_kw):
        raise KeyboardInterrupt("aborted fdopen")

    def _track_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    target = tmp_path / "atomic_target.bin"
    with pytest.raises(KeyboardInterrupt, match="aborted fdopen"):
        atomic_write_bytes(
            target,
            b"payload",
            os_module=SimpleNamespace(
                name=os.name,
                fdopen=_boom_fdopen,
                close=_track_close,
                fsync=os.fsync,
                replace=os.replace,
                rename=os.rename,
                link=os.link,
            ),
        )
    assert len(closed_fds) == 1
    assert not target.exists() and not list(tmp_path.glob("*.tmp"))


def test_staged_external_file_closes_fd_fsyncs_publishes_and_cleans_up_on_errors(tmp_path: Path) -> None:
    """Pure contract for staged_external_file used by external Qt/MATLAB writers."""
    events: list[str] = []
    real_close = os.close
    real_fsync = os.fsync
    real_replace = os.replace
    real_rename = os.rename
    real_link = os.link

    def tracked_os():
        return SimpleNamespace(
            name=os.name,
            close=lambda fd: (events.append("close"), real_close(fd)),
            fsync=lambda fd: (events.append("fsync"), real_fsync(fd)),
            replace=lambda s, d: (events.append("replace"), real_replace(s, d)),
            rename=lambda s, d: (events.append("rename"), real_rename(s, d)),
            link=lambda s, d: (events.append("link"), real_link(s, d)),
        )

    dest = tmp_path / "capture.png"
    with staged_external_file(dest, prefix=".iopanel-ext-", os_module=tracked_os()) as stage:
        assert events == ["close"]
        assert stage.parent == tmp_path and stage.name.startswith(".iopanel-ext-") and stage.suffix == ".png"
        assert stage != dest
        stage.write_bytes(b"PNG-DATA")
    assert events == ["close", "fsync", "replace"]
    assert dest.read_bytes() == b"PNG-DATA"
    assert not list(tmp_path.glob(".iopanel-ext-*"))

    # Empty output fails when require_non_empty=True and preserves existing destination.
    with (
        pytest.raises(OSError, match="empty output"),
        staged_external_file(dest, prefix=".iopanel-ext-", require_non_empty=True) as stage,
    ):
        assert stage.is_file()
    assert dest.read_bytes() == b"PNG-DATA" and not list(tmp_path.glob(".iopanel-ext-*"))

    # Unlinked stage file fails and preserves existing destination.
    with (
        pytest.raises(OSError, match="did not create"),
        staged_external_file(dest, prefix=".iopanel-ext-") as stage,
    ):
        stage.unlink()
    assert dest.read_bytes() == b"PNG-DATA" and not list(tmp_path.glob(".iopanel-ext-*"))

    # require_non_empty=False allows intentional empty external outputs.
    empty_dest = tmp_path / "empty.bin"
    with staged_external_file(empty_dest, prefix=".iopanel-ext-", suffix=".dat", require_non_empty=False) as stage:
        assert stage.suffix == ".dat"
    assert empty_dest.is_file() and empty_dest.stat().st_size == 0

    # Exception inside block cleans up stage and preserves destination.
    def _crash_writer() -> None:
        with staged_external_file(dest, prefix=".iopanel-ext-") as stage:
            stage.write_bytes(b"partial")
            raise RuntimeError("writer crashed")

    with pytest.raises(RuntimeError, match="writer crashed"):
        _crash_writer()
    assert dest.read_bytes() == b"PNG-DATA" and not list(tmp_path.glob(".iopanel-ext-*"))

    # overwrite_confirmed=False refuses to clobber an existing file.
    with (
        pytest.raises(FileExistsError),
        staged_external_file(dest, prefix=".iopanel-ext-", overwrite_confirmed=False) as stage,
    ):
        stage.write_bytes(b"clobber")
    assert dest.read_bytes() == b"PNG-DATA" and not list(tmp_path.glob(".iopanel-ext-*"))

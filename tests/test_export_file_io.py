"""Pure-Python contract tests for shared CSV/MAT serialization and atomic publication."""

from __future__ import annotations

import io
import os
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.io import loadmat

from logic import export_file_io
from logic.export_file_io import derive_export_targets, write_staged_csv_mat
from logic.power_monitor_export import derive_power_monitor_export_targets


def _payload():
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


def _write_csv_mat(fmt: str, destination, payload, *, overwrite: bool = False) -> None:
    write_staged_csv_mat(
        fmt,
        destination,
        payload,
        overwrite_confirmed=overwrite,
        temp_prefix=".iopanel-monitor-" if fmt == "MAT" else ".iopanel-scan-",
        error_context="Power Monitor" if fmt == "MAT" else "scan",
    )


def test_staged_csv_preserves_archival_bytes_binary64_roundtrip_and_cleans_stage(tmp_path):
    payload, destination, expected = _payload(), tmp_path / "record.csv", io.StringIO(newline="")
    np.savetxt(expected, payload.csv_data, delimiter=",", header=payload.csv_header, comments="", fmt="%.17g")
    _write_csv_mat("CSV", destination, payload)
    assert destination.read_bytes() == expected.getvalue().encode("utf-8")
    loaded = np.loadtxt(destination, delimiter=",", comments="#")
    np.testing.assert_array_equal(loaded[:-1], payload.csv_data[:-1])
    assert np.isnan(loaded[-1, 0]) and np.isposinf(loaded[-1, 1])
    assert set(tmp_path.iterdir()) == {destination} and not list(tmp_path.glob(".iopanel-scan-*"))


def test_staged_mat_preserves_payload_and_cleans_stage(tmp_path):
    payload, destination = _payload(), tmp_path / "record.mat"
    _write_csv_mat("MAT", destination, payload)
    result = loadmat(destination, simplify_cells=True)
    np.testing.assert_array_equal(result["measurements"], payload.mat_data["measurements"])
    assert result["comment"] == "optical test µ"
    assert set(tmp_path.iterdir()) == {destination} and not list(tmp_path.glob(".iopanel-monitor-*"))


def test_unsupported_format_and_write_failure_leave_no_temp_or_partial_files(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="Unsupported scan export format"):
        _write_csv_mat("PNG", tmp_path / "not-created.png", _payload())
    assert list(tmp_path.iterdir()) == []

    existing = tmp_path / "record.csv"
    existing.write_bytes(b"original-content")
    monkeypatch.setattr(export_file_io.np, "savetxt", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        _write_csv_mat("CSV", existing, _payload(), overwrite=True)
    assert existing.read_bytes() == b"original-content"
    assert list(tmp_path.iterdir()) == [existing]


@pytest.mark.parametrize(
    ("name", "expected_csv"),
    [
        ("measurement", "measurement.csv"),
        ("measurement.MAT", "measurement.csv"),
        ("measurement.fig", "measurement.fig.csv"),
        ("measurement.txt", "measurement.txt.csv"),
    ],
)
def test_target_derivation_suffix_policies_and_order(name, expected_csv):
    monitor = derive_power_monitor_export_targets(name, include_csv=True, include_mat=False)
    assert monitor["CSV"].name == expected_csv
    assert list(monitor) == ["CSV"]

    scan_like = derive_export_targets(
        "scan.csv",
        formats={"CSV": False, "MAT": True, "FIG": True},
        recognized_suffixes=frozenset({".csv", ".mat", ".fig"}),
    )
    assert {k: v.name for k, v in scan_like.items()} == {"MAT": "scan.mat", "FIG": "scan.fig"}
    assert list(scan_like) == ["MAT", "FIG"]
    assert derive_export_targets("scan.csv", formats={}, recognized_suffixes=frozenset({".csv"})) == {}


def _emulate_virtual_windows_drive(monkeypatch, *, before_rename=None):
    """A virtual drive rejects hard links but accepts Windows no-clobber rename."""
    real_os = export_file_io.os
    calls = []

    def rename(stage, destination):
        calls.append("rename")
        if before_rename is not None:
            before_rename(stage, destination)
        if destination.exists():
            raise FileExistsError(f"Destination was created during export: {destination}")
        real_os.rename(stage, destination)

    def replace(stage, destination):
        calls.append("replace")
        real_os.replace(stage, destination)

    def link(_stage, _destination):
        raise OSError(1, "Incorrect function: hard links unsupported")

    monkeypatch.setattr(
        export_file_io,
        "os",
        SimpleNamespace(
            name="nt", fdopen=real_os.fdopen, fsync=real_os.fsync, rename=rename, replace=replace, link=link
        ),
    )
    return calls


@pytest.mark.parametrize("format_name", ["CSV", "MAT"])
def test_virtual_windows_drive_exports_without_hard_links(tmp_path, monkeypatch, format_name):
    calls, destination, payload = (
        _emulate_virtual_windows_drive(monkeypatch),
        tmp_path / f"measurement.{format_name.lower()}",
        _payload(),
    )
    _write_csv_mat(format_name, destination, payload)
    assert calls == ["rename"] and list(tmp_path.iterdir()) == [destination]
    if format_name == "CSV":
        np.testing.assert_array_equal(np.loadtxt(destination, delimiter=",", comments="#")[:-1], payload.csv_data[:-1])
    else:
        np.testing.assert_array_equal(
            loadmat(destination, simplify_cells=True)["measurements"], payload.mat_data["measurements"]
        )


def test_virtual_windows_drive_race_overwrite_and_rename_failure(tmp_path, monkeypatch):
    calls = _emulate_virtual_windows_drive(
        monkeypatch, before_rename=lambda _s, d: d.write_bytes(b"created by another process")
    )
    raced = tmp_path / "raced.csv"
    with pytest.raises(FileExistsError):
        _write_csv_mat("CSV", raced, _payload())
    assert calls == ["rename"] and raced.read_bytes() == b"created by another process"

    calls_replace = _emulate_virtual_windows_drive(monkeypatch)
    _write_csv_mat("CSV", raced, _payload(), overwrite=True)
    assert calls_replace == ["replace"] and raced.read_bytes() != b"created by another process"

    calls_fail = _emulate_virtual_windows_drive(
        monkeypatch,
        before_rename=lambda _s, _d: (_ for _ in ()).throw(OSError(1, "Incorrect function: rename unsupported")),
    )
    failed = tmp_path / "failed.csv"
    with pytest.raises(OSError, match="rename unsupported"):
        _write_csv_mat("CSV", failed, _payload())
    assert calls_fail == ["rename"] and not failed.exists() and not list(tmp_path.glob(".iopanel-scan-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows no-overwrite rename semantics")
def test_native_windows_rename_preserves_unconfirmed_destination(tmp_path):
    stage, destination = tmp_path / "stage.tmp", tmp_path / "measurement.csv"
    stage.write_bytes(b"new measurement")
    destination.write_bytes(b"existing measurement")
    with pytest.raises(FileExistsError):
        export_file_io._publish_staged_file(stage, destination, overwrite_confirmed=False)
    assert destination.read_bytes() == b"existing measurement" and stage.read_bytes() == b"new measurement"

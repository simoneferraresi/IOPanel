"""Hardware-free scan schema-v2 I/O and Qt pending-callback latency proxy.

Only synthetic ScanMeasurement data, QApplication and temporary local files.
This does not instantiate MainWindow or initialize vendor hardware.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
import tracemalloc
from collections.abc import Callable
from pathlib import Path

import numpy as np
from PySide6 import QtCore, QtWidgets

from hardware.ct400_types import Detector
from logic.scan_export import build_scan_export_v2
from logic.scan_export_worker import _write_staged_format
from logic.scan_import import ScanImportError, load_scan
from logic.scan_measurement import ScanMeasurement
from tools._common.json_io import write_json
from tools._common.qt_cli import ensure_qapplication
from tools._common.synthetic_scans import build_synthetic_io_scan
from tools._common.win32_mem import process_memory_mb


def timed_on_qt_thread[T](app: QtWidgets.QApplication, operation: Callable[[], T]) -> tuple[T, dict[str, object]]:
    """A queued zero-delay callback exposes how long synchronous work blocks Qt.

    This is a *pending-callback latency proxy*, not GUI paint rate, event-loop
    p95, or the actual MainWindow file-handler implementation.
    """
    callbacks: list[float] = []
    QtCore.QTimer.singleShot(0, lambda: callbacks.append(time.perf_counter()))
    started = time.perf_counter()
    cpu_started = time.process_time()
    tracemalloc.start()
    try:
        result = operation()
        traced_current_bytes, traced_peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    elapsed = time.perf_counter() - started
    cpu = time.process_time() - cpu_started
    deadline = time.perf_counter() + 3.0
    while not callbacks and time.perf_counter() < deadline:
        app.processEvents()
    if not callbacks:
        raise RuntimeError("Qt pending-callback probe did not fire")
    return result, {
        "wall_s": elapsed,
        "cpu_s": cpu,
        "qt_pending_callback_delay_s": callbacks[0] - started,
        "python_traced_current_bytes_after_operation": traced_current_bytes,
        "python_traced_peak_bytes_during_operation": traced_peak_bytes,
        "python_traced_memory_scope": "Python allocations tracked during operation; excludes native NumPy/SciPy/Qt allocations",
        **process_memory_mb(),
    }


def _verified_import(path: Path, expected: ScanMeasurement, expected_comment: str) -> None:
    scanned = load_scan(path)
    if scanned.detectors != expected.detectors or scanned.detector_data.shape != expected.detector_data.shape:
        raise AssertionError("Scan I/O benchmark round-trip changed detector identities or dimensions")
    if not np.allclose(scanned.wavelengths_nm, expected.wavelengths_nm, rtol=0, atol=1e-6):
        raise AssertionError("Scan I/O benchmark round-trip changed wavelength samples")
    if not np.allclose(scanned.detector_data, expected.detector_data, rtol=0, atol=1e-6, equal_nan=True):
        raise AssertionError("Scan I/O benchmark round-trip changed detector data")
    if scanned.comment != expected_comment:
        raise AssertionError("Scan I/O benchmark round-trip changed comment metadata")


def _characterize_case(
    app: QtWidgets.QApplication, folder: Path, count: int, num_detectors: int
) -> list[dict[str, object]]:
    """Keep operation callbacks scoped to one fixture instead of loop variables."""
    measurement = build_synthetic_io_scan(
        count, tuple(Detector(i + 1) for i in range(num_detectors)), include_nonfinite=True
    )
    comment = "synthetic I/O benchmark metadata; " + "\n".join(
        "calibration note, unicode lambda, and escaped line" for _ in range(1800)
    )

    def build():
        return build_scan_export_v2(measurement, comment=comment)

    payload, build_stats = timed_on_qt_thread(app, build)
    csv_path = folder / f"scan-{count}-{num_detectors}.csv"
    mat_path = folder / f"scan-{count}-{num_detectors}.mat"
    malformed_csv_path = folder / f"scan-{count}-{num_detectors}-malformed.csv"

    def export_csv() -> None:
        _write_staged_format("CSV", csv_path, payload, overwrite_confirmed=False)

    def export_mat() -> None:
        _write_staged_format("MAT", mat_path, payload, overwrite_confirmed=False)

    def create_malformed_fixture() -> None:
        with csv_path.open(encoding="utf-8") as source:
            lines = source.readlines()
        with malformed_csv_path.open("w", encoding="utf-8", newline="") as target:
            target.writelines(lines[:-1])
            target.write("malformed,row\n")

    def reject_malformed_csv() -> None:
        try:
            load_scan(malformed_csv_path)
        except ScanImportError:
            return
        raise AssertionError("Malformed scan CSV was accepted")

    def read_decode_csv() -> int:
        # Isolate filesystem read plus UTF-8-sig decoding from CSV parsing.
        # The fixture was just written in this subprocess, so this is a
        # warm-cache local-temp-filesystem measurement, not cold-disk latency.
        return len(csv_path.read_bytes().decode("utf-8-sig"))

    operations: tuple[tuple[str, Callable[[], object]], ...] = (
        ("build_payload", build),
        ("csv_export", export_csv),
        ("mat_export", export_mat),
        ("csv_file_read_decode", read_decode_csv),
        ("csv_import", lambda: _verified_import(csv_path, measurement, comment)),
        ("mat_import", lambda: _verified_import(mat_path, measurement, comment)),
        ("prepare_malformed_csv", create_malformed_fixture),
        ("csv_malformed_rejection", reject_malformed_csv),
    )
    rows: list[dict[str, object]] = []
    for label, operation in operations:
        if label == "build_payload":
            stats = build_stats
        else:
            _, stats = timed_on_qt_thread(app, operation)
        artifact = {
            "csv_export": csv_path,
            "csv_import": csv_path,
            "csv_file_read_decode": csv_path,
            "mat_export": mat_path,
            "mat_import": mat_path,
            "prepare_malformed_csv": malformed_csv_path,
            "csv_malformed_rejection": malformed_csv_path,
        }.get(label)
        file_bytes = artifact.stat().st_size if artifact is not None and artifact.exists() else 0
        raw_wall = stats["wall_s"]
        if not isinstance(raw_wall, (int, float)):
            raise TypeError(f"Expected numeric wall_s, got {type(raw_wall).__name__}")
        wall_s = float(raw_wall)
        rows.append(
            {
                "points_per_scan": count,
                "detector_count": num_detectors,
                "operation": label,
                "qt_platform": app.platformName(),
                "window_system": sys.platform,
                "comment_characters": len(comment),
                "file_bytes": file_bytes,
                "throughput_mib_s": file_bytes / wall_s / (1024**2) if file_bytes and wall_s > 0 else 0.0,
                **stats,
            }
        )
    return rows


def characterize(points: list[int], detectors: list[int], output: Path) -> list[dict[str, object]]:
    if not points or any(p < 2 for p in points):
        raise ValueError("points must be >= 2")
    if not detectors or any(d not in (1, 4) for d in detectors):
        raise ValueError("detectors must be 1 or 4")
    app = ensure_qapplication()
    rows: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="iopanel-scan-io-") as temp:
        folder = Path(temp)
        for count in points:
            for num_detectors in detectors:
                rows.extend(_characterize_case(app, folder, count, num_detectors))
    write_json(output, rows, indent=2, allow_nan=False)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--points", nargs="+", type=int, default=[10_000, 50_000, 100_000])
    parser.add_argument("--detectors", nargs="+", type=int, default=[1, 4])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    result = characterize(args.points, args.detectors, args.output)
    print(f"Measured {len(result)} synthetic scan I/O cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

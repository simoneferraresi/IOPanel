"""Characterize *actual* MainWindow scan imports and PlotWidget scan exports.

Synthetic, hardware-free Qt offscreen/native-desktop diagnostic. File dialogs,
message boxes and instrument initialization are replaced only within this
standalone diagnostic; production UI paths execute unchanged. Timing excludes
fixture creation and window construction.
"""

from __future__ import annotations

import argparse
import io
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PySide6 import QtCore, QtWidgets
from scipy.io import savemat

from hardware.ct400_types import Detector
from logic.config_model import AppConfig, InstrumentsConfig
from logic.scan_export import build_scan_export_v2
from logic.scan_import import load_scan
from tools._common.json_io import write_json
from tools._common.qt_cli import ensure_qapplication
from tools._common.synthetic_scans import build_synthetic_io_scan
from tools.benchmarks.scan_io import timed_on_qt_thread
from ui import ct400_init_coordinator, plot_widgets
from ui import main_window as main_window_module
from ui.app_settings import AppSettings
from ui.plots import scan_export
from ui.scan_export_dialog import ScanExportRequest
from ui.shell import camera_controller
from ui.shell.app_services import AppServices, UiWidgetFactories


class _AcceptedExportDialog:
    DialogCode = QtWidgets.QDialog.DialogCode

    def __init__(self, request: ScanExportRequest) -> None:
        self.export_request = request

    def exec(self) -> QtWidgets.QDialog.DialogCode:
        return self.DialogCode.Accepted


def _unexpected_prompt(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("Unexpected user confirmation or error during synthetic GUI benchmark")


def _wait_for_background_import(window: main_window_module.MainWindow, app: QtWidgets.QApplication) -> None:
    """Measure completed import+plot without starving the Qt event loop."""
    deadline = time.perf_counter() + 20
    while window.scan_import_busy:
        app.processEvents()
        if time.perf_counter() >= deadline:
            raise TimeoutError("MainWindow scan import did not complete")
        time.sleep(0.001)


def _save_and_wait(widget: plot_widgets.PlotWidget, app: QtWidgets.QApplication) -> None:
    """Retain complete end-to-end save timing while pumping Qt callbacks."""
    widget.save_scan_data()
    deadline = time.perf_counter() + 20
    while widget.scan_export_busy:
        app.processEvents()
        if time.perf_counter() >= deadline:
            raise TimeoutError("Scan data export did not complete")
        time.sleep(0.001)


def characterize(points: list[int], detectors: list[int], output: Path) -> list[dict[str, object]]:
    """Exercise real GUI handlers with deterministic in-memory acquisition data."""
    if not points or any(value < 2 for value in points):
        raise ValueError("All point counts must be >= 2")
    if not detectors or any(value not in (1, 4) for value in detectors):
        raise ValueError("Active optical detector count must be 1 or 4")

    app = ensure_qapplication(quit_on_last_window_closed=False)
    rows: list[dict[str, object]] = []
    config = AppConfig(instruments=InstrumentsConfig(ct400_backend="simulation"))
    factories = UiWidgetFactories(enable_vimba_startup=False, enable_lazy_init_timer=False)

    with (
        tempfile.TemporaryDirectory(prefix="iopanel-mainwindow-io-") as temp,
        patch.object(main_window_module.MainWindow, "begin_lazy_init", lambda _window: None),
        patch.object(ct400_init_coordinator.CT400InitCoordinator, "init_ct400_lazy", _unexpected_prompt),
        patch.object(camera_controller.CameraLifecycleController, "start_vimbasystem", _unexpected_prompt),
        patch.object(QtWidgets.QMessageBox, "warning", _unexpected_prompt),
        patch.object(QtWidgets.QMessageBox, "question", _unexpected_prompt),
        patch.object(QtWidgets.QMessageBox, "information", lambda *_args, **_kwargs: None),
    ):
        folder = Path(temp)
        for count in points:
            for num_detectors in detectors:
                measurement = build_synthetic_io_scan(
                    count, tuple(Detector(index + 1) for index in range(num_detectors))
                )
                payload = build_scan_export_v2(measurement, comment="synthetic benchmark")
                if payload.csv_data is None:
                    raise AssertionError("build_scan_export_v2 did not produce CSV data")
                csv_path = folder / f"fixture-{count}-{num_detectors}.csv"
                mat_path = folder / f"fixture-{count}-{num_detectors}.mat"
                with io.StringIO() as buffer:
                    np.savetxt(
                        buffer,
                        payload.csv_data,
                        delimiter=",",
                        header=payload.csv_header,
                        comments="",
                        fmt="%.6f",
                    )
                    csv_path.write_text(buffer.getvalue(), encoding="utf-8")
                savemat(mat_path, payload.mat_data, do_compression=True)

                qsettings = QtCore.QSettings(
                    str(folder / f"gui-settings-{count}-{num_detectors}.ini"),
                    QtCore.QSettings.Format.IniFormat,
                )
                settings = AppSettings(qsettings)
                services = AppServices.create(config, settings=settings, factories=factories)
                window = main_window_module.MainWindow(config, settings=settings, services=services)
                window.show()
                app.processEvents()

                def import_foreground(path: Path, *, target_window: main_window_module.MainWindow = window) -> None:
                    with patch.object(
                        QtWidgets.QFileDialog,
                        "getOpenFileName",
                        return_value=(str(path), "IOPanel scan"),
                    ):
                        target_window.scan_io_controller.open_scan_file()
                    _wait_for_background_import(target_window, app)
                    imported = target_window.plot_widget.current_imported_scan
                    if imported is None or imported.source_path != path.resolve():
                        raise AssertionError("MainWindow foreground scan import did not complete")

                def import_overlay(path: Path, *, target_window: main_window_module.MainWindow = window) -> None:
                    before = len(target_window.plot_widget.scan_overlays)
                    with patch.object(
                        QtWidgets.QFileDialog,
                        "getOpenFileName",
                        return_value=(str(path), "IOPanel scan"),
                    ):
                        target_window.scan_io_controller.add_scan_to_plot()
                    _wait_for_background_import(target_window, app)
                    if len(target_window.plot_widget.scan_overlays) != before + 1:
                        raise AssertionError("MainWindow scan overlay import did not complete")

                try:
                    tasks = (
                        ("import_csv_foreground", csv_path, lambda path=csv_path: import_foreground(path)),
                        ("import_mat_overlay", mat_path, lambda path=mat_path: import_overlay(path)),
                    )
                    for name, path, handler in tasks:
                        _, timing = timed_on_qt_thread(app, handler)
                        rows.append(
                            {
                                "points_per_scan": count,
                                "detector_count": num_detectors,
                                "operation": name,
                                "qt_platform": app.platformName(),
                                "window_system": sys.platform,
                                "file_bytes": path.stat().st_size,
                                **timing,
                            }
                        )

                    for kind in ("csv", "mat"):
                        # Preparing the active plot is excluded from export-handler timing.
                        window.plot_widget.set_measurement(measurement)
                        export_request = ScanExportRequest(
                            folder,
                            f"gui-export-{count}-{num_detectors}-{kind}",
                            kind == "csv",
                            kind == "mat",
                            False,
                            False,
                            "benchmark note",
                        )
                        with patch.object(
                            scan_export,
                            "ScanExportDialog",
                            side_effect=lambda *_args, request=export_request, **_kwargs: _AcceptedExportDialog(
                                request
                            ),
                        ):
                            _, timing = timed_on_qt_thread(
                                app, lambda widget=window.plot_widget: _save_and_wait(widget, app)
                            )
                        target = folder / f"{export_request.base_name}.{kind}"
                        if not target.is_file() or not target.stat().st_size:
                            raise AssertionError("PlotWidget export handler failed to write scan")
                        exported = load_scan(target)
                        if exported.detectors != measurement.detectors or exported.comment != export_request.comment:
                            raise AssertionError("Export handler changed schema-v2 detector/comment metadata")
                        if not np.allclose(exported.detector_data, measurement.detector_data, atol=1e-6, rtol=0):
                            raise AssertionError("Export handler changed detector samples")
                        rows.append(
                            {
                                "points_per_scan": count,
                                "detector_count": num_detectors,
                                "operation": f"export_{kind}",
                                "qt_platform": app.platformName(),
                                "window_system": sys.platform,
                                "file_bytes": target.stat().st_size,
                                **timing,
                            }
                        )
                finally:
                    window.close()
                    app.processEvents()

    write_json(output, rows, indent=2, allow_nan=False)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--points", type=int, nargs="+", default=[10_000, 50_000])
    parser.add_argument("--detectors", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    result = characterize(args.points, args.detectors, args.output)
    print(f"Measured {len(result)} real GUI handler cases with simulated fixtures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

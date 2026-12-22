"""PlotWidget imported scans, overlay management, finite gap rendering, and image/MAT export tests."""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np
import pyqtgraph as pg
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QPointF, Qt, QTimer
from PySide6.QtGui import QPainterPath
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox, QPushButton, QRadioButton, QTableWidget

from hardware.ct400_types import Detector
from logic.scan_import import load_scan
from tests.pure_helpers import make_imported_scan as _imported
from tests.pure_helpers import make_scan_measurement as _meas
from tests.pure_helpers import save_scan_fixture
from tests.qt_helpers import (
    make_settings,
    module_widget_scope,
    reset_plot_widget,
    stub_dialog_exec,
    stub_message_boxes,
)
from ui import plot_widgets
from ui.control_panel import ScanSettings
from ui.plot_widgets import PlotWidget
from ui.plots import scan_export
from ui.plots.scan_overlays_and_cursor import OVERLAY_CUSTOM_DASH_PATTERNS, OVERLAY_LINE_STYLES

_EQ = np.testing.assert_array_equal


def _reset_shared_plot(widget: PlotWidget) -> None:
    reset_plot_widget(widget)
    widget.hide()
    widget.resize(640, 480)


@pytest.fixture(scope="module")
def module_plot_widget(qapp, tmp_path_factory):
    settings = make_settings(tmp_path_factory.mktemp("plot-overlays") / "settings.ini")
    with module_widget_scope(qapp, lambda: PlotWidget(ScanSettings(), settings=settings), install_fonts=True) as w:
        yield w


@pytest.fixture
def shared_plot(module_plot_widget: PlotWidget):
    _reset_shared_plot(module_plot_widget)
    try:
        yield module_plot_widget
    finally:
        _reset_shared_plot(module_plot_widget)


def _move_plot_cursor(widget: PlotWidget, x: float, y: float) -> None:
    widget.show()
    QCoreApplication.processEvents()
    view_box = widget.plot_widget.plotItem.vb
    (x_min, x_max), (y_min, y_max) = view_box.viewRange()
    widget.crosshair.on_mouse_moved(
        view_box.mapViewToScene(QPointF(min(max(x, x_min), x_max), min(max(y, y_min), y_max)))
    )


def _large_imported_overlay(path, points: int, detector_count: int, nonfinite_pattern: str = "mixed"):
    wl = np.linspace(1500.0, 1600.0, points)
    resonance = -15.0 * np.exp(-(((wl - wl[points // 2 + 3]) / (100.0 / points * 2.0)) ** 2))
    detectors = tuple(Detector(i + 1) for i in range(detector_count))
    values = np.vstack([-22.0 + i + np.sin(wl * 0.2) + resonance for i in range(detector_count)])
    if nonfinite_pattern in {"nan", "mixed"}:
        values[:, max(2, points // 16) :: max(7, points // 8)] = np.nan
    if nonfinite_pattern in {"inf", "mixed"}:
        values[:, max(3, points // 10) :: max(11, points // 5)] = np.inf
    if nonfinite_pattern == "interval":
        gap_start = max(2, points // 3)
        values[:, gap_start : min(points - 2, gap_start + max(4, points // 16))] = np.nan
    return _imported(path, wl, detectors, values, resolution_pm=1, laser_power=5.0, comment="large fixture")


def _stub_save_dialog(
    monkeypatch, directory, base_name="scan", *, formats=(True, True, False), accepted=True, comment=""
):
    from ui.scan_export_dialog import ScanExportRequest

    stub_dialog_exec(
        monkeypatch,
        scan_export,
        "ScanExportDialog",
        accepted=accepted,
        request_factory=lambda *args: ScanExportRequest(
            Path(directory), base_name, formats[0], formats[1], formats[2] and args[3], formats[2], comment
        ),
    )


# =============================================================================
# 1. Imported Scans & Overlays
# =============================================================================


def test_imported_plot_uses_detector_traces_reference_tooltip_and_disables_reexport(tmp_path, shared_plot):
    m = _meas(
        [1500.123456, 1501.0, 1502.0], [[3.25, np.nan, np.inf], [-1.5, 2.0, -np.inf]], (Detector.DE_3, Detector.DE_1)
    )
    path = save_scan_fixture(tmp_path, "saved.csv", m, comment="offline")
    scan = load_scan(path)
    p = shared_plot
    assert p.set_imported_scan(scan) and p.current_imported_scan is scan and not p.save_btn.isEnabled()
    assert p.plot_widget.getPlotItem().titleLabel.text == f"Imported Scan — {path.name} (simulated acquisition)"
    assert path.name in p.plot_widget.toolTip()
    de3_item = p.detector_plot_items[Detector.DE_3]
    assert de3_item.opts["connect"] == "finite"
    de3_y = de3_item.getData()[1]
    assert de3_y[np.isfinite(de3_y)].tolist() == [3.25] and np.isposinf(scan.detector_data[0, 2])
    p.freeze_current_trace()
    assert p.reference_measurement is scan
    ref_de3 = p.reference_detector_plot_items[Detector.DE_3]
    assert ref_de3.opts["connect"] == "finite" and ref_de3.getData()[1][np.isfinite(ref_de3.getData()[1])].tolist() == [
        3.25
    ]

    # Live measurement, legacy update_plot, and clear_plot all clear stale imported tooltip.
    assert p.set_measurement(_meas([1550.0, 1551.0], [[-20.0, -21.0]], (Detector.DE_1,)))
    assert p.plot_widget.toolTip() == ""
    assert p.set_imported_scan(scan) and path.name in p.plot_widget.toolTip()
    assert p.update_plot(np.array([1550.0, 1551.0]), np.array([-20.0, -21.0])) and p.plot_widget.toolTip() == ""
    assert p.set_imported_scan(scan) and path.name in p.plot_widget.toolTip()
    assert p.clear_plot(confirm=False) and p.plot_widget.toolTip() == ""


def test_imported_overlays_are_independent_bounded_styled_and_managed(shared_plot, tmp_path, monkeypatch):
    p, current = shared_plot, _meas([1.0, 2.0], [[4.0, 5.0]], (Detector.DE_1,))
    p.set_measurement(current)
    p.freeze_current_trace()
    ref = p.reference_measurement
    first = _imported(tmp_path / "a" / "scan.csv", (1.0, 2.0))
    first.source_path.parent.mkdir()
    second = _imported(tmp_path / "b" / "scan.csv", (1.5, 2.5))
    second.source_path.parent.mkdir()
    assert p.add_imported_overlay(first) and p.add_imported_overlay(second) and not p.add_imported_overlay(first)
    assert p.current_measurement is current and p.reference_measurement is ref and len(p.scan_overlays) == 2
    assert p.scan_overlays[0].label != p.scan_overlays[1].label
    assert len(p.scan_overlays[0].items) == 1 and len(p.detector_legend.items) == 3
    ov = p.scan_overlays[0]
    p.set_overlay_visible(ov.identity, False)
    assert not ov.items[Detector.DE_1].isVisible()
    p.set_overlay_visible(ov.identity, True)
    p.remove_overlay(ov.identity)
    assert len(p.scan_overlays) == 1 and p.current_measurement is current and p.reference_measurement is ref
    p.clear_overlays()
    assert not p.scan_overlays and p.current_measurement is current and p.reference_measurement is ref
    stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.No)
    for i in range(plot_widgets.MAX_OVERLAY_SCANS):
        assert p.add_imported_overlay(_imported(tmp_path / f"{i}.csv", [1.0, 2.0, 3.0]))
    assert not p.add_imported_overlay(_imported(tmp_path / "too-many.csv"))
    assert len(p.scan_overlays) == plot_widgets.MAX_OVERLAY_SCANS
    for i, item_ov in enumerate(p.scan_overlays):
        pen = item_ov.items[Detector.DE_1].opts["pen"]
        assert pen.widthF() == pytest.approx(1.0) and pen.isCosmetic() and pen.color().alpha() == 255
        if i < len(OVERLAY_LINE_STYLES):
            assert pen.style() == OVERLAY_LINE_STYLES[i]
        else:
            pat = OVERLAY_CUSTOM_DASH_PATTERNS[i - len(OVERLAY_LINE_STYLES)]
            assert pen.style() == Qt.PenStyle.CustomDashLine and tuple(pen.dashPattern()) == pytest.approx(pat)


def test_overlay_crosshair_and_manager_focus_and_clear(shared_plot, tmp_path):
    p = shared_plot
    p.set_measurement(_meas([1.0, 2.1, 3.0], [[10, 20, 30]], (Detector.DE_1,)))
    p.add_imported_overlay(_imported(tmp_path / "first.csv", [1.0, 2.0, 3.0], (Detector.DE_1, Detector.DE_3)))
    p.add_imported_overlay(_imported(tmp_path / "second.csv", [1.5, 2.5, 3.5], (Detector.DE_2,)))

    first_id, second_id = p.scan_overlays[0].identity, p.scan_overlays[1].identity
    p.set_focused_overlay(first_id)
    _move_plot_cursor(p, 2.1, 10.0)
    txt = p.cursor_label.toPlainText()
    assert "first.csv" in txt and "second.csv" not in txt and "Det 3:" in txt

    p.set_focused_overlay(second_id)
    _move_plot_cursor(p, 2.1, 10.0)
    txt = p.cursor_label.toPlainText()
    assert "second.csv" in txt and "first.csv" not in txt and "@ 2.500 nm" in txt

    observed_rows: list[int] = []

    def focus_then_clear():
        dialog = p.findChild(QDialog)
        assert dialog is not None
        dialog.findChildren(QRadioButton)[0].setChecked(True)
        assert p.focused_overlay_id == first_id
        table = dialog.findChild(QTableWidget)
        assert table is not None and table.rowCount() == 2
        clear_btn = next(btn for btn in dialog.findChildren(QPushButton) if btn.text() == "Clear Overlays")
        clear_btn.click()
        observed_rows.append(table.rowCount())
        dialog.accept()

    QTimer.singleShot(0, focus_then_clear)
    p.manage_overlays()
    assert observed_rows == [0] and p.scan_overlays == [] and p.focused_overlay_id is None


def test_large_overlays_preserve_peak_extrema_and_pan_zoom_never_resubmits_data(shared_plot, tmp_path, monkeypatch):
    p, points = shared_plot, 2_000
    p.resize(900, 500)
    p.show()
    scans = [_large_imported_overlay(tmp_path / f"scan-{i}.csv", points, 2) for i in range(4)]
    originals = [scan.detector_data.copy() for scan in scans]
    for scan in scans:
        assert p.add_imported_overlay(scan)
    assert len(p.scan_overlays) == 4 and all(scan.wavelengths_nm.size == points for scan in scans)
    for scan, orig, overlay in zip(scans, originals, p.scan_overlays, strict=True):
        assert not scan.wavelengths_nm.flags.writeable and not scan.detector_data.flags.writeable
        _EQ(scan.detector_data, orig)
        for row, det in enumerate(scan.detectors):
            item = overlay.items[det]
            assert item.opts["downsampleMethod"] == "peak" and len(item.xData) == points
            finite = item.getData()[1]
            finite = finite[np.isfinite(finite)]
            assert finite.min() == pytest.approx(orig[row, np.isfinite(orig[row])].min())
            assert finite.max() == pytest.approx(orig[row, np.isfinite(orig[row])].max())

    calls, orig_set = [], pg.PlotDataItem.setData
    monkeypatch.setattr(
        pg.PlotDataItem,
        "setData",
        lambda item, *a, **kw: (calls.append(item), orig_set(item, *a, **kw))[1],
    )
    for off in range(4):
        p.plot_widget.plotItem.vb.setRange(xRange=[1540.0 + off * 0.5, 1550.0 + off * 0.5], padding=0)
        QCoreApplication.processEvents()
    assert calls == []

    sel = p.scan_overlays[1]
    p.set_overlay_visible(sel.identity, False)
    assert all(not item.isVisible() for item in sel.items.values())
    p.set_overlay_visible(sel.identity, True)
    p.remove_overlay(sel.identity)
    assert len(p.scan_overlays) == 3
    p.clear_overlays()
    assert not p.scan_overlays


@pytest.mark.parametrize("nonfinite_pattern", ["none", "nan", "inf", "mixed", "interval"])
def test_overlay_finite_handling_preserves_gaps_and_source_data(shared_plot, tmp_path, nonfinite_pattern):
    p = shared_plot
    scan = _large_imported_overlay(tmp_path / f"finite-{nonfinite_pattern}.csv", 128, 1, nonfinite_pattern)
    orig_wl, orig_vals = scan.wavelengths_nm.copy(), scan.detector_data.copy()
    assert p.add_imported_overlay(scan)
    item = p.scan_overlays[0].items[Detector.DE_1]
    assert item.opts["connect"] == "finite" and item.opts["skipFiniteCheck"] is False
    _EQ(scan.wavelengths_nm, orig_wl)
    _EQ(scan.detector_data, orig_vals)
    assert not scan.wavelengths_nm.flags.writeable and not scan.detector_data.flags.writeable
    item.setClipToView(False)
    item.setDownsampling(ds=1, auto=False, method="peak")
    path = item.curve.getPath()
    els = [path.elementAt(i) for i in range(path.elementCount())]
    path_x = [el.x for el in els]
    finite_idx = np.flatnonzero(np.isfinite(orig_vals[0]))
    assert min(path_x) == pytest.approx(orig_wl[finite_idx[0]])
    assert max(path_x) == pytest.approx(orig_wl[finite_idx[-1]])
    if nonfinite_pattern == "none":
        assert sum(el.type == QPainterPath.ElementType.MoveToElement for el in els) == 1
        return
    assert item.curve.opts["skipFiniteCheck"] is False and item.curve.opts["connect"] == "finite"
    gap = np.flatnonzero(~np.isfinite(orig_vals[0]))
    first_gap_x, last_gap_x = orig_wl[gap[0]], orig_wl[gap[-1]]
    prev_x = None
    for el in els:
        if el.type == QPainterPath.ElementType.MoveToElement:
            prev_x = el.x
            continue
        if prev_x is not None:
            assert not (prev_x < first_gap_x and el.x > last_gap_x)
            assert not (prev_x > last_gap_x and el.x < first_gap_x)
        prev_x = el.x


# =============================================================================
# 2. Zero-Sample Guard, Image Export & MAT-Only Off-GUI Export
# =============================================================================


def test_zero_sample_measurement_disables_save_and_guards_save_scan_data(shared_plot, monkeypatch):
    shared_plot.set_measurement(_meas([], np.empty((1, 0)), (Detector.DE_1,)))
    assert not shared_plot.save_btn.isEnabled()
    boxes = stub_message_boxes(monkeypatch)
    shared_plot.save_scan_data()
    assert boxes.warnings and "no wavelength samples" in boxes.warnings[0][2]


def test_export_plot_image_atomic_simulated_tag_and_shutdown_guards(shared_plot, monkeypatch, tmp_path):
    """Atomic PNG export, simulated tagging, failure rollback, and W2-04 shutdown/deleted-widget guards."""
    import pyqtgraph.exporters as pg_exporters

    w = shared_plot
    w.set_measurement(_meas([1510.0, 1520.0], [[-20.0, -21.0]], (Detector.DE_1,)))
    w.set_plot_title("Wavelength Scan")
    dest = tmp_path / "capture.png"
    default_paths, exported_titles, staged_paths = [], [], []
    dialog_calls = exporter_calls = 0

    class _FakeExporter:
        def __init__(self, plot_item):
            self.plot_item = plot_item

        def export(self, file_name):
            staged_paths.append(Path(file_name))
            exported_titles.append(self.plot_item.titleLabel.text)
            Path(file_name).write_bytes(b"\x89PNG\r\n\x1a\nfakepng")

    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda _p, _c, init, _f: (default_paths.append(init), (str(dest), "PNG Image (*.png)"))[1],
    )
    monkeypatch.setattr(pg_exporters, "ImageExporter", _FakeExporter)
    boxes = stub_message_boxes(monkeypatch)

    w.export_plot_image()
    assert Path(default_paths[0]).name == "[SIMULATED]_plot_capture.png"
    assert (
        staged_paths[0].parent == tmp_path
        and staged_paths[0].name.startswith(".iopanel-plot-")
        and staged_paths[0] != dest
    )
    assert exported_titles == ["[SIMULATED] Wavelength Scan"]
    assert w.plot_widget.getPlotItem().titleLabel.text == "Wavelength Scan"
    assert dest.read_bytes() == b"\x89PNG\r\n\x1a\nfakepng" and not list(tmp_path.glob(".iopanel-plot-*"))

    # Failure preserves existing file, restores title, cleans staged temp.
    class _FailingExporter:
        def __init__(self, _plot_item):
            nonlocal exporter_calls
            exporter_calls += 1

        def export(self, _file_name):
            raise OSError("disk full")

    monkeypatch.setattr(pg_exporters, "ImageExporter", _FailingExporter)
    w.export_plot_image()
    assert boxes.warnings and "disk full" in boxes.warnings[0][2]
    assert dest.read_bytes() == b"\x89PNG\r\n\x1a\nfakepng" and not list(tmp_path.glob(".iopanel-plot-*"))
    assert w.plot_widget.getPlotItem().titleLabel.text == "Wavelength Scan"

    # W2-04: 1) Pre-dialog shutdown skips QFileDialog and ImageExporter.
    boxes.warnings.clear()
    exporter_calls = 0

    def tracked_dialog(*_a):
        nonlocal dialog_calls
        dialog_calls += 1
        return str(dest), "PNG Image (*.png)"

    monkeypatch.setattr(QFileDialog, "getSaveFileName", tracked_dialog)
    w.export_coordinator.closing_for_export = True
    w.export_plot_image()
    assert dialog_calls == 0 and exporter_calls == 0

    # W2-04: 2) Post-dialog shutdown aborts before ImageExporter.
    w.export_coordinator.closing_for_export = False

    def dialog_triggers_shutdown(*_a):
        nonlocal dialog_calls
        dialog_calls += 1
        w.export_coordinator.closing_for_export = True
        return str(tmp_path / "post_dialog.png"), "PNG Image (*.png)"

    monkeypatch.setattr(QFileDialog, "getSaveFileName", dialog_triggers_shutdown)
    w.export_plot_image()
    assert (
        dialog_calls == 1
        and exporter_calls == 0
        and not (tmp_path / "post_dialog.png").exists()
        and boxes.warnings == []
    )

    # W2-04: 3) Shutdown latched during export error suppresses modal and guards deleted plot_widget.
    w.export_coordinator.closing_for_export = False

    class _ShutdownOnExport:
        def __init__(self, _plot_item):
            nonlocal exporter_calls
            exporter_calls += 1

        def export(self, _file_name):
            w.export_coordinator.closing_for_export = True
            raise OSError("late failure during shutdown")

    monkeypatch.setattr(pg_exporters, "ImageExporter", _ShutdownOnExport)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(dest), "PNG Image (*.png)"))
    orig_is_valid = shiboken6.isValid
    monkeypatch.setattr(
        shiboken6,
        "isValid",
        lambda obj: False if obj is w.plot_widget and w.export_coordinator.closing_for_export else orig_is_valid(obj),
    )
    w.export_plot_image()
    assert exporter_calls == 1 and boxes.warnings == [] and not list(tmp_path.glob(".iopanel-plot-*"))


def test_mat_only_scan_export_builds_payload_off_gui_thread_and_skips_csv_stacking(
    qtbot, shared_plot, monkeypatch, tmp_path
):
    import logic.scan_export as scan_export_module

    w = shared_plot
    w.set_measurement(_meas([1510.0, 1520.0], [[-20.0, -21.0]], (Detector.DE_1,)))
    _stub_save_dialog(monkeypatch, tmp_path, formats=(False, True, False))
    stub_message_boxes(monkeypatch)
    gui_tid, builder_tids, orig_builder = threading.get_ident(), [], scan_export_module.build_scan_export_v2

    def tracked_builder(*args, **kwargs):
        builder_tids.append(threading.get_ident())
        return orig_builder(*args, **kwargs)

    monkeypatch.setattr(
        scan_export_module.np, "column_stack", lambda *_a, **_kw: pytest.fail("MAT-only export must not stack CSV")
    )
    monkeypatch.setattr(scan_export, "build_scan_export_v2", tracked_builder)
    monkeypatch.setattr(scan_export, "ORIGINAL_BUILD_SCAN_EXPORT_V2", tracked_builder)

    w.save_scan_data()
    qtbot.waitUntil(lambda: not w.scan_export_busy, timeout=5000)
    assert len(builder_tids) == 1 and builder_tids[0] != gui_tid
    assert {path.name for path in tmp_path.iterdir()} == {"scan.mat"}

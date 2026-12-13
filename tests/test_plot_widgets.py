"""Plot widgets, 3D surface orientation, overlays, crosshair, histogram, and colorbar contracts."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyqtgraph as pg
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QPainterPath
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QDialog, QPushButton, QRadioButton, QTableWidget, QToolButton

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput
from logic.scan_import import ImportedScan, load_scan
from logic.scan_measurement import ScanAcquisitionSettings, ScanMeasurement
from tests.pure_helpers import make_scan_measurement as _meas
from tests.pure_helpers import save_scan_fixture
from tests.qt_helpers import cleanup_module_widget, fake_left_click, make_settings, reset_plot_widget, stub_dialog_exec
from tools.qt_test_lifecycle import native_window_roots
from ui import plot_widgets
from ui.alignment_colorbar import ColorBarWidget
from ui.control_panel import ScanSettings
from ui.plot_widgets import HistogramWidget, Plot3DWidget, PlotWidget, PowerMonitorTraceWidget
from ui.typography import PLOT_TITLE_POINT_SIZE, install_application_fonts

_EQ = np.testing.assert_array_equal


def _reset_shared_plot(widget: PlotWidget) -> None:
    reset_plot_widget(widget)
    widget.hide()
    widget.resize(640, 480)


def _reset_shared_histogram(widget: HistogramWidget) -> None:
    widget.hide()
    widget.resize(640, 480)
    widget._pending_power_data = None
    widget.reset_btn.click()
    for text in widget.current_texts:
        if text is not None:
            text.setText("")
            text.setVisible(False)
    widget.plot_widget.setYRange(*widget._DEFAULT_Y_RANGE, padding=0)


@contextmanager
def _module_widget(qapp, factory):
    install_application_fonts(qapp)
    previous_roots = native_window_roots(qapp)
    widget = factory()
    try:
        yield widget
    finally:
        cleanup_module_widget(widget, qapp, previous_roots)


@pytest.fixture(scope="module")
def module_plot_widget(qapp, tmp_path_factory):
    settings = make_settings(tmp_path_factory.mktemp("plot-widgets") / "settings.ini")
    with _module_widget(qapp, lambda: PlotWidget(ScanSettings(), settings=settings)) as w:
        yield w


@pytest.fixture
def shared_plot(module_plot_widget: PlotWidget):
    _reset_shared_plot(module_plot_widget)
    try:
        yield module_plot_widget
    finally:
        _reset_shared_plot(module_plot_widget)


@pytest.fixture(scope="module")
def module_plot3d_widget(qapp):
    with _module_widget(qapp, Plot3DWidget) as w:
        yield w


@pytest.fixture
def shared_plot3d(module_plot3d_widget: Plot3DWidget):
    module_plot3d_widget.surface_plot = None
    module_plot3d_widget.title_label.setText("Power Map")
    try:
        yield module_plot3d_widget
    finally:
        module_plot3d_widget.surface_plot = None
        module_plot3d_widget.title_label.setText("Power Map")


@pytest.fixture(scope="module")
def module_histogram_widget(qapp):
    with _module_widget(qapp, lambda: HistogramWidget(None, ["Det 1"])) as w:
        yield w


@pytest.fixture
def shared_histogram(module_histogram_widget: HistogramWidget):
    _reset_shared_histogram(module_histogram_widget)
    try:
        yield module_histogram_widget
    finally:
        _reset_shared_histogram(module_histogram_widget)


def test_alignment_colorbar_gradient_labels_and_visibility(qtbot):
    cb = ColorBarWidget()
    qtbot.addWidget(cb)
    cb.show()
    assert (
        cb.maximumWidth() == 100
        and cb.max_label.alignment() == cb.min_label.alignment() == Qt.AlignmentFlag.AlignCenter
    )
    assert isinstance(cb.gradient_widget, pg.GradientWidget)
    cb.update_colormap(pg.colormap.get("viridis"), 0.1256, 12.34567)
    assert (cb.max_label.text(), cb.min_label.text()) == ("12.346 mW", "0.126 mW") and not cb.gradient_widget.isHidden()
    cb.update_colormap(None, 0.0, 0.0)
    assert (cb.max_label.text(), cb.min_label.text()) == ("0.000 mW", "0.000 mW") and cb.gradient_widget.isHidden()


def test_plot_titles_share_canonical_size_weight_and_family(qapp, qtbot, shared_plot, shared_histogram, shared_plot3d):
    install_application_fonts(qapp)
    trace = PowerMonitorTraceWidget()
    qtbot.addWidget(trace)
    family = qapp.font().family()
    for widget in (shared_plot, shared_histogram, trace):
        opts = widget.plot_widget.getPlotItem().titleLabel.opts
        assert (opts["size"], opts["bold"], opts["family"]) == (f"{PLOT_TITLE_POINT_SIZE}pt", True, family)
    shared_plot.set_plot_title("SIMULATED CT400 DATA", color="darkorange")
    sim_opts = shared_plot.plot_widget.getPlotItem().titleLabel.opts
    assert (sim_opts["size"], sim_opts["bold"], sim_opts["color"]) == (f"{PLOT_TITLE_POINT_SIZE}pt", True, "darkorange")
    t_font = shared_plot3d.title_label.font()
    assert shared_plot3d.title_label.text() == "Power Map"
    assert (t_font.family(), t_font.pointSize(), t_font.bold()) == (family, PLOT_TITLE_POINT_SIZE, True)
    assert shared_plot3d.title_label.alignment() & Qt.AlignmentFlag.AlignCenter


def test_plot_widget_load_overlay_emits_signal_and_status_toggles(shared_plot):
    p = shared_plot
    p.resize(720, 420)
    p.show()
    QCoreApplication.processEvents()
    assert p.load_btn.focusPolicy() != Qt.FocusPolicy.NoFocus
    spy = QSignalSpy(p.open_scan_requested)
    p.load_btn.click()
    assert spy.count() == 1 and p.matlab_status_label.isHidden()
    p._set_matlab_status("Queueing scan.fig save...")
    assert p.matlab_status_label.isVisible() and p.matlab_status_label.text() == "Queueing scan.fig save..."
    p._clear_matlab_status()
    assert p.matlab_status_label.isHidden()


class _CapturedSurface:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def setGLOptions(self, _options):
        pass


def _patch_gl_surface(shared_plot3d, monkeypatch):
    captured = {}
    monkeypatch.setattr(
        plot_widgets.gl, "GLSurfacePlotItem", lambda **kwargs: captured.update(kwargs) or _CapturedSurface(**kwargs)
    )
    monkeypatch.setattr(shared_plot3d.view, "addItem", lambda _item: None)
    return captured


@pytest.mark.parametrize(
    ("x", "y", "z"),
    [
        ([10, 20], [1, 2, 3], [[11, 12, 13], [21, 22, 23]]),
        ([10, 20, 30], [1, 2], [[11, 12], [21, 22], [31, 32]]),
        ([0, 1], [10, 20], [[1, 2], [100, 200]]),
    ],
)
def test_plot3d_surface_preserves_mapping_xy_orientation(shared_plot3d, monkeypatch, x, y, z):
    captured = _patch_gl_surface(shared_plot3d, monkeypatch)
    shared_plot3d.update_plot(np.asarray(x), np.asarray(y), np.asarray(z))
    surface_z, z_arr = captured["z"], np.asarray(z)
    assert surface_z.shape == (len(x), len(y))
    expected_z = (z_arr - z_arr.min()) * (max(max(x) - min(x), max(y) - min(y)) * 0.3 / (z_arr.max() - z_arr.min()))
    np.testing.assert_allclose(surface_z, expected_z)
    _EQ(captured["x"], np.asarray(x) - (min(x) + max(x)) / 2)
    _EQ(captured["y"], np.asarray(y) - (min(y) + max(y)) / 2)


def test_plot3d_surface_colors_follow_same_xy_orientation(shared_plot3d, monkeypatch):
    class FakeColorMap:
        @staticmethod
        def map(values, _mode):
            return np.stack((values, values + 10, values + 20, np.ones_like(values)), axis=-1)

    captured = _patch_gl_surface(shared_plot3d, monkeypatch)
    monkeypatch.setattr(plot_widgets.pg.colormap, "get", lambda _name: FakeColorMap())
    z = np.array([[1, 2, 3], [21, 22, 23]])
    shared_plot3d.update_plot(np.array([10, 20]), np.array([1, 2, 3]), z)
    assert captured["z"].shape == captured["colors"].shape[:2] == z.shape
    _EQ(captured["colors"][..., 0], (z - z.min()) / (z.max() - z.min()))
    _EQ(captured["colors"][..., 1], captured["colors"][..., 0] + 10)


def test_plot3d_rejects_mapping_shape_mismatch(shared_plot3d):
    with pytest.raises(ValueError, match=r"z shape \(3, 2\).*expected \(2, 3\)"):
        shared_plot3d.update_plot(np.array([10, 20]), np.array([1, 2, 3]), np.ones((3, 2)))


@pytest.mark.parametrize("z", [np.full((2, 3), 7.0), np.full((1, 3), 7.0), np.full((3, 1), 7.0)])
def test_plot3d_flat_surface_preserves_orientation(shared_plot3d, monkeypatch, z):
    captured = _patch_gl_surface(shared_plot3d, monkeypatch)
    monkeypatch.setattr(shared_plot3d.grid_item, "setSpacing", lambda **_kwargs: None)
    shared_plot3d.update_plot(np.arange(z.shape[0], dtype=float), np.arange(z.shape[1], dtype=float), z)
    assert captured["z"].shape == z.shape
    _EQ(captured["z"], np.zeros_like(z))


def _view_range(widget):
    return widget.plot_widget.plotItem.vb.viewRange()


def test_power_monitor_reset_overlay_position_and_reset_behavior(qtbot, shared_histogram):
    w = shared_histogram
    w.resize(640, 360)
    w.show()
    qtbot.waitExposed(w)
    btn = w.reset_btn
    assert isinstance(btn, QToolButton) and btn.autoRaise() and not btn.icon().isNull()
    assert btn.parentWidget() is w.overlay_controls and w.overlay_controls.parentWidget() is w.plot_container
    for height in (360, 520):
        w.resize(640, height)
        QCoreApplication.processEvents()
        center = btn.mapTo(w.plot_container, btn.rect().center())
        assert center.x() > w.plot_container.width() * 0.8 and center.y() < 40
    assert w.plot_widget.geometry().height() == w.plot_container.height()
    w._update_values(np.array([-18.0]))
    assert w.current_values.tolist() == [-18.0] and w.max_values.tolist() == [-18.0]
    w._update_y_axis_scale()
    before_reset_range = w.plot_widget.getViewBox().viewRange()[1]
    w.reset_btn.click()
    assert np.isnan(w.current_values[0]) and np.isneginf(w.max_values[0])
    reset_range = w.plot_widget.getViewBox().viewRange()[1]
    assert reset_range[0] == pytest.approx(-70.0) and reset_range[1] == pytest.approx(10.0)
    assert reset_range != before_reset_range
    assert len(w.bars.opts["height"]) == 0
    assert not w.current_texts[0].isVisible() and not w.max_texts[0].isVisible()


def test_power_monitor_histogram_colors_follow_detector_identity_when_labels_reordered(qtbot):
    o = HistogramWidget(None, ["Det 1", "Det 2", "Det 3", "Det 4"])
    r = HistogramWidget(None, ["Det 4", "Det 2", "Det 1", "Det 3"])
    qtbot.addWidget(o)
    qtbot.addWidget(r)
    by_label = {lbl: pen.color().name() for lbl, pen in zip(o.detector_keys, o.bars.opts["pens"], strict=True)}
    assert len(set(by_label.values())) == 4
    assert [pen.color().name() for pen in r.bars.opts["pens"]] == [by_label[lbl] for lbl in r.detector_keys]


def test_power_monitor_histogram_label_pixel_gap_survives_resize_and_y_range_change(qtbot, shared_histogram):
    w = shared_histogram
    w.resize(640, 700)
    w.show()
    qtbot.waitExposed(w)
    w._update_values(np.array([-20.0]))
    w._update_y_axis_scale()
    w._update_visual_elements()
    QCoreApplication.processEvents()

    def check_gaps(include_max: bool = True) -> None:
        QCoreApplication.processEvents()
        px_h = abs(w.plot_widget.getViewBox().viewPixelSize()[1])
        curr_gap = (w.current_values[0] - w.current_texts[0].pos().y()) / px_h
        assert w.current_texts[0].pos().y() == pytest.approx(w.current_values[0])
        assert curr_gap == pytest.approx(w._VALUE_LABEL_GAP_PX, abs=0.1)
        if include_max:
            max_gap = (w.max_texts[0].pos().y() - w.max_values[0]) / px_h
            assert max_gap == pytest.approx(w._VALUE_LABEL_GAP_PX, abs=0.1)
            assert w.max_texts[0].pos().y() == pytest.approx(w.max_values[0])

    check_gaps()
    w.resize(640, 320)
    check_gaps()
    assert w.max_texts[0].anchor == QPointF(0.5, 1.0) and w.current_texts[0].anchor == QPointF(0.5, 0.0)
    w.plot_widget.setYRange(-70, 10, padding=0)
    check_gaps()
    w.reset_maxima()
    QCoreApplication.processEvents()
    assert not w.current_texts[0].isVisible() and not w.max_texts[0].isVisible()
    w._update_values(np.array([-15.0]))
    w._update_visual_elements()
    check_gaps(include_max=False)
    assert w.current_texts[0].isVisible()


def test_power_monitor_value_annotation_bounds_stay_inside_viewbox_when_resized(qtbot):
    w = HistogramWidget(None, ["Det 1", "Det 2"])
    qtbot.addWidget(w)
    w.resize(640, 600)
    w.show()
    qtbot.waitExposed(w)
    w._update_values(np.array([9.5, -89.5]))
    w._update_y_axis_scale()
    w._update_visual_elements()
    QCoreApplication.processEvents()
    tall_range = w.plot_widget.getViewBox().viewRange()[1]
    short_range = tall_range
    for height in (600, 220):
        w.resize(640, height)
        QCoreApplication.processEvents()
        vb_rect = w.plot_widget.getViewBox().sceneBoundingRect()
        annotations = [it for it in (*w.max_texts, *w.current_texts) if it is not None and it.isVisible()]
        assert annotations
        for item in annotations:
            rect = item.mapRectToScene(item.boundingRect())
            assert rect.top() >= vb_rect.top() - 1.5 and rect.bottom() <= vb_rect.bottom() + 1.5
        if height == 220:
            short_range = w.plot_widget.getViewBox().viewRange()[1]
    assert (short_range[1] - short_range[0]) > (tall_range[1] - tall_range[0])


def test_power_monitor_plot_widgets_have_zero_outer_layout_margins(qtbot, shared_histogram):
    trace = PowerMonitorTraceWidget()
    qtbot.addWidget(trace)
    for layout in (shared_histogram.layout(), trace.layout()):
        m = layout.contentsMargins()
        assert (m.left(), m.top(), m.right(), m.bottom()) == (0, 0, 0, 0) and layout.spacing() == 0


def test_update_plot_autoranges_to_new_finite_trace(shared_plot):
    wl, pw = np.array([1510.0, 1520.0, 1530.0]), np.array([-45.0, -12.0, -30.0])
    shared_plot.update_plot(wl, pw)
    _EQ(shared_plot.plot_data_item.getData()[0], wl)
    _EQ(shared_plot.plot_data_item.getData()[1], pw)
    xr, yr = _view_range(shared_plot)
    assert xr[0] <= wl.min() and xr[1] >= wl.max() and yr[0] <= pw.min() and yr[1] >= pw.max()


def test_update_plot_does_not_autorange_empty_or_nonfinite_trace(shared_plot):
    initial_range = _view_range(shared_plot)
    shared_plot.update_plot(np.array([]), np.array([]))
    shared_plot.update_plot(np.array([1.0, 2.0]), np.array([np.nan, np.inf]))
    assert _view_range(shared_plot) == initial_range
    x_data, y_data = shared_plot.plot_data_item.getData()
    assert (x_data is None or x_data.size == 0) and (y_data is None or y_data.size == 0)


def test_update_plot_reuses_finite_mask_without_info_logging_full_array(shared_plot, caplog):
    wl = np.array([1510.0, 1520.0, 1530.0, float("inf")])
    pw = np.array([-30.0, float("nan"), float("inf"), -10.0])
    with caplog.at_level(logging.INFO, logger="LabApp.plot_widgets"):
        assert shared_plot.update_plot(wl, pw)
    plotted_x, plotted_y = shared_plot.plot_data_item.getData()
    assert shared_plot.plot_data_item.opts["connect"] == "finite"
    assert shared_plot.plot_data_item.opts["skipFiniteCheck"] is False
    finite_plotted = np.isfinite(plotted_x) & np.isfinite(plotted_y)
    _EQ(plotted_x[finite_plotted], [1510.0])
    _EQ(plotted_y[finite_plotted], [-30.0])
    assert np.isnan(plotted_y[3])  # Non-finite wavelength point masked so Y bounds stay finite
    assert "Non-finite data filtered for display" in shared_plot.plot_widget.getPlotItem().titleLabel.text
    assert "Wavelength array contains 1 non-finite value(s)" in caplog.text
    assert "contains 1 NaN" in caplog.text and "contains 1 Inf" in caplog.text
    assert "Received 4 points" not in caplog.text and "y_data last 100" not in caplog.text


def test_status_clear_timer_is_owned_restartable_and_stopped_on_cleanup(qtbot, monkeypatch):
    w = PlotWidget(ScanSettings())
    qtbot.addWidget(w)
    lbl, tmr = w.matlab_status_label, w._status_clear_timer
    label_destroyed, timeout_count, start_calls, orig_start = (
        QSignalSpy(lbl.destroyed),
        QSignalSpy(tmr.timeout),
        [],
        tmr.start,
    )
    monkeypatch.setattr(tmr, "start", lambda *a: (start_calls.append(a), orig_start(*a))[1])
    w.pending_saves, w.saved_files_list, w.error_list = 0, [], []
    lbl.setText("scan.csv saved.")
    w._check_all_saves_done()
    assert tmr.parent() is w and tmr.isSingleShot() and tmr.interval() == 3000 and tmr.isActive()
    assert len(start_calls) == 1
    lbl.setText("mat.csv saved.")
    w._check_all_saves_done()
    assert len(start_calls) == 2 and tmr.isActive()
    w.close()
    assert not tmr.isActive()
    w.deleteLater()
    QCoreApplication.sendPostedEvents(w, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()
    assert label_destroyed.count() == 1 and timeout_count.count() == 0


def test_autorange_keeps_frozen_reference_and_fits_only_live_trace(shared_plot):
    ref_x, ref_y = np.array([100.0, 200.0]), np.array([-100.0, 0.0])
    shared_plot.update_plot(ref_x, ref_y)
    shared_plot.freeze_current_trace()
    live_x, live_y = np.array([1510.0, 1520.0]), np.array([-30.0, -20.0])
    shared_plot.update_plot(live_x, live_y)
    _EQ(shared_plot.reference_plot_item.getData()[0], ref_x)
    _EQ(shared_plot.reference_plot_item.getData()[1], ref_y)
    xr, yr = _view_range(shared_plot)
    assert xr[0] <= live_x.min() and xr[1] >= live_x.max() and yr[0] <= live_y.min() and yr[1] >= live_y.max()
    assert xr[0] > ref_x.max()


def _imported_overlay(path, wl=(1.0, 2.0), det=(Detector.DE_1,), vals=None, *, res=20, max_pw=2.0, comment="fixture"):
    wl_arr = np.asarray(wl)
    arr = np.asarray([[float(i) for i in range(len(wl_arr))] for _ in det]) if vals is None else vals
    return ImportedScan(
        wl_arr,
        arr,
        tuple(det),
        Path(path),
        "CSV",
        2,
        datetime.now(UTC),
        res,
        1.0,
        max_pw,
        "mW",
        LaserInput.LI_2,
        comment,
        "hardware.dummy_ct400.DummyCT400",
        True,
        CT400ScanResultKind.SUCCESS,
        0,
        None,
    )


def _large_imported_overlay(path, points, detector_count, nonfinite_pattern="mixed"):
    wl = np.linspace(1500.0, 1600.0, points)
    resonance = -15.0 * np.exp(-(((wl - wl[points // 2 + 7]) / (100.0 / points * 2.0)) ** 2))
    detectors = tuple(Detector(i + 1) for i in range(detector_count))
    values = np.vstack([-22.0 + i + np.sin(wl * 0.2) + resonance for i in range(detector_count)])
    if nonfinite_pattern in {"nan", "mixed"}:
        values[:, 13::257] = np.nan
    if nonfinite_pattern in {"inf", "mixed"}:
        values[:, 19::509] = np.inf
    if nonfinite_pattern == "interval":
        gap_start = max(2, points // 3)
        values[:, gap_start : min(points - 2, gap_start + max(10, points // 20))] = np.nan
    return _imported_overlay(path, wl, detectors, values, res=1, max_pw=5.0, comment="large deterministic fixture")


def test_imported_plot_uses_detector_traces_reference_and_disables_reexport(tmp_path, shared_plot):
    measurement = _meas(
        [1500.123456, 1501.0, 1502.0], [[3.25, np.nan, np.inf], [-1.5, 2.0, -np.inf]], (Detector.DE_3, Detector.DE_1)
    )
    path = save_scan_fixture(tmp_path, "saved.csv", measurement, comment="offline")
    scan = load_scan(path)
    p = shared_plot
    assert p.set_imported_scan(scan) and p.current_imported_scan is scan and not p.save_btn.isEnabled()
    assert p.plot_widget.getPlotItem().titleLabel.text == f"Imported Scan — {path.name} (simulated acquisition)"
    de3_item = p.detector_plot_items[Detector.DE_3]
    assert de3_item.opts["connect"] == "finite"
    de3_y = de3_item.getData()[1]
    assert de3_y[np.isfinite(de3_y)].tolist() == [3.25]
    assert np.isposinf(scan.detector_data[0, 2])
    p.freeze_current_trace()
    assert p.reference_measurement is scan
    ref_de3_item = p.reference_detector_plot_items[Detector.DE_3]
    assert ref_de3_item.opts["connect"] == "finite"
    ref_de3_y = ref_de3_item.getData()[1]
    assert ref_de3_y[np.isfinite(ref_de3_y)].tolist() == [3.25]


def test_imported_overlays_are_independent_bounded_and_managed(shared_plot, tmp_path, monkeypatch):
    p, current = shared_plot, _meas([1.0, 2.0], [[4.0, 5.0]], (Detector.DE_1,))
    p.set_measurement(current)
    p.freeze_current_trace()
    ref = p.reference_measurement
    first = _imported_overlay(tmp_path / "a" / "scan.csv", (1.0, 2.0))
    first.source_path.parent.mkdir()
    second = _imported_overlay(tmp_path / "b" / "scan.csv", (1.5, 2.5))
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
    monkeypatch.setattr(plot_widgets.QMessageBox, "question", lambda *_a: plot_widgets.QMessageBox.StandardButton.No)
    for i in range(plot_widgets.MAX_OVERLAY_SCANS):
        assert p.add_imported_overlay(_imported_overlay(tmp_path / f"{i}.csv"))
    assert not p.add_imported_overlay(_imported_overlay(tmp_path / "too-many.csv"))
    assert len(p.scan_overlays) == plot_widgets.MAX_OVERLAY_SCANS


def test_overlay_crosshair_inspects_only_the_focused_overlay(shared_plot, tmp_path):
    p = shared_plot
    p.set_measurement(_meas([1.0, 2.1, 3.0], [[10, 20, 30]], (Detector.DE_1,)))
    p.add_imported_overlay(_imported_overlay(tmp_path / "first.csv", [1.0, 2.0, 3.0], (Detector.DE_1, Detector.DE_3)))
    p.add_imported_overlay(_imported_overlay(tmp_path / "second.csv", [1.5, 2.5, 3.5], (Detector.DE_2,)))

    p.set_focused_overlay(p.scan_overlays[0].identity)
    _move_plot_cursor(p, 2.1, 10.0)
    txt = p.cursor_label.toPlainText()
    assert "first.csv" in txt and "second.csv" not in txt and "Det 3:" in txt

    p.set_focused_overlay(p.scan_overlays[1].identity)
    _move_plot_cursor(p, 2.1, 10.0)
    txt = p.cursor_label.toPlainText()
    assert "second.csv" in txt and "first.csv" not in txt and "@ 2.500 nm" in txt


def test_crosshair_mouse_burst_keeps_only_latest_position_and_stops_on_cleanup(qtbot, monkeypatch):
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)
    positions = []
    monkeypatch.setattr(widget, "_on_mouse_moved", positions.append)
    for x in range(10):
        widget._queue_mouse_moved(QPointF(float(x), 1.0))
    assert widget._crosshair_refresh_timer.isActive() and widget._latest_mouse_position == QPointF(9.0, 1.0)
    qtbot.waitUntil(lambda: len(positions) == 1, timeout=250)
    assert positions == [QPointF(9.0, 1.0)]
    widget._queue_mouse_moved(QPointF(10.0, 1.0))
    widget.cleanup()
    assert not widget._crosshair_refresh_timer.isActive() and widget._latest_mouse_position is None


def test_large_overlays_preserve_samples_and_peak_extrema(shared_plot, tmp_path):
    p, points = shared_plot, 10_000
    p.resize(1000, 650)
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
    for offset in range(3):
        p.plot_widget.plotItem.vb.setRange(xRange=[1540.0 + offset, 1550.0 + offset])
        QCoreApplication.processEvents()
    sel = p.scan_overlays[1]
    p.set_overlay_visible(sel.identity, False)
    assert all(not item.isVisible() for item in sel.items.values())
    p.set_overlay_visible(sel.identity, True)
    p.remove_overlay(sel.identity)
    assert len(p.scan_overlays) == 3
    p.clear_overlays()
    assert not p.scan_overlays


def test_overlay_manager_selects_the_focused_crosshair_scan(shared_plot, tmp_path):
    p = shared_plot
    p.add_imported_overlay(_imported_overlay(tmp_path / "first.csv"))
    p.add_imported_overlay(_imported_overlay(tmp_path / "second.csv"))
    expected_id = p.scan_overlays[0].identity

    def select_first():
        dialog = p.findChild(QDialog)
        assert dialog is not None
        dialog.findChildren(QRadioButton)[0].setChecked(True)
        assert p.focused_overlay_id == expected_id
        dialog.accept()

    QTimer.singleShot(0, select_first)
    p.manage_overlays()
    assert p.focused_overlay_id == expected_id


@pytest.mark.parametrize("nonfinite_pattern", ["none", "nan", "inf", "mixed", "interval"])
def test_overlay_finite_handling_preserves_gaps_and_source_data(shared_plot, tmp_path, nonfinite_pattern):
    p = shared_plot
    scan = _large_imported_overlay(tmp_path / f"finite-{nonfinite_pattern}.csv", 4096, 1, nonfinite_pattern)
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
    assert gap.size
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


def test_overlay_pen_is_cosmetic_opaque_and_keeps_scan_patterns(shared_plot, tmp_path):
    p = shared_plot
    for i in range(8):
        assert p.add_imported_overlay(_imported_overlay(tmp_path / f"pen-{i}.csv", [1.0, 2.0, 3.0], (Detector.DE_1,)))
    for i, ov in enumerate(p.scan_overlays):
        pen = ov.items[Detector.DE_1].opts["pen"]
        assert pen.widthF() == pytest.approx(1.0) and pen.isCosmetic() and pen.color().alpha() == 255
        if i < len(plot_widgets._OVERLAY_LINE_STYLES):
            assert pen.style() == plot_widgets._OVERLAY_LINE_STYLES[i]
        else:
            pat = plot_widgets._OVERLAY_CUSTOM_DASH_PATTERNS[i - len(plot_widgets._OVERLAY_LINE_STYLES)]
            assert pen.style() == Qt.PenStyle.CustomDashLine and tuple(pen.dashPattern()) == pytest.approx(pat)


def test_overlay_pan_zoom_does_not_resubmit_source_data(shared_plot, tmp_path, monkeypatch):
    p = shared_plot
    p.show()
    for i in range(4):
        assert p.add_imported_overlay(_large_imported_overlay(tmp_path / f"pan-{i}.csv", 10_000, 2))
    calls, orig = [], plot_widgets.pg.PlotDataItem.setData
    monkeypatch.setattr(
        plot_widgets.pg.PlotDataItem, "setData", lambda item, *a, **kw: (calls.append(item), orig(item, *a, **kw))[1]
    )
    for off in range(8):
        p.plot_widget.plotItem.vb.setRange(xRange=[1540.0 + off * 0.1, 1550.0 + off * 0.1], padding=0)
        QCoreApplication.processEvents()
    assert calls == []


@pytest.mark.parametrize(
    ("wavelengths", "target", "expected"),
    [
        ([1.0, 2.0, 3.0], 2.0, 1),
        ([1.0, 2.0, 3.0], 2.6, 2),
        ([1.0, 2.0, 3.0], -2.0, 0),
        ([1.0, 2.0, 3.0], 9.0, 2),
        ([3.0, 2.0, 1.0], 2.6, 0),
        ([2.0], 5.0, 0),
        ([float("nan"), 2.0, float("inf")], 1.0, 1),
        ([3.0, 1.0, 2.0], 2.2, 2),
    ],
)
def test_nearest_wavelength_lookup_returns_original_row(wavelengths, target, expected):
    lookup = plot_widgets._build_wavelength_lookup(np.asarray(wavelengths))
    assert plot_widgets._nearest_wavelength_index(lookup, target) == expected
    assert plot_widgets._nearest_wavelength_index(plot_widgets._build_wavelength_lookup(np.array([])), target) is None


def test_scan_lookup_cache_lifecycle_tracks_live_reference_and_clear(shared_plot):
    p = shared_plot
    first, second = _meas([1.0, 2.0, 3.0], [[1, 2, 3]], (Detector.DE_1,)), _meas([4.0, 5.0], [[4, 5]], (Detector.DE_1,))
    p.set_measurement(first)
    assert p._current_wavelength_lookup.finite_wavelengths is not None
    _EQ(p._current_wavelength_lookup.finite_wavelengths, first.wavelengths_nm)
    p.freeze_current_trace()
    _EQ(p._reference_wavelength_lookup.finite_wavelengths, first.wavelengths_nm)
    p.set_measurement(second)
    _EQ(p._current_wavelength_lookup.finite_wavelengths, second.wavelengths_nm)
    _EQ(p._reference_wavelength_lookup.finite_wavelengths, first.wavelengths_nm)
    p.clear_plot()
    assert p._current_wavelength_lookup.finite_wavelengths.size == 0
    assert p._reference_wavelength_lookup.finite_wavelengths.size == 0


def test_detector_scan_live_and_frozen_colors_and_legend_toggle(shared_plot):
    p, detectors = shared_plot, (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4, Detector.DE_5)
    m = _meas([1510.0, 1511.0], np.arange(10.0).reshape(5, 2), detectors)
    p.set_measurement(m)
    p.freeze_current_trace()
    for det in detectors:
        live_pen, ref_pen = p.detector_plot_items[det].opts["pen"], p.reference_detector_plot_items[det].opts["pen"]
        assert live_pen.color().name() == plot_widgets._DETECTOR_COLOR_BY_ID[det].lower()
        assert ref_pen.color().name() == plot_widgets._DETECTOR_REFERENCE_COLOR_BY_ID[det].lower()
        assert ref_pen.style() == Qt.PenStyle.SolidLine and ref_pen.widthF() == pytest.approx(1.25)
    assert p.detector_legend is not None
    live_item, frozen_item = p.detector_plot_items[Detector.DE_1], p.reference_detector_plot_items[Detector.DE_1]
    sample, label = next((s, lbl) for s, lbl in p.detector_legend.items if s.item is live_item)
    click = fake_left_click()
    original_data = tuple(np.array(values, copy=True) for values in live_item.getData())
    sample.mouseClickEvent(click)
    assert not live_item.isVisible() and frozen_item.isVisible()
    assert label.opacity() == pytest.approx(0.45) and p.current_measurement is m
    for actual, expected in zip(live_item.getData(), original_data, strict=True):
        _EQ(actual, expected)
    sample.mouseClickEvent(click)
    assert live_item.isVisible() and label.opacity() == pytest.approx(1.0)


def test_detector_curves_clip_and_downsample_display_without_changing_measurement(shared_plot):
    p, n = shared_plot, 10_000
    p.resize(1100, 650)
    p.show()
    QCoreApplication.processEvents()
    wl = np.linspace(1510.0, 1620.0, n)
    pw = np.vstack([np.sin(wl / (i + 1)) for i in range(4)])
    m = _meas(wl, pw, (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4))
    p.set_measurement(m)
    p.freeze_current_trace()
    for item in (*p.detector_plot_items.values(), *p.reference_detector_plot_items.values()):
        assert item.opts["clipToView"] is True and item.opts["autoDownsample"] is True
        assert item.opts["autoDownsampleFactor"] == 1.0 and item.opts["downsampleMethod"] == "peak"
        assert len(item.xData) == n and len(item.yData) == n
    assert m.wavelengths_nm.size == n and m.detector_data.shape == (4, n)


def _plotted_data(item):
    return (np.array([]), np.array([])) if (item.xData is None or item.yData is None) else (item.xData, item.yData)


def _left_axis_label(widget):
    return widget.plot_widget.getAxis("left").labelText


def test_scan_y_axis_label_tracks_measurement_preview_invalid_and_clear_modes(shared_plot):
    m = _meas([1550.0, 1551.0], [[-18.0, -19.0]], (Detector.DE_1,))
    assert _left_axis_label(shared_plot) == "Power (dB)"
    shared_plot.set_measurement(m)
    assert _left_axis_label(shared_plot) == "Transfer function (dB)"
    assert shared_plot.update_plot(np.array([1550.0, 1551.0]), np.array([-18.0, -19.0]))
    assert _left_axis_label(shared_plot) == "Power (dB)"
    shared_plot.set_measurement(m)
    assert _left_axis_label(shared_plot) == "Transfer function (dB)"
    assert not shared_plot.update_plot(np.array([1550.0, 1551.0]), np.array([-18.0]))
    assert shared_plot.current_measurement is None and _left_axis_label(shared_plot) == "Power (dB)"
    shared_plot.set_measurement(m)
    shared_plot.clear_plot()
    assert _left_axis_label(shared_plot) == "Power (dB)"


def _move_plot_cursor(widget, x, y):
    widget.show()
    QCoreApplication.processEvents()
    view_box = widget.plot_widget.plotItem.vb
    (x_min, x_max), (y_min, y_max) = view_box.viewRange()
    widget._on_mouse_moved(view_box.mapViewToScene(QPointF(min(max(x, x_min), x_max), min(max(y, y_min), y_max))))


def _freeze_live_and_move(shared_plot, reference, live, cursor_x):
    shared_plot.set_measurement(reference)
    shared_plot.freeze_current_trace()
    shared_plot.set_measurement(live)
    _move_plot_cursor(shared_plot, cursor_x, -10.0)


def test_completed_multidetector_crosshair_reports_identity_in_acquisition_order(shared_plot):
    p = shared_plot
    p.set_measurement(
        _meas(
            [1550.0, 1550.237, 1550.5], [[-31.07, -32.0, -33.0], [-18.42, -19.0, -20.0]], (Detector.DE_3, Detector.DE_1)
        )
    )
    _move_plot_cursor(p, 1550.24, -25.0)
    assert p.v_line.isVisible() and p.v_line.value() == pytest.approx(1550.237) and not p.h_line.isVisible()
    assert p.cursor_label.toPlainText().splitlines() == ["λ: 1550.237 nm", "Det 3: -32.00 dB", "Det 1: -19.00 dB"]


def test_frozen_detector_cursor_uses_independent_nearest_wavelength_and_detector_order(shared_plot):
    p = shared_plot
    ref = _meas(
        [1550.0, 1550.235, 1550.49],
        [[-10.0, -11.0, -12.0], [-20.0, -21.0, -22.0], [-30.0, -31.0, -32.0]],
        (Detector.DE_2, Detector.DE_4, Detector.DE_1),
    )
    live = _meas(
        [1550.0, 1550.237, 1550.5], [[-40.0, -41.0, -42.0], [-50.0, -51.0, -52.0]], (Detector.DE_3, Detector.DE_1)
    )
    _freeze_live_and_move(p, ref, live, 1550.237)
    assert p.reference_measurement is ref and p.current_measurement is live
    assert p.v_line.value() == pytest.approx(1550.237) and not p.h_line.isVisible()
    assert p.cursor_label.toPlainText().splitlines() == [
        "\u03bb: 1550.237 nm",
        "Live:",
        "Det 3: -41.00 dB",
        "Det 1: -51.00 dB",
        "Reference @ 1550.235 nm:",
        "Det 2: -11.00 dB",
        "Det 4: -21.00 dB",
        "Det 1: -31.00 dB",
    ]


def _lines(p: PlotWidget) -> list[str]:
    return p.cursor_label.toPlainText().splitlines()


@pytest.mark.parametrize("live_wavelength", [1549.5, 1551.0])
def test_frozen_cursor_reports_out_of_range_without_clamping_to_endpoint(shared_plot, live_wavelength):
    p = shared_plot
    ref = _meas(
        [-float("inf"), 1550.0, 1550.2, 1550.4, float("nan"), float("inf")],
        [[-100.0, -10.0, -11.0, -12.0, -200.0, -300.0]],
        (Detector.DE_3,),
    )
    _freeze_live_and_move(p, ref, _meas([live_wavelength], [[-18.42]], (Detector.DE_1,)), live_wavelength)
    assert _lines(p) == [f"\u03bb: {live_wavelength:.3f} nm", "Live:", "Det 1: -18.42 dB", "Reference: out of range"]
    assert "Det 3:" not in p.cursor_label.toPlainText()


@pytest.mark.parametrize("boundary", [1550.0, 1550.4])
def test_frozen_cursor_treats_reference_range_boundaries_as_in_range(shared_plot, boundary):
    p = shared_plot
    ref = _meas([1550.0, 1550.2, 1550.4], [[-10.0, -11.0, -12.0]], (Detector.DE_3,))
    _freeze_live_and_move(p, ref, _meas([boundary], [[-18.42]], (Detector.DE_1,)), boundary)
    assert p.h_line.isVisible() and p.h_line.value() == pytest.approx(-18.42)
    exp = "Det 3: -10.00 dB" if boundary == 1550.0 else "Det 3: -12.00 dB"
    assert _lines(p)[-2:] == [f"Reference @ {boundary:.3f} nm:", exp]


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), -float("inf")])
def test_crosshair_marks_nonfinite_live_and_reference_detectors_n_a(shared_plot, bad_value):
    p = shared_plot
    ref = _meas([1550.0], [[bad_value]], (Detector.DE_3,))
    _freeze_live_and_move(p, ref, _meas([1550.0], [[-18.42], [bad_value]], (Detector.DE_1, Detector.DE_3)), 1550.0)
    assert not p.h_line.isVisible()
    assert _lines(p) == [
        "λ: 1550.000 nm",
        "Live:",
        "Det 1: -18.42 dB",
        "Det 3: n/a",
        "Reference @ 1550.000 nm:",
        "Det 3: n/a",
    ]


def test_frozen_cursor_reports_unavailable_when_reference_has_no_finite_wavelength(shared_plot):
    p = shared_plot
    ref = _meas([float("nan"), float("inf")], [[-30.0, -31.0]], (Detector.DE_3,))
    _freeze_live_and_move(p, ref, _meas([1550.0], [[-18.42]], (Detector.DE_1,)), 1550.0)
    assert "Det 1: -18.42 dB" in p.cursor_label.toPlainText() and _lines(p)[-1] == "Reference: n/a"


def test_single_detector_and_generic_preview_crosshair_and_freeze(shared_plot):
    p = shared_plot
    p.set_measurement(_meas([1550.0, 1550.5], [[-18.42, -20.0]], (Detector.DE_1,)))
    _move_plot_cursor(p, 1550.1, -10.0)
    assert p.v_line.value() == pytest.approx(1550.0) and p.h_line.isVisible()
    assert p.h_line.value() == pytest.approx(-18.42)
    assert p.cursor_label.toPlainText() == "λ: 1550.000 nm\nDet 1: -18.42 dB"

    wl, pw = np.array([1550.0, 1550.5]), np.array([-18.42, -20.0])
    p.update_plot(wl, pw)
    assert p.plot_widget.getAxis("left").labelText == "Power (dB)"
    _move_plot_cursor(p, 1550.1, -10.0)
    assert p.cursor_label.toPlainText() == "λ: 1550.000 nm\nP: -18.42 dB"
    p.freeze_current_trace()
    assert p.reference_measurement is None
    _EQ(p.reference_plot_item.getData()[0], wl)
    _EQ(p.reference_plot_item.getData()[1], pw)
    _move_plot_cursor(p, 1550.1, -10.0)
    assert p.cursor_label.toPlainText() == "λ: 1550.000 nm\nP: -18.42 dB"

    p.set_measurement(_meas([1550.0, 1550.5], [[-12.0, -13.0], [-22.0, -23.0]], (Detector.DE_1, Detector.DE_3)))
    _move_plot_cursor(p, 1550.0, -10.0)
    assert "Det 3:" in p.cursor_label.toPlainText()


def _assert_cursor_hidden(p: PlotWidget) -> None:
    assert not p.v_line.isVisible() and not p.h_line.isVisible() and not p.cursor_label.isVisible()


def test_clear_plot_hides_crosshair_and_empty_or_nonfinite_wavelengths_are_safe(shared_plot):
    p = shared_plot
    p.set_measurement(_meas([1550.0], [[-18.0]], (Detector.DE_1,)))
    _move_plot_cursor(p, 1550.0, -10.0)
    p.clear_plot()
    _assert_cursor_hidden(p)

    for empty_or_bad in ([], [float("nan")]):
        p.set_measurement(_meas(empty_or_bad, np.empty((1, 0)) if not empty_or_bad else [[-18.0]], (Detector.DE_1,)))
        _move_plot_cursor(p, 1550.0, -10.0)
        _assert_cursor_hidden(p)


def test_set_measurement_plots_detector_rows_by_identity_and_reorders_cleanly(shared_plot):
    p = shared_plot
    wl, pw = np.array([1510.0, 1515.0, 1520.0]), np.array([[-3.0, -4.0, -5.0], [-30.0, -40.0, -50.0]])
    m = _meas(wl, pw, (Detector.DE_3, Detector.DE_1))
    assert p.set_measurement(m) and set(p.detector_plot_items) >= {Detector.DE_1, Detector.DE_3}
    for det, row in zip(m.detectors, m.detector_data, strict=True):
        item = p.detector_plot_items[det]
        assert item.isVisible()
        _EQ(_plotted_data(item)[0], wl)
        _EQ(_plotted_data(item)[1], row)
    assert [lbl.text for _s, lbl in p.detector_legend.items] == ["Det 3", "Det 1"]
    _EQ(p.current_powers, pw[0])
    assert p.current_measurement is m and p.current_wavelengths is m.wavelengths_nm and p.current_output_power is None
    assert p.save_btn.isEnabled() and p.freeze_btn.isEnabled()
    styles = {det: item.opts["pen"].color().name() for det, item in p.detector_plot_items.items()}
    p.set_measurement(_meas(wl, [[-30.0, -40.0, -50.0], [-3.0, -4.0, -5.0]], (Detector.DE_1, Detector.DE_3)))
    assert {det: item.opts["pen"].color().name() for det, item in p.detector_plot_items.items()} == styles
    assert [lbl.text for _s, lbl in p.detector_legend.items] == ["Det 1", "Det 3"]


def test_matlab_fig_payloads_preserve_identity_nonfinite_and_readonly_views():
    m = _meas([1510.0, 1520.0], [[30.0, float("inf")], [-10.0, float("nan")]], (Detector.DE_3, Detector.DE_1))
    payload = json.loads(plot_widgets.build_matlab_fig_payload(m))
    assert payload["wavelengths_nm"] == [1510.0, 1520.0]
    assert [t["detector_id"] for t in payload["traces"]] == [3, 1]
    assert [t["label"] for t in payload["traces"]] == ["Det 3", "Det 1"]
    assert payload["traces"][0]["values"][1] == float("inf") and np.isnan(payload["traces"][1]["values"][1])
    prep = plot_widgets.build_prepared_matlab_fig_payload(m)
    assert prep.wavelengths_nm is m.wavelengths_nm and not prep.wavelengths_nm.flags.writeable
    assert [t.label for t in prep.traces] == ["Det 3", "Det 1"]
    assert prep.traces[0].rgb == pytest.approx((117 / 255, 112 / 255, 179 / 255))
    assert prep.traces[1].rgb == pytest.approx((27 / 255, 158 / 255, 119 / 255))
    for i, t in enumerate(prep.traces):
        assert np.shares_memory(t.values, m.detector_data) and not t.values.flags.writeable
        _EQ(t.values, m.detector_data[i])


def test_set_measurement_removes_stale_detectors_and_filters_nonfinite_per_row(shared_plot):
    p = shared_plot
    wl = np.array([1.0, 2.0, 3.0, np.inf])
    pw = np.array([[10.0, 11.0, 12.0, 13.0], [20.0, np.nan, 22.0, 23.0], [np.nan, np.inf, np.nan, 0.0]])
    m = _meas(wl, pw, (Detector.DE_1, Detector.DE_2, Detector.DE_3))
    assert p.set_measurement(m)
    de1_item = p.detector_plot_items[Detector.DE_1]
    de2_item = p.detector_plot_items[Detector.DE_2]
    assert de1_item.opts["connect"] == "finite" and de2_item.opts["connect"] == "finite"
    de1_x, de1_y = _plotted_data(de1_item)
    de1_finite = np.isfinite(de1_x) & np.isfinite(de1_y)
    _EQ(de1_x[de1_finite], [1, 2, 3])
    _EQ(de1_y[de1_finite], [10, 11, 12])
    assert np.isnan(de1_y[3])
    de2_x, de2_y = _plotted_data(de2_item)
    de2_finite = np.isfinite(de2_x) & np.isfinite(de2_y)
    _EQ(de2_x[de2_finite], [1, 3])
    _EQ(de2_y[de2_finite], [20, 22])
    # Verify DE_2 breaks the rendered path across the NaN hole at x=2.0 instead of bridging it.
    de2_path = de2_item.curve.getPath()
    move_to_count = sum(
        de2_path.elementAt(index).type == QPainterPath.ElementType.MoveToElement
        for index in range(de2_path.elementCount())
    )
    assert move_to_count == 2
    assert not p.detector_plot_items[Detector.DE_3].isVisible()
    _EQ(m.detector_data, pw)
    p.set_measurement(_meas([1.0, 2.0], [[7, 8], [9, 10]], (Detector.DE_1, Detector.DE_3)))
    assert not p.detector_plot_items[Detector.DE_2].isVisible()
    _EQ(_plotted_data(p.detector_plot_items[Detector.DE_2])[0], [])
    assert [lbl.text for _s, lbl in p.detector_legend.items] == ["Det 1", "Det 3"]


def test_multi_detector_autorange_and_all_nonfinite_safety(shared_plot):
    p = shared_plot
    initial_range = _view_range(p)
    nonfinite = _meas([1.0, 2.0], [[np.nan, np.inf], [-np.inf, np.nan]], (Detector.DE_1, Detector.DE_2))
    assert p.set_measurement(nonfinite) and _view_range(p) == initial_range
    assert all(not item.isVisible() for item in p.detector_plot_items.values())
    ref_x = np.array([100.0, 200.0])
    p.set_measurement(_meas(ref_x, [[-100.0, 0.0], [-80.0, -10.0]], (Detector.DE_1, Detector.DE_2)))
    p.freeze_current_trace()
    live_x, live = np.array([1510.0, 1520.0]), np.array([[-30.0, -20.0], [5.0, 15.0]])
    p.set_measurement(_meas(live_x, live, (Detector.DE_1, Detector.DE_2)))
    xr, yr = _view_range(p)
    assert xr[0] <= live_x.min() and xr[1] >= live_x.max() and yr[0] <= live.min() and yr[1] >= live.max()
    assert xr[0] > ref_x.max()


def test_freeze_reuses_scene_items_and_clear_resets_state(shared_plot):
    p, wl = shared_plot, np.array([1510.0, 1520.0])
    first = _meas(wl, [[1, 2], [3, 4]], (Detector.DE_1, Detector.DE_3))
    p.set_measurement(first)
    p.freeze_current_trace()
    assert p.reference_measurement is first
    ref_w = p.reference_detector_plot_items[Detector.DE_1].opts["pen"].widthF()
    assert ref_w < p.detector_plot_items[Detector.DE_1].opts["pen"].widthF()
    second = _meas(wl, [[11, 12], [13, 14]], (Detector.DE_1, Detector.DE_3))
    p.set_measurement(second)
    assert p.reference_measurement is first
    p.freeze_current_trace()
    assert p.reference_measurement is second
    _EQ(_plotted_data(p.reference_detector_plot_items[Detector.DE_1])[1], [11, 12])
    reused, scene_count = dict(p.reference_detector_plot_items), len(p.plot_widget.scene().items())
    for _ in range(3):
        p.freeze_current_trace()
    assert all(p.reference_detector_plot_items[k] is item for k, item in reused.items())
    assert len(p.plot_widget.scene().items()) == scene_count
    p.clear_plot()
    for item in (*p.detector_plot_items.values(), *p.reference_detector_plot_items.values()):
        xd, yd = _plotted_data(item)
        assert not item.isVisible() and xd.size == 0 and yd.size == 0
    assert p.detector_legend is not None and not p.detector_legend.isVisible() and p.detector_legend.items == []
    assert p.current_wavelengths is None and p.current_powers is None and p.current_output_power is None
    assert p.current_measurement is None and p.reference_measurement is None
    assert not p.save_btn.isEnabled() and not p.freeze_btn.isEnabled()


def test_histogram_layout_and_none_annotation_guard(qtbot):
    widget = HistogramWidget(None, ["Det 1"])
    qtbot.addWidget(widget)
    assert widget.layout() is widget._main_layout and widget.layout().indexOf(widget.plot_container) >= 0
    widget.max_texts[0], widget.current_texts[0] = None, None
    widget._update_max_text(0, 0.0, 2.0)
    widget._update_current_text(0, 0.0, 1.0)


def _prepare_export_widget(qtbot, settings=None) -> PlotWidget:
    widget = PlotWidget(ScanSettings(), settings=settings)
    qtbot.addWidget(widget)
    widget.set_measurement(_meas([1510.0, 1520.0], [[-20.0, -21.0]], (Detector.DE_1,)))
    return widget


def _stub_save_dialog(
    monkeypatch, directory, base_name="scan", *, formats=(True, True, False), accepted=True, comment=""
):
    from ui.scan_export_dialog import ScanExportRequest

    stub_dialog_exec(
        monkeypatch,
        plot_widgets,
        "ScanExportDialog",
        accepted=accepted,
        request_factory=lambda *args: ScanExportRequest(
            Path(directory), base_name, formats[0], formats[1], formats[2] and args[3], formats[2], comment
        ),
    )


def _silence_export_messages(monkeypatch):
    monkeypatch.setattr(plot_widgets.QMessageBox, "information", lambda *_args: None)
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *_args: None)


def test_crosshair_and_left_axis_follow_measurement_detector_unit(shared_plot):
    widget = shared_plot
    settings = ScanAcquisitionSettings(
        1510.0, 1520.0, 25, "7", "3", "dBm", 1.9952623149688795, LaserInput.LI_2, (Detector.DE_1,)
    )
    measurement_dbm = ScanMeasurement(
        settings=settings,
        wavelengths_nm=np.array([1550.0, 1550.5]),
        detector_data=np.array([[-12.34, -15.0]]),
        detectors=(Detector.DE_1,),
        final_pout=None,
        result_kind=CT400ScanResultKind.SUCCESS,
        raw_result_code=0,
        result_message="",
        backend="hardware.dummy_ct400.DummyCT400",
        simulated=True,
        completed_at_utc=datetime.now(UTC),
        detector_unit="dBm",
    )
    widget.set_measurement(measurement_dbm)
    _move_plot_cursor(widget, 1550.0, -10.0)
    assert widget.plot_widget.getAxis("left").labelText == "Transfer function (dBm)"
    assert widget.cursor_label.toPlainText() == "λ: 1550.000 nm\nDet 1: -12.34 dBm"

    widget.freeze_current_trace()
    widget.set_measurement(_meas([1550.0], [[-18.0]], (Detector.DE_1,)))
    _move_plot_cursor(widget, 1550.0, -10.0)
    assert widget.plot_widget.getAxis("left").labelText == "Transfer function (dB)"
    assert "Det 1: -18.00 dB" in widget.cursor_label.toPlainText()
    assert "Det 1: -12.34 dBm" in widget.cursor_label.toPlainText()


def test_zero_sample_measurement_disables_save_and_guards_save_scan_data(shared_plot, monkeypatch):
    widget = shared_plot
    empty = _meas([], np.empty((1, 0)), (Detector.DE_1,))
    widget.set_measurement(empty)

    assert not widget.save_btn.isEnabled()
    warnings = []
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    widget.save_scan_data()
    assert warnings and "no wavelength samples" in warnings[0]


def test_export_plot_image_is_atomic_tags_simulated_and_preserves_existing_on_failure(qtbot, monkeypatch, tmp_path):
    import pyqtgraph.exporters as pg_exporters

    widget = _prepare_export_widget(qtbot)
    widget.set_plot_title("Wavelength Scan")
    dest = tmp_path / "capture.png"
    default_paths = []
    exported_titles = []
    staged_paths = []

    def fake_save_dialog(_parent, _caption, initial_path, _filter):
        default_paths.append(initial_path)
        return str(dest), "PNG Image (*.png)"

    class _FakeExporter:
        def __init__(self, plot_item):
            self.plot_item = plot_item

        def export(self, file_name):
            staged_paths.append(Path(file_name))
            exported_titles.append(self.plot_item.titleLabel.text)
            Path(file_name).write_bytes(b"\x89PNG\r\n\x1a\nfakepng")

    monkeypatch.setattr(plot_widgets.QFileDialog, "getSaveFileName", fake_save_dialog)
    monkeypatch.setattr(pg_exporters, "ImageExporter", _FakeExporter)

    widget.export_plot_image()

    assert Path(default_paths[0]).name == "[SIMULATED]_plot_capture.png"
    assert staged_paths[0].parent == tmp_path
    assert staged_paths[0].name.startswith(".iopanel-plot-")
    assert staged_paths[0] != dest
    assert exported_titles == ["[SIMULATED] Wavelength Scan"]
    # Title must be restored after export completes.
    assert widget.plot_widget.getPlotItem().titleLabel.text == "Wavelength Scan"
    assert dest.read_bytes() == b"\x89PNG\r\n\x1a\nfakepng"
    assert not list(tmp_path.glob(".iopanel-plot-*"))

    # On export failure, pre-existing PNG stays intact and staged temp file is cleaned up.
    warnings = []
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *args: warnings.append(args[-1]))

    class _FailingExporter:
        def __init__(self, _plot_item):
            pass

        def export(self, _file_name):
            raise OSError("disk full")

    monkeypatch.setattr(pg_exporters, "ImageExporter", _FailingExporter)
    widget.export_plot_image()

    assert warnings and "disk full" in warnings[0]
    assert dest.read_bytes() == b"\x89PNG\r\n\x1a\nfakepng"
    assert widget.plot_widget.getPlotItem().titleLabel.text == "Wavelength Scan"
    assert not list(tmp_path.glob(".iopanel-plot-*"))


def test_mat_only_scan_export_builds_payload_off_gui_thread_and_skips_csv_stacking(qtbot, monkeypatch, tmp_path):
    import threading

    import logic.scan_export as scan_export_module

    widget = _prepare_export_widget(qtbot)
    _stub_save_dialog(monkeypatch, tmp_path, formats=(False, True, False))
    _silence_export_messages(monkeypatch)
    gui_thread_id = threading.get_ident()
    builder_thread_ids = []
    original_builder = scan_export_module.build_scan_export_v2

    def tracked_builder(*args, **kwargs):
        builder_thread_ids.append(threading.get_ident())
        return original_builder(*args, **kwargs)

    def fail_column_stack(*_args, **_kwargs):
        pytest.fail("MAT-only export must not stack CSV columns")

    monkeypatch.setattr(scan_export_module.np, "column_stack", fail_column_stack)
    monkeypatch.setattr(plot_widgets, "build_scan_export_v2", tracked_builder)
    monkeypatch.setattr(plot_widgets, "_ORIGINAL_BUILD_SCAN_EXPORT_V2", tracked_builder)

    widget.save_scan_data()
    qtbot.waitUntil(lambda: not widget.scan_export_busy, timeout=5000)

    assert len(builder_thread_ids) == 1
    assert builder_thread_ids[0] != gui_thread_id
    assert {path.name for path in tmp_path.iterdir()} == {"scan.mat"}


def test_export_plot_image_guards_shutdown_and_widget_validity(qtbot, monkeypatch, tmp_path):
    """W2-04: export_plot_image must skip dialog/export/modals/title-restore on shutdown or deleted widget."""
    import pyqtgraph.exporters as pg_exporters

    widget = _prepare_export_widget(qtbot)
    widget.set_plot_title("Wavelength Scan")
    dest = tmp_path / "capture.png"
    dialog_calls = 0
    exporter_calls = 0
    warnings: list[str] = []

    class _TrackingExporter:
        def __init__(self, _plot_item):
            nonlocal exporter_calls
            exporter_calls += 1

        def export(self, _file_name):
            raise OSError("boom")

    monkeypatch.setattr(pg_exporters, "ImageExporter", _TrackingExporter)
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *args: warnings.append(args[-1]))

    # 1) Pre-dialog shutdown returns early without opening QFileDialog.
    def dialog_should_not_open(*_args):
        nonlocal dialog_calls
        dialog_calls += 1
        return str(dest), "PNG Image (*.png)"

    monkeypatch.setattr(plot_widgets.QFileDialog, "getSaveFileName", dialog_should_not_open)
    widget._closing_for_export = True
    widget.export_plot_image()
    assert dialog_calls == 0
    assert exporter_calls == 0

    # 2) Post-dialog shutdown aborts before creating ImageExporter or writing files.
    widget._closing_for_export = False

    def dialog_triggers_shutdown(*_args):
        nonlocal dialog_calls
        dialog_calls += 1
        widget._closing_for_export = True
        return str(dest), "PNG Image (*.png)"

    monkeypatch.setattr(plot_widgets.QFileDialog, "getSaveFileName", dialog_triggers_shutdown)
    widget.export_plot_image()
    assert dialog_calls == 1
    assert exporter_calls == 0
    assert not dest.exists()
    assert warnings == []

    # 3) Shutdown latched during export error suppresses QMessageBox.warning and guards deleted plot_widget.
    widget._closing_for_export = False

    class _ShutdownOnExport:
        def __init__(self, _plot_item):
            nonlocal exporter_calls
            exporter_calls += 1

        def export(self, _file_name):
            widget._closing_for_export = True
            raise OSError("late failure during shutdown")

    monkeypatch.setattr(pg_exporters, "ImageExporter", _ShutdownOnExport)
    monkeypatch.setattr(
        plot_widgets.QFileDialog,
        "getSaveFileName",
        lambda *_args: (str(dest), "PNG Image (*.png)"),
    )
    orig_is_valid = plot_widgets.shiboken6.isValid
    monkeypatch.setattr(
        plot_widgets.shiboken6,
        "isValid",
        lambda obj: False if obj is widget.plot_widget and widget._closing_for_export else orig_is_valid(obj),
    )
    widget.export_plot_image()
    assert exporter_calls == 1
    assert warnings == []
    assert not list(tmp_path.glob(".iopanel-plot-*"))


def test_histogram_widget_omits_disabled_and_nonfinite_detectors_without_zero_dbm_sentinel(qtbot):
    widget = HistogramWidget(None, ["Det 1", "Det 2", "Det 3", "Det 4"])
    qtbot.addWidget(widget)
    widget.resize(640, 360)
    widget.show()
    qtbot.waitExposed(widget)

    # Initial state has no fabricated 0.00 dBm bars or text labels.
    assert np.all(np.isnan(widget.current_values))
    assert np.all(np.isneginf(widget.max_values))
    assert len(widget.bars.opts["height"]) == 0
    assert all(not text.isVisible() for text in widget.current_texts)

    # Feed Det 1 active (-35 dBm) while Det 2..4 are NaN/None/missing.
    widget.schedule_update(
        {
            "pout": 1.0,
            "detectors": {"Det 1": -35.0, "Det 2": float("nan"), "Det 3": None},
        }
    )
    widget._process_pending_update()

    assert widget.current_values[0] == pytest.approx(-35.0)
    assert all(np.isnan(widget.current_values[idx]) for idx in (1, 2, 3))
    assert widget.max_values[0] == pytest.approx(-35.0)
    assert all(np.isneginf(widget.max_values[idx]) for idx in (1, 2, 3))
    _EQ(widget.bars.opts["x"], [0.0])
    _EQ(widget.bars.opts["height"], [-35.0])
    assert widget.current_texts[0].isVisible()
    assert widget.current_texts[0].toPlainText() == "-35.00"
    for idx in (1, 2, 3):
        assert not widget.current_texts[idx].isVisible()
        assert widget.current_texts[idx].toPlainText() == ""
        assert not widget.max_texts[idx].isVisible()
    y_min, y_max = widget.plot_widget.getViewBox().viewRange()[1]
    assert y_min < -35.0 < y_max
    assert y_max < -20.0  # Not dragged up toward 0.0 dBm by disabled channels
    widget.close()


def test_histogram_widget_deduplicates_y_axis_scale_updates_and_guards_singular_viewbox(qtbot, monkeypatch):
    import warnings

    from PySide6.QtGui import QTransform

    widget = HistogramWidget(None, ["Det 1", "Det 2"])
    qtbot.addWidget(widget)

    # Guard unshown and singular ViewBox even when _VALUE_LABEL_GAP_PX > 0 (IOP-064).
    monkeypatch.setattr(widget, "_VALUE_LABEL_GAP_PX", 4.0)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        widget._handle_view_box_resized()

    view_box = widget.plot_widget.getViewBox()
    monkeypatch.setattr(view_box, "childTransform", lambda: QTransform(0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert widget._value_label_gap_y() == 0.0
        widget._handle_view_box_resized()

    # Visible TextItem with singular parent transform must not trigger pyqtgraph _pinv_fallback warning.
    plot = PlotWidget(ScanSettings())
    qtbot.addWidget(plot)
    assert not plot.cursor_label.isVisible()
    parent_item = plot.cursor_label.parentItem()
    assert parent_item is not None
    monkeypatch.setattr(parent_item, "sceneTransform", lambda: QTransform(0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        plot.cursor_label.setVisible(True)
        plot.cursor_label.updateTransform(force=True)
    plot.close()

    # Deduplicated _update_y_axis_scale calls per update and per reset (IOP-050).
    scale_calls = 0
    original_scale = widget._update_y_axis_scale

    def counted_scale():
        nonlocal scale_calls
        scale_calls += 1
        return original_scale()

    monkeypatch.setattr(widget, "_update_y_axis_scale", counted_scale)
    widget._is_visible = True
    widget.schedule_update({"pout": 0.0, "detectors": {"Det 1": -25.0, "Det 2": float("nan")}})
    widget._process_pending_update()
    assert scale_calls == 1

    scale_calls = 0
    widget.reset_maxima()
    assert scale_calls == 1
    widget.close()


def test_plot_widget_axes_disable_auto_si_prefix_across_extreme_ranges(qtbot):
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)

    for axis in (
        widget.plot_widget.getAxis("left"),
        widget.plot_widget.getAxis("bottom"),
        widget.output_power_axis,
    ):
        assert axis.autoSIPrefix is False
        axis.setRange(0.0, 1e-3)
        axis.updateAutoSIPrefix()
        assert axis.autoSIPrefixScale == pytest.approx(1.0)
        assert axis.labelUnitPrefix == ""
        axis.setRange(0.0, 1e6)
        axis.updateAutoSIPrefix()
        assert axis.autoSIPrefixScale == pytest.approx(1.0)
        assert axis.labelUnitPrefix == ""

    measurement = replace(
        _meas(np.array([1550.0, 1551.0]), np.array([[1e-4, 2e-4]]), (Detector.DE_1,)),
        laser_output_power_dbm=np.array([1e-4, 2e-4]),
    )
    widget.set_measurement(measurement)
    widget.output_power_btn.click()
    for axis in (widget.plot_widget.getAxis("left"), widget.output_power_axis):
        axis.updateAutoSIPrefix()
        assert axis.autoSIPrefix is False
        assert axis.autoSIPrefixScale == pytest.approx(1.0)
        assert axis.labelUnitPrefix == ""
    widget.close()


def test_plot_widget_connect_finite_preserves_nan_gaps_and_reports_nonfinite_wavelengths(shared_plot, caplog):
    widget = shared_plot

    # 1. Optical dropout NaN/Inf in detector data breaks rendered path without bridging.
    wavelengths = np.array([1550.0, 1550.1, 1550.2, 1550.3, 1550.4])
    powers = np.array([[-20.0, -21.0, np.nan, -23.0, -24.0]])
    measurement = _meas(wavelengths, powers, (Detector.DE_1,))
    assert widget.set_measurement(measurement)

    item = widget.detector_plot_items[Detector.DE_1]
    assert item.opts["connect"] == "finite"
    path = item.curve.getPath()
    move_to_xs = [
        path.elementAt(index).x
        for index in range(path.elementCount())
        if path.elementAt(index).type == QPainterPath.ElementType.MoveToElement
    ]
    assert move_to_xs == pytest.approx([1550.0, 1550.3])
    assert "Non-finite data filtered for display" in widget.plot_widget.getPlotItem().titleLabel.text

    # Frozen reference also preserves gaps with connect="finite".
    widget.freeze_current_trace()
    ref_item = widget.reference_detector_plot_items[Detector.DE_1]
    assert ref_item.opts["connect"] == "finite"
    ref_path = ref_item.curve.getPath()
    ref_move_to_xs = [
        ref_path.elementAt(index).x
        for index in range(ref_path.elementCount())
        if ref_path.elementAt(index).type == QPainterPath.ElementType.MoveToElement
    ]
    assert ref_move_to_xs == pytest.approx([1550.0, 1550.3])

    # 2. Wavelength-only NaN triggers warning, title notice, and finite bounds in title (never "nan").
    bad_wl = np.array([np.nan, 1550.0, 1551.0, np.inf])
    good_powers = np.array([[-15.0, -16.0, -17.0, 999.0]])
    with caplog.at_level(logging.WARNING, logger="LabApp.plot_widgets"):
        assert widget.set_measurement(_meas(bad_wl, good_powers, (Detector.DE_1,)))
    title = widget.plot_widget.getPlotItem().titleLabel.text
    assert "1550.0 - 1551.0 nm" in title
    assert "nan" not in title.lower()
    assert "Non-finite data filtered for display" in title
    assert "Wavelength array contains 2 non-finite value(s)" in caplog.text
    # Y range must ignore the 999.0 point paired with inf wavelength.
    y_min, y_max = _view_range(widget)[1]
    assert y_max < 0.0 and y_min < -15.0


def test_plot_widget_clears_imported_scan_tooltip_on_live_measurement_update_and_clear(shared_plot, tmp_path):
    widget = shared_plot
    imported = _imported_overlay(tmp_path / "tooltip-source.csv")

    assert widget.set_imported_scan(imported)
    assert "tooltip-source.csv" in widget.plot_widget.toolTip()

    # Live ScanMeasurement clears stale imported tooltip.
    live = _meas(np.array([1550.0, 1551.0]), np.array([[-20.0, -21.0]]), (Detector.DE_1,))
    assert widget.set_measurement(live)
    assert widget.plot_widget.toolTip() == ""

    # Legacy update_plot() clears stale imported tooltip.
    assert widget.set_imported_scan(imported)
    assert "tooltip-source.csv" in widget.plot_widget.toolTip()
    assert widget.update_plot(np.array([1550.0, 1551.0]), np.array([-20.0, -21.0]))
    assert widget.plot_widget.toolTip() == ""

    # clear_plot() clears stale imported tooltip.
    assert widget.set_imported_scan(imported)
    assert "tooltip-source.csv" in widget.plot_widget.toolTip()
    assert widget.clear_plot(confirm=False)
    assert widget.plot_widget.toolTip() == ""


def test_overlay_manager_clear_button_clears_table_rows_and_overlays(shared_plot, tmp_path):
    widget = shared_plot
    widget.add_imported_overlay(_imported_overlay(tmp_path / "overlay-a.csv"))
    widget.add_imported_overlay(_imported_overlay(tmp_path / "overlay-b.csv"))
    assert len(widget.scan_overlays) == 2

    observed_rows_after_clear: list[int] = []

    def click_clear_and_close():
        dialog = widget.findChild(QDialog)
        assert dialog is not None
        table = dialog.findChild(QTableWidget)
        assert table is not None
        assert table.rowCount() == 2
        clear_button = next(btn for btn in dialog.findChildren(QPushButton) if btn.text() == "Clear Overlays")
        clear_button.click()
        observed_rows_after_clear.append(table.rowCount())
        dialog.accept()

    QTimer.singleShot(0, click_clear_and_close)
    widget.manage_overlays()

    assert observed_rows_after_clear == [0]
    assert widget.scan_overlays == []
    assert widget.focused_overlay_id is None


def test_nonfinite_wavelength_interpolates_monotonic_x_for_clip_to_view_and_breaks_across_nan(shared_plot):
    """W2-05: non-finite X must interpolate monotonically so clipToView keeps right half while breaking at NaN."""
    widget = shared_plot
    widget.resize(800, 400)
    widget.show()
    QCoreApplication.processEvents()

    # 1) 5-point trace with wl[2] = nan: plot_x is finite/monotonic, plot_y[2] is NaN, path breaks across index 2.
    wl5 = np.array([1550.0, 1551.0, np.nan, 1553.0, 1554.0])
    y5 = np.array([[-10.0, -11.0, -12.0, -13.0, -14.0]])
    assert widget.set_measurement(_meas(wl5, y5, (Detector.DE_1,)))
    item = widget.detector_plot_items[Detector.DE_1]
    assert item.opts["clipToView"] is True
    assert item.opts["connect"] == "finite"
    assert item.xData is not None and item.yData is not None
    np.testing.assert_allclose(item.xData, [1550.0, 1551.0, 1552.0, 1553.0, 1554.0])
    assert np.isnan(item.yData[2])
    path5 = item.curve.getPath()
    move_to_xs5 = [
        path5.elementAt(index).x
        for index in range(path5.elementCount())
        if path5.elementAt(index).type == QPainterPath.ElementType.MoveToElement
    ]
    assert move_to_xs5 == pytest.approx([1550.0, 1553.0])

    # 2) 1001-point trace with wl[500] = nan: zoomed view [1556, 1559] must preserve the entire right half
    # under clipToView=True and full view must break across index 500 (1555.0 nm).
    wl1001 = np.linspace(1550.0, 1560.0, 1001)
    wl1001[500] = np.nan
    y1001 = np.full((1, 1001), -12.0, dtype=float)
    assert widget.set_measurement(_meas(wl1001, y1001, (Detector.DE_1,)))
    item = widget.detector_plot_items[Detector.DE_1]
    assert item.opts["clipToView"] is True
    assert item.xData is not None and np.all(np.isfinite(item.xData))
    assert item.yData is not None and np.isnan(item.yData[500])

    view_box = widget.plot_widget.getViewBox()
    view_box.setXRange(1556.0, 1559.0, padding=0.0)
    QCoreApplication.processEvents()
    clipped_x, clipped_y = item.getData()
    assert clipped_x is not None and clipped_y is not None
    assert clipped_x.size > 0
    assert np.all(np.isfinite(clipped_x))
    assert float(clipped_x[0]) <= 1556.05
    assert float(clipped_x[-1]) >= 1558.95
    assert np.all(np.isfinite(clipped_y))

    # Full-range view breaks across the NaN at index 500 (1555.0 nm).
    view_box.setXRange(1550.0, 1560.0, padding=0.0)
    QCoreApplication.processEvents()
    path1001 = item.curve.getPath()
    move_to_xs1001 = [
        path1001.elementAt(index).x
        for index in range(path1001.elementCount())
        if path1001.elementAt(index).type == QPainterPath.ElementType.MoveToElement
    ]
    assert len(move_to_xs1001) >= 2
    assert move_to_xs1001[0] == pytest.approx(1550.0, abs=0.05)
    assert any(x > 1555.0 for x in move_to_xs1001[1:])


def test_histogram_widget_rejects_python_and_numpy_bool_values_as_nan(qtbot):
    """W2-13: boolean detector payloads must be treated as NaN, never coerced to 1.0/0.0 dBm."""
    widget = HistogramWidget(None, ["Det 1", "Det 2", "Det 3", "Det 4"])
    qtbot.addWidget(widget)
    widget.show()

    widget.schedule_update(
        {
            "detectors": {
                "Det 1": True,
                "Det 2": False,
                "Det 3": np.bool_(True),
                "Det 4": -15.5,
            }
        }
    )
    widget._process_pending_update()

    assert np.isnan(widget.current_values[0])
    assert np.isnan(widget.current_values[1])
    assert np.isnan(widget.current_values[2])
    assert widget.current_values[3] == pytest.approx(-15.5)
    assert np.isneginf(widget.max_values[0])
    assert np.isneginf(widget.max_values[1])
    assert np.isneginf(widget.max_values[2])
    assert widget.max_values[3] == pytest.approx(-15.5)
    assert not widget.current_texts[0].isVisible()
    assert not widget.current_texts[1].isVisible()
    assert not widget.current_texts[2].isVisible()
    assert widget.current_texts[3].isVisible()
    widget.close()


def test_output_power_and_reference_plot_items_enable_clip_and_peak_downsampling(qtbot):
    import warnings

    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)
    widget.resize(1100, 650)
    widget.show()
    QCoreApplication.processEvents()

    # reference_plot_item is optimized immediately upon showEvent().
    assert widget.reference_plot_item.opts["clipToView"] is True
    assert widget.reference_plot_item.opts["autoDownsample"] is True
    assert widget.reference_plot_item.opts["autoDownsampleFactor"] == 1.0
    assert widget.reference_plot_item.opts["downsampleMethod"] == "peak"
    assert widget.reference_plot_item.opts["connect"] == "finite"

    # Lazily allocated output_power_curve receives clipToView + peak downsampling immediately on toggle after show().
    wavelengths = np.linspace(1500.0, 1600.0, 20_000)
    powers = np.vstack([-20.0 + np.sin(wavelengths * 0.2), -25.0 + np.cos(wavelengths * 0.3)])
    pout = 2.0 + 0.1 * np.sin(wavelengths * 0.1)
    measurement = replace(
        _meas(wavelengths, powers, (Detector.DE_1, Detector.DE_2)),
        laser_output_power_dbm=pout,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        widget.set_measurement(measurement)
        widget.output_power_btn.setChecked(True)
        QCoreApplication.processEvents()

    curve = widget.output_power_curve
    assert curve is not None
    assert curve.opts["clipToView"] is True
    assert curve.opts["autoDownsample"] is True
    assert curve.opts["autoDownsampleFactor"] == 1.0
    assert curve.opts["downsampleMethod"] == "peak"
    assert curve.opts["connect"] == "finite"
    assert widget.output_power_axis.autoSIPrefix is False
    assert np.shares_memory(curve.xData, measurement.wavelengths_nm)
    assert np.shares_memory(curve.yData, measurement.laser_output_power_dbm)
    widget.close()

    # Toggling output_power_btn BEFORE show() still activates optimizations once showEvent() runs, with zero warnings.
    pre_show = PlotWidget(ScanSettings())
    qtbot.addWidget(pre_show)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        pre_show.set_measurement(measurement)
        pre_show.output_power_btn.setChecked(True)
        pre_show.resize(1100, 650)
        pre_show.show()
        QCoreApplication.processEvents()

    assert pre_show.output_power_curve is not None
    assert pre_show.output_power_curve.opts["clipToView"] is True
    assert pre_show.output_power_curve.opts["autoDownsample"] is True
    assert pre_show.output_power_curve.opts["downsampleMethod"] == "peak"
    assert pre_show.reference_plot_item.opts["clipToView"] is True
    assert pre_show.reference_plot_item.opts["autoDownsample"] is True
    pre_show.close()


def test_wavelength_lookup_caches_negated_descending_array_and_avoids_hover_allocations():
    import tracemalloc

    descending = np.linspace(1640.0, 1440.0, 50_000)
    descending.setflags(write=False)
    desc_lookup = plot_widgets._build_wavelength_lookup(descending)
    assert desc_lookup.direction == -1
    assert desc_lookup.negated_wavelengths is not None
    assert not desc_lookup.negated_wavelengths.flags.writeable
    assert desc_lookup.minimum == pytest.approx(1440.0)
    assert desc_lookup.maximum == pytest.approx(1640.0)
    assert np.shares_memory(desc_lookup.finite_wavelengths, descending)

    # Accuracy across endpoints, interior, and out-of-range targets.
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1640.0) == 0
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1440.0) == 49_999
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1540.0) == int(np.abs(descending - 1540.0).argmin())
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1700.0) == 0
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1400.0) == 49_999

    # Repeated hover lookups must not allocate a 50k-float (~400 KiB) negated array per call.
    tracemalloc.start()
    try:
        for step in range(50):
            plot_widgets._nearest_wavelength_index(desc_lookup, 1450.0 + step * 3.0)
        _current, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_bytes < 128 * 1024

    ascending = np.linspace(1440.0, 1640.0, 1_000)
    ascending.setflags(write=False)
    asc_lookup = plot_widgets._build_wavelength_lookup(ascending)
    assert asc_lookup.direction == 1
    assert asc_lookup.negated_wavelengths is None
    assert np.shares_memory(asc_lookup.finite_wavelengths, ascending)


def test_set_measurement_and_freeze_share_readonly_arrays_and_lookup(qtbot):
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)
    wavelengths = np.linspace(1500.0, 1600.0, 10_000)
    powers = np.vstack([-20.0 + i + np.sin(wavelengths * 0.1) for i in range(4)])
    measurement = _meas(
        wavelengths,
        powers,
        (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4),
    )

    assert widget.set_measurement(measurement)
    for detector in measurement.detectors:
        item = widget.detector_plot_items[detector]
        assert np.shares_memory(item.xData, measurement.wavelengths_nm)
        assert np.shares_memory(item.yData, measurement.detector_data)

    widget.freeze_current_trace()
    assert widget._reference_wavelength_lookup is widget._current_wavelength_lookup
    for detector in measurement.detectors:
        ref_item = widget.reference_detector_plot_items[detector]
        assert np.shares_memory(ref_item.xData, measurement.wavelengths_nm)
        assert np.shares_memory(ref_item.yData, measurement.detector_data)
    widget.close()

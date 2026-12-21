"""Plot widgets, 3D surface orientation/GL-stub lifecycle, overlays, crosshair, histogram, and colorbar contracts."""

from __future__ import annotations

import json
import logging
import threading
import tracemalloc
import warnings
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import numpy as np
import pyqtgraph as pg
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QPainterPath, QTransform
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import (
    QDialog,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QToolButton,
    QWidget,
)

from hardware.ct400_types import Detector
from logic.scan_import import load_scan
from tests.pure_helpers import make_imported_scan as _imported
from tests.pure_helpers import make_scan_measurement as _meas
from tests.pure_helpers import save_scan_fixture
from tests.qt_helpers import (
    cleanup_module_widget,
    fake_left_click,
    make_settings,
    native_window_roots,
    reset_plot_widget,
    stub_dialog_exec,
)
from ui import plot_widgets
from ui.alignment_colorbar import ColorBarWidget
from ui.control_panel import ScanSettings
from ui.plot_widgets import HistogramWidget, PlotWidget, PowerMonitorTraceWidget
from ui.typography import PLOT_TITLE_POINT_SIZE, install_application_fonts

_EQ = np.testing.assert_array_equal


class _FakeGLView(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.opts: dict[str, Any] = {}
        self.items: list[object] = []
        self.camera_calls: list[dict[str, object]] = []

    def setFormat(self, _fmt: object) -> None:
        pass

    def addItem(self, item: object) -> None:
        self.items.append(item)

    def removeItem(self, item: object) -> None:
        if item not in self.items:
            raise ValueError(f"Item {item!r} not in view")
        self.items.remove(item)

    def setCameraPosition(self, **kwargs: object) -> None:
        self.camera_calls.append(kwargs)


class _FakeGridItem:
    def __init__(self) -> None:
        self.size_calls: list[tuple[float, float]] = []
        self.spacing_calls: list[tuple[float, float]] = []
        self.reset_count = 0

    def resetTransform(self) -> None:
        self.reset_count += 1

    def setSize(self, x: float, y: float) -> None:
        self.size_calls.append((float(x), float(y)))

    def setSpacing(self, x: float, y: float) -> None:
        self.spacing_calls.append((float(x), float(y)))


class _FakeDataItem:
    def __init__(self) -> None:
        self.last_kwargs: dict[str, object] = {}

    def setData(self, **kwargs: object) -> None:
        self.last_kwargs = kwargs


class _FakeSurfaceItem:
    instances: ClassVar[list[_FakeSurfaceItem]] = []

    def __init__(self, **kwargs: object) -> None:
        self.init_kwargs = kwargs
        self.set_data_calls: list[dict[str, object]] = []
        self.gl_options: str | None = None
        _FakeSurfaceItem.instances.append(self)

    def setGLOptions(self, option: str) -> None:
        self.gl_options = option

    def setData(self, **kwargs: object) -> None:
        self.set_data_calls.append(kwargs)


def _reset_shared_plot(widget: PlotWidget) -> None:
    reset_plot_widget(widget)
    widget.hide()
    widget.resize(640, 480)


def _reset_shared_histogram(widget: HistogramWidget) -> None:
    widget.hide()
    widget.resize(640, 480)
    widget._pending_power_data = None
    widget._is_visible = False
    widget.reset_btn.click()
    for text in widget.current_texts:
        if text is not None:
            text.setText("")
            text.setVisible(False)
    widget.plot_widget.setYRange(*widget._DEFAULT_Y_RANGE, padding=0)


def _reset_shared_plot3d(widget: Any) -> None:
    _FakeSurfaceItem.instances.clear()
    widget.surface_plot = None
    widget.title_label.setText("Power Map")
    view = widget.view
    view.items = [
        widget.grid_item,
        widget.x_axis,
        widget.y_axis,
        widget.z_axis,
        widget.x_label,
        widget.y_label,
        widget.z_label,
    ]
    view.camera_calls.clear()
    widget.grid_item.size_calls.clear()
    widget.grid_item.spacing_calls.clear()
    widget.grid_item.reset_count = 0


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
    """Lazily import Plot3DWidget and stub OpenGL items so no GPU context is created here."""
    import ui.plot_3d_widget as plot3d_mod

    with ExitStack() as stack:
        stack.enter_context(patch.object(plot3d_mod.gl, "GLViewWidget", _FakeGLView))
        stack.enter_context(patch.object(plot3d_mod.gl, "GLGridItem", _FakeGridItem))
        stack.enter_context(patch.object(plot3d_mod.gl, "GLLinePlotItem", _FakeDataItem))
        stack.enter_context(patch.object(plot3d_mod.gl, "GLTextItem", _FakeDataItem))
        stack.enter_context(patch.object(plot3d_mod.gl, "GLSurfacePlotItem", _FakeSurfaceItem))
        with _module_widget(qapp, plot3d_mod.Plot3DWidget) as w:
            yield w


@pytest.fixture
def shared_plot3d(module_plot3d_widget):
    _reset_shared_plot3d(module_plot3d_widget)
    try:
        yield module_plot3d_widget
    finally:
        _reset_shared_plot3d(module_plot3d_widget)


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


@pytest.fixture(scope="module")
def module_histogram4_widget(qapp):
    with _module_widget(qapp, lambda: HistogramWidget(None, ["Det 1", "Det 2", "Det 3", "Det 4"])) as w:
        yield w


@pytest.fixture
def shared_histogram4(module_histogram4_widget: HistogramWidget):
    _reset_shared_histogram(module_histogram4_widget)
    try:
        yield module_histogram4_widget
    finally:
        _reset_shared_histogram(module_histogram4_widget)


@pytest.fixture(scope="module")
def module_trace_widget(qapp):
    with _module_widget(qapp, PowerMonitorTraceWidget) as w:
        yield w


def _view_range(widget: PlotWidget):
    return widget.plot_widget.plotItem.vb.viewRange()


def _plotted_data(item):
    return (np.array([]), np.array([])) if (item.xData is None or item.yData is None) else (item.xData, item.yData)


def _left_axis_label(widget: PlotWidget):
    return widget.plot_widget.getAxis("left").labelText


def _move_plot_cursor(widget: PlotWidget, x: float, y: float) -> None:
    widget.show()
    QCoreApplication.processEvents()
    view_box = widget.plot_widget.plotItem.vb
    (x_min, x_max), (y_min, y_max) = view_box.viewRange()
    widget._on_mouse_moved(view_box.mapViewToScene(QPointF(min(max(x, x_min), x_max), min(max(y, y_min), y_max))))


def _freeze_live_and_move(shared_plot: PlotWidget, reference, live, cursor_x: float) -> None:
    shared_plot.set_measurement(reference)
    shared_plot.freeze_current_trace()
    shared_plot.set_measurement(live)
    _move_plot_cursor(shared_plot, cursor_x, -10.0)


def _lines(p: PlotWidget) -> list[str]:
    return p.cursor_label.toPlainText().splitlines()


def _move_to_xs(path: QPainterPath) -> list[float]:
    return [
        path.elementAt(i).x
        for i in range(path.elementCount())
        if path.elementAt(i).type == QPainterPath.ElementType.MoveToElement
    ]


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
        plot_widgets,
        "ScanExportDialog",
        accepted=accepted,
        request_factory=lambda *args: ScanExportRequest(
            Path(directory), base_name, formats[0], formats[1], formats[2] and args[3], formats[2], comment
        ),
    )


def _silence_export_messages(monkeypatch) -> None:
    monkeypatch.setattr(plot_widgets.QMessageBox, "information", lambda *_args: None)
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *_args: None)


# =============================================================================
# 1. Colorbar, Titles, Layout Margins, Vertical Policy & Load Overlay
# =============================================================================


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


def test_plot_titles_margins_and_vertical_shrinking_policies(
    qapp, shared_plot, shared_histogram, shared_plot3d, module_trace_widget
):
    install_application_fonts(qapp)
    trace = module_trace_widget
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
    for w in (shared_histogram, trace):
        m = w.layout().contentsMargins()
        assert (m.left(), m.top(), m.right(), m.bottom()) == (0, 0, 0, 0) and w.layout().spacing() == 0
        assert not w.findChildren(QScrollArea)
        assert w.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Ignored
        assert w.plot_widget.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Ignored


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


# =============================================================================
# 2. Plot3DWidget Orientation, Grid, NaN/Inf, Flat Threshold & Reuse (Stubbed GL)
# =============================================================================


@pytest.mark.parametrize(
    ("x", "y", "z"),
    [
        ([10, 20], [1, 2, 3], [[11, 12, 13], [21, 22, 23]]),
        ([10, 20, 30], [1, 2], [[11, 12], [21, 22], [31, 32]]),
        ([0, 1], [10, 20], [[1, 2], [100, 200]]),
    ],
)
def test_plot3d_surface_preserves_mapping_xy_orientation(shared_plot3d, x, y, z):
    shared_plot3d.update_plot(np.asarray(x), np.asarray(y), np.asarray(z))
    surface = shared_plot3d.surface_plot
    assert isinstance(surface, _FakeSurfaceItem)
    surface_z, z_arr = np.asarray(surface.init_kwargs["z"]), np.asarray(z)
    assert surface_z.shape == (len(x), len(y))
    expected_z = (z_arr - z_arr.min()) * (max(max(x) - min(x), max(y) - min(y)) * 0.3 / (z_arr.max() - z_arr.min()))
    np.testing.assert_allclose(surface_z, expected_z)
    _EQ(surface.init_kwargs["x"], np.asarray(x) - (min(x) + max(x)) / 2)
    _EQ(surface.init_kwargs["y"], np.asarray(y) - (min(y) + max(y)) / 2)


def test_plot3d_surface_colors_follow_same_xy_orientation(shared_plot3d, monkeypatch):
    import ui.plot_3d_widget as plot3d_mod

    class FakeColorMap:
        @staticmethod
        def map(values, _mode):
            return np.stack((values, values + 10, values + 20, np.ones_like(values)), axis=-1)

    monkeypatch.setattr(plot3d_mod.pg.colormap, "get", lambda _name: FakeColorMap())
    z = np.array([[1, 2, 3], [21, 22, 23]])
    shared_plot3d.update_plot(np.array([10, 20]), np.array([1, 2, 3]), z)
    surface = shared_plot3d.surface_plot
    assert isinstance(surface, _FakeSurfaceItem)
    colors = np.asarray(surface.init_kwargs["colors"])
    assert colors.dtype == np.float32
    assert np.asarray(surface.init_kwargs["z"]).shape == colors.shape[:2] == z.shape
    expected_norm = (z - z.min()) / (z.max() - z.min())
    np.testing.assert_allclose(colors[..., 0], expected_norm, rtol=1e-6, atol=1e-6)
    np.testing.assert_allclose(colors[..., 1], colors[..., 0] + 10, rtol=1e-6, atol=1e-6)


def test_plot3d_clears_stale_surface_on_empty_mismatch_and_nonfinite_inputs(shared_plot3d):
    w, fake_view = shared_plot3d, shared_plot3d.view
    emitted: list[tuple[object, float, float]] = []
    w.colormap_updated.connect(lambda cmap, zmin, zmax: emitted.append((cmap, zmin, zmax)))
    x, y, z = np.array([-3.0, 0.0, 3.0]), np.array([-2.0, 0.0, 2.0]), np.arange(9, dtype=float).reshape(3, 3)

    w.update_plot(x, y, z)
    assert w.surface_plot is not None and w.surface_plot in fake_view.items

    w.update_plot(np.array([]), np.array([]), np.empty((0, 0)))
    assert w.surface_plot is None and not any(isinstance(i, _FakeSurfaceItem) for i in fake_view.items)
    assert w.title_label.text() == "Power Map (No Data)" and emitted[-1] == (None, 0.0, 0.0)

    w.update_plot(x, y, z)
    assert w.surface_plot is not None and w.surface_plot in fake_view.items

    with pytest.raises(ValueError, match=r"z shape \(2, 2\).*expected \(3, 3\)"):
        w.update_plot(x, y, np.ones((2, 2)))
    assert w.surface_plot is None and not any(isinstance(i, _FakeSurfaceItem) for i in fake_view.items)

    w.update_plot(x, y, z)
    with pytest.raises(ValueError, match="must be finite"):
        w.update_plot(np.array([0.0, np.nan, 2.0]), y, z)
    assert w.surface_plot is None

    w.update_plot(x, y, z)
    w.update_plot(x, y, np.full((3, 3), np.nan))
    assert w.surface_plot is None and w.title_label.text() == "Power Map (No Finite Data)"
    assert emitted[-1] == (None, 0.0, 0.0)


def test_plot3d_grid_spans_and_flat_1d_and_single_point_orientations(shared_plot3d):
    w, fake_grid = shared_plot3d, shared_plot3d.grid_item
    w.update_plot(np.array([-3.0, 0.0, 3.0]), np.array([-2.0, 0.0, 2.0]), np.arange(9, dtype=float).reshape(3, 3))
    assert fake_grid.size_calls[-1] == pytest.approx((6.0, 4.0))
    assert fake_grid.spacing_calls[-1] == pytest.approx((1.2, 0.8))

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        for x, y, z, exp_size in (
            ([5.0], [0.0, 5.0, 10.0], [[1.0, 2.0, 3.0]], (10.0, 10.0)),
            ([0.0, 4.0, 8.0], [2.0], [[1.0], [2.0], [3.0]], (8.0, 8.0)),
            ([1.0], [2.0], [[4.5]], (1.0, 1.0)),
            ([0.0, 1.0], [0.0, 1.0, 2.0], np.full((2, 3), 7.0), (1.0, 2.0)),
            ([0.0], [0.0, 1.0, 2.0], np.full((1, 3), 7.0), (2.0, 2.0)),
            ([0.0, 1.0, 2.0], [0.0], np.full((3, 1), 7.0), (2.0, 2.0)),
        ):
            z_arr = np.asarray(z, dtype=float)
            w.update_plot(np.asarray(x, dtype=float), np.asarray(y, dtype=float), z_arr)
            assert fake_grid.size_calls[-1] == pytest.approx(exp_size)
            assert all(sp > 0.0 for sp in fake_grid.spacing_calls[-1])
            last_z = (
                w.surface_plot.set_data_calls[-1]["z"]
                if w.surface_plot.set_data_calls
                else w.surface_plot.init_kwargs["z"]
            )
            assert np.asarray(last_z).shape == z_arr.shape
            if np.ptp(z_arr) == 0.0:
                _EQ(last_z, np.zeros_like(z_arr))


def test_plot3d_nan_inf_flat_threshold_extreme_range_and_surface_reuse(shared_plot3d):
    """W2-13 + reuse: neutral NaN cells, consistent 1e-9 threshold, [-1e308, 1e308] safety, setData reuse & cleanup."""
    w, fake_view = shared_plot3d, shared_plot3d.view
    emitted: list[tuple[object, float, float]] = []
    w.colormap_updated.connect(lambda cmap, zmin, zmax: emitted.append((cmap, zmin, zmax)))
    x, y = np.array([0.0, 1.0, 2.0]), np.array([0.0, 1.0, 2.0])

    # Partial NaN/Inf in z -> nanmin/nanmax over finite entries & neutral non-finite cells.
    z_holes = np.array([[1.0, np.nan, 3.0], [2.0, np.inf, 4.0], [-np.inf, 5.0, 6.0]])
    w.update_plot(x, y, z_holes)
    assert emitted[-1][0] is not None and emitted[-1][1:] == pytest.approx((1.0, 6.0))
    surface = w.surface_plot
    assert isinstance(surface, _FakeSurfaceItem) and len(_FakeSurfaceItem.instances) == 1
    colors = np.asarray(surface.init_kwargs["colors"])
    assert np.all(np.isfinite(surface.init_kwargs["z"])) and np.all(np.isfinite(colors))
    for r, c in ((0, 1), (1, 1), (2, 0)):
        np.testing.assert_allclose(colors[r, c], w._NONFINITE_CELL_COLOR)

    # Consistent 1e-9 flat-surface threshold reuses surface via setData without allocating a new item.
    for base, delta, expect_flat in ((0.0, 1e-9, True), (2.0, 5e-10, True), (2.0, 1e-6, False)):
        z_t = np.full((3, 3), base)
        z_t[1, 1] = base + delta
        w.update_plot(x, y, z_t)
        assert w.surface_plot is surface and len(_FakeSurfaceItem.instances) == 1
        assert (emitted[-1][0] is None) is expect_flat
        if expect_flat:
            np.testing.assert_allclose(np.asarray(surface.set_data_calls[-1]["colors"])[0, 0], w._FLAT_SURFACE_COLOR)

    # Flat surface with NaN cell + extreme [-1e308, 1e308] range without RuntimeWarning overflow.
    x2, y2 = np.array([0.0, 1.0]), np.array([0.0, 1.0])
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        w.update_plot(x2, y2, np.array([[5.0, np.nan], [5.0, 5.0]]))
        assert emitted[-1][0] is None and emitted[-1][1:] == pytest.approx((5.0, 5.0))
        flat_c = np.asarray(surface.set_data_calls[-1]["colors"])
        np.testing.assert_allclose(flat_c[0, 0], w._FLAT_SURFACE_COLOR)
        np.testing.assert_allclose(flat_c[0, 1], w._NONFINITE_CELL_COLOR)

        w.update_plot(x2, y2, np.array([[-1e308, np.nan], [0.0, 1e308]]))
        assert emitted[-1][0] is not None and emitted[-1][1:] == (-1e308, 1e308)
        last = surface.set_data_calls[-1]
        assert np.all(np.isfinite(last["z"])) and np.all(np.isfinite(last["colors"]))
        np.testing.assert_allclose(np.asarray(last["colors"])[0, 1], w._NONFINITE_CELL_COLOR)

    # Idempotent cleanup removes all GL items cleanly.
    w.cleanup()
    assert w.surface_plot is None and fake_view.items == []
    w.cleanup()
    assert fake_view.items == []


# =============================================================================
# 3. HistogramWidget Overlays, Annotations, NaN/Bool & ViewBox Safety
# =============================================================================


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
    assert reset_range != before_reset_range and len(w.bars.opts["height"]) == 0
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


def test_power_monitor_value_annotation_bounds_stay_inside_viewbox_when_resized(qtbot, shared_histogram4):
    w = shared_histogram4
    w.resize(640, 600)
    w.show()
    qtbot.waitExposed(w)
    w._update_values(np.array([9.5, -89.5, np.nan, np.nan]))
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


def test_histogram_omits_disabled_nonfinite_and_bool_detectors_without_zero_sentinel(shared_histogram4):
    """W2-13: initial, disabled, NaN/None, and Python/NumPy bool detector payloads must never coerce to 0/1 dBm."""
    w = shared_histogram4
    w.resize(640, 360)
    w.show()
    QCoreApplication.processEvents()

    assert np.all(np.isnan(w.current_values)) and np.all(np.isneginf(w.max_values))
    assert len(w.bars.opts["height"]) == 0 and all(not t.isVisible() for t in w.current_texts)

    w.schedule_update({"pout": 1.0, "detectors": {"Det 1": -35.0, "Det 2": float("nan"), "Det 3": None}})
    w._process_pending_update()
    assert w.current_values[0] == pytest.approx(-35.0) and w.max_values[0] == pytest.approx(-35.0)
    assert all(np.isnan(w.current_values[i]) and np.isneginf(w.max_values[i]) for i in (1, 2, 3))
    _EQ(w.bars.opts["x"], [0.0])
    _EQ(w.bars.opts["height"], [-35.0])
    assert w.current_texts[0].isVisible() and w.current_texts[0].toPlainText() == "-35.00"
    for i in (1, 2, 3):
        assert not w.current_texts[i].isVisible() and w.current_texts[i].toPlainText() == ""
        assert not w.max_texts[i].isVisible()
    y_min, y_max = w.plot_widget.getViewBox().viewRange()[1]
    assert y_min < -35.0 < y_max < -20.0

    w.reset_maxima()
    w.schedule_update({"detectors": {"Det 1": True, "Det 2": False, "Det 3": np.bool_(True), "Det 4": -15.5}})
    w._process_pending_update()
    for i in (0, 1, 2):
        assert np.isnan(w.current_values[i]) and np.isneginf(w.max_values[i]) and not w.current_texts[i].isVisible()
    assert w.current_values[3] == pytest.approx(-15.5) and w.max_values[3] == pytest.approx(-15.5)
    assert w.current_texts[3].isVisible()


def test_perf_a5_histogram_idle_zero_hz_single_shot_and_dirty_check(qtbot, shared_histogram4, monkeypatch):
    """PERF-A5 / D10: visible idle HistogramWidget has 0 timer wakeups over 300 ms and arms single-shot on demand."""
    hist = shared_histogram4
    hist.resize(640, 360)
    hist.show()
    qtbot.waitExposed(hist)
    QCoreApplication.processEvents()
    assert not hist.update_timer_active

    redraw_calls = 0
    assert hist.bars is not None
    orig_set_opts = hist.bars.setOpts

    def counted_set_opts(*args: Any, **kwargs: Any) -> Any:
        nonlocal redraw_calls
        redraw_calls += 1
        return orig_set_opts(*args, **kwargs)

    monkeypatch.setattr(hist.bars, "setOpts", counted_set_opts)

    idle_done: list[bool] = []
    QTimer.singleShot(300, lambda: idle_done.append(True))
    qtbot.waitUntil(lambda: bool(idle_done), timeout=1500)
    assert not hist.update_timer_active and redraw_calls == 0

    hist.schedule_update({"pout": 0.0, "detectors": {"Det 1": -20.0}})
    assert hist.update_timer_active
    qtbot.waitUntil(lambda: not hist.update_timer_active, timeout=1500)
    assert redraw_calls == 1 and hist.current_values[0] == pytest.approx(-20.0)

    # Identical payload skips redundant redraw via dirty-check; reset_maxima invalidates snapshot.
    hist.schedule_update({"pout": 0.0, "detectors": {"Det 1": -20.0}})
    assert hist.update_timer_active
    qtbot.waitUntil(lambda: not hist.update_timer_active, timeout=1500)
    assert redraw_calls == 1

    hist.reset_maxima()
    assert redraw_calls == 2 and not hist.update_timer_active


def test_pm5020_channel_trace_view_and_lazy_3d_host_public_contracts(qtbot):
    """Verify R-15 PM5020ChannelTraceWidget and R-16 LazyPlot3DHost public contracts with zero private pokes."""
    from hardware.pm5020_types import PowerChannel
    from ui.alignment_3d_host import LazyPlot3DHost
    from ui.plots.pm5020_trace_view import PM5020ChannelTraceWidget

    trace = PM5020ChannelTraceWidget(PowerChannel.CH1, default_unit="mW", color="#1976d2", max_points=4)
    qtbot.addWidget(trace)
    assert trace.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Ignored and trace.minimumHeight() == 0
    assert trace.rendered_unit == "mW" and trace.point_count == 0 and not trace.dirty

    extra_btn = QToolButton()
    trace.add_action_widget(extra_btn, index=1)
    assert extra_btn.parentWidget() is trace.plot_actions

    trace.append_point(0.0, 1e-3)
    trace.append_point(1.0, 0.0)
    trace.append_point(2.0, 1e-320)
    trace.append_point(3.0, 1e-2)
    assert trace.point_count == 4 and trace.dirty
    assert trace.redraw(3.0, 10.0, unit="dBm") is True
    assert trace.rendered_unit == "dBm" and not trace.dirty
    prev_x_range = trace.plot.viewRange()[0]
    _xs, ys = trace.curve.getData()
    assert ys is not None and np.isfinite(ys[0]) and np.isnan(ys[1]) and np.isnan(ys[2]) and np.isfinite(ys[3])
    assert trace.redraw(3.0, 10.0) is False
    # Window advance updates X-range even when points did not change (PyQtGraph default X padding preserved).
    assert trace.redraw(20.0, 10.0) is True
    next_x_range = trace.plot.viewRange()[0]
    assert next_x_range[0] > prev_x_range[0] and next_x_range[1] > prev_x_range[1]
    assert next_x_range[0] <= 10.0 and next_x_range[1] >= 20.0

    trace.replace_rows([(0.5, 2e-3), (1.5, 4e-3)])
    assert trace.rows_snapshot() == [(0.5, 2e-3), (1.5, 4e-3)]
    trace.clear()
    assert trace.point_count == 0 and trace.dirty

    cb = ColorBarWidget()
    qtbot.addWidget(cb)
    created: list[Any] = []
    cleanup_calls = 0

    class _Stub3D(QWidget):
        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.title_label = pg.QtWidgets.QLabel("", self)
            self.updates: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
            self.colormap_updated = trace.clear_button.clicked  # dummy connectable signal

        def update_plot(self, x: np.ndarray, y: np.ndarray, z: np.ndarray) -> None:
            self.updates.append((x, y, z))

        def cleanup(self) -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1

    host = LazyPlot3DHost(
        colorbar_widget=cb,
        viewer_factory=lambda parent: (created.append(_Stub3D(parent)), created[-1])[1],
    )
    qtbot.addWidget(host)
    assert host.placeholder.parent() is host and host.viewer is None and not host.is_initializing
    x_arr, y_arr, z_arr = np.array([0.0, 1.0]), np.array([0.0, 1.0]), np.ones((2, 2))
    assert host.set_mapping_result(x_arr, y_arr, z_arr, title="Custom Map") is True
    assert host.viewer is None and host.pending_mapping is not None and host.pending_mapping[0] is not x_arr
    viewer = host.ensure_viewer()
    assert viewer is created[0] and host.viewer is viewer and host.pending_mapping is None
    assert viewer.title_label.text() == "Custom Map"
    host.cleanup()
    assert cleanup_calls == 1 and host.viewer is viewer
    host.cleanup()
    assert cleanup_calls == 2 and host.viewer is viewer
    host.reset_for_reuse()
    assert host.viewer is None and host.pending_mapping is None and host.placeholder.parent() is host


def test_histogram_layout_none_guard_dedup_y_scale_and_singular_viewbox(shared_histogram4, shared_plot, monkeypatch):
    """IOP-050 + IOP-064: layout ownership, None-annotation guard, singular ViewBox/TextItem & deduped Y scaling."""
    w = shared_histogram4
    assert w.layout() is w._main_layout and w.layout().indexOf(w.plot_container) >= 0

    orig_max0, orig_cur0 = w.max_texts[0], w.current_texts[0]
    try:
        w.max_texts[0], w.current_texts[0] = None, None
        w._update_max_text(0, 0.0, 2.0)
        w._update_current_text(0, 0.0, 1.0)
    finally:
        w.max_texts[0], w.current_texts[0] = orig_max0, orig_cur0

    monkeypatch.setattr(w, "_VALUE_LABEL_GAP_PX", 4.0)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        w._handle_view_box_resized()

    view_box = w.plot_widget.getViewBox()
    with monkeypatch.context() as mp:
        mp.setattr(view_box, "childTransform", lambda: QTransform(0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            assert w._value_label_gap_y() == 0.0
            w._handle_view_box_resized()

    parent_item = shared_plot.cursor_label.parentItem()
    assert parent_item is not None and not shared_plot.cursor_label.isVisible()
    with monkeypatch.context() as mp:
        mp.setattr(parent_item, "sceneTransform", lambda: QTransform(0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            shared_plot.cursor_label.setVisible(True)
            shared_plot.cursor_label.updateTransform(force=True)
    shared_plot.cursor_label.setVisible(False)

    scale_calls, orig_scale = 0, w._update_y_axis_scale

    def counted_scale():
        nonlocal scale_calls
        scale_calls += 1
        return orig_scale()

    monkeypatch.setattr(w, "_update_y_axis_scale", counted_scale)
    w._is_visible = True
    w.schedule_update({"pout": 0.0, "detectors": {"Det 1": -25.0, "Det 2": float("nan")}})
    w._process_pending_update()
    assert scale_calls == 1
    scale_calls = 0
    w.reset_maxima()
    assert scale_calls == 1


# =============================================================================
# 4. PlotWidget Live Traces, Non-Finite Masking, Clip/Downsample & Timers
# =============================================================================


def test_update_plot_autoranges_finite_skips_empty_and_filters_nonfinite_without_dump(shared_plot, caplog):
    p = shared_plot
    initial_range = _view_range(p)
    p.update_plot(np.array([]), np.array([]))
    p.update_plot(np.array([1.0, 2.0]), np.array([np.nan, np.inf]))
    assert _view_range(p) == initial_range
    xd, yd = p.plot_data_item.getData()
    assert (xd is None or xd.size == 0) and (yd is None or yd.size == 0)

    wl, pw = np.array([1510.0, 1520.0, 1530.0]), np.array([-45.0, -12.0, -30.0])
    p.update_plot(wl, pw)
    _EQ(p.plot_data_item.getData()[0], wl)
    _EQ(p.plot_data_item.getData()[1], pw)
    xr, yr = _view_range(p)
    assert xr[0] <= wl.min() and xr[1] >= wl.max() and yr[0] <= pw.min() and yr[1] >= pw.max()

    bad_wl = np.array([1510.0, 1520.0, 1530.0, float("inf")])
    bad_pw = np.array([-30.0, float("nan"), float("inf"), -10.0])
    with caplog.at_level(logging.INFO, logger="LabApp.plot_widgets"):
        assert p.update_plot(bad_wl, bad_pw)
    px, py = p.plot_data_item.getData()
    assert p.plot_data_item.opts["connect"] == "finite" and p.plot_data_item.opts["skipFiniteCheck"] is False
    fin = np.isfinite(px) & np.isfinite(py)
    _EQ(px[fin], [1510.0])
    _EQ(py[fin], [-30.0])
    assert np.isnan(py[3])
    assert "Non-finite data filtered for display" in p.plot_widget.getPlotItem().titleLabel.text
    assert "Wavelength array contains 1 non-finite value(s)" in caplog.text
    assert "contains 1 NaN" in caplog.text and "contains 1 Inf" in caplog.text
    assert "Received 4 points" not in caplog.text and "y_data last 100" not in caplog.text


def test_status_clear_and_crosshair_timers_are_owned_coalesced_and_stopped_on_cleanup(qtbot, monkeypatch):
    w = PlotWidget(ScanSettings())
    qtbot.addWidget(w)
    lbl, tmr = w.matlab_status_label, w._status_clear_timer
    label_destroyed, timeout_count = QSignalSpy(lbl.destroyed), QSignalSpy(tmr.timeout)
    start_calls, orig_start = [], tmr.start
    monkeypatch.setattr(tmr, "start", lambda *a: (start_calls.append(a), orig_start(*a))[1])
    w.pending_saves, w.saved_files_list, w.error_list = 0, [], []
    lbl.setText("scan.csv saved.")
    w._check_all_saves_done()
    assert tmr.parent() is w and tmr.isSingleShot() and tmr.interval() == 3000 and tmr.isActive()
    lbl.setText("mat.csv saved.")
    w._check_all_saves_done()
    assert len(start_calls) == 2 and tmr.isActive()

    positions: list[QPointF] = []
    monkeypatch.setattr(w, "_on_mouse_moved", positions.append)
    for x in range(10):
        w._queue_mouse_moved(QPointF(float(x), 1.0))
    assert w._crosshair_refresh_timer.isActive() and w._latest_mouse_position == QPointF(9.0, 1.0)
    qtbot.waitUntil(lambda: len(positions) == 1, timeout=250)
    assert positions == [QPointF(9.0, 1.0)]

    w._queue_mouse_moved(QPointF(10.0, 1.0))
    w.cleanup()
    assert not w._crosshair_refresh_timer.isActive() and w._latest_mouse_position is None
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


# =============================================================================
# 5. Imported Scans & Overlays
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
    monkeypatch.setattr(plot_widgets.QMessageBox, "question", lambda *_a: plot_widgets.QMessageBox.StandardButton.No)
    for i in range(plot_widgets.MAX_OVERLAY_SCANS):
        assert p.add_imported_overlay(_imported(tmp_path / f"{i}.csv", [1.0, 2.0, 3.0]))
    assert not p.add_imported_overlay(_imported(tmp_path / "too-many.csv"))
    assert len(p.scan_overlays) == plot_widgets.MAX_OVERLAY_SCANS
    for i, item_ov in enumerate(p.scan_overlays):
        pen = item_ov.items[Detector.DE_1].opts["pen"]
        assert pen.widthF() == pytest.approx(1.0) and pen.isCosmetic() and pen.color().alpha() == 255
        if i < len(plot_widgets._OVERLAY_LINE_STYLES):
            assert pen.style() == plot_widgets._OVERLAY_LINE_STYLES[i]
        else:
            pat = plot_widgets._OVERLAY_CUSTOM_DASH_PATTERNS[i - len(plot_widgets._OVERLAY_LINE_STYLES)]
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

    calls, orig_set = [], plot_widgets.pg.PlotDataItem.setData
    monkeypatch.setattr(
        plot_widgets.pg.PlotDataItem,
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
# 6. Wavelength Lookup, Detector Traces, Crosshair & Non-Finite Rendering
# =============================================================================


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


def test_wavelength_lookup_caches_negated_descending_array_and_avoids_hover_allocations():
    descending = np.linspace(1640.0, 1440.0, 5_000)
    descending.setflags(write=False)
    desc_lookup = plot_widgets._build_wavelength_lookup(descending)
    assert desc_lookup.direction == -1 and desc_lookup.negated_wavelengths is not None
    assert not desc_lookup.negated_wavelengths.flags.writeable
    assert desc_lookup.minimum == pytest.approx(1440.0) and desc_lookup.maximum == pytest.approx(1640.0)
    assert np.shares_memory(desc_lookup.finite_wavelengths, descending)
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1640.0) == 0
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1440.0) == 4_999
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1540.0) == int(np.abs(descending - 1540.0).argmin())
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1700.0) == 0
    assert plot_widgets._nearest_wavelength_index(desc_lookup, 1400.0) == 4_999

    tracemalloc.start()
    try:
        for step in range(25):
            plot_widgets._nearest_wavelength_index(desc_lookup, 1450.0 + step * 5.0)
        _current, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_bytes < 32 * 1024

    ascending = np.linspace(1440.0, 1640.0, 500)
    ascending.setflags(write=False)
    asc_lookup = plot_widgets._build_wavelength_lookup(ascending)
    assert asc_lookup.direction == 1 and asc_lookup.negated_wavelengths is None
    assert np.shares_memory(asc_lookup.finite_wavelengths, ascending)


def test_scan_lookup_cache_lifecycle_tracks_live_reference_and_clear(shared_plot):
    p = shared_plot
    first, second = _meas([1.0, 2.0, 3.0], [[1, 2, 3]], (Detector.DE_1,)), _meas([4.0, 5.0], [[4, 5]], (Detector.DE_1,))
    p.set_measurement(first)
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


def test_detector_curves_clip_downsample_and_share_readonly_arrays_and_lookup(shared_plot):
    p, n = shared_plot, 2_000
    p.resize(1100, 650)
    p.show()
    QCoreApplication.processEvents()
    wl = np.linspace(1510.0, 1620.0, n)
    pw = np.vstack([np.sin(wl / (i + 1)) for i in range(4)])
    m = _meas(wl, pw, (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4))
    assert p.set_measurement(m)
    p.freeze_current_trace()
    assert p._reference_wavelength_lookup is p._current_wavelength_lookup
    for item in (*p.detector_plot_items.values(), *p.reference_detector_plot_items.values()):
        assert item.opts["clipToView"] is True and item.opts["autoDownsample"] is True
        assert item.opts["autoDownsampleFactor"] == 1.0 and item.opts["downsampleMethod"] == "peak"
        assert len(item.xData) == n and len(item.yData) == n
        assert np.shares_memory(item.xData, m.wavelengths_nm) and np.shares_memory(item.yData, m.detector_data)
    assert m.wavelengths_nm.size == n and m.detector_data.shape == (4, n)


def test_scan_y_axis_label_and_measurement_detector_unit_modes(shared_plot):
    p = shared_plot
    m = _meas([1550.0, 1551.0], [[-18.0, -19.0]], (Detector.DE_1,))
    assert _left_axis_label(p) == "Power (dB)"
    p.set_measurement(m)
    assert _left_axis_label(p) == "Transfer function (dB)"
    assert p.update_plot(np.array([1550.0, 1551.0]), np.array([-18.0, -19.0])) and _left_axis_label(p) == "Power (dB)"
    p.set_measurement(m)
    assert not p.update_plot(np.array([1550.0, 1551.0]), np.array([-18.0]))
    assert p.current_measurement is None and _left_axis_label(p) == "Power (dB)"

    m_dbm = _meas([1550.0, 1550.5], [[-12.34, -15.0]], (Detector.DE_1,), detector_unit="dBm")
    p.set_measurement(m_dbm)
    _move_plot_cursor(p, 1550.0, -10.0)
    assert _left_axis_label(p) == "Transfer function (dBm)"
    assert p.cursor_label.toPlainText() == "λ: 1550.000 nm\nDet 1: -12.34 dBm"
    p.freeze_current_trace()
    p.set_measurement(_meas([1550.0], [[-18.0]], (Detector.DE_1,)))
    _move_plot_cursor(p, 1550.0, -10.0)
    assert _left_axis_label(p) == "Transfer function (dB)"
    assert "Det 1: -18.00 dB" in p.cursor_label.toPlainText() and "Det 1: -12.34 dBm" in p.cursor_label.toPlainText()
    p.clear_plot()
    assert _left_axis_label(p) == "Power (dB)"


def test_multidetector_and_frozen_crosshair_ordering_and_single_preview_modes(shared_plot):
    p = shared_plot
    p.set_measurement(
        _meas(
            [1550.0, 1550.237, 1550.5], [[-31.07, -32.0, -33.0], [-18.42, -19.0, -20.0]], (Detector.DE_3, Detector.DE_1)
        )
    )
    _move_plot_cursor(p, 1550.24, -25.0)
    assert p.v_line.isVisible() and p.v_line.value() == pytest.approx(1550.237) and not p.h_line.isVisible()
    assert _lines(p) == ["λ: 1550.237 nm", "Det 3: -32.00 dB", "Det 1: -19.00 dB"]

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
    assert _lines(p) == [
        "λ: 1550.237 nm",
        "Live:",
        "Det 3: -41.00 dB",
        "Det 1: -51.00 dB",
        "Reference @ 1550.235 nm:",
        "Det 2: -11.00 dB",
        "Det 4: -21.00 dB",
        "Det 1: -31.00 dB",
    ]

    p.clear_plot()
    p.set_measurement(_meas([1550.0, 1550.5], [[-18.42, -20.0]], (Detector.DE_1,)))
    _move_plot_cursor(p, 1550.1, -10.0)
    assert (
        p.v_line.value() == pytest.approx(1550.0) and p.h_line.isVisible() and p.h_line.value() == pytest.approx(-18.42)
    )
    assert p.cursor_label.toPlainText() == "λ: 1550.000 nm\nDet 1: -18.42 dB"

    wl, pw = np.array([1550.0, 1550.5]), np.array([-18.42, -20.0])
    p.update_plot(wl, pw)
    _move_plot_cursor(p, 1550.1, -10.0)
    assert p.cursor_label.toPlainText() == "λ: 1550.000 nm\nP: -18.42 dB"
    p.freeze_current_trace()
    assert p.reference_measurement is None
    _EQ(p.reference_plot_item.getData()[0], wl)
    _EQ(p.reference_plot_item.getData()[1], pw)
    _move_plot_cursor(p, 1550.1, -10.0)
    assert p.cursor_label.toPlainText() == "λ: 1550.000 nm\nP: -18.42 dB"

    p.clear_plot()
    assert not p.v_line.isVisible() and not p.h_line.isVisible() and not p.cursor_label.isVisible()
    for empty_or_bad in ([], [float("nan")]):
        p.set_measurement(_meas(empty_or_bad, np.empty((1, 0)) if not empty_or_bad else [[-18.0]], (Detector.DE_1,)))
        _move_plot_cursor(p, 1550.0, -10.0)
        assert not p.v_line.isVisible() and not p.h_line.isVisible() and not p.cursor_label.isVisible()


def test_frozen_crosshair_range_boundaries_and_nonfinite_edge_cases(shared_plot):
    p = shared_plot
    ref_with_bad = _meas(
        [-float("inf"), 1550.0, 1550.2, 1550.4, float("nan"), float("inf")],
        [[-100.0, -10.0, -11.0, -12.0, -200.0, -300.0]],
        (Detector.DE_3,),
    )
    for live_wl in (1549.5, 1551.0):
        _freeze_live_and_move(p, ref_with_bad, _meas([live_wl], [[-18.42]], (Detector.DE_1,)), live_wl)
        assert _lines(p) == [f"λ: {live_wl:.3f} nm", "Live:", "Det 1: -18.42 dB", "Reference: out of range"]

    ref_clean = _meas([1550.0, 1550.2, 1550.4], [[-10.0, -11.0, -12.0]], (Detector.DE_3,))
    for boundary, exp_det in ((1550.0, "Det 3: -10.00 dB"), (1550.4, "Det 3: -12.00 dB")):
        _freeze_live_and_move(p, ref_clean, _meas([boundary], [[-18.42]], (Detector.DE_1,)), boundary)
        assert p.h_line.isVisible() and p.h_line.value() == pytest.approx(-18.42)
        assert _lines(p)[-2:] == [f"Reference @ {boundary:.3f} nm:", exp_det]

    for bad_value in (float("nan"), float("inf"), -float("inf")):
        ref_bad = _meas([1550.0], [[bad_value]], (Detector.DE_3,))
        _freeze_live_and_move(
            p, ref_bad, _meas([1550.0], [[-18.42], [bad_value]], (Detector.DE_1, Detector.DE_3)), 1550.0
        )
        assert not p.h_line.isVisible()
        assert _lines(p) == [
            "λ: 1550.000 nm",
            "Live:",
            "Det 1: -18.42 dB",
            "Det 3: n/a",
            "Reference @ 1550.000 nm:",
            "Det 3: n/a",
        ]

    _freeze_live_and_move(
        p,
        _meas([float("nan"), float("inf")], [[-30.0, -31.0]], (Detector.DE_3,)),
        _meas([1550.0], [[-18.42]], (Detector.DE_1,)),
        1550.0,
    )
    assert "Det 1: -18.42 dB" in p.cursor_label.toPlainText() and _lines(p)[-1] == "Reference: n/a"


def test_set_measurement_orders_detectors_reuses_frozen_items_and_clears_cleanly(shared_plot):
    p, wl = shared_plot, np.array([1510.0, 1515.0, 1520.0])
    pw = np.array([[-3.0, -4.0, -5.0], [-30.0, -40.0, -50.0]])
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
    second = _meas(wl, [[-30.0, -40.0, -50.0], [-3.0, -4.0, -5.0]], (Detector.DE_1, Detector.DE_3))
    p.freeze_current_trace()
    assert p.reference_measurement is m
    assert (
        p.reference_detector_plot_items[Detector.DE_1].opts["pen"].widthF()
        < p.detector_plot_items[Detector.DE_1].opts["pen"].widthF()
    )
    p.set_measurement(second)
    assert p.reference_measurement is m
    assert {det: item.opts["pen"].color().name() for det, item in p.detector_plot_items.items()} == styles
    assert [lbl.text for _s, lbl in p.detector_legend.items] == ["Det 1", "Det 3"]

    p.freeze_current_trace()
    assert p.reference_measurement is second
    _EQ(_plotted_data(p.reference_detector_plot_items[Detector.DE_1])[1], [-30.0, -40.0, -50.0])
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


def test_set_measurement_filters_nonfinite_breaks_live_and_frozen_gaps_and_removes_stale(shared_plot, caplog):
    p = shared_plot
    initial_range = _view_range(p)
    nonfinite = _meas([1.0, 2.0], [[np.nan, np.inf], [-np.inf, np.nan]], (Detector.DE_1, Detector.DE_2))
    assert p.set_measurement(nonfinite) and _view_range(p) == initial_range
    assert all(not item.isVisible() for item in p.detector_plot_items.values())

    wl = np.array([1.0, 2.0, 3.0, np.inf])
    pw = np.array([[10.0, 11.0, 12.0, 13.0], [20.0, np.nan, 22.0, 23.0], [np.nan, np.inf, np.nan, 0.0]])
    m = _meas(wl, pw, (Detector.DE_1, Detector.DE_2, Detector.DE_3))
    assert p.set_measurement(m)
    de1, de2 = p.detector_plot_items[Detector.DE_1], p.detector_plot_items[Detector.DE_2]
    assert de1.opts["connect"] == "finite" and de2.opts["connect"] == "finite"
    de1_x, de1_y = _plotted_data(de1)
    _EQ(de1_x[np.isfinite(de1_x) & np.isfinite(de1_y)], [1, 2, 3])
    _EQ(de1_y[np.isfinite(de1_x) & np.isfinite(de1_y)], [10, 11, 12])
    assert np.isnan(de1_y[3])
    assert _move_to_xs(de2.curve.getPath()) == pytest.approx([1.0, 3.0])
    assert not p.detector_plot_items[Detector.DE_3].isVisible()
    _EQ(m.detector_data, pw)

    # Frozen reference preserves NaN gaps too.
    p.freeze_current_trace()
    ref_de2 = p.reference_detector_plot_items[Detector.DE_2]
    assert ref_de2.opts["connect"] == "finite" and _move_to_xs(ref_de2.curve.getPath()) == pytest.approx([1.0, 3.0])

    # Stale detector removed on subsequent scan + multi-detector live autorange ignores frozen ref.
    ref_x = np.array([100.0, 200.0])
    p.set_measurement(_meas(ref_x, [[-100.0, 0.0], [-80.0, -10.0]], (Detector.DE_1, Detector.DE_3)))
    assert not p.detector_plot_items[Detector.DE_2].isVisible()
    _EQ(_plotted_data(p.detector_plot_items[Detector.DE_2])[0], [])
    assert [lbl.text for _s, lbl in p.detector_legend.items] == ["Det 1", "Det 3"]
    p.freeze_current_trace()
    live_x, live = np.array([1510.0, 1520.0]), np.array([[-30.0, -20.0], [5.0, 15.0]])
    p.set_measurement(_meas(live_x, live, (Detector.DE_1, Detector.DE_3)))
    xr, yr = _view_range(p)
    assert xr[0] > ref_x.max() and xr[0] <= live_x.min() and xr[1] >= live_x.max()
    assert yr[0] <= live.min() and yr[1] >= live.max()

    # Wavelength-only NaN logs warning, keeps finite title bounds (never "nan"), and excludes masked Y outlier.
    with caplog.at_level(logging.WARNING, logger="LabApp.plot_widgets"):
        assert p.set_measurement(
            _meas([np.nan, 1550.0, 1551.0, np.inf], [[-15.0, -16.0, -17.0, 999.0]], (Detector.DE_1,))
        )
    title = p.plot_widget.getPlotItem().titleLabel.text
    assert (
        "1550.0 - 1551.0 nm" in title and "nan" not in title.lower() and "Non-finite data filtered for display" in title
    )
    assert "Wavelength array contains 2 non-finite value(s)" in caplog.text
    y_min, y_max = _view_range(p)[1]
    assert y_max < 0.0 and y_min < -15.0


def test_nonfinite_wavelength_interpolates_monotonic_x_for_clip_to_view_and_breaks_across_nan(shared_plot):
    """W2-05: non-finite X must interpolate monotonically so clipToView keeps right half while breaking at NaN."""
    w = shared_plot
    w.resize(800, 400)
    w.show()
    QCoreApplication.processEvents()

    wl5 = np.array([1550.0, 1551.0, np.nan, 1553.0, 1554.0])
    assert w.set_measurement(_meas(wl5, [[-10.0, -11.0, -12.0, -13.0, -14.0]], (Detector.DE_1,)))
    item = w.detector_plot_items[Detector.DE_1]
    assert item.opts["clipToView"] is True and item.opts["connect"] == "finite"
    np.testing.assert_allclose(item.xData, [1550.0, 1551.0, 1552.0, 1553.0, 1554.0])
    assert np.isnan(item.yData[2]) and _move_to_xs(item.curve.getPath()) == pytest.approx([1550.0, 1553.0])

    wl1001 = np.linspace(1550.0, 1560.0, 1001)
    wl1001[500] = np.nan
    assert w.set_measurement(_meas(wl1001, np.full((1, 1001), -12.0), (Detector.DE_1,)))
    item = w.detector_plot_items[Detector.DE_1]
    assert item.opts["clipToView"] is True and np.all(np.isfinite(item.xData)) and np.isnan(item.yData[500])

    vb = w.plot_widget.getViewBox()
    vb.setXRange(1556.0, 1559.0, padding=0.0)
    QCoreApplication.processEvents()
    clipped_x, clipped_y = item.getData()
    assert clipped_x is not None and clipped_y is not None and clipped_x.size > 0
    assert np.all(np.isfinite(clipped_x)) and np.all(np.isfinite(clipped_y))
    assert float(clipped_x[0]) <= 1556.05 and float(clipped_x[-1]) >= 1558.95

    vb.setXRange(1550.0, 1560.0, padding=0.0)
    QCoreApplication.processEvents()
    move_xs = _move_to_xs(item.curve.getPath())
    assert len(move_xs) >= 2 and move_xs[0] == pytest.approx(1550.0, abs=0.05) and any(x > 1555.0 for x in move_xs[1:])


# =============================================================================
# 7. Axes SI-Prefix Guard, Output Power Performance & Export/MATLAB Payloads
# =============================================================================


def test_plot_widget_axes_disable_auto_si_prefix_across_extreme_ranges(shared_plot):
    w = shared_plot
    for axis in (w.plot_widget.getAxis("left"), w.plot_widget.getAxis("bottom"), w.output_power_axis):
        assert axis.autoSIPrefix is False
        for upper in (1e-3, 1e6):
            axis.setRange(0.0, upper)
            axis.updateAutoSIPrefix()
            assert axis.autoSIPrefixScale == pytest.approx(1.0) and axis.labelUnitPrefix == ""

    m = replace(
        _meas([1550.0, 1551.0], [[1e-4, 2e-4]], (Detector.DE_1,)), laser_output_power_dbm=np.array([1e-4, 2e-4])
    )
    w.set_measurement(m)
    w.output_power_btn.click()
    for axis in (w.plot_widget.getAxis("left"), w.output_power_axis):
        axis.updateAutoSIPrefix()
        assert (
            axis.autoSIPrefix is False and axis.autoSIPrefixScale == pytest.approx(1.0) and axis.labelUnitPrefix == ""
        )


def test_output_power_and_reference_plot_items_enable_clip_and_peak_downsampling(qtbot, shared_plot):
    wavelengths = np.linspace(1500.0, 1600.0, 500)
    powers = np.vstack([-20.0 + np.sin(wavelengths * 0.2), -25.0 + np.cos(wavelengths * 0.3)])
    pout = 2.0 + 0.1 * np.sin(wavelengths * 0.1)
    measurement = replace(_meas(wavelengths, powers, (Detector.DE_1, Detector.DE_2)), laser_output_power_dbm=pout)

    w = shared_plot
    w.resize(1100, 650)
    w.show()
    QCoreApplication.processEvents()
    for opt, exp in (
        ("clipToView", True),
        ("autoDownsample", True),
        ("autoDownsampleFactor", 1.0),
        ("downsampleMethod", "peak"),
        ("connect", "finite"),
    ):
        assert w.reference_plot_item.opts[opt] == exp

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        w.set_measurement(measurement)
        w.output_power_btn.setChecked(True)
        QCoreApplication.processEvents()
    curve = w.output_power_curve
    assert curve is not None and w.output_power_axis.autoSIPrefix is False
    for opt, exp in (
        ("clipToView", True),
        ("autoDownsample", True),
        ("autoDownsampleFactor", 1.0),
        ("downsampleMethod", "peak"),
        ("connect", "finite"),
    ):
        assert curve.opts[opt] == exp
    assert np.shares_memory(curve.xData, measurement.wavelengths_nm)
    assert np.shares_memory(curve.yData, measurement.laser_output_power_dbm)

    # Pre-show toggle activates optimizations once showEvent() runs with zero warnings.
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


def test_zero_sample_measurement_disables_save_and_guards_save_scan_data(shared_plot, monkeypatch):
    shared_plot.set_measurement(_meas([], np.empty((1, 0)), (Detector.DE_1,)))
    assert not shared_plot.save_btn.isEnabled()
    warnings_list: list[str] = []
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *args: warnings_list.append(args[-1]))
    shared_plot.save_scan_data()
    assert warnings_list and "no wavelength samples" in warnings_list[0]


def test_export_plot_image_atomic_simulated_tag_and_shutdown_guards(shared_plot, monkeypatch, tmp_path):
    """Atomic PNG export, simulated tagging, failure rollback, and W2-04 shutdown/deleted-widget guards."""
    import pyqtgraph.exporters as pg_exporters

    w = shared_plot
    w.set_measurement(_meas([1510.0, 1520.0], [[-20.0, -21.0]], (Detector.DE_1,)))
    w.set_plot_title("Wavelength Scan")
    dest = tmp_path / "capture.png"
    default_paths, exported_titles, staged_paths, warnings_list = [], [], [], []
    dialog_calls = exporter_calls = 0

    class _FakeExporter:
        def __init__(self, plot_item):
            self.plot_item = plot_item

        def export(self, file_name):
            staged_paths.append(Path(file_name))
            exported_titles.append(self.plot_item.titleLabel.text)
            Path(file_name).write_bytes(b"\x89PNG\r\n\x1a\nfakepng")

    monkeypatch.setattr(
        plot_widgets.QFileDialog,
        "getSaveFileName",
        lambda _p, _c, init, _f: (default_paths.append(init), (str(dest), "PNG Image (*.png)"))[1],
    )
    monkeypatch.setattr(pg_exporters, "ImageExporter", _FakeExporter)
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *args: warnings_list.append(args[-1]))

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
    assert warnings_list and "disk full" in warnings_list[0]
    assert dest.read_bytes() == b"\x89PNG\r\n\x1a\nfakepng" and not list(tmp_path.glob(".iopanel-plot-*"))
    assert w.plot_widget.getPlotItem().titleLabel.text == "Wavelength Scan"

    # W2-04: 1) Pre-dialog shutdown skips QFileDialog and ImageExporter.
    warnings_list.clear()
    exporter_calls = 0

    def tracked_dialog(*_a):
        nonlocal dialog_calls
        dialog_calls += 1
        return str(dest), "PNG Image (*.png)"

    monkeypatch.setattr(plot_widgets.QFileDialog, "getSaveFileName", tracked_dialog)
    w._closing_for_export = True
    w.export_plot_image()
    assert dialog_calls == 0 and exporter_calls == 0

    # W2-04: 2) Post-dialog shutdown aborts before ImageExporter.
    w._closing_for_export = False

    def dialog_triggers_shutdown(*_a):
        nonlocal dialog_calls
        dialog_calls += 1
        w._closing_for_export = True
        return str(tmp_path / "post_dialog.png"), "PNG Image (*.png)"

    monkeypatch.setattr(plot_widgets.QFileDialog, "getSaveFileName", dialog_triggers_shutdown)
    w.export_plot_image()
    assert (
        dialog_calls == 1
        and exporter_calls == 0
        and not (tmp_path / "post_dialog.png").exists()
        and warnings_list == []
    )

    # W2-04: 3) Shutdown latched during export error suppresses modal and guards deleted plot_widget.
    w._closing_for_export = False

    class _ShutdownOnExport:
        def __init__(self, _plot_item):
            nonlocal exporter_calls
            exporter_calls += 1

        def export(self, _file_name):
            w._closing_for_export = True
            raise OSError("late failure during shutdown")

    monkeypatch.setattr(pg_exporters, "ImageExporter", _ShutdownOnExport)
    monkeypatch.setattr(plot_widgets.QFileDialog, "getSaveFileName", lambda *_a: (str(dest), "PNG Image (*.png)"))
    orig_is_valid = plot_widgets.shiboken6.isValid
    monkeypatch.setattr(
        plot_widgets.shiboken6,
        "isValid",
        lambda obj: False if obj is w.plot_widget and w._closing_for_export else orig_is_valid(obj),
    )
    w.export_plot_image()
    assert exporter_calls == 1 and warnings_list == [] and not list(tmp_path.glob(".iopanel-plot-*"))


def test_mat_only_scan_export_builds_payload_off_gui_thread_and_skips_csv_stacking(
    qtbot, shared_plot, monkeypatch, tmp_path
):
    import logic.scan_export as scan_export_module

    w = shared_plot
    w.set_measurement(_meas([1510.0, 1520.0], [[-20.0, -21.0]], (Detector.DE_1,)))
    _stub_save_dialog(monkeypatch, tmp_path, formats=(False, True, False))
    _silence_export_messages(monkeypatch)
    gui_tid, builder_tids, orig_builder = threading.get_ident(), [], scan_export_module.build_scan_export_v2

    def tracked_builder(*args, **kwargs):
        builder_tids.append(threading.get_ident())
        return orig_builder(*args, **kwargs)

    monkeypatch.setattr(
        scan_export_module.np, "column_stack", lambda *_a, **_kw: pytest.fail("MAT-only export must not stack CSV")
    )
    monkeypatch.setattr(plot_widgets, "build_scan_export_v2", tracked_builder)
    monkeypatch.setattr(plot_widgets, "_ORIGINAL_BUILD_SCAN_EXPORT_V2", tracked_builder)

    w.save_scan_data()
    qtbot.waitUntil(lambda: not w.scan_export_busy, timeout=5000)
    assert len(builder_tids) == 1 and builder_tids[0] != gui_tid
    assert {path.name for path in tmp_path.iterdir()} == {"scan.mat"}

"""Plot3DWidget orientation/GL-stub lifecycle, ColorBarWidget, PM5020ChannelTraceWidget, and LazyPlot3DHost tests."""

from __future__ import annotations

import warnings
from contextlib import ExitStack
from typing import Any, ClassVar
from unittest.mock import patch

import numpy as np
import pyqtgraph as pg
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QSizePolicy, QToolButton, QWidget

from tests.qt_helpers import module_widget_scope
from ui.alignment_colorbar import ColorBarWidget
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
        with module_widget_scope(qapp, plot3d_mod.Plot3DWidget, install_fonts=True) as w:
            yield w


@pytest.fixture
def shared_plot3d(module_plot3d_widget):
    _reset_shared_plot3d(module_plot3d_widget)
    try:
        yield module_plot3d_widget
    finally:
        _reset_shared_plot3d(module_plot3d_widget)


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


def test_plot3d_title_font_and_alignment(qapp, shared_plot3d):
    install_application_fonts(qapp)
    family = qapp.font().family()
    t_font = shared_plot3d.title_label.font()
    assert shared_plot3d.title_label.text() == "Power Map"
    assert (t_font.family(), t_font.pointSize(), t_font.bold()) == (family, PLOT_TITLE_POINT_SIZE, True)
    assert shared_plot3d.title_label.alignment() & Qt.AlignmentFlag.AlignCenter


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

from __future__ import annotations

import warnings
from typing import ClassVar

import numpy as np
import pytest

from ui.plot_3d_widget import Plot3DWidget


class _FakeGLView:
    def __init__(self) -> None:
        self.items: list[object] = []
        self.camera_calls: list[dict[str, object]] = []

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


def _make_stubbed_plot3d(qtbot, monkeypatch) -> tuple[Plot3DWidget, _FakeGLView, _FakeGridItem]:
    """Create a Plot3DWidget with lightweight GL stubs so offscreen CI never depends on a GPU driver."""
    import ui.plot_3d_widget as plot3d_mod

    _FakeSurfaceItem.instances.clear()
    fake_view = _FakeGLView()
    fake_grid = _FakeGridItem()

    widget = Plot3DWidget()
    qtbot.addWidget(widget)
    widget.cleanup()
    widget.view = fake_view
    widget.grid_item = fake_grid
    widget.x_axis = _FakeDataItem()
    widget.y_axis = _FakeDataItem()
    widget.z_axis = _FakeDataItem()
    widget.x_label = _FakeDataItem()
    widget.y_label = _FakeDataItem()
    widget.z_label = _FakeDataItem()
    for item in (
        widget.grid_item,
        widget.x_axis,
        widget.y_axis,
        widget.z_axis,
        widget.x_label,
        widget.y_label,
        widget.z_label,
    ):
        fake_view.addItem(item)
    widget.surface_plot = None

    monkeypatch.setattr(plot3d_mod.gl, "GLSurfacePlotItem", _FakeSurfaceItem)
    return widget, fake_view, fake_grid


def test_plot3d_clears_stale_surface_on_empty_mismatch_and_nonfinite_inputs(qtbot, monkeypatch):
    widget, fake_view, _fake_grid = _make_stubbed_plot3d(qtbot, monkeypatch)
    emitted: list[tuple[object, float, float]] = []
    widget.colormap_updated.connect(lambda cmap, zmin, zmax: emitted.append((cmap, zmin, zmax)))

    x = np.array([-3.0, 0.0, 3.0])
    y = np.array([-2.0, 0.0, 2.0])
    z = np.arange(9, dtype=float).reshape(3, 3)

    # 1. Valid plot adds a surface.
    widget.update_plot(x, y, z)
    assert widget.surface_plot is not None
    assert widget.surface_plot in fake_view.items

    # 2. Empty update removes the surface AND clears self.surface_plot (no stale reference).
    widget.update_plot(np.array([]), np.array([]), np.empty((0, 0)))
    assert widget.surface_plot is None
    assert not any(isinstance(item, _FakeSurfaceItem) for item in fake_view.items)
    assert widget.title_label.text() == "Power Map (No Data)"
    assert emitted[-1] == (None, 0.0, 0.0)

    # 3. Subsequent valid plot must succeed without ValueError from removing an already-removed surface.
    widget.update_plot(x, y, z)
    assert widget.surface_plot is not None
    assert widget.surface_plot in fake_view.items

    # 4. Shape mismatch raises ValueError and clears stale surface cleanly.
    with pytest.raises(ValueError, match="does not match expected"):
        widget.update_plot(x, y, np.ones((2, 2)))
    assert widget.surface_plot is None
    assert not any(isinstance(item, _FakeSurfaceItem) for item in fake_view.items)

    # 5. Non-finite x or y raises ValueError and leaves no stale surface.
    widget.update_plot(x, y, z)
    with pytest.raises(ValueError, match="must be finite"):
        widget.update_plot(np.array([0.0, np.nan, 2.0]), y, z)
    assert widget.surface_plot is None

    # 6. All-nonfinite z clears surface gracefully without raising.
    widget.update_plot(x, y, z)
    widget.update_plot(x, y, np.full((3, 3), np.nan))
    assert widget.surface_plot is None
    assert widget.title_label.text() == "Power Map (No Finite Data)"
    assert emitted[-1] == (None, 0.0, 0.0)
    widget.close()


def test_plot3d_grid_uses_full_coordinate_span_and_handles_1d_and_single_point_grids(qtbot, monkeypatch):
    widget, _fake_view, fake_grid = _make_stubbed_plot3d(qtbot, monkeypatch)

    # Full 2D grid: x in [-3, 3] (span 6.0), y in [-2, 2] (span 4.0).
    # GLGridItem draws over [-size/2, +size/2], so setSize must receive full spans (6.0, 4.0).
    x = np.array([-3.0, 0.0, 3.0])
    y = np.array([-2.0, 0.0, 2.0])
    z = np.arange(9, dtype=float).reshape(3, 3)
    widget.update_plot(x, y, z)
    assert fake_grid.size_calls[-1] == pytest.approx((6.0, 4.0))
    assert fake_grid.spacing_calls[-1] == pytest.approx((1.2, 0.8))

    # 1D grids (1xN and Nx1) and single-point (1x1) grid must produce strictly positive size and spacing.
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        widget.update_plot(np.array([5.0]), np.array([0.0, 5.0, 10.0]), np.array([[1.0, 2.0, 3.0]]))
        size_1xn = fake_grid.size_calls[-1]
        spacing_1xn = fake_grid.spacing_calls[-1]
        assert size_1xn == pytest.approx((10.0, 10.0))
        assert spacing_1xn[0] > 0.0 and spacing_1xn[1] > 0.0

        widget.update_plot(np.array([0.0, 4.0, 8.0]), np.array([2.0]), np.array([[1.0], [2.0], [3.0]]))
        size_nx1 = fake_grid.size_calls[-1]
        spacing_nx1 = fake_grid.spacing_calls[-1]
        assert size_nx1 == pytest.approx((8.0, 8.0))
        assert spacing_nx1[0] > 0.0 and spacing_nx1[1] > 0.0

        widget.update_plot(np.array([1.0]), np.array([2.0]), np.array([[4.5]]))
        size_1x1 = fake_grid.size_calls[-1]
        spacing_1x1 = fake_grid.spacing_calls[-1]
        assert size_1x1 == pytest.approx((1.0, 1.0))
        assert spacing_1x1 == pytest.approx((0.2, 0.2))
    widget.close()


def test_plot3d_handles_nan_inf_z_and_consistent_flat_surface_threshold(qtbot, monkeypatch):
    widget, _fake_view, _fake_grid = _make_stubbed_plot3d(qtbot, monkeypatch)
    emitted: list[tuple[object, float, float]] = []
    widget.colormap_updated.connect(lambda cmap, zmin, zmax: emitted.append((cmap, zmin, zmax)))

    x = np.array([0.0, 1.0, 2.0])
    y = np.array([0.0, 1.0, 2.0])

    # Partial NaN/Inf in z must compute nanmin/nanmax over finite entries only and color non-finite cells neutrally.
    z_with_holes = np.array(
        [
            [1.0, np.nan, 3.0],
            [2.0, np.inf, 4.0],
            [-np.inf, 5.0, 6.0],
        ]
    )
    widget.update_plot(x, y, z_with_holes)
    cmap, z_min, z_max = emitted[-1]
    assert cmap is not None
    assert z_min == pytest.approx(1.0)
    assert z_max == pytest.approx(6.0)
    surface = widget.surface_plot
    assert isinstance(surface, _FakeSurfaceItem)
    colors = np.asarray(surface.init_kwargs["colors"])
    z_scaled = np.asarray(surface.init_kwargs["z"])
    assert np.all(np.isfinite(z_scaled))
    assert np.all(np.isfinite(colors))
    np.testing.assert_allclose(colors[0, 1], widget._NONFINITE_CELL_COLOR)
    np.testing.assert_allclose(colors[1, 1], widget._NONFINITE_CELL_COLOR)
    np.testing.assert_allclose(colors[2, 0], widget._NONFINITE_CELL_COLOR)

    # Consistent 1e-9 flat-surface threshold: exact 1e-9 span (and sub-threshold spans) emit cmap=None and flat color.
    z_exact_threshold = np.zeros((3, 3), dtype=float)
    z_exact_threshold[1, 1] = 1e-9
    widget.update_plot(x, y, z_exact_threshold)
    exact_cmap, exact_min, exact_max = emitted[-1]
    assert exact_cmap is None
    assert exact_min == pytest.approx(0.0)
    assert exact_max == pytest.approx(1e-9)
    exact_colors = np.asarray(surface.set_data_calls[-1]["colors"])
    np.testing.assert_allclose(exact_colors[0, 0], widget._FLAT_SURFACE_COLOR)

    z_flat = np.full((3, 3), 2.0)
    z_flat[1, 1] = 2.0 + 5e-10
    widget.update_plot(x, y, z_flat)
    flat_cmap, flat_min, flat_max = emitted[-1]
    assert flat_cmap is None
    assert flat_min == pytest.approx(2.0)
    assert flat_max == pytest.approx(2.0 + 5e-10)
    flat_colors = np.asarray(surface.set_data_calls[-1]["colors"])
    np.testing.assert_allclose(flat_colors[0, 0], widget._FLAT_SURFACE_COLOR)

    # Slightly above 1e-9 span activates colormap and dynamic Z scaling.
    z_nonflat = np.full((3, 3), 2.0)
    z_nonflat[1, 1] = 2.0 + 1e-6
    widget.update_plot(x, y, z_nonflat)
    nonflat_cmap, _, _ = emitted[-1]
    assert nonflat_cmap is not None
    widget.close()


def test_plot3d_reuses_surface_item_via_setdata_and_cleanup_is_idempotent(qtbot, monkeypatch):
    widget, fake_view, _fake_grid = _make_stubbed_plot3d(qtbot, monkeypatch)
    x = np.array([0.0, 1.0, 2.0])
    y = np.array([0.0, 1.0, 2.0])
    z1 = np.arange(9, dtype=float).reshape(3, 3)
    z2 = np.arange(9, dtype=float).reshape(3, 3) * 2.0

    widget.update_plot(x, y, z1)
    first_surface = widget.surface_plot
    assert isinstance(first_surface, _FakeSurfaceItem)
    assert len(_FakeSurfaceItem.instances) == 1

    # Second update reuses the existing GLSurfacePlotItem via setData without allocating a new item.
    widget.update_plot(x, y, z2)
    assert widget.surface_plot is first_surface
    assert len(_FakeSurfaceItem.instances) == 1
    assert len(first_surface.set_data_calls) == 1

    # cleanup() removes all GL items and is safe to invoke multiple times (including on closeEvent).
    widget.cleanup()
    assert widget.surface_plot is None
    assert fake_view.items == []
    widget.cleanup()
    widget.close()
    assert fake_view.items == []


def test_plot3d_flat_surface_colors_nan_cells_neutrally_and_handles_extreme_finite_range_without_warning(
    qtbot, monkeypatch
):
    """W2-13: flat surfaces still color NaN cells neutrally, and [-1e308, 1e308] emits no overflow RuntimeWarning."""
    widget, _fake_view, _fake_grid = _make_stubbed_plot3d(qtbot, monkeypatch)
    emitted: list[tuple[object, float, float]] = []
    widget.colormap_updated.connect(lambda cmap, zmin, zmax: emitted.append((cmap, zmin, zmax)))

    x = np.array([0.0, 1.0])
    y = np.array([0.0, 1.0])

    # 1) Flat surface containing a NaN cell: finite cells get _FLAT_SURFACE_COLOR, NaN cell gets _NONFINITE_CELL_COLOR.
    z_flat_with_nan = np.array([[5.0, np.nan], [5.0, 5.0]], dtype=float)
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        widget.update_plot(x, y, z_flat_with_nan)

    cmap_flat, zmin_flat, zmax_flat = emitted[-1]
    assert cmap_flat is None
    assert zmin_flat == pytest.approx(5.0)
    assert zmax_flat == pytest.approx(5.0)
    surface = widget.surface_plot
    assert isinstance(surface, _FakeSurfaceItem)
    flat_colors = np.asarray(surface.init_kwargs["colors"])
    np.testing.assert_allclose(flat_colors[0, 0], widget._FLAT_SURFACE_COLOR)
    np.testing.assert_allclose(flat_colors[0, 1], widget._NONFINITE_CELL_COLOR)
    np.testing.assert_allclose(flat_colors[1, 0], widget._FLAT_SURFACE_COLOR)
    np.testing.assert_allclose(flat_colors[1, 1], widget._FLAT_SURFACE_COLOR)

    # 2) Extreme finite [-1e308, 1e308] range (plus a NaN cell) must not trigger RuntimeWarning overflow.
    z_extreme = np.array([[-1e308, np.nan], [0.0, 1e308]], dtype=float)
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        widget.update_plot(x, y, z_extreme)

    cmap_ext, zmin_ext, zmax_ext = emitted[-1]
    assert cmap_ext is not None
    assert zmin_ext == -1e308
    assert zmax_ext == 1e308
    last_call = surface.set_data_calls[-1]
    ext_z = np.asarray(last_call["z"])
    ext_colors = np.asarray(last_call["colors"])
    assert np.all(np.isfinite(ext_z))
    assert np.all(np.isfinite(ext_colors))
    np.testing.assert_allclose(ext_colors[0, 1], widget._NONFINITE_CELL_COLOR)
    widget.close()

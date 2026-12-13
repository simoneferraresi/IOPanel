from __future__ import annotations

import functools

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, Signal
from PySide6.QtGui import QOffscreenSurface, QOpenGLContext
from PySide6.QtWidgets import QLabel, QMessageBox, QRadioButton, QWidget

from tests.qt_helpers import build_test_mainwindow, close_and_delete_widget, make_settings
from ui.alignment_panel import AlignmentPanel


class _ViewerStub(QWidget):
    colormap_updated = Signal(object, object)

    def __init__(self, parent=None, *, fail_update=False):
        super().__init__(parent)
        self.title_label = QLabel("", self)
        self.surface_plot = None
        self.fail_update = fail_update
        self.updates = []

    def update_plot(self, x_coords, y_coords, z_grid):
        if self.fail_update:
            self.fail_update = False
            raise RuntimeError("injected map replay failure")
        self.updates.append((x_coords, y_coords, z_grid))


def _install_viewer_stub(panel, monkeypatch, *, fail_construction=False, fail_first_update=False):
    created = []

    def factory():
        if fail_construction:
            raise RuntimeError("injected viewer construction failure")
        viewer = _ViewerStub(panel._plot_host, fail_update=fail_first_update and not created)
        created.append(viewer)
        return viewer

    monkeypatch.setattr(panel, "_create_plot3d_widget", factory)
    return created


def _pending_map(panel):
    x, y = np.array([0.0, 1.0]), np.array([0.0, 2.0])
    z = np.array([[0.0, 1.0], [2.0, 3.0]])
    title = "Power Map (Peak: 3.000 mW at X=1.00, Y=2.00 \u00b5m)"
    panel._pending_mapping = (x, y, z, title)
    return x, y, z, title


def _reset_alignment_panel(panel: AlignmentPanel) -> None:
    panel.hide()
    widget = panel._plot3d_widget
    if widget is not None and shiboken6.isValid(widget):
        panel._plot_host_layout.removeWidget(widget)
        widget.setParent(None)
        widget.deleteLater()
    panel._plot3d_widget, panel._plot3d_initializing, panel._pending_mapping = None, False, None
    if panel._plot_host_layout.indexOf(panel._plot_placeholder) < 0:
        panel._plot_host_layout.addWidget(panel._plot_placeholder)
    panel._plot_placeholder.setText("Select Auto Alignment to initialize the 3D viewer")
    panel._plot_placeholder.show()
    panel.colorbar_widget.update_colormap(None, 0.0, 0.0)
    panel.butt_coupling_cb.setChecked(True)
    panel.set_hardware_ready(False)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()


@pytest.fixture(scope="module")
def module_alignment_panel(qapp):
    panel = AlignmentPanel(None, None, None)
    try:
        yield panel
    finally:
        close_and_delete_widget(panel, qapp)


@pytest.fixture
def shared_panel(module_alignment_panel: AlignmentPanel):
    _reset_alignment_panel(module_alignment_panel)
    try:
        yield module_alignment_panel
    finally:
        _reset_alignment_panel(module_alignment_panel)


def _make_window(qtbot, tmp_path, monkeypatch, active_tab=0):
    settings = make_settings(tmp_path / "settings.ini")
    settings.set_active_tab(active_tab)
    return build_test_mainwindow(
        qtbot, monkeypatch, settings=settings, stub_histogram=True, stub_log_console=True, stub_monitor_thread=True
    )


def test_window_defers_alignment_viewer_until_selected_and_reuses_it(qtbot, tmp_path, monkeypatch):
    w = _make_window(qtbot, tmp_path, monkeypatch, active_tab=2)
    _install_viewer_stub(w.alignment_tab, monkeypatch)
    panel = w.alignment_tab
    assert w.tab_widget.currentIndex() == 0 and panel._plot3d_widget is None
    w.show()
    QCoreApplication.processEvents()
    assert panel._plot3d_widget is None
    w.tab_widget.setCurrentIndex(1)
    QCoreApplication.processEvents()
    assert panel._plot3d_widget is None
    w.tab_widget.setCurrentIndex(2)
    qtbot.waitUntil(lambda: panel._plot3d_widget is not None)
    viewer = panel._plot3d_widget
    assert viewer.thread() == w.thread()
    w.tab_widget.setCurrentIndex(0)
    w.tab_widget.setCurrentIndex(2)
    QCoreApplication.processEvents()
    assert panel._plot3d_widget is viewer
    w.close()


def test_pending_map_replay_keeps_title_and_updates_colorbar(shared_panel, monkeypatch):
    _, _, _, title = _pending_map(shared_panel)
    _install_viewer_stub(shared_panel, monkeypatch)
    viewer = shared_panel.plot3d_widget
    assert viewer.thread() == shared_panel.thread() and viewer.updates
    assert viewer.title_label.text() == title and shared_panel._pending_mapping is None


def test_immediate_map_title_keeps_micrometre_unit(shared_panel, monkeypatch):
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    _install_viewer_stub(shared_panel, monkeypatch)
    viewer = shared_panel.plot3d_widget
    shared_panel.on_mapping_finished(np.array([0.0, 1.0]), np.array([0.0, 2.0]), np.array([[0.0, 1.0], [2.0, 3.0]]))
    assert viewer.title_label.text() == "Power Map (Peak: 3.000 mW at X=1.00, Y=2.00 \u00b5m)"
    assert shared_panel._pending_mapping is None


def test_unvisited_panel_retains_only_the_latest_copied_map(shared_panel, monkeypatch):
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    x, y = np.array([0.0, 1.0]), np.array([0.0, 2.0])
    shared_panel.on_mapping_finished(x, y, np.ones((2, 2)))
    first_snapshot = shared_panel._pending_mapping
    second_grid = np.full((2, 2), 4.0)
    shared_panel.on_mapping_finished(x, y, second_grid)
    assert shared_panel._pending_mapping is not first_snapshot and len(shared_panel._pending_mapping) == 4
    assert shared_panel._pending_mapping[2].max() == 4.0
    assert shared_panel._pending_mapping[0] is not x and shared_panel._pending_mapping[2] is not second_grid


def test_viewer_construction_failure_preserves_placeholder_and_retries(shared_panel, monkeypatch):
    p = shared_panel
    _pending_map(p)
    _install_viewer_stub(p, monkeypatch, fail_construction=True)
    p.show()
    QCoreApplication.processEvents()
    assert p._plot3d_widget is None and p._pending_mapping is not None and p._plot_placeholder.isVisible()
    assert "viewer unavailable" in p._plot_placeholder.text() and "retry" in p._plot_placeholder.text()
    _install_viewer_stub(p, monkeypatch)
    assert p.plot3d_widget.title_label.text().endswith("\u00b5m)") and p._pending_mapping is None


def test_pending_map_replay_failure_rolls_back_and_retries(shared_panel, monkeypatch):
    _pending_map(shared_panel)
    created = _install_viewer_stub(shared_panel, monkeypatch, fail_first_update=True)
    with pytest.raises(RuntimeError, match="injected map replay failure"):
        _ = shared_panel.plot3d_widget
    assert shared_panel._plot3d_widget is None and shared_panel._pending_mapping is not None
    assert shared_panel._plot_placeholder.parent() is shared_panel._plot_host and created[0].parent() is None

    viewer = shared_panel.plot3d_widget
    assert viewer is created[1] and viewer.updates and shared_panel._pending_mapping is None


def test_immediate_map_render_failure_retains_latest_snapshot_and_recovers(shared_panel, monkeypatch):
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    created = _install_viewer_stub(shared_panel, monkeypatch)
    viewer = shared_panel.plot3d_widget
    viewer.fail_update = True
    x, y, z, title = _pending_map(shared_panel)
    shared_panel._pending_mapping = None
    shared_panel.on_mapping_finished(x, y, z)

    assert shared_panel._plot3d_widget is None and shared_panel._pending_mapping is not None
    assert shared_panel._pending_mapping[3] == title
    assert "Power map retained" in shared_panel._plot_placeholder.text()
    recovered = shared_panel.plot3d_widget
    assert recovered is created[1] and recovered.title_label.text() == title and shared_panel._pending_mapping is None


def test_alignment_panel_coupling_radios_are_exclusive(shared_panel):
    assert isinstance(shared_panel.butt_coupling_cb, QRadioButton) and isinstance(
        shared_panel.top_coupling_cb, QRadioButton
    )
    assert shared_panel.coupling_button_group.exclusive()
    assert shared_panel.butt_coupling_cb.isChecked() and not shared_panel.top_coupling_cb.isChecked()
    shared_panel.set_hardware_ready(True)
    shared_panel.top_coupling_cb.click()
    assert shared_panel.top_coupling_cb.isChecked() and not shared_panel.butt_coupling_cb.isChecked()
    assert shared_panel._alignment_settings().coupling_type == "top"


@functools.cache
def _offscreen_gl_capability_error():
    surface, context = QOffscreenSurface(), QOpenGLContext()
    surface.create()
    try:
        if not surface.isValid():
            return "Qt could not create an offscreen OpenGL surface"
        if not context.create() or not context.isValid():
            return "Qt could not create a valid OpenGL context"
        if not context.makeCurrent(surface):
            return "Qt could not make the OpenGL context current"
        from OpenGL import GL
        from OpenGL.error import GLError

        try:
            GL.glClearColor(0.0, 0.0, 0.0, 1.0)
            GL.glFinish()
        except GLError as exc:
            return f"OpenGL context rejected a basic rendering operation: {exc}"
        return None
    finally:
        context.doneCurrent()
        surface.destroy()


def test_real_gl_render_requires_a_usable_context(qtbot):
    if err := _offscreen_gl_capability_error():
        pytest.skip(err)
    from ui.plot_3d_widget import Plot3DWidget

    viewer = Plot3DWidget()
    qtbot.addWidget(viewer)
    viewer.resize(320, 240)
    viewer.show()
    qtbot.waitUntil(lambda: viewer.view.isValid(), timeout=1500)
    viewer.update_plot(np.array([0.0, 1.0]), np.array([0.0, 1.0]), np.array([[0.0, 1.0], [1.0, 3.0]]))
    assert viewer.view.opts["distance"] == pytest.approx(2.5) and viewer.view.opts["center"].z() == pytest.approx(0.15)
    assert (viewer.x_label.text, viewer.y_label.text, viewer.z_label.text) == (
        "X (\u00b5m)",
        "Y (\u00b5m)",
        "Power (a.u.)",
    )
    QCoreApplication.processEvents()
    assert viewer.view.isValid()


def test_real_viewer_restored_map_title_survives_failure_then_retry(qtbot, tmp_path, monkeypatch):
    if err := _offscreen_gl_capability_error():
        pytest.skip(err)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    window = _make_window(qtbot, tmp_path, monkeypatch, active_tab=0)
    panel = window.alignment_tab
    x, y, z, title = _pending_map(panel)
    panel.on_mapping_finished(x, y, z)
    orig_factory, attempts = panel._create_plot3d_widget, 0

    def fail_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("injected initial real-viewer failure")
        return orig_factory()

    monkeypatch.setattr(panel, "_create_plot3d_widget", fail_once)
    window.setUpdatesEnabled(False)
    window.show()
    window.tab_widget.setCurrentIndex(2)
    qtbot.waitUntil(lambda: "viewer unavailable" in panel._plot_placeholder.text())
    assert panel._pending_mapping is not None

    window.tab_widget.setCurrentIndex(0)
    window.tab_widget.setCurrentIndex(2)
    qtbot.waitUntil(lambda: panel._plot3d_widget is not None)
    QCoreApplication.processEvents()

    w3d = panel._plot3d_widget
    assert attempts == 2 and w3d.title_label.text() == title and panel._pending_mapping is None
    assert w3d.surface_plot is not None
    assert all(item in w3d.view.items for item in (w3d.grid_item, w3d.x_axis, w3d.y_axis, w3d.z_axis))
    assert (w3d.x_label.text, w3d.y_label.text, w3d.z_label.text) == ("X (\u00b5m)", "Y (\u00b5m)", "Power (a.u.)")
    assert panel.colorbar_widget.min_label.text() == "0.000 mW" and panel.colorbar_widget.max_label.text() == "3.000 mW"
    window.close()


def test_alignment_panel_cleanup_and_close_event_call_plot3d_cleanup(qtbot):
    """W2-09: AlignmentPanel.cleanup() and closeEvent() must release the 3D viewer via cleanup()."""
    cleanup_calls = 0

    class _TrackedPlot3D(QWidget):
        def cleanup(self) -> None:
            nonlocal cleanup_calls
            cleanup_calls += 1

    panel = AlignmentPanel(None, None, None)
    qtbot.addWidget(panel)
    fake_viewer = _TrackedPlot3D(panel._plot_host)
    panel._plot3d_widget = fake_viewer

    assert panel.cleanup() is True
    assert cleanup_calls == 1

    assert panel.close() is True
    assert cleanup_calls == 2

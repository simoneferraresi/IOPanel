"""HistogramWidget overlays, annotations, NaN/bool handling, PERF-A5 idle timer, and ViewBox safety tests."""

from __future__ import annotations

import warnings
from typing import Any

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication, QPointF, QTimer
from PySide6.QtGui import QTransform
from PySide6.QtWidgets import QScrollArea, QSizePolicy, QToolButton

from tests.qt_helpers import module_widget_scope
from ui.plot_widgets import HistogramWidget, PowerMonitorTraceWidget
from ui.typography import PLOT_TITLE_POINT_SIZE, install_application_fonts

_EQ = np.testing.assert_array_equal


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


@pytest.fixture(scope="module")
def module_histogram_widget(qapp):
    with module_widget_scope(qapp, lambda: HistogramWidget(None, ["Det 1"]), install_fonts=True) as w:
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
    with module_widget_scope(
        qapp, lambda: HistogramWidget(None, ["Det 1", "Det 2", "Det 3", "Det 4"]), install_fonts=True
    ) as w:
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
    with module_widget_scope(qapp, PowerMonitorTraceWidget, install_fonts=True) as w:
        yield w


def test_histogram_and_trace_titles_margins_and_vertical_shrinking_policies(
    qapp, shared_histogram, module_trace_widget
):
    install_application_fonts(qapp)
    trace = module_trace_widget
    family = qapp.font().family()
    for widget in (shared_histogram, trace):
        opts = widget.plot_widget.getPlotItem().titleLabel.opts
        assert (opts["size"], opts["bold"], opts["family"]) == (f"{PLOT_TITLE_POINT_SIZE}pt", True, family)
        m = widget.layout().contentsMargins()
        assert (m.left(), m.top(), m.right(), m.bottom()) == (0, 0, 0, 0) and widget.layout().spacing() == 0
        assert not widget.findChildren(QScrollArea)
        assert widget.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Ignored
        assert widget.plot_widget.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Ignored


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


def test_histogram_layout_none_guard_dedup_y_scale_and_singular_viewbox(shared_histogram4, monkeypatch):
    """IOP-050 + IOP-064: layout ownership, None-annotation guard, singular ViewBox & deduped Y scaling."""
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

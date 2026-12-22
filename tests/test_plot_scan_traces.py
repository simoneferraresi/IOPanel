"""PlotWidget live traces, detector legends, crosshair, non-finite rendering, timers, and output-power tests."""

from __future__ import annotations

import logging
import warnings
from dataclasses import replace

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt
from PySide6.QtGui import QPainterPath, QTransform
from PySide6.QtTest import QSignalSpy

from hardware.ct400_types import Detector
from logic.matlab_fig_payload import build_matlab_fig_payload
from tests.pure_helpers import make_scan_measurement as _meas
from tests.qt_helpers import (
    fake_left_click,
    make_settings,
    module_widget_scope,
    reset_plot_widget,
)
from ui import plot_widgets
from ui.control_panel import ScanSettings
from ui.plot_widgets import PlotWidget
from ui.plots import matlab_fig_export
from ui.plots.canvas import DETECTOR_COLOR_BY_ID, DETECTOR_REFERENCE_COLOR_BY_ID
from ui.typography import PLOT_TITLE_POINT_SIZE, install_application_fonts

_EQ = np.testing.assert_array_equal


def _reset_shared_plot(widget: PlotWidget) -> None:
    reset_plot_widget(widget)
    widget.hide()
    widget.resize(640, 480)


@pytest.fixture(scope="module")
def module_plot_widget(qapp, tmp_path_factory):
    settings = make_settings(tmp_path_factory.mktemp("plot-scan-traces") / "settings.ini")
    with module_widget_scope(qapp, lambda: PlotWidget(ScanSettings(), settings=settings), install_fonts=True) as w:
        yield w


@pytest.fixture
def shared_plot(module_plot_widget: PlotWidget):
    _reset_shared_plot(module_plot_widget)
    try:
        yield module_plot_widget
    finally:
        _reset_shared_plot(module_plot_widget)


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
    widget.crosshair.on_mouse_moved(
        view_box.mapViewToScene(QPointF(min(max(x, x_min), x_max), min(max(y, y_min), y_max)))
    )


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


# =============================================================================
# 1. Titles, Load Overlay, SafeTextItem & Compat Re-Exports
# =============================================================================


def test_plot_widget_title_and_compat_payload_aliases(qapp, shared_plot):
    install_application_fonts(qapp)
    family = qapp.font().family()
    opts = shared_plot.plot_widget.getPlotItem().titleLabel.opts
    assert (opts["size"], opts["bold"], opts["family"]) == (f"{PLOT_TITLE_POINT_SIZE}pt", True, family)
    shared_plot.set_plot_title("SIMULATED CT400 DATA", color="darkorange")
    sim_opts = shared_plot.plot_widget.getPlotItem().titleLabel.opts
    assert (sim_opts["size"], sim_opts["bold"], sim_opts["color"]) == (f"{PLOT_TITLE_POINT_SIZE}pt", True, "darkorange")
    assert plot_widgets.build_matlab_fig_payload is matlab_fig_export.build_matlab_fig_payload
    assert plot_widgets.build_prepared_matlab_fig_payload is matlab_fig_export.build_prepared_matlab_fig_payload
    assert plot_widgets.build_matlab_fig_payload(_meas([1550.0], [[-10.0]], (Detector.DE_1,))) == (
        build_matlab_fig_payload(_meas([1550.0], [[-10.0]], (Detector.DE_1,)))
    )


def test_plot_widget_load_overlay_emits_signal_and_status_toggles(shared_plot):
    p = shared_plot
    p.resize(720, 420)
    p.show()
    QCoreApplication.processEvents()
    assert p.load_btn.focusPolicy() != Qt.FocusPolicy.NoFocus
    spy = QSignalSpy(p.open_scan_requested)
    p.load_btn.click()
    assert spy.count() == 1 and p.matlab_status_label.isHidden()
    p.set_matlab_status("Queueing scan.fig save...")
    assert p.matlab_status_label.isVisible() and p.matlab_status_label.text() == "Queueing scan.fig save..."
    p.clear_matlab_status()
    assert p.matlab_status_label.isHidden()


def test_safe_text_item_singular_scene_transform_has_no_deprecation_warning(shared_plot, monkeypatch):
    parent_item = shared_plot.cursor_label.parentItem()
    assert parent_item is not None and not shared_plot.cursor_label.isVisible()
    with monkeypatch.context() as mp:
        mp.setattr(parent_item, "sceneTransform", lambda: QTransform(0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            shared_plot.cursor_label.setVisible(True)
            shared_plot.cursor_label.updateTransform(force=True)
    shared_plot.cursor_label.setVisible(False)


# =============================================================================
# 2. Live Traces, Non-Finite Masking, Clip/Downsample & Timers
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
    lbl, tmr = w.matlab_status_label, w.status_clear_timer
    label_destroyed, timeout_count = QSignalSpy(lbl.destroyed), QSignalSpy(tmr.timeout)
    start_calls, orig_start = [], tmr.start
    monkeypatch.setattr(tmr, "start", lambda *a: (start_calls.append(a), orig_start(*a))[1])
    w.pending_saves, w.saved_files_list, w.error_list = 0, [], []
    lbl.setText("scan.csv saved.")
    w.export_coordinator.check_all_saves_done()
    assert tmr.parent() is w and tmr.isSingleShot() and tmr.interval() == 3000 and tmr.isActive()
    lbl.setText("mat.csv saved.")
    w.export_coordinator.check_all_saves_done()
    assert len(start_calls) == 2 and tmr.isActive()

    positions: list[QPointF] = []
    monkeypatch.setattr(w.crosshair, "on_mouse_moved", positions.append)
    for x in range(10):
        w.crosshair.queue_mouse_moved(QPointF(float(x), 1.0))
    assert w.crosshair.refresh_timer.isActive() and w.crosshair.latest_mouse_position == QPointF(9.0, 1.0)
    qtbot.waitUntil(lambda: len(positions) == 1, timeout=250)
    assert positions == [QPointF(9.0, 1.0)]

    w.crosshair.queue_mouse_moved(QPointF(10.0, 1.0))
    w.cleanup()
    assert not w.crosshair.refresh_timer.isActive() and w.crosshair.latest_mouse_position is None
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
# 3. Detector Traces, Crosshair & Non-Finite Rendering
# =============================================================================


def test_scan_lookup_cache_lifecycle_tracks_live_reference_and_clear(shared_plot):
    p = shared_plot
    first, second = _meas([1.0, 2.0, 3.0], [[1, 2, 3]], (Detector.DE_1,)), _meas([4.0, 5.0], [[4, 5]], (Detector.DE_1,))
    p.set_measurement(first)
    _EQ(p.crosshair.current_wavelength_lookup.finite_wavelengths, first.wavelengths_nm)
    p.freeze_current_trace()
    _EQ(p.crosshair.reference_wavelength_lookup.finite_wavelengths, first.wavelengths_nm)
    p.set_measurement(second)
    _EQ(p.crosshair.current_wavelength_lookup.finite_wavelengths, second.wavelengths_nm)
    _EQ(p.crosshair.reference_wavelength_lookup.finite_wavelengths, first.wavelengths_nm)
    p.clear_plot()
    assert p.crosshair.current_wavelength_lookup.finite_wavelengths.size == 0
    assert p.crosshair.reference_wavelength_lookup.finite_wavelengths.size == 0


def test_detector_scan_live_and_frozen_colors_and_legend_toggle(shared_plot):
    p, detectors = shared_plot, (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4, Detector.DE_5)
    m = _meas([1510.0, 1511.0], np.arange(10.0).reshape(5, 2), detectors)
    p.set_measurement(m)
    p.freeze_current_trace()
    for det in detectors:
        live_pen, ref_pen = p.detector_plot_items[det].opts["pen"], p.reference_detector_plot_items[det].opts["pen"]
        assert live_pen.color().name() == DETECTOR_COLOR_BY_ID[det].lower()
        assert ref_pen.color().name() == DETECTOR_REFERENCE_COLOR_BY_ID[det].lower()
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
    assert p.crosshair.reference_wavelength_lookup is p.crosshair.current_wavelength_lookup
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
# 4. Axes SI-Prefix Guard & Output Power Performance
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

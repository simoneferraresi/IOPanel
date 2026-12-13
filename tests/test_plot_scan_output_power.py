"""Native Qt regression tests for the optional CT400 laser output-power overlay."""

from __future__ import annotations

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication, QPointF

from hardware.ct400_types import Detector, LaserInput
from logic.scan_import import load_scan
from logic.scan_settings import ScanSettings
from tests.pure_helpers import make_scan_measurement, save_scan_fixture
from tests.qt_helpers import cleanup_module_widget, make_settings, reset_plot_widget
from tools.qt_test_lifecycle import native_window_roots
from ui.plot_widgets import PlotWidget

_EQ = np.testing.assert_array_equal


def _scan(*, values=(0.5, 0.8, 0.6), detector_values=(-20.0, -40.0, -30.0)):
    return make_scan_measurement(
        [1550.0, 1550.1, 1550.2],
        [detector_values],
        (Detector.DE_1,),
        final_pout=-1.0,
        laser_output_power_dbm=values,
        backend="hardware.dummy_ct400.DummyCT400",
        start_wavelength_nm=1550.0,
        end_wavelength_nm=1550.2,
        resolution_pm=100,
        speed_nm_s="5",
        entered_laser_power="1",
        entered_laser_power_unit="mW",
        laser_input=LaserInput.LI_1,
    )


def _cursor(widget, wavelength, detector_db=-30.0):
    widget.show()
    QCoreApplication.processEvents()
    main_view = widget.plot_widget.getViewBox()
    widget._on_mouse_moved(main_view.mapViewToScene(QPointF(wavelength, detector_db)))
    return widget.cursor_label.toPlainText().splitlines()


@pytest.fixture(scope="module")
def module_plot_widget(qapp, tmp_path_factory):
    previous_roots = native_window_roots(qapp)
    ini = tmp_path_factory.mktemp("plot-scan-output-power") / "settings.ini"
    widget = PlotWidget(ScanSettings(), settings=make_settings(ini))
    try:
        yield widget
    finally:
        cleanup_module_widget(widget, qapp, previous_roots)


def _reset_shared(widget: PlotWidget) -> None:
    reset_plot_widget(widget)
    widget.hide()
    widget.resize(600, 380)


@pytest.fixture
def shared_plot(module_plot_widget: PlotWidget):
    _reset_shared(module_plot_widget)
    try:
        yield module_plot_widget
    finally:
        _reset_shared(module_plot_widget)


def _assert_power_hidden(w: PlotWidget) -> None:
    assert not w.output_power_btn.isEnabled()
    assert not w.output_power_btn.isChecked()
    assert not w.output_power_axis.isVisible()


def test_power_toggle_is_disabled_without_data_and_hidden_by_default(qtbot):
    w = PlotWidget(ScanSettings())
    qtbot.addWidget(w)
    assert w.output_power_btn.objectName() == "scanPlotOutputPowerButton"
    assert not w.output_power_btn.isChecked() and not w.output_power_btn.isEnabled()
    assert not w.output_power_axis.isVisible() and w.output_power_viewbox is None
    scan = _scan()
    w.set_measurement(scan)
    assert w.output_power_btn.isEnabled() and not w.output_power_btn.isChecked()
    assert not w.output_power_axis.isVisible() and w.output_power_viewbox is None
    assert w.output_power_axis.labelUnits == "dBm" and w.output_power_axis.labelText == "Laser output power"
    _EQ(scan.laser_output_power_dbm, [0.5, 0.8, 0.6])


def test_toggle_uses_independent_right_y_axis_and_linked_x_without_changing_detector_range(qtbot, shared_plot):
    w = shared_plot
    w.set_measurement(_scan())
    w.show()
    QCoreApplication.processEvents()
    left_view = w.plot_widget.getViewBox()
    before_y, det_vals = left_view.viewRange()[1][:], w.detector_plot_items[Detector.DE_1].yData.copy()
    w.output_power_btn.click()
    w.resize(640, 400)
    QCoreApplication.processEvents()
    scene_count = len(w.plot_widget.scene().items())
    assert w.output_power_btn.isChecked() and w.output_power_axis.isVisible()
    assert w.output_power_viewbox is not None and w.output_power_viewbox.isVisible()
    assert w.output_power_curve is not None
    _EQ(w.output_power_curve.xData, [1550.0, 1550.1, 1550.2])
    _EQ(w.output_power_curve.yData, [0.5, 0.8, 0.6])
    assert left_view.viewRange()[1] == pytest.approx(before_y)
    assert w.output_power_viewbox.viewRange()[1][0] <= 0.5 and w.output_power_viewbox.viewRange()[1][1] >= 0.8
    assert w.plot_widget.getAxis("left").labelText == "Transfer function (dB)"
    _EQ(w.detector_plot_items[Detector.DE_1].yData, det_vals)
    left_view.setXRange(1550.05, 1550.15, padding=0)
    qtbot.waitUntil(
        lambda: (
            w.output_power_viewbox is not None
            and w.output_power_viewbox.viewRange()[0] == pytest.approx(left_view.viewRange()[0])
            and w.output_power_viewbox.geometry() == left_view.sceneBoundingRect()
        ),
        timeout=2000,
    )
    assert w.output_power_viewbox.viewRange()[0] == pytest.approx(left_view.viewRange()[0])
    assert w.output_power_viewbox.geometry() == left_view.sceneBoundingRect()
    for _ in range(3):
        w.output_power_btn.click()
        assert not w.output_power_axis.isVisible() and w.output_power_viewbox is not None
        assert not w.output_power_viewbox.isVisible() and w.output_power_curve is not None
        assert w.output_power_curve.xData is None or len(w.output_power_curve.xData) == 0
        w.output_power_btn.click()
        assert w.output_power_axis.isVisible()
    assert len(w.plot_widget.scene().items()) == scene_count


def test_enabled_output_power_is_reported_in_crosshair_only_for_current_scan(shared_plot):
    w, first = shared_plot, _scan(values=(1.2, 1.3, 1.4))
    w.set_measurement(first)
    w.freeze_current_trace()
    w.set_measurement(_scan(values=(0.1, -1.25, 0.2)))
    assert not any("Laser output" in line for line in _cursor(w, 1550.1))
    w.output_power_btn.click()
    lines = _cursor(w, 1550.1)
    assert "Det 1: -40.00 dB" in lines and "Laser output: -1.25 dBm" in lines
    assert sum(line.startswith("Laser output:") for line in lines) == 1
    assert w.reference_measurement is first and "Reference @ 1550.100 nm:" in lines
    w.output_power_btn.click()
    assert not any("Laser output" in line for line in _cursor(w, 1550.1))


def test_imported_scan_uses_same_toggle_and_legacy_scan_disables_it(shared_plot, tmp_path):
    w = shared_plot
    imported = load_scan(save_scan_fixture(tmp_path, "powered.csv", _scan(values=(0.1, 0.2, 0.3))))
    assert w.set_imported_scan(imported) and w.output_power_btn.isEnabled() and not w.save_btn.isEnabled()
    w.output_power_btn.click()
    assert w.output_power_curve is not None and w.output_power_viewbox is not None
    _EQ(w.output_power_curve.yData, [0.1, 0.2, 0.3])
    assert "Laser output: 0.20 dBm" in _cursor(w, 1550.1)
    w.set_imported_scan(load_scan(save_scan_fixture(tmp_path, "legacy.csv", _scan(values=None))))
    _assert_power_hidden(w)
    assert w.output_power_viewbox is not None and not w.output_power_viewbox.isVisible()
    assert not any("Laser output" in line for line in _cursor(w, 1550.1))


def test_missing_or_nonfinite_output_power_is_safe_and_does_not_mutate_acquisition(shared_plot):
    w = shared_plot
    data = _scan(values=(np.nan, 0.5, np.inf))
    w.set_measurement(data)
    w.output_power_btn.click()
    assert w.output_power_curve is not None
    assert w.output_power_curve.opts["connect"] == "finite"
    assert w.output_power_axis.autoSIPrefix is False
    finite_mask = np.isfinite(w.output_power_curve.xData) & np.isfinite(w.output_power_curve.yData)
    _EQ(w.output_power_curve.xData[finite_mask], [1550.1])
    _EQ(w.output_power_curve.yData[finite_mask], [0.5])
    assert "Laser output: n/a" in _cursor(w, 1550.0) and "Laser output: 0.50 dBm" in _cursor(w, 1550.1)
    assert np.isnan(data.laser_output_power_dbm[0]) and np.isposinf(data.laser_output_power_dbm[2])
    w.set_measurement(_scan(values=(np.nan, np.inf, -np.inf)))
    _assert_power_hidden(w)
    w.set_measurement(data)
    w.output_power_btn.click()
    assert w.output_power_axis.isVisible()
    assert w.update_plot(np.array([1550.0, 1550.1]), np.array([-20.0, -21.0]))
    _assert_power_hidden(w)
    w.set_measurement(data)
    w.output_power_btn.click()
    w.clear_plot()
    assert w.output_power_curve is not None
    _assert_power_hidden(w)
    assert w.output_power_curve.xData is None or not len(w.output_power_curve.xData)


def test_toggle_preserves_user_visibility_across_powered_scans_and_leaves_frozen_data_untouched(shared_plot):
    w, first, second = shared_plot, _scan(values=(0.1, 0.2, 0.3)), _scan(values=(0.4, 0.5, 0.6))
    w.set_measurement(first)
    w.freeze_current_trace()
    w.output_power_btn.click()
    w.set_measurement(second)
    assert w.output_power_btn.isChecked() and w.output_power_curve is not None
    _EQ(w.output_power_curve.yData, [0.4, 0.5, 0.6])
    assert w.reference_measurement is first and set(w.reference_detector_plot_items) == {Detector.DE_1}
    assert w.current_measurement is second

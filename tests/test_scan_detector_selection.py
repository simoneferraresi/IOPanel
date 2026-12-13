import threading

import numpy as np
import pytest

from hardware.ct400_types import Detector, Enable
from hardware.dummy_ct400 import DummyCT400
from logic.scan_settings import ScanSettings
from tests.qt_helpers import close_and_delete_widget, make_in_memory_config, reset_ct400_panel, reset_plot_widget
from ui.control_panel import CT400ControlPanel, HistogramControlPanel
from ui.plot_widgets import PlotWidget


@pytest.fixture(scope="module")
def module_scan_panel(qapp):
    panel = CT400ControlPanel(ScanSettings(), DummyCT400(scan_duration=0), make_in_memory_config())
    try:
        yield panel
    finally:
        close_and_delete_widget(panel, qapp)


@pytest.fixture
def scan_panel(module_scan_panel: CT400ControlPanel):
    reset_ct400_panel(module_scan_panel)
    try:
        yield module_scan_panel
    finally:
        reset_ct400_panel(module_scan_panel)


@pytest.mark.parametrize(
    ("selected", "expected"),
    [
        ((), (Detector.DE_1,)),
        ((Detector.DE_3,), (Detector.DE_1, Detector.DE_3)),
        ((Detector.DE_2, Detector.DE_4), (Detector.DE_1, Detector.DE_2, Detector.DE_4)),
        ((Detector.DE_2, Detector.DE_3, Detector.DE_4), (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)),
    ],
)
def test_scan_detector_selection_is_identity_based_ordered_and_excludes_de5(scan_panel, selected, expected):
    for detector in (Detector.DE_2, Detector.DE_3, Detector.DE_4):
        scan_panel.scan_detector_cbs[detector].setChecked(detector in selected)
    assert scan_panel._selected_scan_detectors() == expected
    assert Detector.DE_5 not in scan_panel._selected_scan_detectors()


def test_scan_detector_controls_have_required_defaults_and_connection_states(scan_panel):
    cbs = scan_panel.scan_detector_cbs
    opt = (Detector.DE_2, Detector.DE_3, Detector.DE_4)
    assert tuple(cbs) == (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)
    assert [cb.text() for cb in cbs.values()] == ["Det 1", "Det 2", "Det 3", "Det 4"]
    assert [cb.isChecked() for cb in cbs.values()] == [True, False, False, False]
    assert not cbs[Detector.DE_1].isEnabled() and all(cbs[d].isEnabled() for d in opt)

    scan_panel.on_instrument_connected(False)
    assert all(not cbs[d].isEnabled() for d in cbs) and cbs[Detector.DE_1].isChecked()
    scan_panel.on_instrument_connected(True)
    assert (
        not cbs[Detector.DE_1].isEnabled() and cbs[Detector.DE_1].isChecked() and all(cbs[d].isEnabled() for d in opt)
    )

    scan_panel.set_ct400_operation_state("MONITORING")
    assert all(not cbs[d].isEnabled() for d in cbs)
    scan_panel.set_ct400_operation_state("IDLE")
    assert all(cbs[d].isEnabled() for d in opt)


def test_scan_and_monitor_detector_preferences_are_independent(qtbot, scan_panel):
    monitor = HistogramControlPanel(None, make_in_memory_config())
    qtbot.addWidget(monitor)
    try:
        scan_panel.scan_detector_cbs[Detector.DE_3].setChecked(True)
        assert [cb.isChecked() for cb in monitor.detector_cbs] == [True, True, True, True]
        monitor.detector_cbs[1].setChecked(False)
        assert not scan_panel.scan_detector_cbs[Detector.DE_2].isChecked()
        assert scan_panel.scan_detector_cbs[Detector.DE_3].isChecked()
    finally:
        monitor.cleanup_worker_thread()


def test_simulated_scan_freezes_detector_selection_and_applies_one_array_write(qtbot, scan_panel):
    p, device = scan_panel, scan_panel.ct400
    assert isinstance(device, DummyCT400)
    gate = threading.Event()
    device._wait_gate = gate
    writes, requests, measurements = [], [], []
    orig_data = device.get_data_points
    device.set_detector_array = lambda *flags: writes.append(flags)
    device.get_data_points = lambda dets: (requests.append(tuple(dets)), orig_data(dets))[1]
    p.scan_data_ready.connect(measurements.append)

    for d in (Detector.DE_2, Detector.DE_3, Detector.DE_4):
        p.scan_detector_cbs[d].setChecked(True)
    p.scan_detector_cbs[Detector.DE_2].setChecked(False)
    p.scan_detector_cbs[Detector.DE_4].setChecked(False)
    assert writes == []

    plot = PlotWidget(ScanSettings())
    qtbot.addWidget(plot)
    try:
        p._start_scan()
        qtbot.waitUntil(lambda: len(writes) == 1, timeout=2000)
        assert writes == [(Enable.DISABLE, Enable.ENABLE, Enable.DISABLE, Enable.DISABLE)]
        assert all(not p.scan_detector_cbs[d].isEnabled() for d in p.scan_detector_cbs)
        assert p.scan_detector_cbs[Detector.DE_1].isChecked()

        p.scan_detector_cbs[Detector.DE_2].setChecked(True)
        p.scan_detector_cbs[Detector.DE_3].setChecked(False)
        gate.set()
        qtbot.waitUntil(lambda: len(measurements) == 1 and not p.scanning, timeout=3000)

        first = measurements[0]
        assert (
            first.settings.detectors == (Detector.DE_1, Detector.DE_3) and first.detectors == first.settings.detectors
        )
        assert first.detector_data.shape == (2, len(first.wavelengths_nm))
        assert requests == [(Detector.DE_1, Detector.DE_3)] and len(writes) == 1
        assert p.scan_detector_cbs[Detector.DE_1].isChecked() and not p.scan_detector_cbs[Detector.DE_1].isEnabled()
        assert all(p.scan_detector_cbs[d].isEnabled() for d in (Detector.DE_2, Detector.DE_3, Detector.DE_4))

        assert plot.set_measurement(first)
        for d in (Detector.DE_1, Detector.DE_3):
            px, py = plot.detector_plot_items[d].getData()
            np.testing.assert_array_equal(px, first.wavelengths_nm)
            np.testing.assert_array_equal(py, first.detector_data[first.detectors.index(d)])

        gate.clear()
        p.scan_detector_cbs[Detector.DE_2].setChecked(True)
        p.scan_detector_cbs[Detector.DE_3].setChecked(False)
        p.scan_detector_cbs[Detector.DE_4].setChecked(True)
        p._start_scan()
        qtbot.waitUntil(lambda: len(writes) == 2, timeout=2000)
        assert writes[1] == (Enable.ENABLE, Enable.DISABLE, Enable.ENABLE, Enable.DISABLE)
        gate.set()
        qtbot.waitUntil(lambda: len(measurements) == 2 and not p.scanning, timeout=3000)

        second = measurements[1]
        assert second.settings.detectors == (Detector.DE_1, Detector.DE_2, Detector.DE_4)
        assert second.detectors == second.settings.detectors and requests[1] == (
            Detector.DE_1,
            Detector.DE_2,
            Detector.DE_4,
        )
        assert len(writes) == 2
        reset_plot_widget(plot)
    finally:
        gate.set()
        p.scan_data_ready.disconnect(measurements.append)
        if p.scanning and p.scan_thread is not None:
            qtbot.waitUntil(lambda: not p.scanning, timeout=3000)

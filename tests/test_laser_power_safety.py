"""Regression tests for CT400 laser power safety, locale-safe validators, and disable paths (PR-02)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QLocale
from PySide6.QtGui import QValidator
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from config_model import AppConfig
from hardware.alignment_worker import AlignmentSettings, AlignmentWorker, MappingSettings
from hardware.ct400_types import Enable, LaserInput
from hardware.dummy_ct400 import DummyCT400
from logic.laser_power import DEFAULT_MAX_LASER_POWER_MW, DEFAULT_MIN_LASER_POWER_MW, format_wavelength_nm
from logic.scan_settings import ScanSettings
from tests.qt_helpers import build_test_mainwindow, cleanup_module_widget, native_window_roots
from ui.alignment_panel import AlignmentPanel
from ui.camera_widgets import ParameterControl, ParameterControlSpec
from ui.control_panel import (
    CT400ConnectionWorker,
    CT400ControlPanel,
    HistogramControlPanel,
    ScanRequest,
    ScanWorker,
)


class _RecordingCT400(DummyCT400):
    def __init__(self) -> None:
        super().__init__(scan_duration=0.0)
        self.recorded_set_scans: list[tuple[float, float, float]] = []
        self.recorded_cmd_lasers: list[tuple[LaserInput, Enable, float, float]] = []

    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        self.recorded_set_scans.append((laser_power, min_wavelength, max_wavelength))
        super().set_scan(laser_power, min_wavelength, max_wavelength)

    def cmd_laser(self, laser_input: LaserInput, enable: Enable, wavelength: float, power: float) -> None:
        self.recorded_cmd_lasers.append((laser_input, enable, wavelength, power))
        super().cmd_laser(laser_input, enable, wavelength, power)


def _shutdown_histogram_panel(qtbot, panel: HistogramControlPanel) -> None:
    if panel._monitor_stop_pending:
        qtbot.waitUntil(lambda: not panel._monitor_stop_pending, timeout=3000)
    panel.cleanup_worker_thread()
    qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)


@pytest.fixture(scope="module")
def shared_safety_panels(qapp):
    prev = native_window_roots(qapp)
    cfg = AppConfig(instruments={"ct400_backend": "simulation"})
    scan_panel = CT400ControlPanel(ScanSettings(), None, cfg)
    align_panel = AlignmentPanel(None, None, None, config=cfg)
    try:
        yield scan_panel, align_panel
    finally:
        cleanup_module_widget(scan_panel, qapp, prev)
        cleanup_module_widget(align_panel, qapp, prev)


def test_gui_unit_toggle_bounds_and_high_precision_config_defaults(qtbot, monkeypatch, tmp_path, shared_safety_panels):
    scan_panel, _align = shared_safety_panels
    # Out-of-range inputs stay unacceptable across unit toggle.
    for val, src, dst in (("0.09999", "mW", "dBm"), ("16.98972", "dBm", "mW")):
        scan_panel.set_laser_power_input(val, src)
        assert scan_panel.laser_power.hasAcceptableInput() is False
        scan_panel.power_unit.setCurrentText(dst)
        assert scan_panel.laser_power.hasAcceptableInput() is False

    # High-precision valid config defaults load Acceptable across standalone panels (both units) & MainWindow.
    for idx, (power_value, power_unit) in enumerate((("16.9897", "dBm"), ("0.1234", "mW"))):
        cfg = AppConfig.from_ini_dict(
            {
                "Instruments": {"ct400_backend": "simulation"},
                "ScanDefaults": {
                    "start_wavelength_nm": "1550.1234",
                    "end_wavelength_nm": "1560.5678",
                    "safe_parking_wavelength": "1550.1234",
                    "laser_power": power_value,
                    "power_unit": power_unit,
                },
                "HistogramDefaults": {
                    "wavelength_nm": "1550.1234",
                    "laser_power": power_value,
                    "power_unit": power_unit,
                },
            }
        )
        sp = CT400ControlPanel(ScanSettings(), None, cfg)
        hp = HistogramControlPanel(None, cfg)
        ap = AlignmentPanel(None, None, None, config=cfg)
        qtbot.addWidget(sp)
        qtbot.addWidget(hp)
        qtbot.addWidget(ap)
        try:
            assert (
                sp.initial_wl.hasAcceptableInput()
                and sp.final_wl.hasAcceptableInput()
                and sp.laser_power.hasAcceptableInput()
            )
            assert DEFAULT_MIN_LASER_POWER_MW <= sp._get_laser_power_mw() <= DEFAULT_MAX_LASER_POWER_MW
            assert hp.wavelength_input.hasAcceptableInput() and hp.laser_power.hasAcceptableInput()
            assert DEFAULT_MIN_LASER_POWER_MW <= hp._get_laser_power_mw() <= DEFAULT_MAX_LASER_POWER_MW
            assert ap.wavelength_input.hasAcceptableInput() and ap.power_input.hasAcceptableInput()
            assert DEFAULT_MIN_LASER_POWER_MW <= ap._get_laser_power_mw() <= DEFAULT_MAX_LASER_POWER_MW
            assert ap._alignment_settings().laser_wavelength_nm == pytest.approx(1550.123)
        finally:
            _shutdown_histogram_panel(qtbot, hp)

        if idx == 0:
            window = build_test_mainwindow(
                qtbot,
                monkeypatch,
                config=cfg,
                settings_path=tmp_path / "hp.ini",
                stub_histogram=True,
                stub_log_console=True,
                stub_monitor_thread=True,
            )
            try:
                assert (
                    window.histogram_control.wavelength_input.hasAcceptableInput()
                    and window.histogram_control.laser_power.hasAcceptableInput()
                )
                assert (
                    window.control_panel.initial_wl.hasAcceptableInput()
                    and window.control_panel.final_wl.hasAcceptableInput()
                    and window.control_panel.laser_power.hasAcceptableInput()
                )
                assert (
                    window.alignment_tab.wavelength_input.hasAcceptableInput()
                    and window.alignment_tab.power_input.hasAcceptableInput()
                )
                assert format_wavelength_nm(1550.1234) == "1550.123"
            finally:
                window.close()
                qtbot.waitUntil(lambda w=window: w._shutdown_complete, timeout=3000)


def test_panels_negative_dbm_unit_toggle_and_hazardous_input_rejection(qtbot, monkeypatch, shared_safety_panels):
    dialogs: list[object] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a: dialogs.append(a) or QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: dialogs.append(a) or QMessageBox.StandardButton.Ok)

    cfg = AppConfig.from_ini_dict(
        {
            "Instruments": {"ct400_backend": "simulation"},
            "ScanDefaults": {"laser_power": "-10.0", "power_unit": "dBm", "safe_parking_wavelength": "1530.0"},
            "HistogramDefaults": {"wavelength_nm": "1550.0", "laser_power": "-10.0", "power_unit": "dBm"},
        }
    )
    spy = _RecordingCT400()
    sp = CT400ControlPanel(ScanSettings(), spy, cfg)
    hp = HistogramControlPanel(spy, cfg)
    ap = AlignmentPanel(None, None, None, config=cfg)
    qtbot.addWidget(sp)
    qtbot.addWidget(hp)
    qtbot.addWidget(ap)

    try:
        # Initial dBm bounds & typing "-10" in dBm yields 0.1 mW (never 10 mW).
        assert sp.power_unit.currentText() == hp.power_unit.currentText() == ap.power_unit_combo.currentText() == "dBm"
        assert sp.laser_power.validator().bottom() == pytest.approx(-10.0)
        assert hp.laser_power.validator().bottom() == pytest.approx(-10.0)
        hp.laser_power.clear()
        QTest.keyClicks(hp.laser_power, "-10")
        hp.wavelength_input.setText("1550.0")
        assert hp.laser_power.text() == "-10" and hp.laser_power.hasAcceptableInput()
        assert hp._get_laser_power_mw() == pytest.approx(0.1) and hp._apply_monitoring_settings() is True
        assert spy.recorded_cmd_lasers[-1][3] == pytest.approx(0.1)

        # Unit toggle 20 mW -> dBm & 50 mW -> dBm preserves physical power & stays <= cap.
        for panel_obj, unit_box, edit in (
            (sp, sp.power_unit, sp.laser_power),
            (ap, ap.power_unit_combo, ap.power_input),
        ):
            unit_box.setCurrentText("mW")
            edit.setText("20")
            unit_box.setCurrentText("dBm")
            assert panel_obj._get_laser_power_mw() == pytest.approx(20.0, rel=1e-3)
        sp.power_unit.setCurrentText("mW")
        sp.laser_power.setText("50")
        sp.power_unit.setCurrentText("dBm")
        assert sp.laser_power.hasAcceptableInput() and sp._get_laser_power_mw() <= DEFAULT_MAX_LASER_POWER_MW

        # Scan panel rejects hazardous & non-finite inputs.
        spy.recorded_cmd_lasers.clear()
        for sw, ew, p_txt, p_unit in (
            ("nan", "1560.0", "1.0", "mW"),
            ("1550.0", "nan", "1.0", "mW"),
            ("1700", "1710", "1.0", "mW"),
            ("15", "1560.0", "1.0", "mW"),
            ("1560.0", "1550.0", "1.0", "mW"),
            ("1550.0", "1560.0", "-5.0", "mW"),
            ("1550.0", "1560.0", "50", "dBm"),
            ("1550.0", "1560.0", "500", "mW"),
            ("1550.0", "1560.0", "nan", "mW"),
            ("1550.0", "1560.0", "1,5", "mW"),
        ):
            dialogs.clear()
            sp.initial_wl.setText(sw)
            sp.final_wl.setText(ew)
            sp.resolution.setText("10")
            sp.motor_speed.setText("10")
            sp.set_laser_power_input(p_txt, p_unit)
            sp._start_scan()
            assert (
                not sp.scanning
                and sp.scan_thread is None
                and spy.recorded_set_scans == []
                and spy.recorded_cmd_lasers == []
                and dialogs
            )

        # Monitor panel rejects hazardous & non-finite inputs.
        for wl, p_txt, p_unit in (
            ("1550.0", "50", "dBm"),
            ("1550.0", "60", "mW"),
            ("1550.0", "500", "mW"),
            ("1550.0", "-5.0", "mW"),
            ("1550.0", "nan", "mW"),
            ("1550.0", "1,5", "mW"),
            ("1700", "1.0", "mW"),
            ("15", "1.0", "mW"),
            ("nan", "1.0", "mW"),
        ):
            dialogs.clear()
            hp.wavelength_input.setText(wl)
            hp.set_laser_power_input(p_txt, p_unit)
            assert hp._apply_monitoring_settings() is False and spy.recorded_cmd_lasers == [] and dialogs

        # Alignment panel negative dBm, settings rejection, toggle_mapping rejection & worker _prepare_laser/_shutdown_laser.
        ap.set_hardware_ready(True)
        ap.power_unit_combo.setCurrentText("dBm")
        ap.power_input.clear()
        QTest.keyClicks(ap.power_input, "-10")
        ap.wavelength_input.setText("1550.0")
        assert ap._get_laser_power_mw() == pytest.approx(0.1) and ap._alignment_settings().power_unit == "dBm"
        ap.wavelength_input.setText("1700")
        with pytest.raises(ValueError):
            ap._alignment_settings()
        ap.wavelength_input.setText("1550.0")
        ap.set_laser_power_input("50", "dBm")
        with pytest.raises(ValueError):
            ap._alignment_settings()

        map_reqs: list[object] = []
        ap.start_mapping_requested.connect(map_reqs.append)
        ap._can_start_operation = lambda: True  # type: ignore[method-assign]
        dialogs.clear()
        for bad_wl, bad_p, bad_u in (
            ("1700", "1.0", "mW"),
            ("nan", "1.0", "mW"),
            ("1550.0", "50", "dBm"),
            ("1550.0", "-5.0", "mW"),
            ("1550.0", "nan", "mW"),
            ("1550.0", "1,5", "mW"),
        ):
            ap.wavelength_input.setText(bad_wl)
            ap.set_laser_power_input(bad_p, bad_u)
            ap.map_button.setChecked(True)
            ap.toggle_mapping(True)
            assert not ap.map_button.isChecked()
        assert map_reqs == [] and len(dialogs) == 6

        worker = AlignmentWorker(spy, None, None, config=cfg)  # type: ignore[arg-type]
        for bad_s in (
            AlignmentSettings(1550.0, 50.0, "dBm", 1, 1, 100.0, 1, "butt"),
            AlignmentSettings(1700.0, 1.0, "mW", 1, 1, 100.0, 1, "butt"),
            AlignmentSettings(float("nan"), 1.0, "mW", 1, 1, 100.0, 1, "butt"),
            AlignmentSettings(1550.0, -5.0, "mW", 1, 1, 100.0, 1, "butt"),
            MappingSettings(1550.0, 1.0, "W", 1, -100, 100, 50, -100, 100, 50, 1, "left"),
        ):
            with pytest.raises(ValueError):
                worker._prepare_laser(bad_s)
        assert spy.recorded_cmd_lasers == []
        worker._shutdown_laser(AlignmentSettings(1565.0, 20.0, "mW", 2, 1, 100.0, 1, "butt"))
        assert spy.recorded_cmd_lasers == [(LaserInput.LI_2, Enable.DISABLE, 1530.0, pytest.approx(0.1))]
        worker.deleteLater()
    finally:
        _shutdown_histogram_panel(qtbot, hp)


def test_c_locale_enforced_under_italian_default_locale_across_all_panels(qtbot):
    previous_locale = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.Italian, QLocale.Country.Italy))
    try:
        cfg = AppConfig(instruments={"ct400_backend": "simulation"})
        sp = CT400ControlPanel(ScanSettings(), None, cfg)
        hp = HistogramControlPanel(None, cfg)
        ap = AlignmentPanel(None, None, None, config=cfg)
        cam_param = ParameterControl(ParameterControlSpec("Exposure", 0.0, 100.0, 10.0, decimals=2))
        for w in (sp, hp, ap, cam_param):
            qtbot.addWidget(w)
        try:
            for field, valid_dot, invalid_comma in (
                (sp.laser_power, "1.5", "1,5"),
                (sp.initial_wl, "1550.5", "1550,5"),
                (sp.final_wl, "1555.5", "1555,5"),
                (hp.laser_power, "1.5", "1,5"),
                (hp.wavelength_input, "1550.5", "1550,5"),
                (ap.power_input, "1.5", "1,5"),
                (ap.wavelength_input, "1550.5", "1550,5"),
                (cam_param.edit, "12.5", "12,5"),
            ):
                validator = field.validator()
                assert validator is not None and validator.locale().decimalPoint() == "."
                assert validator.validate(valid_dot, len(valid_dot))[0] == QValidator.State.Acceptable
                assert validator.validate(invalid_comma, len(invalid_comma))[0] == QValidator.State.Invalid

            for bad_txt in ("12,5", "nan"):
                cam_param.edit.setText(bad_txt)
                cam_param._handle_edit_change()
                assert cam_param.value() == pytest.approx(10.0)
        finally:
            _shutdown_histogram_panel(qtbot, hp)
    finally:
        QLocale.setDefault(previous_locale)


def test_disable_paths_and_connection_worker_fail_closed(qtbot, monkeypatch, tmp_path):
    cfg = AppConfig.from_ini_dict(
        {
            "Instruments": {"ct400_backend": "simulation"},
            "ScanDefaults": {
                "laser_power": "-10.0",
                "power_unit": "dBm",
                "safe_parking_wavelength": "1530.0",
                "input_port": "2",
            },
            "HistogramDefaults": {
                "wavelength_nm": "1550.0",
                "laser_power": "-10.0",
                "power_unit": "dBm",
                "input_port": "2",
            },
        }
    )

    # 1. AlignmentWorker without config never sends out-of-band wavelength on disable.
    spy_nc = _RecordingCT400()
    fake_p = SimpleNamespace(get_voltage=lambda _ax: 5.0)
    w_nc = AlignmentWorker(spy_nc, fake_p, fake_p, config=None)  # type: ignore[arg-type]
    statuses: list[str] = []
    w_nc.alignment_finished.connect(lambda st, *_r: statuses.append(st))
    w_nc.begin_operation()
    w_nc.run_alignment(AlignmentSettings(999999.0, 1.0, "mW", 1, 1, 100.0, 1, "butt"))
    assert len(statuses) == 1 and statuses[0].startswith("Error:")
    assert not any(c[1] is Enable.ENABLE for c in spy_nc.recorded_cmd_lasers)
    assert [c for c in spy_nc.recorded_cmd_lasers if c[1] is Enable.DISABLE] == [
        (LaserInput.LI_1, Enable.DISABLE, 1550.0, pytest.approx(1.0))
    ]
    w_nc.deleteLater()

    # 2. CT400ConnectionWorker disconnect & fail-closed on unknown tunics_laser_type.
    conn_calls: list[dict] = []
    CT400ConnectionWorker(
        SimpleNamespace(cmd_laser=lambda **kw: conn_calls.append(kw)), cfg, connect=False, laser_input=LaserInput.LI_2
    ).run()  # type: ignore[arg-type]
    assert conn_calls == [
        {"laser_input": LaserInput.LI_2, "enable": Enable.DISABLE, "wavelength": 1530.0, "power": pytest.approx(0.1)}
    ]

    bad_cfg = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    bad_cfg.instruments.tunics_laser_type = "LS_TunicsT100S_HP"
    set_calls, fail_msgs = [], []
    bad_cw = CT400ConnectionWorker(
        SimpleNamespace(set_laser=lambda **kw: set_calls.append(kw)), bad_cfg, connect=True, laser_input=LaserInput.LI_1
    )  # type: ignore[arg-type]
    bad_cw.signals.connection_failed.connect(lambda msg, _t, _d: fail_msgs.append(msg))
    bad_cw.run()
    assert set_calls == [] and len(fail_msgs) == 1 and "Unknown tunics_laser_type" in fail_msgs[0]

    # 3. ScanWorker, HistogramControlPanel, and MainWindow disable paths & non-double-conversion of dBm defaults.
    spy = _RecordingCT400()
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=cfg,
        settings_path=tmp_path / "dis.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
    )
    try:
        assert (
            window.histogram_control.power_unit.currentText() == "dBm"
            and window.histogram_control.laser_power.text() == "-10"
            and window.histogram_control.laser_power.hasAcceptableInput()
        )
        assert (
            window.control_panel.power_unit.currentText() == "dBm"
            and window.control_panel.laser_power.text() == "-10"
            and window.control_panel.laser_power.hasAcceptableInput()
        )

        sp = window.control_panel
        sp.set_instrument(spy, simulated=True)
        sp.initial_wl.setText("1550.0")
        sp.final_wl.setText("1551.0")
        sp.resolution.setText("100")
        sp.motor_speed.setText("10")
        sp.set_laser_power_input("-10", "dBm")
        sp._start_scan()
        qtbot.waitUntil(lambda: not sp.scanning and sp.scan_thread is None, timeout=3000)
        disables = [c for c in spy.recorded_cmd_lasers if c[1] is Enable.DISABLE]
        assert len(disables) == 2 and all(wl == 1530.0 and p == pytest.approx(0.1) for _i, _e, wl, p in disables)
        with pytest.raises(ValueError):
            ScanWorker(
                spy,
                ScanRequest(1550.0, 1551.0, 10, 1.0, LaserInput.LI_1, disable_wl=1530.0, disable_power=-10.0),
            )

        spy2 = _RecordingCT400()
        window.histogram_control.set_instrument(spy2, simulated=True)
        assert window.histogram_control._perform_laser_disable() is True
        assert spy2.recorded_cmd_lasers[-1] == (LaserInput.LI_2, Enable.DISABLE, 1530.0, pytest.approx(0.1))

        shutdown_calls: list[dict] = []
        window.ct400_device = SimpleNamespace(cmd_laser=lambda **kw: shutdown_calls.append(kw))  # type: ignore[assignment]
        window._ct400_cleanup_laser_input = LaserInput.LI_2
        assert window._disable_configured_ct400_input_for_shutdown() is True
        assert shutdown_calls == [
            {
                "laser_input": LaserInput.LI_2,
                "enable": Enable.DISABLE,
                "wavelength": 1530.0,
                "power": pytest.approx(0.1),
            }
        ]
    finally:
        window.ct400_device = None
        window._ct400_cleanup_laser_input = None
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)

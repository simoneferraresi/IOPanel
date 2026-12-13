"""Regression tests for CT400 laser power safety, locale-safe validators, and disable paths."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QLocale, QSettings
from PySide6.QtGui import QValidator
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from app_settings import AppSettings
from config_model import AppConfig
from hardware.alignment_worker import AlignmentSettings, AlignmentWorker, MappingSettings
from hardware.ct400 import CT400
from hardware.ct400_types import Enable, LaserInput, LaserSource
from hardware.dummy_ct400 import DummyCT400
from logic.laser_power import (
    DEFAULT_MAX_LASER_POWER_MW,
    DEFAULT_MIN_LASER_POWER_MW,
    convert_display_power_text,
    dbm_to_mw,
    format_power_for_unit,
    format_wavelength_nm,
    laser_power_to_mw,
    parse_laser_power_mw,
    resolve_laser_source,
    resolve_safe_disable_parameters,
    validate_laser_power_mw,
)
from logic.scan_settings import ScanSettings
from ui.alignment_panel import AlignmentPanel
from ui.camera_widgets import ParameterControl
from ui.control_panel import (
    CT400ConnectionWorker,
    CT400ControlPanel,
    HistogramControlPanel,
    ScanWorker,
)
from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog
from ui.main_window import MainWindow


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


# ---------------------------------------------------------------------------
# Pure-Python logic/laser_power.py tests
# ---------------------------------------------------------------------------


def test_laser_power_conversion_and_bounds():
    assert parse_laser_power_mw("-10", "dBm") == pytest.approx(0.1)
    assert parse_laser_power_mw("0", "dBm") == pytest.approx(1.0)
    assert parse_laser_power_mw("10", "dBm") == pytest.approx(10.0)
    assert parse_laser_power_mw("16.989", "dBm") <= DEFAULT_MAX_LASER_POWER_MW
    assert parse_laser_power_mw("0.1", "mW") == pytest.approx(0.1)
    assert parse_laser_power_mw("50.0", "mW") == pytest.approx(50.0)

    for text, unit in (
        ("50", "dBm"),
        ("16.99", "dBm"),
        ("-10.1", "dBm"),
        ("5000", "dBm"),
        ("0", "mW"),
        ("-5.0", "mW"),
        ("50.1", "mW"),
        ("500", "mW"),
        ("nan", "mW"),
        ("inf", "dBm"),
        ("-inf", "mW"),
        ("1,5", "mW"),
        ("1_0", "mW"),
        ("1.0", "W"),
        ("1.0", "dbm"),
        ("", "mW"),
    ):
        with pytest.raises(ValueError):
            parse_laser_power_mw(text, unit)

    with pytest.raises(TypeError):
        laser_power_to_mw(True, "mW")  # type: ignore[arg-type]


def test_display_unit_conversion_preserves_power_and_bounds():
    converted_20 = convert_display_power_text("20", "mW", "dBm")
    assert converted_20 is not None
    assert parse_laser_power_mw(converted_20, "dBm") == pytest.approx(20.0, rel=1e-3)
    round_trip = convert_display_power_text(converted_20, "dBm", "mW")
    assert round_trip is not None
    assert parse_laser_power_mw(round_trip, "mW") == pytest.approx(20.0, rel=1e-3)

    # Upper cap (50 mW) must never round above 50.0 mW in dBm display form.
    converted_50 = convert_display_power_text("50", "mW", "dBm")
    assert converted_50 is not None
    assert parse_laser_power_mw(converted_50, "dBm") <= DEFAULT_MAX_LASER_POWER_MW
    assert parse_laser_power_mw(converted_50, "dBm") == pytest.approx(50.0, rel=1e-3)

    # Lower cap (-10 dBm = 0.1 mW) round-trips cleanly.
    assert convert_display_power_text("0.1", "mW", "dBm") == "-10"
    assert convert_display_power_text("-10", "dBm", "mW") == "0.1"
    assert format_power_for_unit(1.0, "dBm") == "0"

    # Negative mW must clear rather than becoming a valid negative dBm!
    assert convert_display_power_text("-5.0", "mW", "dBm") == ""
    # Below-min positive mW stays below-min in dBm rather than jumping into valid range.
    below_min_dbm = convert_display_power_text("0.05", "mW", "dBm")
    assert below_min_dbm is not None
    with pytest.raises(ValueError):
        parse_laser_power_mw(below_min_dbm, "dBm")


def test_format_power_for_unit_narrow_bounds_and_high_decimals_terminate_within_cap():
    # Narrow bounds (min_mw == max_mw == 50.0): upper safety cap <= max_mw must always win.
    narrow = format_power_for_unit(50.0, "dBm", decimals=3, min_mw=50.0, max_mw=50.0)
    assert narrow == "16.989"
    assert dbm_to_mw(float(narrow)) <= 50.0

    # High decimals (>= 17) where 10**-decimals < float ULP must terminate cleanly within cap.
    for decimals in (17, 20, 25):
        formatted = format_power_for_unit(0.101, "dBm", decimals=decimals, min_mw=0.1, max_mw=0.101)
        assert dbm_to_mw(float(formatted)) <= 0.101
        formatted_narrow = format_power_for_unit(0.101, "dBm", decimals=decimals, min_mw=0.101, max_mw=0.101)
        assert dbm_to_mw(float(formatted_narrow)) <= 0.101


def test_convert_display_power_text_never_promotes_out_of_range_values_into_valid_bounds(qtbot):
    # Pure-Python outward rounding guarantees invalid inputs remain invalid in target unit.
    low_to_dbm = convert_display_power_text("0.09999", "mW", "dBm")
    assert low_to_dbm is not None
    with pytest.raises(ValueError):
        parse_laser_power_mw(low_to_dbm, "dBm")

    high_to_mw = convert_display_power_text("16.98972", "dBm", "mW")
    assert high_to_mw is not None
    with pytest.raises(ValueError):
        parse_laser_power_mw(high_to_mw, "mW")

    high_mw_to_dbm = convert_display_power_text("50.0001", "mW", "dBm")
    assert high_mw_to_dbm is not None
    with pytest.raises(ValueError):
        parse_laser_power_mw(high_mw_to_dbm, "dBm")

    low_dbm_to_mw = convert_display_power_text("-10.0001", "dBm", "mW")
    assert low_dbm_to_mw is not None
    with pytest.raises(ValueError):
        parse_laser_power_mw(low_dbm_to_mw, "mW")

    # End-to-end GUI unit toggle also keeps out-of-range inputs unacceptable.
    panel = CT400ControlPanel(ScanSettings(), None, AppConfig(instruments={"ct400_backend": "simulation"}))
    qtbot.addWidget(panel)
    panel.set_laser_power_input("0.09999", "mW")
    assert panel.laser_power.hasAcceptableInput() is False
    panel.power_unit.setCurrentText("dBm")
    assert panel.laser_power.hasAcceptableInput() is False

    panel.set_laser_power_input("16.98972", "dBm")
    assert panel.laser_power.hasAcceptableInput() is False
    panel.power_unit.setCurrentText("mW")
    assert panel.laser_power.hasAcceptableInput() is False


@pytest.mark.parametrize(
    ("power_value", "power_unit"),
    [
        ("16.9897", "dBm"),
        ("0.1234", "mW"),
    ],
)
def test_high_precision_valid_config_defaults_load_with_acceptable_ui_validators(
    qtbot, monkeypatch, tmp_path, power_value, power_unit
):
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

    # Standalone panels load formatted defaults immediately with Acceptable validator state.
    scan_panel = CT400ControlPanel(ScanSettings(), None, cfg)
    hist_panel = HistogramControlPanel(None, cfg)
    align_panel = AlignmentPanel(None, None, None, config=cfg)
    qtbot.addWidget(scan_panel)
    qtbot.addWidget(hist_panel)
    qtbot.addWidget(align_panel)
    try:
        assert scan_panel.initial_wl.hasAcceptableInput() is True
        assert scan_panel.final_wl.hasAcceptableInput() is True
        assert scan_panel.laser_power.hasAcceptableInput() is True
        assert DEFAULT_MIN_LASER_POWER_MW <= scan_panel._get_laser_power_mw() <= DEFAULT_MAX_LASER_POWER_MW

        assert hist_panel.wavelength_input.hasAcceptableInput() is True
        assert hist_panel.laser_power.hasAcceptableInput() is True
        assert DEFAULT_MIN_LASER_POWER_MW <= hist_panel._get_laser_power_mw() <= DEFAULT_MAX_LASER_POWER_MW

        assert align_panel.wavelength_input.hasAcceptableInput() is True
        assert align_panel.power_input.hasAcceptableInput() is True
        assert DEFAULT_MIN_LASER_POWER_MW <= align_panel._get_laser_power_mw() <= DEFAULT_MAX_LASER_POWER_MW
        assert align_panel._alignment_settings().laser_wavelength_nm == pytest.approx(1550.123)
    finally:
        _shutdown_histogram_panel(qtbot, hist_panel)

    # MainWindow config loading also preserves Acceptable validator state across panels.
    monkeypatch.setattr(MainWindow, "_begin_lazy_init", lambda _self: None)
    settings = AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    window = MainWindow(cfg, settings=settings)
    qtbot.addWidget(window)
    try:
        assert window.histogram_control.wavelength_input.hasAcceptableInput() is True
        assert window.histogram_control.laser_power.hasAcceptableInput() is True
        assert window.control_panel.initial_wl.hasAcceptableInput() is True
        assert window.control_panel.final_wl.hasAcceptableInput() is True
        assert window.control_panel.laser_power.hasAcceptableInput() is True
        assert window.alignment_tab.wavelength_input.hasAcceptableInput() is True
        assert window.alignment_tab.power_input.hasAcceptableInput() is True
        assert format_wavelength_nm(1550.1234) == "1550.123"
    finally:
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)


def test_resolve_laser_source_fails_closed():
    for member in LaserSource:
        assert resolve_laser_source(member.name) is member

    for invalid in ("NON_EXISTENT_LASER", "LS_TunicsT100S_HP", "LS_Agilent ", ""):
        with pytest.raises(ValueError, match="Unknown tunics_laser_type"):
            resolve_laser_source(invalid)


def test_resolve_safe_disable_parameters_converts_dbm_and_uses_parking_wl():
    cfg = AppConfig.from_ini_dict(
        {
            "ScanDefaults": {
                "min_wavelength_nm": "1260.0",
                "max_wavelength_nm": "1360.0",
                "start_wavelength_nm": "1280.0",
                "end_wavelength_nm": "1320.0",
                "safe_parking_wavelength": "1310.0",
                "laser_power": "-10.0",
                "power_unit": "dBm",
            },
            "HistogramDefaults": {"wavelength_nm": "1310.0"},
        }
    )
    params = resolve_safe_disable_parameters(cfg.scan_defaults)
    assert params.wavelength_nm == 1310.0
    assert params.power_mw == pytest.approx(0.1)


def test_resolve_safe_disable_parameters_without_config_bounds_active_wavelength():
    # In-band active wavelength is preserved when no explicit ScanDefaults config is provided.
    in_band = resolve_safe_disable_parameters(None, active_wavelength_nm=1530.0)
    assert in_band.wavelength_nm == 1530.0
    assert in_band.power_mw == pytest.approx(1.0)

    # None, out-of-band, non-finite, negative, or bool values fall back safely to 1550.0 nm.
    for bad_wl in (None, 1700.0, 999999.0, float("nan"), float("inf"), -50.0, 0.0, True):
        fallback = resolve_safe_disable_parameters(None, active_wavelength_nm=bad_wl)  # type: ignore[arg-type]
        assert fallback.wavelength_nm == 1550.0
        assert fallback.power_mw == pytest.approx(1.0)


def test_alignment_worker_without_config_never_sends_out_of_band_wavelength_on_disable():
    spy = _RecordingCT400()
    fake_piezo = SimpleNamespace(get_voltage=lambda _axis: 5.0)
    worker = AlignmentWorker(spy, fake_piezo, fake_piezo, config=None)  # type: ignore[arg-type]
    finished_statuses = []
    worker.alignment_finished.connect(lambda status, *_rest: finished_statuses.append(status))
    worker.begin_operation()

    bad_settings = AlignmentSettings(999999.0, 1.0, "mW", 1, 1, 100.0, 1, "butt")
    worker.run_alignment(bad_settings)

    assert len(finished_statuses) == 1
    assert finished_statuses[0].startswith("Error:")
    assert not any(call[1] is Enable.ENABLE for call in spy.recorded_cmd_lasers)
    disable_calls = [call for call in spy.recorded_cmd_lasers if call[1] is Enable.DISABLE]
    assert disable_calls == [(LaserInput.LI_1, Enable.DISABLE, 1550.0, pytest.approx(1.0))]
    worker.deleteLater()


# ---------------------------------------------------------------------------
# Qt GUI: unit toggle, negative dBm, bounds rejection, and locale safety
# ---------------------------------------------------------------------------


def test_control_and_monitor_panels_allow_negative_dbm_and_convert_on_unit_toggle(qtbot, monkeypatch):
    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)

    cfg = AppConfig.from_ini_dict(
        {
            "Instruments": {"ct400_backend": "simulation"},
            "ScanDefaults": {"laser_power": "-10.0", "power_unit": "dBm", "safe_parking_wavelength": "1530.0"},
            "HistogramDefaults": {"wavelength_nm": "1550.0", "laser_power": "-10.0", "power_unit": "dBm"},
        }
    )
    spy = _RecordingCT400()
    scan_panel = CT400ControlPanel(ScanSettings(), spy, cfg)
    hist_panel = HistogramControlPanel(spy, cfg)
    qtbot.addWidget(scan_panel)
    qtbot.addWidget(hist_panel)

    try:
        # Initial validator bounds match initial dBm config immediately.
        assert scan_panel.power_unit.currentText() == "dBm"
        assert hist_panel.power_unit.currentText() == "dBm"
        assert scan_panel.laser_power.validator().bottom() == pytest.approx(-10.0)
        assert hist_panel.laser_power.validator().bottom() == pytest.approx(-10.0)

        # Typing "-10" in dBm mode yields -10 dBm = 0.1 mW (never +10 dBm = 10 mW!).
        hist_panel.laser_power.clear()
        QTest.keyClicks(hist_panel.laser_power, "-10")
        hist_panel.wavelength_input.setText("1550.0")
        assert hist_panel.laser_power.text() == "-10"
        assert hist_panel.laser_power.hasAcceptableInput() is True
        assert hist_panel._get_laser_power_mw() == pytest.approx(0.1)
        assert hist_panel._apply_monitoring_settings() is True
        assert spy.recorded_cmd_lasers[-1][3] == pytest.approx(0.1)

        # Toggling 20 mW <-> dBm preserves physical power (~20 mW, never 100 mW).
        scan_panel.power_unit.setCurrentText("mW")
        scan_panel.laser_power.setText("20")
        mw_before = scan_panel._get_laser_power_mw()
        scan_panel.power_unit.setCurrentText("dBm")
        mw_after = scan_panel._get_laser_power_mw()
        assert mw_before == pytest.approx(20.0)
        assert mw_after == pytest.approx(20.0, rel=1e-3)
        assert scan_panel.laser_power.hasAcceptableInput() is True

        # Toggling 50 mW -> dBm stays <= 50 mW and remains Acceptable.
        scan_panel.power_unit.setCurrentText("mW")
        scan_panel.laser_power.setText("50")
        scan_panel.power_unit.setCurrentText("dBm")
        assert scan_panel.laser_power.hasAcceptableInput() is True
        assert scan_panel._get_laser_power_mw() <= DEFAULT_MAX_LASER_POWER_MW
    finally:
        _shutdown_histogram_panel(qtbot, hist_panel)


@pytest.mark.parametrize(
    ("start_wl", "end_wl", "power_text", "power_unit"),
    [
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
    ],
)
def test_scan_panel_rejects_hazardous_and_non_finite_inputs(
    qtbot, monkeypatch, start_wl, end_wl, power_text, power_unit
):
    dialogs = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a: dialogs.append(a))
    spy = _RecordingCT400()
    panel = CT400ControlPanel(ScanSettings(), spy, AppConfig(instruments={"ct400_backend": "simulation"}))
    qtbot.addWidget(panel)

    panel.initial_wl.setText(start_wl)
    panel.final_wl.setText(end_wl)
    panel.resolution.setText("10")
    panel.motor_speed.setText("10")
    panel.set_laser_power_input(power_text, power_unit)

    panel._start_scan()

    assert panel.scanning is False
    assert panel.scan_thread is None
    assert spy.recorded_set_scans == []
    assert spy.recorded_cmd_lasers == []
    assert dialogs


@pytest.mark.parametrize(
    ("wavelength", "power_text", "power_unit"),
    [
        ("1550.0", "50", "dBm"),
        ("1550.0", "60", "mW"),
        ("1550.0", "500", "mW"),
        ("1550.0", "-5.0", "mW"),
        ("1550.0", "nan", "mW"),
        ("1550.0", "1,5", "mW"),
        ("1700", "1.0", "mW"),
        ("15", "1.0", "mW"),
        ("nan", "1.0", "mW"),
    ],
)
def test_monitor_panel_rejects_hazardous_and_non_finite_inputs(qtbot, monkeypatch, wavelength, power_text, power_unit):
    dialogs = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a: dialogs.append(a))
    spy = _RecordingCT400()
    panel = HistogramControlPanel(spy, AppConfig(instruments={"ct400_backend": "simulation"}))
    qtbot.addWidget(panel)

    try:
        panel.wavelength_input.setText(wavelength)
        panel.set_laser_power_input(power_text, power_unit)
        assert panel._apply_monitoring_settings() is False
        assert spy.recorded_cmd_lasers == []
        assert dialogs
    finally:
        _shutdown_histogram_panel(qtbot, panel)


def test_alignment_panel_and_worker_enforce_bounds_negative_dbm_and_unit_toggle(qtbot):
    cfg = AppConfig.from_ini_dict(
        {
            "Instruments": {"ct400_backend": "simulation"},
            "ScanDefaults": {
                "laser_power": "-10.0",
                "power_unit": "dBm",
                "safe_parking_wavelength": "1530.0",
            },
        }
    )
    panel = AlignmentPanel(None, None, None, config=cfg)
    qtbot.addWidget(panel)
    panel.set_hardware_ready(True)

    # Initial dBm unit accepts "-10" cleanly as -10 dBm = 0.1 mW.
    assert panel.power_unit_combo.currentText() == "dBm"
    panel.power_input.clear()
    QTest.keyClicks(panel.power_input, "-10")
    panel.wavelength_input.setText("1550.0")
    assert panel.power_input.text() == "-10"
    assert panel._get_laser_power_mw() == pytest.approx(0.1)
    settings = panel._alignment_settings()
    assert settings.laser_power == pytest.approx(-10.0)
    assert settings.power_unit == "dBm"

    # Switching 20 mW -> dBm preserves physical power (~20 mW).
    panel.power_unit_combo.setCurrentText("mW")
    panel.power_input.setText("20")
    panel.power_unit_combo.setCurrentText("dBm")
    assert panel._get_laser_power_mw() == pytest.approx(20.0, rel=1e-3)

    # Out-of-range Intermediate inputs are rejected by _alignment_settings().
    panel.wavelength_input.setText("1700")
    with pytest.raises(ValueError):
        panel._alignment_settings()

    panel.wavelength_input.setText("1550.0")
    panel.set_laser_power_input("50", "dBm")
    with pytest.raises(ValueError):
        panel._alignment_settings()

    # toggle_mapping() also blocks invalid wavelength/power inputs before emitting.
    mapping_requests = []
    panel.start_mapping_requested.connect(mapping_requests.append)
    panel._can_start_operation = lambda: True  # type: ignore[method-assign]
    warnings_shown = []
    orig_critical = QMessageBox.critical
    QMessageBox.critical = staticmethod(lambda *a: warnings_shown.append(a))  # type: ignore[assignment]
    try:
        for bad_wl, bad_power, bad_unit in (
            ("1700", "1.0", "mW"),
            ("nan", "1.0", "mW"),
            ("1550.0", "50", "dBm"),
            ("1550.0", "-5.0", "mW"),
            ("1550.0", "nan", "mW"),
            ("1550.0", "1,5", "mW"),
        ):
            panel.wavelength_input.setText(bad_wl)
            panel.set_laser_power_input(bad_power, bad_unit)
            panel.map_button.setChecked(True)
            panel.toggle_mapping(True)
            assert panel.map_button.isChecked() is False
    finally:
        QMessageBox.critical = orig_critical  # type: ignore[assignment]
    assert mapping_requests == []
    assert len(warnings_shown) == 6

    # AlignmentWorker._prepare_laser independently blocks hazardous settings.
    spy = _RecordingCT400()
    worker = AlignmentWorker(spy, None, None, config=cfg)  # type: ignore[arg-type]
    for bad_settings in (
        AlignmentSettings(1550.0, 50.0, "dBm", 1, 1, 100.0, 1, "butt"),
        AlignmentSettings(1700.0, 1.0, "mW", 1, 1, 100.0, 1, "butt"),
        AlignmentSettings(float("nan"), 1.0, "mW", 1, 1, 100.0, 1, "butt"),
        AlignmentSettings(1550.0, -5.0, "mW", 1, 1, 100.0, 1, "butt"),
        MappingSettings(1550.0, 1.0, "W", 1, -100, 100, 50, -100, 100, 50, 1, "left"),
    ):
        with pytest.raises(ValueError):
            worker._prepare_laser(bad_settings)
    assert spy.recorded_cmd_lasers == []

    # AlignmentWorker._shutdown_laser uses safe_parking_wavelength & converted mW power.
    valid_high = AlignmentSettings(1565.0, 20.0, "mW", 2, 1, 100.0, 1, "butt")
    worker._shutdown_laser(valid_high)
    assert spy.recorded_cmd_lasers == [(LaserInput.LI_2, Enable.DISABLE, 1530.0, pytest.approx(0.1))]
    worker.deleteLater()


def test_c_locale_enforced_under_italian_default_locale_across_all_panels(qtbot):
    previous_locale = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.Italian, QLocale.Country.Italy))
    try:
        cfg = AppConfig(instruments={"ct400_backend": "simulation"})
        scan_panel = CT400ControlPanel(ScanSettings(), None, cfg)
        hist_panel = HistogramControlPanel(None, cfg)
        align_panel = AlignmentPanel(None, None, None, config=cfg)
        cam_param = ParameterControl("Exposure", 0.0, 100.0, 10.0, decimals=2)
        qtbot.addWidget(scan_panel)
        qtbot.addWidget(hist_panel)
        qtbot.addWidget(align_panel)
        qtbot.addWidget(cam_param)

        try:
            float_fields = (
                (scan_panel.laser_power, "1.5", "1,5"),
                (scan_panel.initial_wl, "1550.5", "1550,5"),
                (scan_panel.final_wl, "1555.5", "1555,5"),
                (hist_panel.laser_power, "1.5", "1,5"),
                (hist_panel.wavelength_input, "1550.5", "1550,5"),
                (align_panel.power_input, "1.5", "1,5"),
                (align_panel.wavelength_input, "1550.5", "1550,5"),
                (cam_param.edit, "12.5", "12,5"),
            )
            for field, valid_dot, invalid_comma in float_fields:
                validator = field.validator()
                assert validator is not None
                assert validator.locale().decimalPoint() == "."
                assert validator.validate(valid_dot, len(valid_dot))[0] == QValidator.State.Acceptable
                assert validator.validate(invalid_comma, len(invalid_comma))[0] == QValidator.State.Invalid

            # ParameterControl reverts cleanly on comma or NaN text.
            cam_param.edit.setText("12,5")
            cam_param._handle_edit_change()
            assert cam_param.value() == pytest.approx(10.0)
            cam_param.edit.setText("nan")
            cam_param._handle_edit_change()
            assert cam_param.value() == pytest.approx(10.0)
        finally:
            _shutdown_histogram_panel(qtbot, hist_panel)
    finally:
        QLocale.setDefault(previous_locale)


# ---------------------------------------------------------------------------
# Disable-path parity & fail-closed laser source resolution
# ---------------------------------------------------------------------------


def test_disable_paths_convert_dbm_and_honor_safe_parking_wavelength(qtbot, monkeypatch, tmp_path):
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

    # 1. CT400ConnectionWorker disconnect
    conn_calls = []
    conn_dev = SimpleNamespace(cmd_laser=lambda **kwargs: conn_calls.append(kwargs))
    conn_worker = CT400ConnectionWorker(conn_dev, cfg, connect=False, laser_input=LaserInput.LI_2)  # type: ignore[arg-type]
    conn_worker.run()
    assert conn_calls == [
        {
            "laser_input": LaserInput.LI_2,
            "enable": Enable.DISABLE,
            "wavelength": 1530.0,
            "power": pytest.approx(0.1),
        }
    ]

    # 2. CT400ControlPanel -> ScanWorker disable path
    spy = _RecordingCT400()
    scan_panel = CT400ControlPanel(ScanSettings(), spy, cfg)
    qtbot.addWidget(scan_panel)
    scan_panel.initial_wl.setText("1550.0")
    scan_panel.final_wl.setText("1551.0")
    scan_panel.resolution.setText("100")
    scan_panel.motor_speed.setText("10")
    scan_panel.set_laser_power_input("-10", "dBm")
    scan_panel._start_scan()
    qtbot.waitUntil(lambda: not scan_panel.scanning and scan_panel.scan_thread is None, timeout=3000)
    disable_calls = [call for call in spy.recorded_cmd_lasers if call[1] is Enable.DISABLE]
    assert len(disable_calls) == 2
    assert all(wl == 1530.0 and power == pytest.approx(0.1) for _inp, _en, wl, power in disable_calls)

    # Direct ScanWorker construction also rejects invalid raw negative disable_power.
    with pytest.raises(ValueError):
        ScanWorker(spy, 1550.0, 1551.0, 10, 1.0, LaserInput.LI_1, disable_wl=1530.0, disable_power=-10.0)

    # 3. HistogramControlPanel._perform_laser_disable
    spy2 = _RecordingCT400()
    hist_panel = HistogramControlPanel(spy2, cfg)
    qtbot.addWidget(hist_panel)
    try:
        assert hist_panel._perform_laser_disable() is True
        assert spy2.recorded_cmd_lasers[-1] == (LaserInput.LI_2, Enable.DISABLE, 1530.0, pytest.approx(0.1))
    finally:
        _shutdown_histogram_panel(qtbot, hist_panel)

    # 4. MainWindow._disable_configured_ct400_input_for_shutdown and config loading
    monkeypatch.setattr(MainWindow, "_begin_lazy_init", lambda _self: None)
    settings = AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    window = MainWindow(cfg, settings=settings)
    qtbot.addWidget(window)
    try:
        # Config defaults loaded in dBm must NOT be double-converted.
        assert window.histogram_control.power_unit.currentText() == "dBm"
        assert window.histogram_control.laser_power.text() == "-10"
        assert window.histogram_control.laser_power.hasAcceptableInput() is True
        assert window.control_panel.power_unit.currentText() == "dBm"
        assert window.control_panel.laser_power.text() == "-10"
        assert window.control_panel.laser_power.hasAcceptableInput() is True

        shutdown_calls = []
        window.ct400_device = SimpleNamespace(cmd_laser=lambda **kwargs: shutdown_calls.append(kwargs))  # type: ignore[assignment]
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


def test_connection_worker_fails_closed_on_unknown_tunics_laser_type():
    cfg = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    # Simulate an unvalidated/mutated in-memory config value reaching the worker.
    cfg.instruments.tunics_laser_type = "LS_TunicsT100S_HP"
    set_laser_calls = []
    failed_messages = []
    device = SimpleNamespace(set_laser=lambda **kwargs: set_laser_calls.append(kwargs))
    worker = CT400ConnectionWorker(device, cfg, connect=True, laser_input=LaserInput.LI_1)  # type: ignore[arg-type]
    worker.signals.connection_failed.connect(lambda msg, _tok, _dev: failed_messages.append(msg))

    worker.run()

    assert set_laser_calls == []
    assert len(failed_messages) == 1
    assert "Unknown tunics_laser_type" in failed_messages[0]


def test_supervised_campaign_preflight_enforces_power_cap_and_restores_dbm_without_conversion(
    qtbot, monkeypatch, tmp_path
):
    monkeypatch.setattr(MainWindow, "_begin_lazy_init", lambda _self: None)
    cfg = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    cfg.scan_defaults.min_wavelength_nm = 1530.0
    cfg.scan_defaults.max_wavelength_nm = 1565.0
    cfg.scan_defaults.speed_nm_s = 10
    settings = AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    window = MainWindow(cfg, settings=settings)
    qtbot.addWidget(window)
    device = CT400.__new__(CT400)
    device.handle = 1
    device.dll = SimpleNamespace(CT400_Close=lambda _handle: 0)
    device.cmd_laser = lambda **_kwargs: None  # type: ignore[method-assign]
    window._on_ct400_initialized(device)
    window.control_panel.input_port.setCurrentIndex(window.control_panel.input_port.findData(LaserInput.LI_1))
    window._handle_ct400_connection_success("Connected", LaserInput.LI_1)
    window._ct400_connected_speed_nm_s = 10

    dialog = CT400SupervisedCampaignDialog(window)
    qtbot.addWidget(dialog)
    dialog.export_directory.setText(str(tmp_path / "campaign"))
    dialog.confirm_safe.setChecked(True)

    try:
        # 50 dBm (100,000 mW) is blocked in preflight.
        window.control_panel.set_laser_power_input("50", "dBm")
        with pytest.raises(ValueError):
            dialog._validate_preflight()

        # Even if _get_laser_power_mw were bypassed, preflight enforces validate_laser_power_mw.
        monkeypatch.setattr(window.control_panel, "_get_laser_power_mw", lambda: 100000.0)
        with pytest.raises(ValueError, match="outside allowed bounds"):
            dialog._validate_preflight()
        monkeypatch.undo()

        # Restoring dBm fields does not double-convert the displayed text.
        window.control_panel.set_laser_power_input("3", "dBm")
        dialog._original_fields = {
            "start": "1550.0",
            "end": "1560.0",
            "resolution": "1",
            "speed": "10",
            "power": "-10",
            "power_unit": "dBm",
            "input_port": LaserInput.LI_1,
            "detectors": window.control_panel._selected_scan_detectors(),
        }
        window.control_panel.set_laser_power_input("1", "mW")
        dialog._restore_fields()
        assert window.control_panel.power_unit.currentText() == "dBm"
        assert window.control_panel.laser_power.text() == "-10"
        assert window.control_panel._get_laser_power_mw() == pytest.approx(DEFAULT_MIN_LASER_POWER_MW)
        assert validate_laser_power_mw(window.control_panel._get_laser_power_mw()) == pytest.approx(0.1)
    finally:
        window._ct400_error_reset_timer.stop()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)

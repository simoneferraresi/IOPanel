"""Pure-Python unit and safety-bound tests for logic/laser_power.py."""

from __future__ import annotations

import pytest

from hardware.ct400_types import LaserSource
from logic.config_model import AppConfig
from logic.laser_power import (
    DEFAULT_MAX_LASER_POWER_MW,
    convert_display_power_text,
    dbm_to_mw,
    format_power_for_unit,
    laser_power_to_mw,
    parse_laser_power_mw,
    resolve_laser_source,
    resolve_safe_disable_parameters,
)


def test_laser_power_conversion_bounds_and_outward_rounding() -> None:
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

    converted_20 = convert_display_power_text("20", "mW", "dBm")
    assert converted_20 is not None and parse_laser_power_mw(converted_20, "dBm") == pytest.approx(20.0, rel=1e-3)
    round_trip = convert_display_power_text(converted_20, "dBm", "mW")
    assert round_trip is not None and parse_laser_power_mw(round_trip, "mW") == pytest.approx(20.0, rel=1e-3)

    converted_50 = convert_display_power_text("50", "mW", "dBm")
    assert converted_50 is not None and parse_laser_power_mw(converted_50, "dBm") <= DEFAULT_MAX_LASER_POWER_MW
    assert parse_laser_power_mw(converted_50, "dBm") == pytest.approx(50.0, rel=1e-3)
    assert convert_display_power_text("0.1", "mW", "dBm") == "-10"
    assert convert_display_power_text("-10", "dBm", "mW") == "0.1"
    assert format_power_for_unit(1.0, "dBm") == "0"
    assert convert_display_power_text("-5.0", "mW", "dBm") == ""

    # Narrow bounds & high decimals terminate within cap; out-of-range values never promote into valid bounds.
    narrow = format_power_for_unit(50.0, "dBm", decimals=3, min_mw=50.0, max_mw=50.0)
    assert narrow == "16.989" and dbm_to_mw(float(narrow)) <= 50.0
    for decimals in (17, 20, 25):
        assert (
            dbm_to_mw(float(format_power_for_unit(0.101, "dBm", decimals=decimals, min_mw=0.1, max_mw=0.101))) <= 0.101
        )
        assert (
            dbm_to_mw(float(format_power_for_unit(0.101, "dBm", decimals=decimals, min_mw=0.101, max_mw=0.101)))
            <= 0.101
        )

    for raw, src, dst in (
        ("0.05", "mW", "dBm"),
        ("0.09999", "mW", "dBm"),
        ("16.98972", "dBm", "mW"),
        ("50.0001", "mW", "dBm"),
        ("-10.0001", "dBm", "mW"),
    ):
        converted = convert_display_power_text(raw, src, dst)
        assert converted is not None
        with pytest.raises(ValueError):
            parse_laser_power_mw(converted, dst)


def test_resolve_laser_source_and_safe_disable_parameters() -> None:
    for member in LaserSource:
        assert resolve_laser_source(member.name) is member
    for invalid in ("NON_EXISTENT_LASER", "LS_TunicsT100S_HP", "LS_Agilent ", ""):
        with pytest.raises(ValueError, match="Unknown tunics_laser_type"):
            resolve_laser_source(invalid)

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
    assert params.wavelength_nm == 1310.0 and params.power_mw == pytest.approx(0.1)

    in_band = resolve_safe_disable_parameters(None, active_wavelength_nm=1530.0)
    assert in_band.wavelength_nm == 1530.0 and in_band.power_mw == pytest.approx(1.0)
    for bad_wl in (None, 1700.0, 999999.0, float("nan"), float("inf"), -50.0, 0.0, True):
        fb = resolve_safe_disable_parameters(None, active_wavelength_nm=bad_wl)  # type: ignore[arg-type]
        assert fb.wavelength_nm == 1550.0 and fb.power_mw == pytest.approx(1.0)


def test_dead_valid_laser_source_names_removed_and_wavelength_bound_formatting() -> None:
    """Dead VALID_LASER_SOURCE_NAMES is deleted and refactored decimal stepping preserves bounds."""
    from logic import laser_power as laser_power_module
    from logic.laser_power import format_scan_wavelength_pair, format_wavelength_nm

    assert not hasattr(laser_power_module, "VALID_LASER_SOURCE_NAMES")

    # Narrow wavelength bounds & high precision respect upper cap first and lower nudge safely.
    assert format_wavelength_nm(1550.0006, min_wavelength_nm=1549.0, max_wavelength_nm=1550.0008, decimals=3) == "1550"
    for decimals in (3, 17, 22):
        formatted = format_wavelength_nm(
            1550.1234, min_wavelength_nm=1550.0, max_wavelength_nm=1550.1234, decimals=decimals
        )
        assert 1550.0 <= float(formatted) <= 1550.1234

    start_text, end_text = format_scan_wavelength_pair(
        1550.0001, 1550.0004, min_wavelength_nm=1540.0, max_wavelength_nm=1560.0, decimals=3
    )
    assert 1540.0 <= float(start_text) < float(end_text) <= 1560.0

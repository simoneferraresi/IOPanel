"""Pure-Python schema validation and fail-closed INI hygiene tests for config_model.AppConfig."""

from __future__ import annotations

import configparser
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from hardware.ct400_types import LaserSource
from logic.config_model import (
    AppConfig,
    CameraConfig,
    ConfigLoadError,
    ConfigSemanticError,
    CT400Profile,
    EDFAProfile,
    HistogramDefaults,
    InstrumentsConfig,
    LoggingConfig,
    PiezoProfile,
    PM5020Profile,
    ScanDefaults,
    StrictConfigFloat,
    StrictConfigInt,
    UIConfig,
    load_raw_config_from_ini,
)


def test_defaults_aliases_case_insensitivity_and_non_mutation() -> None:
    defaults = AppConfig()
    assert (defaults.app_name, defaults.scan_defaults.input_port, defaults.histogram_defaults.input_port) == (
        "IOPanel",
        1,
        1,
    )
    assert defaults.instruments.ct400_backend == "physical"
    assert (
        defaults.instruments.pm5020_backend,
        defaults.instruments.pm5020_resource_name,
        defaults.instruments.pm5020_wrapper_path,
        defaults.instruments.pm5020_dll_path,
    ) == ("simulation", "", "", "")

    for raw, getter, expected in (
        ({"ScanDefaults": {"start_wavelength_nm": "1530.0"}}, lambda c: c.scan_defaults.start_wavelength_nm, 1530.0),
        ({"HistogramDefaults": {"wavelength_nm": "1545.0"}}, lambda c: c.histogram_defaults.wavelength_nm, 1545.0),
        ({"App": {"name": "Lab Control"}}, lambda c: c.app_name, "Lab Control"),
        ({"ScanDefaults": {"input_port": "3"}}, lambda c: c.scan_defaults.input_port, 3),
        ({"Logging": {"level": "INFO", "mode": "a"}}, lambda c: c.logging.level, "INFO"),
        ({"iNsTrUmEnTs": {"ct400_backend": "simulation"}}, lambda c: c.instruments.ct400_backend, "simulation"),
    ):
        val = getter(AppConfig.from_ini_dict(raw))
        assert val == expected and type(val) is type(expected)

    # Underscored [Scan_Defaults] / [Histogram_Defaults] aliases and caller dict non-mutation.
    scan_sec = {
        "start_wavelength_nm": "1520.0",
        "end_wavelength_nm": "1530.0",
        "laser_power": "2.5",
        "safe_parking_wavelength": "1525.0",
        "input_port": "2",
    }
    hist_sec = {"wavelength_nm": "1542.0", "laser_power": "-10.0", "power_unit": "dBm", "input_port": "3"}
    log_sec = {"level": "INFO", "mode": "a"}
    snap = (dict(scan_sec), dict(hist_sec), dict(log_sec))
    cfg = AppConfig.from_ini_dict(
        {
            "App": {"name": "IOPanel"},
            "Logging": log_sec,
            "Instruments": {"ct400_backend": "simulation"},
            "Scan_Defaults": scan_sec,
            "Histogram_Defaults": hist_sec,
        }
    )
    assert (cfg.scan_defaults.start_wavelength_nm, cfg.scan_defaults.end_wavelength_nm) == (1520.0, 1530.0)
    assert (cfg.scan_defaults.laser_power, cfg.scan_defaults.safe_parking_wavelength, cfg.scan_defaults.input_port) == (
        2.5,
        1525.0,
        2,
    )
    assert (cfg.histogram_defaults.wavelength_nm, cfg.histogram_defaults.laser_power) == (1542.0, -10.0)
    assert (cfg.histogram_defaults.power_unit, cfg.histogram_defaults.input_port) == ("dBm", 3)
    assert (scan_sec, hist_sec, log_sec) == snap


def test_pm5020_edfa_and_laser_source_configuration_contracts() -> None:
    legacy = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    assert legacy.instruments.pm5020_backend == "simulation"
    assert (
        legacy.instruments.edfa_backend,
        legacy.instruments.edfa_gpib_resource_name,
        legacy.instruments.edfa_gpib_timeout_ms,
        legacy.instruments.edfa_gpib_write_termination,
    ) == ("simulation", "", 3000, "none")

    for backend in ("physical", "simulation"):
        assert (
            AppConfig.from_ini_dict({"Instruments": {"pm5020_backend": backend}}).instruments.pm5020_backend == backend
        )

    valid_edfa = AppConfig.from_ini_dict(
        {
            "Instruments": {
                "edfa_backend": "physical",
                "edfa_gpib_resource_name": "GPIB0::12::INSTR",
                "edfa_gpib_timeout_ms": "5000",
                "edfa_gpib_write_termination": "lf",
                "edfa_gpib_read_termination": "crlf",
            }
        }
    )
    assert (
        valid_edfa.instruments.edfa_gpib_resource_name,
        valid_edfa.instruments.edfa_gpib_timeout_ms,
        valid_edfa.instruments.edfa_gpib_write_termination,
    ) == ("GPIB0::12::INSTR", 5000, "lf")

    # Valid negative dBm and every LaserSource enum member.
    dbm_cfg = AppConfig.from_ini_dict(
        {
            "ScanDefaults": {"laser_power": "-10.0", "power_unit": "dBm", "safe_parking_wavelength": "1530.0"},
            "HistogramDefaults": {"wavelength_nm": "1545.0", "laser_power": "16.989", "power_unit": "dBm"},
        }
    )
    assert (
        dbm_cfg.scan_defaults.laser_power,
        dbm_cfg.scan_defaults.power_unit,
        dbm_cfg.histogram_defaults.laser_power,
    ) == (
        -10.0,
        "dBm",
        16.989,
    )
    for source in LaserSource:
        assert (
            AppConfig.from_ini_dict({"Instruments": {"tunics_laser_type": source.name}}).instruments.tunics_laser_type
            == source.name
        )


def test_camera_sections_duplicates_stripping_and_semantic_errors() -> None:
    with pytest.raises(ConfigSemanticError):
        AppConfig.from_ini_dict({})
    with pytest.raises(ConfigSemanticError, match="Instrument"):
        AppConfig.from_ini_dict({"Instrument": {"ct400_backend": "simulation"}})
    for stray in ("app_name", "App_Name", "Cameras", "cameras"):
        with pytest.raises(ConfigSemanticError, match=stray):
            AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}, stray: {"anything": "dropped"}})

    for bad_cam_sec in ("Camera:", "Camera:   "):
        with pytest.raises(ConfigSemanticError, match="suffix"):
            AppConfig.from_ini_dict({bad_cam_sec: {"identifier": "c1", "name": "Top"}})
    for cam_data in (
        {"enabled": "true", "name": "Top camera"},
        {"identifier": "", "enabled": "true", "name": "Top camera"},
        {"identifier": "   ", "enabled": "true", "name": "Top camera"},
    ):
        with pytest.raises(ConfigSemanticError, match="Camera:Top"):
            AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}, "Camera:Top": cam_data})

    for dup_raw, match in (
        (
            {"ScanDefaults": {"start_wavelength_nm": "1550.0"}, "Scan_Defaults": {"start_wavelength_nm": "1540.0"}},
            "Duplicate",
        ),
        (
            {
                "Camera:Top": {"identifier": "cam-1", "name": "Top"},
                "camera:top": {"identifier": "cam-2", "name": "Top 2"},
            },
            "Duplicate",
        ),
        (
            {
                "Camera:Top": {"identifier": "cam-1", "name": "Top"},
                "Camera:Side": {"identifier": " cam-1 ", "name": "Side"},
            },
            "Duplicate camera identifier",
        ),
    ):
        with pytest.raises(ConfigSemanticError, match=match) as err:
            AppConfig.from_ini_dict(dup_raw)
        if "Camera:Side" in dup_raw:
            assert "Camera:Top" in str(err.value) and "Camera:Side" in str(err.value)

    stripped = AppConfig.from_ini_dict(
        {
            "Camera:Top": {"identifier": " c1 ", "name": " Top Cam ", "enabled": "true", "backend": "simulation"},
            "Camera:Side": {"identifier": "side-id", "name": "Side"},
        }
    )
    assert list(stripped.cameras.keys()) == ["c1", "side-id"]
    assert stripped.cameras["c1"].identifier == "c1" and stripped.cameras["c1"].name == "Top Cam"


def test_extra_forbid_bounds_strings_and_invalid_values_rejected() -> None:
    bad_configs = (
        # extra="forbid" across all 7 sections
        {"App": {"name": "IOPanel", "unexpected_key": "ignored"}},
        {"Logging": {"level": "INFO", "unknown_option": "1"}},
        {"Instruments": {"ct400_backed": "simulation"}},
        {"Camera:Top": {"identifier": "SIM-1", "name": "Top", "enabled": "true", "bakcend": "simulation"}},
        {"ScanDefaults": {"start_wavelength_nm": "1550.0", "bogus_key": "1"}},
        {"HistogramDefaults": {"wavelength_nm": "1550.0", "bogus_key": "1"}},
        {"UI": {"initial_width_ratio": "0.8", "extra_ui": "1"}},
        # Invalid enums, ports, missing camera name, EDFA GPIB guards
        {"HistogramDefaults": {"input_port": "5"}},
        {"Instruments": {"pm5020_backend": "auto"}},
        {"Camera:Top": {"identifier": "top-id"}},
        {"Instruments": {"edfa_gpib_resource_name": "GPIB0::31::INSTR"}},
        {"Instruments": {"edfa_gpib_resource_name": "ASRL1::INSTR"}},
        {"Instruments": {"edfa_gpib_resource_name": "GPIB0::12::INSTR;SOUR:POW:STAT 1"}},
        {"Instruments": {"edfa_gpib_timeout_ms": "0"}},
        {"Instruments": {"edfa_gpib_read_termination": "anything"}},
        # Non-finite / out-of-bounds / invalid laser types
        {"ScanDefaults": {"laser_power": "nan"}},
        {"ScanDefaults": {"laser_power": "inf"}},
        {"ScanDefaults": {"laser_power": "-5.0", "power_unit": "mW"}},
        {"ScanDefaults": {"laser_power": "0.0", "power_unit": "mW"}},
        {"ScanDefaults": {"laser_power": "1000.0", "power_unit": "mW"}},
        {"ScanDefaults": {"laser_power": "50.0", "power_unit": "dBm"}},
        {"ScanDefaults": {"laser_power": "-15.0", "power_unit": "dBm"}},
        {"ScanDefaults": {"start_wavelength_nm": "1560.0", "end_wavelength_nm": "1550.0"}},
        {"ScanDefaults": {"end_wavelength_nm": "inf"}},
        {"ScanDefaults": {"min_wavelength_nm": "1700.0"}},
        {"ScanDefaults": {"min_wavelength_nm": "1640.0", "max_wavelength_nm": "1440.0"}},
        {"ScanDefaults": {"safe_parking_wavelength": "2500.0"}},
        {"ScanDefaults": {"safe_parking_wavelength": "nan"}},
        {"ScanDefaults": {"speed_nm_s": "999999"}},
        {"ScanDefaults": {"speed_nm_s": "0"}},
        {"ScanDefaults": {"resolution_pm": "1001"}},
        {"HistogramDefaults": {"wavelength_nm": "-50.0"}},
        {"HistogramDefaults": {"wavelength_nm": "1700.0"}},
        {"HistogramDefaults": {"laser_power": "nan"}},
        {"HistogramDefaults": {"laser_power": "50.0", "power_unit": "dBm"}},
        {"HistogramDefaults": {"laser_power": "-5.0", "power_unit": "mW"}},
        {"Instruments": {"tunics_laser_type": "NON_EXISTENT_LASER"}},
        {"Instruments": {"tunics_laser_type": "LS_TunicsT100S_HP"}},
        {"Instruments": {"tunics_laser_type": "LS_Agilent "}},
        {"UI": {"initial_width_ratio": "nan"}},
        # Empty/whitespace strings
        {"App": {"name": ""}},
        {"App": {"name": "   "}},
        {"Logging": {"file": ""}},
        {"Logging": {"file": "   "}},
        {"Camera:Top": {"identifier": "c1", "name": ""}},
        {"Camera:Top": {"identifier": "c1", "name": "   "}},
    )
    for bad in bad_configs:
        with pytest.raises(ValidationError), pytest.MonkeyPatch.context():
            AppConfig.from_ini_dict(bad)
    with pytest.raises(ValidationError):
        AppConfig(app_name="   ")


def test_numeric_config_fields_reject_booleans_and_underscore_literals() -> None:
    bool_cases: tuple[tuple[type, dict], ...] = (
        (LoggingConfig, {"max_bytes": True}),
        (LoggingConfig, {"backup_count": False}),
        (InstrumentsConfig, {"tunics_gpib_address": True}),
        (InstrumentsConfig, {"edfa_gpib_timeout_ms": True}),
        (CameraConfig, {"identifier": "cam-1", "name": "Top", "simulation_width": True}),
        (CameraConfig, {"identifier": "cam-1", "name": "Top", "simulation_height": False}),
        (ScanDefaults, {"start_wavelength_nm": True}),
        (ScanDefaults, {"end_wavelength_nm": True}),
        (ScanDefaults, {"resolution_pm": True}),
        (ScanDefaults, {"speed_nm_s": True}),
        (ScanDefaults, {"laser_power": True}),
        (ScanDefaults, {"input_port": True}),
        (ScanDefaults, {"min_wavelength_nm": False}),
        (ScanDefaults, {"max_wavelength_nm": True}),
        (ScanDefaults, {"safe_parking_wavelength": True}),
        (HistogramDefaults, {"wavelength_nm": True}),
        (HistogramDefaults, {"laser_power": True}),
        (HistogramDefaults, {"input_port": True}),
        (UIConfig, {"initial_width_ratio": True}),
        (UIConfig, {"initial_height_ratio": False}),
    )
    for cls, kwargs in bool_cases:
        with pytest.raises(ValidationError):
            cls(**kwargs)

    for bad in (
        {"ScanDefaults": {"laser_power": "1_0"}},
        {"ScanDefaults": {"start_wavelength_nm": "1_550"}},
        {"ScanDefaults": {"end_wavelength_nm": "1_560.0"}},
        {"ScanDefaults": {"resolution_pm": "1_0"}},
        {"ScanDefaults": {"speed_nm_s": "1_0"}},
        {"ScanDefaults": {"input_port": "1_0"}},
        {"HistogramDefaults": {"wavelength_nm": "1_550.0"}},
        {"HistogramDefaults": {"laser_power": "1_0"}},
        {"Instruments": {"tunics_gpib_address": "1_0"}},
        {"Instruments": {"edfa_gpib_timeout_ms": "3_000"}},
        {"Logging": {"max_bytes": "1_000_000"}},
        {"UI": {"initial_width_ratio": "0.8_0"}},
    ):
        with pytest.raises(ValidationError):
            AppConfig.from_ini_dict(bad)


def test_committed_config_ini_is_sanitized_valid_and_simulation_default() -> None:
    config_path = Path(__file__).resolve().parents[1] / "config.ini"
    raw_text = config_path.read_text(encoding="utf-8")
    assert re.search(r"(?i)[a-z]:[/\\]users[/\\]", raw_text) is None, "Committed config.ini must not contain user paths"
    assert re.search(r"DEV_[0-9A-Fa-f]{12}\b", raw_text) is None, "Committed config.ini must not embed camera MAC IDs"

    parser = configparser.ConfigParser()
    parser.read_string(raw_text)
    cfg = AppConfig.from_ini_dict({section: dict(parser.items(section)) for section in parser.sections()})
    assert cfg.instruments.ct400_backend == "simulation"
    assert cfg.instruments.pm5020_backend == "simulation"
    assert cfg.instruments.edfa_backend == "simulation"
    assert cfg.instruments.ct400_dll_path == ""
    assert cfg.instruments.pm5020_resource_name == ""
    assert cfg.instruments.pm5020_dll_path == ""
    assert cfg.instruments.piezo_dll_path == ""
    assert cfg.instruments.piezo_left_serial == ""
    assert cfg.instruments.piezo_right_serial == ""
    assert cfg.instruments.piezo_left_usb_serial == ""
    assert cfg.instruments.piezo_right_usb_serial == ""
    assert all(not cam.enabled or cam.backend == "simulation" for cam in cfg.cameras.values())
    assert cfg.is_simulation_only_profile() is True


def test_ini_file_loader_strict_types_typed_views_and_simulation_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import TypeAdapter

    int_adapter = TypeAdapter(StrictConfigInt)
    float_adapter = TypeAdapter(StrictConfigFloat)
    assert int_adapter.validate_python("42") == 42
    assert float_adapter.validate_python("1.25") == 1.25
    for bad_int in (True, False, "1_000", "1,000"):
        with pytest.raises(ValidationError):
            int_adapter.validate_python(bad_int)
    for bad_float in (True, False, "1_5.0", "1,5"):
        with pytest.raises(ValidationError):
            float_adapter.validate_python(bad_float)

    ini_path = tmp_path / "sim.ini"
    ini_path.write_text(
        "[App]\nname = Lab Sim\n"
        "[Instruments]\n"
        "ct400_backend = simulation\n"
        "pm5020_backend = simulation\n"
        "edfa_backend = simulation\n"
        "tunics_gpib_address = 12\n"
        "[Camera:Top]\n"
        "identifier = SIM-TOP\n"
        "name = Top\n"
        "enabled = true\n"
        "backend = simulation\n",
        encoding="utf-8",
    )
    raw = load_raw_config_from_ini(ini_path)
    assert raw["App"] == {"name": "Lab Sim"}
    cfg = AppConfig.from_ini_file(ini_path)
    assert cfg.app_name == "Lab Sim" and cfg.is_simulation_only_profile() is True

    # Typed read-only instrument profile views match InstrumentsConfig fields and are frozen.
    ct400_view = cfg.instruments.ct400_profile
    pm_view = cfg.instruments.pm5020_profile
    edfa_view = cfg.instruments.edfa_profile
    piezo_view = cfg.instruments.piezo_profile
    assert isinstance(ct400_view, CT400Profile) and ct400_view.tunics_gpib_address == 12
    assert isinstance(pm_view, PM5020Profile) and pm_view.backend == "simulation"
    assert isinstance(edfa_view, EDFAProfile) and edfa_view.gpib_timeout_ms == 3000
    assert isinstance(piezo_view, PiezoProfile) and not piezo_view.has_any_binding

    # Any physical instrument, enabled vimba camera, or non-empty piezo binding flips is_simulation_only_profile().
    cfg.instruments.piezo_left_serial = "   "
    assert cfg.is_simulation_only_profile() is False
    cfg.instruments.piezo_left_serial = ""
    assert cfg.is_simulation_only_profile() is True
    assert not AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "physical"}}).is_simulation_only_profile()
    assert not AppConfig.from_ini_dict(
        {
            "Instruments": {"ct400_backend": "simulation"},
            "Camera:Real": {"identifier": "cam-1", "name": "Real", "enabled": "true", "backend": "vimba"},
        }
    ).is_simulation_only_profile()

    # ConfigLoadError semantics on missing, malformed, and unreadable files.
    missing = tmp_path / "missing.ini"
    with pytest.raises(ConfigLoadError, match="File does not exist") as err_missing:
        load_raw_config_from_ini(missing)
    assert isinstance(err_missing.value.__cause__, FileNotFoundError)

    malformed = tmp_path / "bad.ini"
    malformed.write_text("[App\nname = broken\n", encoding="utf-8")
    with pytest.raises(ConfigLoadError, match="INI parsing failed"):
        AppConfig.from_ini_file(malformed)

    unreadable = tmp_path / "unreadable.ini"
    orig_read = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, *a, **kw: (
            (_ for _ in ()).throw(OSError("permission denied")) if self == unreadable else orig_read(self, *a, **kw)
        ),
    )
    with pytest.raises(ConfigLoadError, match="Could not read file: permission denied") as err_io:
        load_raw_config_from_ini(unreadable)
    assert isinstance(err_io.value.__cause__, OSError)

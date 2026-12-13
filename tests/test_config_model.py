import pytest
from pydantic import ValidationError

from config_model import AppConfig, ConfigSemanticError


@pytest.mark.parametrize(
    ("raw", "getter", "expected"),
    [
        ({"ScanDefaults": {"start_wavelength_nm": "1530.0"}}, lambda c: c.scan_defaults.start_wavelength_nm, 1530.0),
        ({"HistogramDefaults": {"wavelength_nm": "1545.0"}}, lambda c: c.histogram_defaults.wavelength_nm, 1545.0),
        ({"App": {"name": "Lab Control"}}, lambda c: c.app_name, "Lab Control"),
        ({"ScanDefaults": {"input_port": "3"}}, lambda c: c.scan_defaults.input_port, 3),
        ({"Logging": {"level": "INFO", "mode": "a"}}, lambda c: c.logging.level, "INFO"),
    ],
)
def test_ini_aliases_type_conversion_and_unknown_keys(raw, getter, expected):
    value = getter(AppConfig.from_ini_dict(raw))
    assert value == expected
    assert type(value) is type(expected)


def test_defaults_are_preserved_and_invalid_input_port_is_rejected():
    config = AppConfig()
    assert (
        config.app_name == "IOPanel"
        and config.scan_defaults.input_port == 1
        and config.histogram_defaults.input_port == 1
    )
    assert (
        config.instruments.pm5020_backend,
        config.instruments.pm5020_resource_name,
        config.instruments.pm5020_wrapper_path,
        config.instruments.pm5020_dll_path,
    ) == ("simulation", "", "", "")
    with pytest.raises(ValidationError):
        AppConfig.from_ini_dict({"HistogramDefaults": {"input_port": "5"}})


@pytest.mark.parametrize("backend", ["physical", "simulation"])
def test_pm5020_backend_mode_is_validated_and_older_ini_defaults_to_simulation(backend):
    legacy = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    configured = AppConfig.from_ini_dict({"Instruments": {"pm5020_backend": backend}})
    assert legacy.instruments.pm5020_backend == "simulation"
    assert configured.instruments.pm5020_backend == backend

    with pytest.raises(ValidationError):
        AppConfig.from_ini_dict({"Instruments": {"pm5020_backend": "auto"}})


def test_empty_unknown_section_and_case_insensitivity():
    assert AppConfig().instruments.ct400_backend == "physical"
    with pytest.raises(ConfigSemanticError):
        AppConfig.from_ini_dict({})
    with pytest.raises(ConfigSemanticError, match="Instrument"):
        AppConfig.from_ini_dict({"Instrument": {"ct400_backend": "simulation"}})
    assert (
        AppConfig.from_ini_dict({"iNsTrUmEnTs": {"ct400_backend": "simulation"}}).instruments.ct400_backend
        == "simulation"
    )


@pytest.mark.parametrize(
    "camera_data",
    [
        {"enabled": "true", "name": "Top camera"},
        {"identifier": "", "enabled": "true", "name": "Top camera"},
        {"identifier": "   ", "enabled": "true", "name": "Top camera"},
    ],
)
def test_camera_section_without_identifier_is_rejected_with_section_name(camera_data):
    with pytest.raises(ConfigSemanticError, match="Camera:Top"):
        AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}, "Camera:Top": camera_data})


def test_duplicate_camera_identifiers_and_distinct_loading():
    with pytest.raises(ConfigSemanticError, match="same-id") as error:
        AppConfig.from_ini_dict(
            {
                "Camera:Top": {"identifier": "same-id", "name": "Top"},
                "Camera:Side": {"identifier": "same-id", "name": "Side"},
            }
        )
    assert "Camera:Top" in str(error.value) and "Camera:Side" in str(error.value)
    assert set(
        AppConfig.from_ini_dict(
            {
                "Camera:Top": {"identifier": "top-id", "name": "Top"},
                "Camera:Side": {"identifier": "side-id", "name": "Side"},
            }
        ).cameras
    ) == {"top-id", "side-id"}
    with pytest.raises(ValidationError):
        AppConfig.from_ini_dict({"Camera:Top": {"identifier": "top-id"}})


def test_edfa_readonly_gpib_config_is_explicit_and_validated():
    old = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    assert (
        old.instruments.edfa_backend,
        old.instruments.edfa_gpib_resource_name,
        old.instruments.edfa_gpib_timeout_ms,
        old.instruments.edfa_gpib_write_termination,
    ) == ("simulation", "", 3000, "none")
    valid = AppConfig.from_ini_dict(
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
        valid.instruments.edfa_gpib_resource_name,
        valid.instruments.edfa_gpib_timeout_ms,
        valid.instruments.edfa_gpib_write_termination,
    ) == ("GPIB0::12::INSTR", 5000, "lf")
    for key, bad in (
        ("edfa_gpib_resource_name", "GPIB0::31::INSTR"),
        ("edfa_gpib_resource_name", "ASRL1::INSTR"),
        ("edfa_gpib_resource_name", "GPIB0::12::INSTR;SOUR:POW:STAT 1"),
        ("edfa_gpib_timeout_ms", "0"),
        ("edfa_gpib_read_termination", "anything"),
    ):
        with pytest.raises(ValidationError):
            AppConfig.from_ini_dict({"Instruments": {key: bad}})


@pytest.mark.parametrize(
    "raw_config",
    [
        {"App": {"name": "IOPanel", "unexpected_key": "ignored"}},
        {"Logging": {"level": "INFO", "unknown_option": "1"}},
        {"Instruments": {"ct400_backed": "simulation"}},
        {"Camera:Top": {"identifier": "SIM-1", "name": "Top", "enabled": "true", "bakcend": "simulation"}},
        {"ScanDefaults": {"start_wavelength_nm": "1550.0", "bogus_key": "1"}},
        {"HistogramDefaults": {"wavelength_nm": "1550.0", "bogus_key": "1"}},
        {"UI": {"initial_width_ratio": "0.8", "extra_ui": "1"}},
    ],
    ids=["app", "logging", "instruments", "camera", "scan_defaults", "histogram_defaults", "ui"],
)
def test_extra_forbid_rejects_typos_and_unknown_keys_in_all_sections(raw_config):
    with pytest.raises(ValidationError):
        AppConfig.from_ini_dict(raw_config)


def test_underscored_scan_and_histogram_defaults_aliases_are_preserved():
    config = AppConfig.from_ini_dict(
        {
            "App": {"name": "IOPanel"},
            "Instruments": {"ct400_backend": "simulation"},
            "Scan_Defaults": {
                "start_wavelength_nm": "1520.0",
                "end_wavelength_nm": "1530.0",
                "laser_power": "2.5",
                "safe_parking_wavelength": "1525.0",
                "input_port": "2",
            },
            "Histogram_Defaults": {
                "wavelength_nm": "1542.0",
                "laser_power": "-10.0",
                "power_unit": "dBm",
                "input_port": "3",
            },
        }
    )

    assert config.scan_defaults.start_wavelength_nm == 1520.0
    assert config.scan_defaults.end_wavelength_nm == 1530.0
    assert config.scan_defaults.laser_power == 2.5
    assert config.scan_defaults.safe_parking_wavelength == 1525.0
    assert config.scan_defaults.input_port == 2
    assert config.histogram_defaults.wavelength_nm == 1542.0
    assert config.histogram_defaults.laser_power == -10.0
    assert config.histogram_defaults.power_unit == "dBm"
    assert config.histogram_defaults.input_port == 3


@pytest.mark.parametrize("stray_section", ["app_name", "App_Name", "Cameras", "cameras"])
def test_stray_model_field_sections_are_rejected(stray_section):
    with pytest.raises(ConfigSemanticError, match=stray_section):
        AppConfig.from_ini_dict(
            {
                "Instruments": {"ct400_backend": "simulation"},
                stray_section: {"anything": "dropped"},
            }
        )


def test_duplicate_canonical_and_camera_sections_are_rejected():
    with pytest.raises(ConfigSemanticError, match="Duplicate"):
        AppConfig.from_ini_dict(
            {
                "ScanDefaults": {"start_wavelength_nm": "1550.0"},
                "Scan_Defaults": {"start_wavelength_nm": "1540.0"},
            }
        )

    with pytest.raises(ConfigSemanticError, match="Duplicate"):
        AppConfig.from_ini_dict(
            {
                "Camera:Top": {"identifier": "cam-1", "name": "Top"},
                "camera:top": {"identifier": "cam-2", "name": "Top Duplicate"},
            }
        )

    with pytest.raises(ConfigSemanticError, match="Duplicate camera identifier"):
        AppConfig.from_ini_dict(
            {
                "Camera:Top": {"identifier": "cam-1", "name": "Top"},
                "Camera:Side": {"identifier": " cam-1 ", "name": "Side"},
            }
        )


def test_from_ini_dict_does_not_mutate_caller_dictionaries():
    scan_section = {"input_port": "3", "laser_power": "2.0"}
    hist_section = {"input_port": "2", "wavelength_nm": "1550.0"}
    logging_section = {"level": "INFO", "mode": "a"}
    raw = {
        "Logging": logging_section,
        "ScanDefaults": scan_section,
        "HistogramDefaults": hist_section,
    }

    config = AppConfig.from_ini_dict(raw)

    assert config.scan_defaults.input_port == 3
    assert config.histogram_defaults.input_port == 2
    assert scan_section == {"input_port": "3", "laser_power": "2.0"}
    assert hist_section == {"input_port": "2", "wavelength_nm": "1550.0"}
    assert logging_section == {"level": "INFO", "mode": "a"}


@pytest.mark.parametrize(
    "bad_config",
    [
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
    ],
)
def test_config_rejects_non_finite_out_of_bounds_and_invalid_laser_type(bad_config):
    with pytest.raises(ValidationError):
        AppConfig.from_ini_dict(bad_config)


def test_config_accepts_valid_negative_dbm_and_all_valid_laser_sources():
    from hardware.ct400_types import LaserSource

    cfg = AppConfig.from_ini_dict(
        {
            "ScanDefaults": {
                "laser_power": "-10.0",
                "power_unit": "dBm",
                "safe_parking_wavelength": "1530.0",
            },
            "HistogramDefaults": {
                "wavelength_nm": "1545.0",
                "laser_power": "16.989",
                "power_unit": "dBm",
            },
        }
    )
    assert cfg.scan_defaults.laser_power == -10.0
    assert cfg.scan_defaults.power_unit == "dBm"
    assert cfg.histogram_defaults.laser_power == 16.989

    for source in LaserSource:
        parsed = AppConfig.from_ini_dict({"Instruments": {"tunics_laser_type": source.name}})
        assert parsed.instruments.tunics_laser_type == source.name


def test_numeric_config_fields_reject_booleans():
    from config_model import CameraConfig, HistogramDefaults, InstrumentsConfig, LoggingConfig, ScanDefaults, UIConfig

    bad_constructors = [
        lambda: LoggingConfig(max_bytes=True),
        lambda: LoggingConfig(backup_count=False),
        lambda: InstrumentsConfig(tunics_gpib_address=True),
        lambda: InstrumentsConfig(edfa_gpib_timeout_ms=True),
        lambda: CameraConfig(identifier="cam-1", name="Top", simulation_width=True),
        lambda: CameraConfig(identifier="cam-1", name="Top", simulation_height=False),
        lambda: ScanDefaults(start_wavelength_nm=True),
        lambda: ScanDefaults(end_wavelength_nm=True),
        lambda: ScanDefaults(resolution_pm=True),
        lambda: ScanDefaults(speed_nm_s=True),
        lambda: ScanDefaults(laser_power=True),
        lambda: ScanDefaults(input_port=True),  # type: ignore[arg-type]
        lambda: ScanDefaults(min_wavelength_nm=False),
        lambda: ScanDefaults(max_wavelength_nm=True),
        lambda: ScanDefaults(safe_parking_wavelength=True),
        lambda: HistogramDefaults(wavelength_nm=True),
        lambda: HistogramDefaults(laser_power=True),
        lambda: HistogramDefaults(input_port=True),  # type: ignore[arg-type]
        lambda: UIConfig(initial_width_ratio=True),
        lambda: UIConfig(initial_height_ratio=False),
    ]
    for make in bad_constructors:
        with pytest.raises(ValidationError):
            make()


@pytest.mark.parametrize(
    "bad_config",
    [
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
    ],
)
def test_numeric_config_fields_reject_underscore_literals(bad_config):
    with pytest.raises(ValidationError):
        AppConfig.from_ini_dict(bad_config)


def test_empty_and_whitespace_strings_and_camera_section_suffix_are_rejected():
    for bad_config in (
        {"App": {"name": ""}},
        {"App": {"name": "   "}},
        {"Logging": {"file": ""}},
        {"Logging": {"file": "   "}},
        {"Camera:Top": {"identifier": "c1", "name": ""}},
        {"Camera:Top": {"identifier": "c1", "name": "   "}},
    ):
        with pytest.raises(ValidationError):
            AppConfig.from_ini_dict(bad_config)

    with pytest.raises(ValidationError):
        AppConfig(app_name="   ")

    for bad_camera_section in ("Camera:", "Camera:   "):
        with pytest.raises(ConfigSemanticError, match="suffix"):
            AppConfig.from_ini_dict({bad_camera_section: {"identifier": "c1", "name": "Top"}})


def test_camera_identifier_is_stripped_consistently_in_cameras_dict_and_model():
    config = AppConfig.from_ini_dict(
        {
            "Camera:Top": {
                "identifier": " c1 ",
                "name": " Top Cam ",
                "enabled": "true",
                "backend": "simulation",
            }
        }
    )

    assert list(config.cameras.keys()) == ["c1"]
    assert config.cameras["c1"].identifier == "c1"
    assert config.cameras["c1"].name == "Top Cam"

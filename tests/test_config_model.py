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

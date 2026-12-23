"""Defines the type-safe configuration models and INI loader for the application.

Uses Pydantic v2 models to validate ``config.ini`` strictly (``extra="forbid"``)
and provides typed read-only instrument profile views without altering the INI
schema or error semantics.
"""

from __future__ import annotations

import configparser
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from logic.laser_power import (
    DEFAULT_MAX_WAVELENGTH_NM,
    DEFAULT_MIN_WAVELENGTH_NM,
    DEFAULT_SAFE_PARKING_WAVELENGTH_NM,
    laser_power_to_mw,
    resolve_laser_source,
    validate_scan_wavelength_range,
    validate_wavelength_nm,
)

logger = logging.getLogger("LabApp.config_model")


def _reject_bool_and_underscore_numeric(value: object) -> object:
    """Reject booleans and underscore/comma numeric literals before Pydantic coercion."""
    if type(value) is bool:
        raise ValueError("Boolean values are not valid numeric configuration values.")
    if isinstance(value, str):
        if "_" in value:
            raise ValueError(f"Numeric configuration values must not contain underscores (got {value!r}).")
        if "," in value:
            raise ValueError(f"Numeric configuration values must use '.' as the decimal separator (got {value!r}).")
    return value


StrictConfigInt = Annotated[int, BeforeValidator(_reject_bool_and_underscore_numeric)]
StrictConfigFloat = Annotated[float, BeforeValidator(_reject_bool_and_underscore_numeric)]
_StrictLaserPort = Annotated[Literal[1, 2, 3, 4], BeforeValidator(_reject_bool_and_underscore_numeric)]


def _require_non_empty_text(value: object, *, field_name: str) -> object:
    """Strip string values and reject empty or whitespace-only configuration strings."""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{field_name} must not be empty or whitespace-only.")
        return stripped
    return value


class ConfigLoadError(Exception):
    """Raised when the requested configuration file cannot be loaded."""


class ConfigSemanticError(ValueError):
    """Raised when parsed INI structure would silently lose user intent."""


def load_raw_config_from_ini(config_file: Path | str) -> dict[str, dict[str, str]]:
    """Load an INI file into a raw section dictionary without schema validation.

    Raises:
        ConfigLoadError: If the file is missing, unreadable, or invalid INI.
    """
    path = Path(config_file)
    config = configparser.ConfigParser()
    try:
        contents = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigLoadError(f"File does not exist: {path}") from exc
    except (OSError, UnicodeError) as exc:
        raise ConfigLoadError(f"Could not read file: {exc}") from exc

    try:
        config.read_string(contents)
        return {section: dict(config.items(section)) for section in config.sections()}
    except configparser.Error as exc:
        raise ConfigLoadError(f"INI parsing failed: {exc}") from exc


@dataclass(frozen=True, slots=True)
class CT400Profile:
    """Read-only typed view of CT400 instrument settings."""

    backend: Literal["physical", "simulation"]
    dll_path: str
    tunics_gpib_address: int
    tunics_laser_type: str


@dataclass(frozen=True, slots=True)
class PM5020Profile:
    """Read-only typed view of PM5020 power-meter settings."""

    backend: Literal["physical", "simulation"]
    resource_name: str
    wrapper_path: str
    wrapper_sha256: str
    dll_path: str


@dataclass(frozen=True, slots=True)
class EDFAProfile:
    """Read-only typed view of read-only IPG EDFA settings."""

    backend: Literal["simulation", "physical"]
    gpib_resource_name: str
    gpib_timeout_ms: int
    gpib_write_termination: Literal["none", "lf", "cr", "crlf"]
    gpib_read_termination: Literal["none", "lf", "cr", "crlf"]


@dataclass(frozen=True, slots=True)
class PiezoProfile:
    """Read-only typed view of Piezo controller binding settings."""

    dll_path: str
    left_serial: str
    right_serial: str
    left_usb_serial: str
    right_usb_serial: str

    @property
    def has_any_binding(self) -> bool:
        return any((self.dll_path, self.left_serial, self.right_serial, self.left_usb_serial, self.right_usb_serial))


class _AppSectionConfig(BaseModel):
    """Validation model for keys inside the [App] INI section."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="IOPanel", min_length=1, description="The application display name.")

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: object) -> object:
        return _require_non_empty_text(value, field_name="Application name")


class LoggingConfig(BaseModel):
    """Configuration for the application's logging behavior."""

    model_config = ConfigDict(extra="forbid")

    _DEPRECATED_LEGACY_KEYS: ClassVar[frozenset[str]] = frozenset({"mode"})

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO", description="The minimum level of log messages to record."
    )
    file: str = Field(default="lab_app.log", min_length=1, description="The path to the log file.")
    max_bytes: StrictConfigInt = Field(
        default=5 * 1024 * 1024, gt=0, description="Maximum log file size in bytes before rotation."
    )
    backup_count: StrictConfigInt = Field(
        default=3, ge=0, description="Number of old log files to keep after rotation."
    )

    @field_validator("file", mode="before")
    @classmethod
    def _validate_file(cls, value: object) -> object:
        return _require_non_empty_text(value, field_name="Log file path")

    @model_validator(mode="before")
    @classmethod
    def _strip_deprecated_legacy_keys(cls, data: object) -> object:
        if isinstance(data, Mapping):
            cleaned = dict(data)
            for key in tuple(cleaned):
                if key in cls._DEPRECATED_LEGACY_KEYS:
                    logger.warning("Ignoring deprecated legacy [Logging] key '%s'.", key)
                    cleaned.pop(key)
            return cleaned
        return data


class InstrumentsConfig(BaseModel):
    """Configuration for physical hardware addresses and driver paths."""

    model_config = ConfigDict(extra="forbid")

    ct400_backend: Literal["physical", "simulation"] = Field(
        default="physical", description="Select the physical CT400 driver or deterministic DummyCT400 backend."
    )
    ct400_dll_path: str = Field(default="", description="The absolute path to the CT400_lib.dll file.")
    pm5020_backend: Literal["physical", "simulation"] = Field(
        default="simulation", description="Select the physical PM5020 driver or deterministic simulator."
    )
    pm5020_resource_name: str = Field(
        default="",
        description="USB/VISA resource name used by an operator-requested physical PM5020 connection.",
    )
    pm5020_wrapper_path: str = Field(default="", description="Optional path to the Thorlabs TLPMX.py wrapper.")
    pm5020_wrapper_sha256: str = Field(
        default="",
        description="Expected 64-character hex SHA-256 digest of the configured Thorlabs TLPMX.py wrapper.",
    )
    pm5020_dll_path: str = Field(default="", description="Optional path to the matching native Thorlabs TLPMX DLL.")
    edfa_backend: Literal["simulation", "physical"] = Field(
        default="simulation", description="EDFA communication profile; never automatically connects."
    )
    edfa_gpib_resource_name: str = Field(
        default="", description="Explicit EDFA GPIB address, e.g. GPIB0::12::INSTR (no bus discovery)."
    )
    edfa_gpib_timeout_ms: StrictConfigInt = Field(default=3000, ge=100, le=60000)
    edfa_gpib_write_termination: Literal["none", "lf", "cr", "crlf"] = Field(default="none")
    edfa_gpib_read_termination: Literal["none", "lf", "cr", "crlf"] = Field(default="none")
    tunics_gpib_address: StrictConfigInt = Field(
        default=10, ge=0, le=30, description="The GPIB address of the Tunics laser source (0-30)."
    )
    tunics_laser_type: str = Field(
        default="LS_TunicsT100s_HP",
        description="The model type of the Tunics laser, corresponding to a LaserSource enum member.",
    )
    piezo_dll_path: str = Field(default="", description="Path to the Thorlabs MDT_COMMAND_LIB.dll file.")
    piezo_left_serial: str = Field(default="", description="Legacy COM port / vendor identifier for left piezo.")
    piezo_right_serial: str = Field(default="", description="Legacy COM port / vendor identifier for right piezo.")
    piezo_left_usb_serial: str = Field(
        default="", description="Optional unique USB-interface serial for port-independent left piezo selection."
    )
    piezo_right_usb_serial: str = Field(
        default="", description="Optional unique USB-interface serial for port-independent right piezo selection."
    )

    @field_validator("pm5020_wrapper_sha256")
    @classmethod
    def validate_pm5020_wrapper_sha256(cls, digest: str) -> str:
        normalized = digest.strip().lower()
        if normalized and re.fullmatch(r"[0-9a-f]{64}", normalized) is None:
            raise ValueError("pm5020_wrapper_sha256 must be a 64-character hexadecimal SHA-256 digest")
        return normalized

    @field_validator("edfa_gpib_resource_name")
    @classmethod
    def validate_edfa_resource(cls, resource: str) -> str:
        if resource and re.fullmatch(r"GPIB(?:0|[1-9][0-9]*)::(?:[1-9]|[12][0-9]|30)::INSTR", resource) is None:
            raise ValueError("Expected an explicit EDFA GPIB primary address, e.g. GPIB0::12::INSTR")
        return resource

    @field_validator("tunics_laser_type")
    @classmethod
    def validate_tunics_laser_type(cls, laser_type: str) -> str:
        resolve_laser_source(laser_type)
        return laser_type

    @field_validator(
        "piezo_dll_path",
        "piezo_left_serial",
        "piezo_right_serial",
        "piezo_left_usb_serial",
        "piezo_right_usb_serial",
    )
    @classmethod
    def _strip_piezo_binding(cls, value: str) -> str:
        return value.strip()

    @property
    def ct400_profile(self) -> CT400Profile:
        return CT400Profile(
            backend=self.ct400_backend,
            dll_path=self.ct400_dll_path,
            tunics_gpib_address=self.tunics_gpib_address,
            tunics_laser_type=self.tunics_laser_type,
        )

    @property
    def pm5020_profile(self) -> PM5020Profile:
        return PM5020Profile(
            backend=self.pm5020_backend,
            resource_name=self.pm5020_resource_name,
            wrapper_path=self.pm5020_wrapper_path,
            wrapper_sha256=self.pm5020_wrapper_sha256,
            dll_path=self.pm5020_dll_path,
        )

    @property
    def edfa_profile(self) -> EDFAProfile:
        return EDFAProfile(
            backend=self.edfa_backend,
            gpib_resource_name=self.edfa_gpib_resource_name,
            gpib_timeout_ms=self.edfa_gpib_timeout_ms,
            gpib_write_termination=self.edfa_gpib_write_termination,
            gpib_read_termination=self.edfa_gpib_read_termination,
        )

    @property
    def piezo_profile(self) -> PiezoProfile:
        return PiezoProfile(
            dll_path=self.piezo_dll_path,
            left_serial=self.piezo_left_serial,
            right_serial=self.piezo_right_serial,
            left_usb_serial=self.piezo_left_usb_serial,
            right_usb_serial=self.piezo_right_usb_serial,
        )


class CameraConfig(BaseModel):
    """Configuration for a single camera instance from a ``[Camera:Name]`` INI section."""

    model_config = ConfigDict(extra="forbid")

    identifier: str = Field(
        min_length=1,
        description="Unique Vimba ID for the camera (e.g., 'DEV_...'). Primary key used to open the device.",
    )
    enabled: bool = Field(
        default=False, description="If True, the application will attempt to initialize this camera on startup."
    )
    name: str = Field(min_length=1, description="A user-friendly name for display in the GUI.")
    flip_horizontal: bool = Field(
        default=False, description="If True, the camera's video feed will be flipped horizontally."
    )
    backend: Literal["vimba", "simulation"] = Field(
        default="vimba", description="Explicit camera backend; simulation never acts as a Vimba fallback."
    )
    simulation_width: StrictConfigInt = Field(default=64, gt=1, description="Simulated mono8 frame width in pixels.")
    simulation_height: StrictConfigInt = Field(default=48, gt=1, description="Simulated mono8 frame height in pixels.")

    @field_validator("identifier", mode="before")
    @classmethod
    def _validate_identifier(cls, value: object) -> object:
        return _require_non_empty_text(value, field_name="Camera identifier")

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: object) -> object:
        return _require_non_empty_text(value, field_name="Camera name")


class ScanDefaults(BaseModel):
    """Default parameters for the CT400 Wavelength Scan panel."""

    model_config = ConfigDict(extra="forbid")

    start_wavelength_nm: StrictConfigFloat = Field(
        default=1550.0, allow_inf_nan=False, gt=0.0, le=5000.0, description="Default starting wavelength in nanometers."
    )
    end_wavelength_nm: StrictConfigFloat = Field(
        default=1560.0, allow_inf_nan=False, gt=0.0, le=5000.0, description="Default ending wavelength in nanometers."
    )
    resolution_pm: StrictConfigInt = Field(
        default=1, gt=0, le=1000, description="Default scan resolution step in picometers."
    )
    speed_nm_s: StrictConfigInt = Field(
        default=10, gt=0, le=100, description="Default laser sweep speed in nanometers per second."
    )
    laser_power: StrictConfigFloat = Field(default=1.0, allow_inf_nan=False, description="Default laser power value.")
    power_unit: Literal["mW", "dBm"] = Field(default="mW", description="Default unit for laser power ('mW' or 'dBm').")
    input_port: _StrictLaserPort = Field(default=1, description="Default laser input port on the CT400 (1-4).")
    min_wavelength_nm: StrictConfigFloat = Field(
        default=DEFAULT_MIN_WAVELENGTH_NM,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="The minimum wavelength boundary for the connected laser.",
    )
    max_wavelength_nm: StrictConfigFloat = Field(
        default=DEFAULT_MAX_WAVELENGTH_NM,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="The maximum wavelength boundary for the connected laser.",
    )
    safe_parking_wavelength: StrictConfigFloat = Field(
        default=DEFAULT_SAFE_PARKING_WAVELENGTH_NM,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="Wavelength to set the laser to when disabling or stopping operations.",
    )

    @model_validator(mode="after")
    def _validate_physical_bounds(self) -> ScanDefaults:
        validate_scan_wavelength_range(
            self.start_wavelength_nm,
            self.end_wavelength_nm,
            min_wavelength_nm=self.min_wavelength_nm,
            max_wavelength_nm=self.max_wavelength_nm,
        )
        validate_wavelength_nm(
            self.safe_parking_wavelength,
            min_wavelength_nm=self.min_wavelength_nm,
            max_wavelength_nm=self.max_wavelength_nm,
            field_name="Safe parking wavelength",
        )
        laser_power_to_mw(self.laser_power, self.power_unit)
        return self


class HistogramDefaults(BaseModel):
    """Default parameters for the Power Monitor (Histogram) panel."""

    model_config = ConfigDict(extra="forbid")

    wavelength_nm: StrictConfigFloat = Field(
        default=1550.0,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="Default wavelength for monitoring in nanometers.",
    )
    laser_power: StrictConfigFloat = Field(
        default=1.0, allow_inf_nan=False, description="Default laser power value for monitoring."
    )
    power_unit: Literal["mW", "dBm"] = Field(default="mW", description="Default unit for laser power ('mW' or 'dBm').")
    input_port: _StrictLaserPort = Field(
        default=1, description="Default laser input port on the CT400 for monitoring (1-4)."
    )
    detector_1_enabled: bool = Field(default=True, description="Default state for detector 1 checkbox.")
    detector_2_enabled: bool = Field(default=True, description="Default state for detector 2 checkbox.")
    detector_3_enabled: bool = Field(default=True, description="Default state for detector 3 checkbox.")
    detector_4_enabled: bool = Field(default=True, description="Default state for detector 4 checkbox.")

    @model_validator(mode="after")
    def _validate_physical_bounds(self) -> HistogramDefaults:
        laser_power_to_mw(self.laser_power, self.power_unit)
        return self


class UIConfig(BaseModel):
    """Configuration for general user interface behavior."""

    model_config = ConfigDict(extra="forbid")

    initial_width_ratio: StrictConfigFloat = Field(
        default=0.8,
        allow_inf_nan=False,
        gt=0.1,
        le=1.0,
        description="Initial window width as a ratio of the screen's available width (0.1 to 1.0).",
    )
    initial_height_ratio: StrictConfigFloat = Field(
        default=0.8,
        allow_inf_nan=False,
        gt=0.1,
        le=1.0,
        description="Initial window height as a ratio of the screen's available height (0.1 to 1.0).",
    )


def _record_unique_section(
    seen: dict[str, str],
    key: str,
    section_name: str,
    *,
    label: str = "configuration",
) -> None:
    if key in seen:
        previous_section = seen[key]
        raise ConfigSemanticError(f"Duplicate {label} section '{section_name}' (conflicts with '{previous_section}').")
    seen[key] = section_name


def _parse_camera_section(
    section_name: str,
    section_data: Mapping[str, Any],
    seen_camera_sections: dict[str, str],
    camera_identifier_sections: dict[str, str],
) -> tuple[str, CameraConfig]:
    camera_suffix = section_name.split(":", 1)[1].strip()
    if not camera_suffix:
        raise ConfigSemanticError(f"Camera section '{section_name}' must provide a non-empty suffix after 'Camera:'.")
    normalized_camera_section = f"camera:{camera_suffix.lower()}"
    _record_unique_section(seen_camera_sections, normalized_camera_section, section_name, label="camera")
    section_copy = dict(section_data)
    identifier = section_copy.get("identifier")
    if not isinstance(identifier, str) or not identifier.strip():
        raise ConfigSemanticError(f"Camera section '{section_name}' must provide a non-empty 'identifier'.")
    normalized_identifier = identifier.strip()
    if normalized_identifier in camera_identifier_sections:
        previous_section = camera_identifier_sections[normalized_identifier]
        raise ConfigSemanticError(
            f"Duplicate camera identifier '{normalized_identifier}' in sections "
            f"'{previous_section}' and '{section_name}'."
        )
    camera_identifier_sections[normalized_identifier] = section_name
    section_copy["identifier"] = normalized_identifier
    return normalized_identifier, CameraConfig(**section_copy)


def _coerce_ini_input_port(field_name: str, section_copy: dict[str, Any]) -> None:
    """Convert ASCII decimal string input_port values for Pydantic Literal[1, 2, 3, 4] fields."""
    if field_name not in ("scan_defaults", "histogram_defaults"):
        return
    raw_value = section_copy.get("input_port")
    if not isinstance(raw_value, str):
        return
    raw_port = raw_value.strip()
    if "_" not in raw_port and raw_port.isascii() and raw_port.isdecimal():
        section_copy["input_port"] = int(raw_port)


class AppConfig(BaseModel):
    """The main typed configuration class aggregating all validated config sections."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    _INI_SECTION_TO_FIELD: ClassVar[dict[str, str]] = {
        "logging": "logging",
        "instruments": "instruments",
        "scandefaults": "scan_defaults",
        "scan_defaults": "scan_defaults",
        "histogramdefaults": "histogram_defaults",
        "histogram_defaults": "histogram_defaults",
        "ui": "ui",
    }

    app_name: str = Field(
        default="IOPanel", alias="name", min_length=1, description="The application name, read from [App] section."
    )
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    instruments: InstrumentsConfig = Field(default_factory=InstrumentsConfig)
    scan_defaults: ScanDefaults = Field(default_factory=ScanDefaults, alias="scandefaults")
    histogram_defaults: HistogramDefaults = Field(default_factory=HistogramDefaults, alias="histogramdefaults")
    ui: UIConfig = Field(default_factory=UIConfig)
    cameras: dict[str, CameraConfig] = Field(default_factory=dict)

    @field_validator("app_name", mode="before")
    @classmethod
    def _validate_app_name(cls, value: object) -> object:
        return _require_non_empty_text(value, field_name="Application name")

    @model_validator(mode="after")
    def _validate_cross_section_bounds(self) -> AppConfig:
        validate_wavelength_nm(
            self.histogram_defaults.wavelength_nm,
            min_wavelength_nm=self.scan_defaults.min_wavelength_nm,
            max_wavelength_nm=self.scan_defaults.max_wavelength_nm,
            field_name="Histogram default wavelength",
        )
        return self

    def is_simulation_only_profile(self) -> bool:
        """Return True only when all configured backends and enabled cameras are simulated with no piezo bindings."""
        instruments = self.instruments
        return (
            instruments.ct400_backend == "simulation"
            and instruments.pm5020_backend == "simulation"
            and instruments.edfa_backend == "simulation"
            and not instruments.piezo_profile.has_any_binding
            and all(not camera.enabled or camera.backend == "simulation" for camera in self.cameras.values())
        )

    @classmethod
    def from_ini_file(cls, config_file: Path | str) -> AppConfig:
        """Load, parse, and validate an INI configuration file."""
        return cls.from_ini_dict(load_raw_config_from_ini(config_file))

    @classmethod
    def from_ini_dict(cls, config_dict: Mapping[str, Any]) -> AppConfig:
        """Adapt a configparser section mapping into a validated ``AppConfig``."""
        if not config_dict:
            raise ConfigSemanticError("The parsed configuration contains no sections.")

        init_data: dict[str, Any] = {}
        cameras_data: dict[str, CameraConfig] = {}
        seen_sections: dict[str, str] = {}
        seen_camera_sections: dict[str, str] = {}
        camera_identifier_sections: dict[str, str] = {}

        for section_name, section_data in config_dict.items():
            if not isinstance(section_data, Mapping):
                raise ConfigSemanticError(f"Configuration section '{section_name}' must map keys to values.")
            section_lower = section_name.lower()
            if section_lower.startswith("camera:"):
                cam_id, cam_cfg = _parse_camera_section(
                    section_name, section_data, seen_camera_sections, camera_identifier_sections
                )
                cameras_data[cam_id] = cam_cfg
                continue
            if section_lower == "app":
                _record_unique_section(seen_sections, "app", section_name)
                init_data["app_name"] = _AppSectionConfig(**dict(section_data)).name
                continue
            field_name = cls._INI_SECTION_TO_FIELD.get(section_lower)
            if field_name is None:
                raise ConfigSemanticError(f"Unrecognized configuration section '{section_name}'.")
            _record_unique_section(seen_sections, field_name, section_name)
            section_copy = dict(section_data)
            _coerce_ini_input_port(field_name, section_copy)
            init_data[field_name] = section_copy

        init_data["cameras"] = cameras_data
        return cls(**init_data)

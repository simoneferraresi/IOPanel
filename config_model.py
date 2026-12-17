"""Defines the type-safe configuration models for the application.

This module uses Pydantic to create strongly-typed data models that represent
the structure of the `config.ini` file. This approach provides several key
benefits:
1.  **Validation:** Automatically validates the configuration on load,
    preventing runtime errors from typos or incorrect data types.
2.  **Type-Safety:** Enables static analysis and autocompletion in IDEs.
3.  **Default Values:** Provides a single source of truth for default settings.
4.  **Clear Schema:** The models themselves serve as clear, enforceable
    documentation for the application's configuration structure.

The main class, `AppConfig`, aggregates all other configuration models and
includes a class method `from_ini_dict` to adapt the structure read by
Python's `configparser` into a format Pydantic can validate.
"""

import logging
import re
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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


def _require_non_empty_text(value: object, *, field_name: str) -> object:
    """Strip string values and reject empty or whitespace-only configuration strings."""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{field_name} must not be empty or whitespace-only.")
        return stripped
    return value


class ConfigSemanticError(ValueError):
    """Raised when parsed INI structure would silently lose user intent."""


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
    max_bytes: int = Field(default=5 * 1024 * 1024, gt=0, description="Maximum log file size in bytes before rotation.")
    backup_count: int = Field(default=3, ge=0, description="Number of old log files to keep after rotation.")

    @field_validator("file", mode="before")
    @classmethod
    def _validate_file(cls, value: object) -> object:
        return _require_non_empty_text(value, field_name="Log file path")

    @field_validator("max_bytes", "backup_count", mode="before")
    @classmethod
    def _validate_numeric_inputs(cls, value: object) -> object:
        return _reject_bool_and_underscore_numeric(value)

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
    edfa_gpib_timeout_ms: int = Field(default=3000, ge=100, le=60000)
    edfa_gpib_write_termination: Literal["none", "lf", "cr", "crlf"] = Field(default="none")
    edfa_gpib_read_termination: Literal["none", "lf", "cr", "crlf"] = Field(default="none")

    @field_validator("edfa_gpib_timeout_ms", "tunics_gpib_address", mode="before")
    @classmethod
    def _validate_numeric_inputs(cls, value: object) -> object:
        return _reject_bool_and_underscore_numeric(value)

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

    tunics_gpib_address: int = Field(
        default=10, ge=0, le=30, description="The GPIB address of the Tunics laser source (0-30)."
    )
    tunics_laser_type: str = Field(
        default="LS_TunicsT100s_HP",
        description="The model type of the Tunics laser, corresponding to a LaserSource enum member.",
    )

    @field_validator("tunics_laser_type")
    @classmethod
    def validate_tunics_laser_type(cls, laser_type: str) -> str:
        resolve_laser_source(laser_type)
        return laser_type

    piezo_dll_path: str = Field(default="", description="Path to the Thorlabs MDT_COMMAND_LIB.dll file.")
    piezo_left_serial: str = Field(default="", description="Legacy COM port / vendor identifier for left piezo.")
    piezo_right_serial: str = Field(default="", description="Legacy COM port / vendor identifier for right piezo.")
    piezo_left_usb_serial: str = Field(
        default="", description="Optional unique USB-interface serial for port-independent left piezo selection."
    )
    piezo_right_usb_serial: str = Field(
        default="", description="Optional unique USB-interface serial for port-independent right piezo selection."
    )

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


class CameraConfig(BaseModel):
    """Configuration for a single camera instance.

    Each camera to be used by the application should have its own corresponding
    `[Camera:Name]` section in the `config.ini` file.
    """

    model_config = ConfigDict(extra="forbid")

    identifier: str = Field(
        min_length=1,
        description="Unique Vimba ID for the camera (e.g., 'DEV_...'). This is the primary key used to open the device.",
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
    simulation_width: int = Field(default=64, gt=1, description="Simulated mono8 frame width in pixels.")
    simulation_height: int = Field(default=48, gt=1, description="Simulated mono8 frame height in pixels.")

    @field_validator("identifier", mode="before")
    @classmethod
    def _validate_identifier(cls, value: object) -> object:
        return _require_non_empty_text(value, field_name="Camera identifier")

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: object) -> object:
        return _require_non_empty_text(value, field_name="Camera name")

    @field_validator("simulation_width", "simulation_height", mode="before")
    @classmethod
    def _validate_numeric_inputs(cls, value: object) -> object:
        return _reject_bool_and_underscore_numeric(value)


class ScanDefaults(BaseModel):
    """Default parameters for the CT400 Wavelength Scan panel."""

    model_config = ConfigDict(extra="forbid")

    start_wavelength_nm: float = Field(
        default=1550.0,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="Default starting wavelength for a scan, in nanometers.",
    )
    end_wavelength_nm: float = Field(
        default=1560.0,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="Default ending wavelength for a scan, in nanometers.",
    )
    resolution_pm: int = Field(default=1, gt=0, le=1000, description="Default scan resolution step, in picometers.")
    speed_nm_s: int = Field(
        default=10, gt=0, le=100, description="Default laser sweep speed, in nanometers per second."
    )
    laser_power: float = Field(default=1.0, allow_inf_nan=False, description="Default laser power value.")
    power_unit: Literal["mW", "dBm"] = Field(default="mW", description="Default unit for laser power ('mW' or 'dBm').")
    input_port: Literal[1, 2, 3, 4] = Field(default=1, description="Default laser input port on the CT400 (1-4).")
    min_wavelength_nm: float = Field(
        default=DEFAULT_MIN_WAVELENGTH_NM,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="The minimum wavelength boundary for the connected laser.",
    )
    max_wavelength_nm: float = Field(
        default=DEFAULT_MAX_WAVELENGTH_NM,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="The maximum wavelength boundary for the connected laser.",
    )
    safe_parking_wavelength: float = Field(
        default=DEFAULT_SAFE_PARKING_WAVELENGTH_NM,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="Wavelength to set the laser to when disabling or stopping operations.",
    )

    @field_validator(
        "start_wavelength_nm",
        "end_wavelength_nm",
        "resolution_pm",
        "speed_nm_s",
        "laser_power",
        "input_port",
        "min_wavelength_nm",
        "max_wavelength_nm",
        "safe_parking_wavelength",
        mode="before",
    )
    @classmethod
    def _validate_numeric_inputs(cls, value: object) -> object:
        return _reject_bool_and_underscore_numeric(value)

    @model_validator(mode="after")
    def _validate_physical_bounds(self) -> "ScanDefaults":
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

    wavelength_nm: float = Field(
        default=1550.0,
        allow_inf_nan=False,
        gt=0.0,
        le=5000.0,
        description="Default wavelength for monitoring, in nanometers.",
    )
    laser_power: float = Field(
        default=1.0, allow_inf_nan=False, description="Default laser power value for monitoring."
    )
    power_unit: Literal["mW", "dBm"] = Field(default="mW", description="Default unit for laser power ('mW' or 'dBm').")
    input_port: Literal[1, 2, 3, 4] = Field(
        default=1, description="Default laser input port on the CT400 for monitoring (1-4)."
    )
    detector_1_enabled: bool = Field(default=True, description="Default state for detector 1 checkbox.")
    detector_2_enabled: bool = Field(default=True, description="Default state for detector 2 checkbox.")
    detector_3_enabled: bool = Field(default=True, description="Default state for detector 3 checkbox.")
    detector_4_enabled: bool = Field(default=True, description="Default state for detector 4 checkbox.")

    @field_validator("wavelength_nm", "laser_power", "input_port", mode="before")
    @classmethod
    def _validate_numeric_inputs(cls, value: object) -> object:
        return _reject_bool_and_underscore_numeric(value)

    @model_validator(mode="after")
    def _validate_physical_bounds(self) -> "HistogramDefaults":
        laser_power_to_mw(self.laser_power, self.power_unit)
        return self


class UIConfig(BaseModel):
    """Configuration for general user interface behavior."""

    model_config = ConfigDict(extra="forbid")

    initial_width_ratio: float = Field(
        default=0.8,
        allow_inf_nan=False,
        gt=0.1,
        le=1.0,
        description="Initial window width as a ratio of the screen's available width (0.1 to 1.0).",
    )
    initial_height_ratio: float = Field(
        default=0.8,
        allow_inf_nan=False,
        gt=0.1,
        le=1.0,
        description="Initial window height as a ratio of the screen's available height (0.1 to 1.0).",
    )

    @field_validator("initial_width_ratio", "initial_height_ratio", mode="before")
    @classmethod
    def _validate_numeric_inputs(cls, value: object) -> object:
        return _reject_bool_and_underscore_numeric(value)


class AppConfig(BaseModel):
    """The main typed configuration class for the entire application.

    This model aggregates all other configuration sections into a single,
    validated object. It is the primary configuration object used throughout
    the application.
    """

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
        default="IOPanel",
        alias="name",
        min_length=1,
        description="The application name, read from [App] section.",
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
    def _validate_cross_section_bounds(self) -> "AppConfig":
        validate_wavelength_nm(
            self.histogram_defaults.wavelength_nm,
            min_wavelength_nm=self.scan_defaults.min_wavelength_nm,
            max_wavelength_nm=self.scan_defaults.max_wavelength_nm,
            field_name="Histogram default wavelength",
        )
        return self

    @classmethod
    def from_ini_dict(cls, config_dict: dict) -> "AppConfig":
        """Creates an AppConfig instance from a raw dictionary from config.ini.

        This method acts as an adapter, transforming the dictionary structure
        produced by Python's `configparser` into the nested structure that
        Pydantic expects for validation. It specifically handles the mapping of
        `[section]` names to model field names and parses the dynamic
        `[Camera:...]` sections into a dictionary of CameraConfig objects.

        Args:
            config_dict: A dictionary where keys are section names from the INI
                file and values are dictionaries of key-value pairs within
                that section.

        Returns:
            A fully validated AppConfig instance.

        Raises:
            ConfigSemanticError: If the parsed INI has no sections or contains
                an unrecognized top-level section or invalid camera structure.
            pydantic.ValidationError: If the provided configuration data
                does not conform to the model schema.
        """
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
                camera_suffix = section_name.split(":", 1)[1].strip()
                if not camera_suffix:
                    raise ConfigSemanticError(
                        f"Camera section '{section_name}' must provide a non-empty suffix after 'Camera:'."
                    )
                normalized_camera_section = f"camera:{camera_suffix.lower()}"
                if normalized_camera_section in seen_camera_sections:
                    previous_section = seen_camera_sections[normalized_camera_section]
                    raise ConfigSemanticError(
                        f"Duplicate camera section '{section_name}' (conflicts with '{previous_section}')."
                    )
                seen_camera_sections[normalized_camera_section] = section_name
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
                cameras_data[normalized_identifier] = CameraConfig(**section_copy)
                continue

            if section_lower == "app":
                if "app" in seen_sections:
                    previous_section = seen_sections["app"]
                    raise ConfigSemanticError(
                        f"Duplicate configuration section '{section_name}' (conflicts with '{previous_section}')."
                    )
                seen_sections["app"] = section_name
                app_section = _AppSectionConfig(**dict(section_data))
                init_data["app_name"] = app_section.name
                continue

            field_name = cls._INI_SECTION_TO_FIELD.get(section_lower)
            if field_name is None:
                raise ConfigSemanticError(f"Unrecognized configuration section '{section_name}'.")

            if field_name in seen_sections:
                previous_section = seen_sections[field_name]
                raise ConfigSemanticError(
                    f"Duplicate configuration section '{section_name}' (conflicts with '{previous_section}')."
                )
            seen_sections[field_name] = section_name

            section_copy = dict(section_data)
            # configparser returns every INI value as a string. Pydantic v2 does not
            # coerce strings to values inside Literal[int, ...], so convert only
            # ASCII integer-shaped input_port values on our local copy and leave
            # invalid values for normal Pydantic validation.
            if field_name in ("scan_defaults", "histogram_defaults") and isinstance(
                section_copy.get("input_port"), str
            ):
                raw_port = section_copy["input_port"].strip()
                if "_" not in raw_port and raw_port.isascii() and raw_port.isdecimal():
                    section_copy["input_port"] = int(raw_port)

            init_data[field_name] = section_copy

        init_data["cameras"] = cameras_data
        return cls(**init_data)

import decimal
import inspect
import math
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, IntEnum, auto
from typing import Any, TypedDict

from hardware._validation import require_c_int32, require_enum_choice, require_finite_positive


# --- Custom Exceptions for Clear Error Reporting ---
class CT400Error(Exception):
    """Base exception class for all CT400-related errors."""


class CT400InitializationError(CT400Error):
    """Raised for errors during CT400 initialization or DLL loading."""


class CT400CommunicationError(CT400Error):
    """Raised for errors during communication with the CT400 device after successful initialization."""


# --- Enums Mirroring the C Header for Type Safety and Readability ---
class LaserSource(IntEnum):
    LS_TunicsPlus = 0
    LS_TunicsPurity = 1
    LS_TunicsReference = 2
    LS_TunicsT100s_HP = 3
    LS_TunicsT100r = 4
    LS_JdsuSws = 5
    LS_Agilent = 6


class LaserInput(IntEnum):
    LI_1 = 1
    LI_2 = 2
    LI_3 = 3
    LI_4 = 4


class Detector(IntEnum):
    """
    Enumeration for the detector channels.
    Note: POUT is treated separately. DE_5 is defined in the header but
    is not readable by the `CT400_ReadPowerDetectors` function.
    """

    POUT = 0
    DE_1 = 1
    DE_2 = 2
    DE_3 = 3
    DE_4 = 4
    DE_5 = 5


class Enable(IntEnum):
    DISABLE = 0
    ENABLE = 1


class Unit(IntEnum):
    Unit_mW = 0
    Unit_dBm = 1


@dataclass(frozen=True)
class PowerData:
    """Represents an instantaneous power reading from all CT400 detectors."""

    pout: float
    detectors: "dict[Detector, float]"


class CT400ScanCode(IntEnum):
    """ScanWaitEnd codes documented by CT400 Programming Guide 1.4.

    Unknown values remain plain integers in ScanWaitResult.raw_code.  These
    names describe vendor codes only; application errors have no vendor code.
    """

    SUCCESS = 0
    USER_CANCELLED = 1
    DATA_EXCHANGE_DSP_FAILURE = 2
    WAVELENGTH_REFERENCING_ERROR = 3
    SWITCH_FAILURE = 4
    DSP_COMMUNICATION_FAILURE = 5
    WARNING_100 = 100
    WARNING_101 = 101
    WARNING_102 = 102
    WARNING_103 = 103
    WARNING_104 = 104
    WARNING_106 = 106
    WARNING_108 = 108
    WARNING_109 = 109
    WARNING_110 = 110
    WARNING_111 = 111
    WARNING_112 = 112
    WARNING_113 = 113
    WARNING_114 = 114
    WARNING_115 = 115
    WARNING_117 = 117
    WARNING_118 = 118
    WARNING_119 = 119
    WARNING_120 = 120
    WARNING_121 = 121
    WARNING_122 = 122
    WARNING_123 = 123
    WARNING_124 = 124
    # Scan is performed after sampling resolution is adjusted.
    WARNING_999 = 999


class CT400ScanResultKind(Enum):
    SUCCESS = auto()
    USER_CANCELLED = auto()
    FATAL_ERROR = auto()
    WARNING = auto()
    UNEXPECTED = auto()


_CT400_WARNING_CODES = frozenset((*range(100, 105), 106, *range(108, 116), *range(117, 125), 999))


@dataclass(frozen=True)
class ScanWaitResult:
    """Raw ScanWaitEnd result plus a classification from the vendor guide."""

    raw_code: int
    error_message: str

    @property
    def kind(self) -> CT400ScanResultKind:
        if self.raw_code == CT400ScanCode.SUCCESS:
            return CT400ScanResultKind.SUCCESS
        if self.raw_code == CT400ScanCode.USER_CANCELLED:
            return CT400ScanResultKind.USER_CANCELLED
        if 2 <= self.raw_code <= 5:
            return CT400ScanResultKind.FATAL_ERROR
        if self.raw_code in _CT400_WARNING_CODES:
            return CT400ScanResultKind.WARNING
        return CT400ScanResultKind.UNEXPECTED


@dataclass(frozen=True)
class InstrumentError:
    """
    A structured object to represent an error from an instrument.
    This is emitted by signals instead of a raw string.
    """

    code: int | None
    message: str
    source: str  # e.g., "ScanWorker", "PowerFetchWorker"
    kind: CT400ScanResultKind | None = None

    @property
    def code_name(self) -> str:
        if self.code is None:
            return "APPLICATION_ERROR"
        try:
            return CT400ScanCode(self.code).name
        except ValueError:
            return str(self.code)


def _to_finite_decimal(value: float | Decimal, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite number, not bool")  # noqa: TRY004
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{field_name} must be finite")
        return value
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite")
        return Decimal(str(value))
    raise ValueError(f"{field_name} must be a finite number")


def predicted_sample_count(
    start_wavelength_nm: float | Decimal,
    end_wavelength_nm: float | Decimal,
    resolution_pm: int,
) -> int:
    """Return inclusive resampled CT400 point count using exact Decimal picometer math.

    Uses ``floor(span_pm / resolution_pm) + 1`` so the generated wavelength grid
    never exceeds ``end_wavelength_nm`` and matches ``DummyCT400.get_data_points()``.
    Physical CT400 rounding on non-divisible spans is tracked under lab Gate Q1-D.
    """
    start_nm = _to_finite_decimal(start_wavelength_nm, "start_wavelength_nm")
    end_nm = _to_finite_decimal(end_wavelength_nm, "end_wavelength_nm")
    if start_nm >= end_nm:
        raise ValueError("start_wavelength_nm must be less than end_wavelength_nm")
    if isinstance(resolution_pm, bool) or not isinstance(resolution_pm, int) or resolution_pm <= 0:
        raise ValueError("resolution_pm must be a positive integer")
    with decimal.localcontext() as ctx:
        ctx.prec = 50
        span_pm = (end_nm - start_nm) * Decimal(1000)
        num_intervals = int(span_pm // Decimal(resolution_pm))
    return num_intervals + 1


@dataclass(frozen=True, slots=True)
class CT400LaserConfig:
    """Validated CT400 laser-input configuration passed to ``AbstractCT400.set_laser``."""

    laser_input: LaserInput
    enable: Enable
    gpib_address: int
    laser_type: LaserSource
    min_wavelength: float
    max_wavelength: float
    speed: int

    def __post_init__(self) -> None:
        validated_input = require_enum_choice(self.laser_input, LaserInput, "laser_input")
        validated_enable = require_enum_choice(self.enable, Enable, "enable")
        validated_type = require_enum_choice(self.laser_type, LaserSource, "laser_type")
        validated_gpib = require_c_int32(self.gpib_address, "gpib_address", min_value=0)
        validated_speed = require_c_int32(self.speed, "speed", min_value=1)
        validated_min_wl = require_finite_positive(self.min_wavelength, "min_wavelength")
        validated_max_wl = require_finite_positive(self.max_wavelength, "max_wavelength")
        if validated_min_wl >= validated_max_wl:
            raise ValueError(
                f"min_wavelength ({validated_min_wl}) must be less than max_wavelength ({validated_max_wl})."
            )
        object.__setattr__(self, "laser_input", validated_input)
        object.__setattr__(self, "enable", validated_enable)
        object.__setattr__(self, "laser_type", validated_type)
        object.__setattr__(self, "gpib_address", validated_gpib)
        object.__setattr__(self, "min_wavelength", validated_min_wl)
        object.__setattr__(self, "max_wavelength", validated_max_wl)
        object.__setattr__(self, "speed", validated_speed)


class CT400LaserConfigKwargs(TypedDict, total=False):
    """Keyword arguments accepted by ``AbstractCT400.set_laser``."""

    laser_input: LaserInput
    enable: Enable
    gpib_address: int
    laser_type: LaserSource
    min_wavelength: float
    max_wavelength: float
    speed: int


_SET_LASER_LEGACY_SIGNATURE = inspect.Signature(
    [
        inspect.Parameter(name, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        for name in (
            "laser_input",
            "enable",
            "gpib_address",
            "laser_type",
            "min_wavelength",
            "max_wavelength",
            "speed",
        )
    ]
)


def resolve_ct400_laser_config(
    args: tuple[Any, ...],
    config: CT400LaserConfig | None,
    kwargs: Mapping[str, Any],
) -> CT400LaserConfig:
    """Resolve and validate ``set_laser`` arguments from config object or legacy 7-arg forms."""
    if config is not None:
        if args or kwargs:
            raise TypeError("Pass either config or individual set_laser arguments, not both.")
        if not isinstance(config, CT400LaserConfig):
            raise TypeError(f"config must be a CT400LaserConfig, got {type(config).__name__}.")
        return config
    if len(args) == 1 and isinstance(args[0], CT400LaserConfig):
        if kwargs:
            raise TypeError("Pass either CT400LaserConfig or individual set_laser arguments, not both.")
        return args[0]
    bound = _SET_LASER_LEGACY_SIGNATURE.bind(*args, **kwargs)
    return CT400LaserConfig(**bound.arguments)

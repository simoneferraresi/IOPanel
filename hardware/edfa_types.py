"""Pure, unit-explicit models for the IPG EAD-2K-C read-only integration.

Status bits follow the photographed EAD-2K-C manual, P21-006000 Rev A,
page 29. Status flags must never be treated as an independent safety interlock.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto

from hardware._validation import require_finite_real

# Bounded photodiode dark-offset tolerance for linear optical-power readbacks
# (INP? in mW, SOUR:POW? in W). Replies strictly below these floors remain
# protocol errors; replies within [floor, 0) are clamped to 0.0 while retaining
# raw_negative_offset so small dark-noise offsets never latch EDFAState.ERROR.
LINEAR_DARK_OFFSET_FLOOR_W = -0.05
LINEAR_DARK_OFFSET_FLOOR_MW = -0.05

# Shared status-register bitmasks checked for mid-snapshot consistency.
TELEMETRY_CONSISTENCY_BITS = (1 << 18) | (1 << 21) | (1 << 22)
CONFIGURATION_CONSISTENCY_BITS = TELEMETRY_CONSISTENCY_BITS | (1 << 0) | (1 << 9) | (1 << 16) | (1 << 20)


def _require_edfa_real(value: object, name: str, *, min_value: float | None = None) -> float:
    return require_finite_real(value, name, min_value=min_value)


def _require_edfa_optional_real(value: object, name: str) -> float | None:
    if value is None:
        return None
    return require_finite_real(value, name)


class EDFAState(Enum):
    DISCONNECTED = auto()
    IDLE = auto()
    ERROR = auto()


class EDFAControlMode(Enum):
    ACC = auto()
    APC = auto()
    AGC = auto()


class PowerUnit(Enum):
    W = "W"
    MW = "mW"
    DBM = "dBm"


class EDFAStateError(RuntimeError):
    """An operation is not permitted in the current backend state."""


class EDFACommunicationError(RuntimeError):
    """A transport call failed; device state must be re-established."""


class EDFAProtocolError(ValueError):
    """A read-only command returned an unrecognized or invalid response."""


@dataclass(frozen=True, slots=True)
class EDFAOpticalPower:
    value: float
    unit: PowerUnit
    raw_negative_offset: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.unit, PowerUnit):
            raise TypeError("unit must be a PowerUnit")
        if type(self.value) is bool or not isinstance(self.value, (int, float)):
            raise TypeError("optical power must be a finite real number")
        if not math.isfinite(self.value):
            raise ValueError("optical power must be finite")
        if self.unit is not PowerUnit.DBM and self.value < 0:
            raise ValueError("linear optical power cannot be negative")
        if self.raw_negative_offset is not None:
            if type(self.raw_negative_offset) is bool or not isinstance(self.raw_negative_offset, (int, float)):
                raise TypeError("raw_negative_offset must be a finite real number")
            if not math.isfinite(self.raw_negative_offset):
                raise ValueError("raw_negative_offset must be finite")
            if self.unit is PowerUnit.DBM:
                raise ValueError("raw_negative_offset only applies to linear optical power units")
            if self.raw_negative_offset >= 0:
                raise ValueError("raw_negative_offset must be strictly negative")
            if self.value != 0.0:
                raise ValueError("dark-offset readings must report clamped linear value 0.0")

    @property
    def is_dark_offset_clamped(self) -> bool:
        return self.raw_negative_offset is not None

    @classmethod
    def from_measured_linear_or_dbm(cls, value: float, unit: PowerUnit) -> EDFAOpticalPower:
        """Construct optical power from a monitor readback, clamping tiny negative dark offsets."""
        if not isinstance(unit, PowerUnit):
            raise TypeError("unit must be a PowerUnit")
        if type(value) is bool or not isinstance(value, (int, float)):
            raise TypeError("optical power must be a finite real number")
        if not math.isfinite(value):
            raise ValueError("optical power must be finite")
        normalized = 0.0 if value == 0.0 else float(value)
        if unit is PowerUnit.DBM or normalized >= 0.0:
            return cls(normalized, unit)
        floor = LINEAR_DARK_OFFSET_FLOOR_MW if unit is PowerUnit.MW else LINEAR_DARK_OFFSET_FLOOR_W
        if normalized >= floor:
            return cls(0.0, unit, raw_negative_offset=normalized)
        raise ValueError(
            f"linear optical power {normalized} {unit.value} is below the dark-offset floor ({floor} {unit.value})"
        )


@dataclass(frozen=True, slots=True)
class EDFAStatus:
    """Unmodified 32-bit status word with manual-defined interpretations.

    In particular, bit 5 is described as 'emission is starting' and is NOT
    reliable confirmation of steady optical emission.
    """

    raw_word: int

    def __post_init__(self) -> None:
        if type(self.raw_word) is not int or not 0 <= self.raw_word <= 0xFFFFFFFF:
            raise ValueError("raw_word must be an unsigned 32-bit integer")

    def _bit(self, index: int) -> bool:
        return bool(self.raw_word & (1 << index))

    @property
    def interlock_open(self) -> bool:
        return self._bit(2)

    @property
    def overtemperature(self) -> bool:
        return self._bit(3)

    @property
    def input_power_low(self) -> bool:
        return self._bit(4)

    @property
    def emission_starting(self) -> bool:
        return self._bit(5)

    @property
    def back_reflection_alarm(self) -> bool:
        return self._bit(6)

    @property
    def three_second_startup(self) -> bool:
        return self._bit(14)

    @property
    def logarithmic_power_units(self) -> bool:
        return self._bit(18)

    @property
    def agc_available(self) -> bool:
        return self._bit(20)

    @property
    def input_monitor_available(self) -> bool:
        return self._bit(21)

    @property
    def back_reflection_monitor_available(self) -> bool:
        return self._bit(22)

    @property
    def control_mode(self) -> EDFAControlMode | None:
        active = [
            mode
            for bit, mode in ((0, EDFAControlMode.APC), (9, EDFAControlMode.AGC), (16, EDFAControlMode.ACC))
            if self._bit(bit)
        ]
        return active[0] if len(active) == 1 else None

    @property
    def known_fault_reported(self) -> bool:
        return self.interlock_open or self.overtemperature or self.input_power_low or self.back_reflection_alarm

    @property
    def unassigned_bits(self) -> int:
        defined = (0, 2, 3, 4, 5, 6, 9, 14, 16, 17, 18, 20, 21, 22)
        mask = sum(1 << bit for bit in defined)
        return self.raw_word & (0xFFFFFFFF ^ mask)


@dataclass(frozen=True, slots=True)
class EDFATelemetry:
    """Read-only snapshot. Sequential queries are not atomic."""

    status: EDFAStatus
    output_power: EDFAOpticalPower | None
    diode_current_a: float
    case_temperature_c: float
    acquired_at_utc: datetime
    input_power: EDFAOpticalPower | None = None
    minimum_input_power: EDFAOpticalPower | None = None
    power_setpoint: EDFAOpticalPower | None = None
    back_reflection_percent_of_max: float | None = None
    output_power_non_numeric_reply: str | None = None

    def __post_init__(self) -> None:
        # The real EAD-2K-C returned 'Off' to SOUR:POW? during its
        # first read-only, emission-disabled GPIB qualification. Do not
        # fabricate a measured zero or infer optical safety from this token.
        if self.output_power is None:
            if self.output_power_non_numeric_reply != "Off":
                raise ValueError("Missing output power requires the explicit instrument 'Off' reply")
        elif self.output_power_non_numeric_reply is not None:
            raise ValueError("A numeric output-power reading cannot also report 'Off'")
        if self.acquired_at_utc.tzinfo is None or self.acquired_at_utc.utcoffset() is None:
            raise ValueError("acquired_at_utc must be timezone-aware")
        object.__setattr__(self, "acquired_at_utc", self.acquired_at_utc.astimezone(UTC))
        for name in ("diode_current_a", "case_temperature_c", "back_reflection_percent_of_max"):
            value = getattr(self, name)
            if value is not None:
                if type(value) is bool or not isinstance(value, (int, float)):
                    raise TypeError(f"{name} must be a real number")
                if not math.isfinite(value):
                    raise ValueError(f"{name} must be finite")
        if self.diode_current_a < 0:
            raise ValueError("diode_current_a cannot be negative")
        if self.back_reflection_percent_of_max is not None and self.back_reflection_percent_of_max < 0:
            raise ValueError("back_reflection_percent_of_max cannot be negative")


@dataclass(frozen=True, slots=True)
class EDFAConfiguration:
    """Explicitly requested read-only settings/limits, not a telemetry sample.

    Numeric fields are device readbacks. None in the gain fields means the
    status register did not advertise AGC capability; it is not zero gain.
    The five raw GPIB responses are retained for supervised qualification.
    """

    status: EDFAStatus
    power_limit: EDFAOpticalPower
    diode_current_setpoint_a: float
    diode_current_limit_a: float
    acquired_at_utc: datetime
    gain_setpoint_db: float | None = None
    gain_limit_db: float | None = None
    raw_replies: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.acquired_at_utc.tzinfo is None or self.acquired_at_utc.utcoffset() is None:
            raise ValueError("acquired_at_utc must be timezone-aware")
        object.__setattr__(self, "acquired_at_utc", self.acquired_at_utc.astimezone(UTC))
        _require_edfa_real(self.diode_current_setpoint_a, "diode_current_setpoint_a", min_value=0.0)
        _require_edfa_real(self.diode_current_limit_a, "diode_current_limit_a", min_value=0.0)
        _require_edfa_optional_real(self.gain_setpoint_db, "gain_setpoint_db")
        _require_edfa_optional_real(self.gain_limit_db, "gain_limit_db")
        if (self.gain_setpoint_db is None) != (self.gain_limit_db is None):
            raise ValueError("gain setpoint and limit must both be available or both absent")
        if not self.status.agc_available and self.gain_setpoint_db is not None:
            raise ValueError("gain fields cannot be reported without advertised AGC capability")
        expected_power_unit = PowerUnit.DBM if self.status.logarithmic_power_units else PowerUnit.W
        if self.power_limit.unit is not expected_power_unit:
            raise ValueError("power limit unit disagrees with status bit 18")


# Bitmask of status-register fields whose change invalidates cached read-only configuration.
EDFA_CONFIG_INVALIDATION_BITS = (1 << 0) | (1 << 9) | (1 << 16) | (1 << 18) | (1 << 20)


def format_edfa_power(value: EDFAOpticalPower | None, *, nonnumeric_reply: str | None = None) -> str:
    """Format an optical power reading, dark-offset clamp, or explicit non-numeric reply."""
    if value is None:
        return f"{nonnumeric_reply} (instrument reply; not a measurement)" if nonnumeric_reply else "—"
    if value.raw_negative_offset is not None:
        return f"{value.value:.5g} {value.unit.value} (dark offset: {value.raw_negative_offset:.5g} {value.unit.value})"
    return f"{value.value:.5g} {value.unit.value}"


@dataclass(frozen=True, slots=True)
class EDFAAlarmDisplay:
    """Pure presentation view of EDFA transient startup flags, faults, and status observations."""

    emission_starting_text: str
    emission_starting_alert: bool
    three_second_startup_text: str
    three_second_startup_alert: bool
    startup_banner_text: str | None
    alarms: tuple[str, ...]
    observations_summary: str


@dataclass(frozen=True, slots=True)
class EDFATelemetryView:
    """Pure formatted display fields and alarm/invalidation summary for one telemetry sample."""

    field_texts: tuple[tuple[str, str], ...]
    alarms: EDFAAlarmDisplay
    invalidates_configuration: bool


@dataclass(frozen=True, slots=True)
class EDFAObservationStatusInput:
    """Pure state bundle formatted into the persistent EDFA status-bar observation text."""

    backend_mode: str
    state: EDFAState
    activity: str
    operation_pending: bool
    monitoring: bool
    last_error: str | None
    last_observations: str | None


def _collect_edfa_alarms(report: EDFATelemetry) -> tuple[str, ...]:
    status = report.status
    flag_messages: tuple[tuple[bool, str], ...] = (
        (status.emission_starting, "Emission starting (bit 5 — not proof of steady emission)"),
        (status.three_second_startup, "3-second startup active (bit 14)"),
        (status.interlock_open, "Interlock open"),
        (status.overtemperature, "Overtemperature"),
        (status.input_power_low, "Input-low flag"),
        (status.back_reflection_alarm, "Back-reflection alarm"),
    )
    alarms = [label for active, label in flag_messages if active]
    if status.unassigned_bits:
        alarms.append(f"Unassigned status bits set (0x{status.unassigned_bits:08X})")
    if (
        report.input_power is not None
        and report.minimum_input_power is not None
        and report.input_power.unit is report.minimum_input_power.unit
        and report.input_power.value < report.minimum_input_power.value
    ):
        alarms.append("Input reading below device threshold (even if the input-low flag is clear)")
    return tuple(alarms)


def format_edfa_alarms(report: EDFATelemetry) -> EDFAAlarmDisplay:
    """Format EDFA startup bits, fault flags, startup banner, and observation summary."""
    status = report.status
    startup_flags = [
        label
        for active, label in (
            (status.emission_starting, "Emission starting (bit 5)"),
            (status.three_second_startup, "3-second startup (bit 14)"),
        )
        if active
    ]
    banner_text = (
        f"TRANSIENT STARTUP STATE: {'; '.join(startup_flags)}"
        " — read-only indicator; not proof of steady emission or optical safety."
        if startup_flags
        else None
    )
    alarms = _collect_edfa_alarms(report)
    summary = "; ".join(alarms) if alarms else "No alarm bits asserted (not a safety check)"
    return EDFAAlarmDisplay(
        emission_starting_text=(
            "ASSERTED (bit 5 — startup in progress; not proof of steady emission)"
            if status.emission_starting
            else "Clear (not a safety check)"
        ),
        emission_starting_alert=status.emission_starting,
        three_second_startup_text=(
            "ASSERTED (bit 14 — 3 s startup delay active)" if status.three_second_startup else "Clear"
        ),
        three_second_startup_alert=status.three_second_startup,
        startup_banner_text=banner_text,
        alarms=alarms,
        observations_summary=summary,
    )


def format_edfa_telemetry_view(
    report: EDFATelemetry,
    *,
    previous_configuration: EDFAConfiguration | None = None,
) -> EDFATelemetryView:
    """Format a read-only ``EDFATelemetry`` sample into widget field strings and alarm metadata."""
    status = report.status
    alarms = format_edfa_alarms(report)
    invalidates_configuration = previous_configuration is not None and bool(
        (previous_configuration.status.raw_word ^ status.raw_word) & EDFA_CONFIG_INVALIDATION_BITS
    )
    refl = (
        f"{report.back_reflection_percent_of_max:.5g} %"
        if report.back_reflection_percent_of_max is not None
        else "Not available"
    )
    fields: tuple[tuple[str, str], ...] = (
        (
            "edfaOutputLabel",
            format_edfa_power(report.output_power, nonnumeric_reply=report.output_power_non_numeric_reply),
        ),
        ("edfaInputLabel", format_edfa_power(report.input_power)),
        ("edfaInputThresholdLabel", format_edfa_power(report.minimum_input_power)),
        ("edfaSetpointLabel", format_edfa_power(report.power_setpoint)),
        ("edfaCurrentLabel", f"{report.diode_current_a:.5g} A"),
        ("edfaTemperatureLabel", f"{report.case_temperature_c:.5g} °C"),
        ("edfaReflectionLabel", refl),
        ("edfaControlModeLabel", status.control_mode.name if status.control_mode else "Unknown"),
        ("edfaRawStatusLabel", f"{status.raw_word} (0x{status.raw_word:08X})"),
        ("edfaUpdatedLabel", report.acquired_at_utc.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")),
        ("edfaEmissionStartingLabel", alarms.emission_starting_text),
        ("edfaThreeSecondStartupLabel", alarms.three_second_startup_text),
    )
    return EDFATelemetryView(field_texts=fields, alarms=alarms, invalidates_configuration=invalidates_configuration)


def _format_optional_gain(value: float | None, *, agc_available: bool) -> str:
    if value is not None:
        return f"{value:.5g} dB"
    return "Not available" if not agc_available else "—"


def format_edfa_configuration_fields(report: EDFAConfiguration) -> tuple[tuple[str, str], ...]:
    """Format a read-only ``EDFAConfiguration`` snapshot into widget field strings."""
    agc = report.status.agc_available
    return (
        ("edfaPowerLimitLabel", format_edfa_power(report.power_limit)),
        ("edfaCurrentSetpointLabel", f"{report.diode_current_setpoint_a:.5g} A"),
        ("edfaCurrentLimitLabel", f"{report.diode_current_limit_a:.5g} A"),
        ("edfaGainSetpointLabel", _format_optional_gain(report.gain_setpoint_db, agc_available=agc)),
        ("edfaGainLimitLabel", _format_optional_gain(report.gain_limit_db, agc_available=agc)),
        ("edfaConfigUpdatedLabel", report.acquired_at_utc.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")),
    )


def format_edfa_observations_status(status_input: EDFAObservationStatusInput) -> str:
    """Format the persistent EDFA status-bar text combining backend mode and observation detail."""
    prefix = "EDFA [SIM]" if status_input.backend_mode == "simulation" else "EDFA [GPIB]"
    if status_input.last_error:
        detail = "Error — see EDFA tab"
    elif status_input.operation_pending:
        detail = status_input.activity
    elif status_input.state is EDFAState.DISCONNECTED:
        detail = "Disconnected"
    elif status_input.state is EDFAState.ERROR:
        detail = "Recovery required"
    elif status_input.last_observations is not None:
        detail = status_input.last_observations
    else:
        detail = "Monitoring — awaiting telemetry" if status_input.monitoring else "Connected — awaiting telemetry"
    return f"{prefix}: {detail}"

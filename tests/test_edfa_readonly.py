"""Zero-Qt read-only EDFA protocol, GPIB transport, extended readback, and simulator tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

import hardware.ipg_ead2kc as edfa_backend_module
from config_model import AppConfig, InstrumentsConfig
from hardware.dummy_edfa import DummyEDFA
from hardware.edfa_gpib import (
    _READ_QUERIES,
    EXTENDED_READ_QUERIES,
    GPIBReadOnlyReader,
    parse_identity,
    parse_number,
    parse_optical_power,
    parse_output_power,
    parse_status,
)
from hardware.edfa_types import (
    LINEAR_DARK_OFFSET_FLOOR_MW,
    LINEAR_DARK_OFFSET_FLOOR_W,
    EDFACommunicationError,
    EDFAConfiguration,
    EDFAControlMode,
    EDFAOpticalPower,
    EDFAProtocolError,
    EDFAState,
    EDFAStateError,
    EDFAStatus,
    EDFATelemetry,
    PowerUnit,
)
from hardware.ipg_ead2kc import (
    IPGEAD2KCGPIB,
    VI_GPIB_REN_ADDRESS_GTL,
    VI_GPIB_REN_DEASSERT_GTL,
    GPIBLocalOnCloseMode,
)
from tools.edfa_readonly_probe import run as run_edfa_probe
from tools.edfa_readonly_probe import summarize_telemetry

RESOURCE = "GPIB0::10::INSTR"
GOOD_STATUS = (1 << 0) | (1 << 21) | (1 << 22)
AGC_AVAILABLE = (1 << 0) | (1 << 20) | (1 << 21)
EXTENDED_REPLIES = {
    "SOUR:POW:LIM:HIGH?": "2.0",
    "SOUR:CURR:SPO?": "0.25",
    "SOUR:CURR:LIM:HIGH?": "1.20",
    "SOUR:GAIN:SPO?": "15.5",
    "SOUR:GAIN:LIM:HIGH?": "30.0",
}


# =============================================================================
# 1. Read-Only SCPI Parsers, Allowlist & DummyEDFA
# =============================================================================


def _make_session(
    replies=None, *, identity="IPG PHOTONICS,EAD-2K-C,FA160101", status=GOOD_STATUS, change_status=False, **overrides
) -> FakeSession:
    session = FakeSession(replies=replies, identity=identity, status=status, change_status=change_status)
    session.response_overrides.update(overrides)
    return session


def _replies(*, status: int = GOOD_STATUS) -> dict[str, str]:
    return {
        "*IDN?": "IPG, EAD-2K-C, FA160101",
        "SOUR:POW:STAT?": f"{status}\r\n",
        "SOUR:POW?": "0.0",
        "SOUR:POW:SPO?": "1.2",
        "SOUR:CURR?": "0.0",
        "SOUR:TEMP:LEV?": "28.9",
        "INP?": "1.23",
        "INP:LIM:LOW?": "0.50",
        "SOUR:POW:BACK?": "27",
    }


@pytest.mark.parametrize(
    ("fn", "raw"),
    [
        *((parse_number, v) for v in ("", "\r\n", "nan", "inf", "-inf", "1,25", "1.0 W", "not a number")),
        *((parse_status, v) for v in ("-1", "4294967296", "0x8000", "1.25", "STA: something", "1\n2", "")),
        *(
            (lambda v: parse_output_power(v, PowerUnit.W), v)
            for v in ("Off!", "Output Off", "Error", "Disabled", "", "nan", "inf")
        ),
    ],
)
def test_scpi_parsers_reject_invalid_values(fn, raw: str) -> None:
    with pytest.raises(EDFAProtocolError):
        fn(raw)


def test_scpi_parsers_accept_valid_numbers_status_and_output_power() -> None:
    assert parse_number("2.31\r\n") == pytest.approx(2.31) and parse_number("-3.0") == pytest.approx(-3.0)
    for raw in ("123", "STA: 123", "sta:123\r\n"):
        assert parse_status(raw).raw_word == 123
    for raw in ("Off", "off", "OFF", " Off\r\n "):
        assert parse_output_power(raw, PowerUnit.W) == (None, "Off")
    assert parse_output_power("0.0", PowerUnit.W) == (EDFAOpticalPower(0.0, PowerUnit.W), None)


def test_status_bits_and_conflicting_modes_are_preserved() -> None:
    word = sum(1 << i for i in (0, 2, 3, 4, 5, 6, 14, 17, 18, 20, 21, 22, 31))
    status = EDFAStatus(word)
    assert status.control_mode is EDFAControlMode.APC
    assert status.interlock_open and status.overtemperature and status.input_power_low
    assert status.emission_starting and status.three_second_startup and status.back_reflection_alarm
    assert status.logarithmic_power_units and status.input_monitor_available and status.agc_available
    assert status.known_fault_reported
    assert status.unassigned_bits == 1 << 31
    assert EDFAStatus((1 << 0) | (1 << 16)).control_mode is None
    assert EDFAStatus(0).control_mode is None


@pytest.mark.parametrize("word", [-1, 2**32, 1.0, True])
def test_status_rejects_invalid_words(word: int) -> None:
    with pytest.raises(ValueError):
        EDFAStatus(word)


def test_read_only_reader_uses_exact_allowlist_and_preserves_units() -> None:
    session = _make_session(_replies())
    reader = GPIBReadOnlyReader(session)
    assert reader.identify() == "IPG, EAD-2K-C, FA160101"
    report = reader.read_telemetry()
    assert report.status.control_mode is EDFAControlMode.APC and report.acquired_at_utc.utcoffset() is not None
    assert report.output_power == EDFAOpticalPower(0.0, PowerUnit.W) and report.power_setpoint == EDFAOpticalPower(
        1.2, PowerUnit.W
    )
    assert report.input_power == EDFAOpticalPower(
        1.23, PowerUnit.MW
    ) and report.minimum_input_power == EDFAOpticalPower(0.5, PowerUnit.MW)
    assert report.back_reflection_percent_of_max == 27.0 and report.case_temperature_c == 28.9
    assert session.calls == [
        "*IDN?",
        "SOUR:POW:STAT?",
        "SOUR:POW?",
        "SOUR:POW:SPO?",
        "SOUR:CURR?",
        "SOUR:TEMP:LEV?",
        "INP?",
        "INP:LIM:LOW?",
        "SOUR:POW:BACK?",
    ]
    assert all(command.endswith("?") for command in session.calls)


def test_read_only_reader_skips_unavailable_monitors() -> None:
    session = _make_session(_replies(status=1 << 16))
    report = GPIBReadOnlyReader(session).read_telemetry()
    assert report.status.control_mode is EDFAControlMode.ACC
    assert (report.input_power, report.minimum_input_power, report.back_reflection_percent_of_max) == (None, None, None)
    assert "INP?" not in session.calls and "SOUR:POW:BACK?" not in session.calls


def test_logarithmic_units_are_not_confused_with_watts() -> None:
    session = _make_session(
        _replies(status=(1 << 18) | (1 << 21)),
        **{"SOUR:POW?": "33.0", "SOUR:POW:SPO?": "32.0", "INP?": "0.0", "INP:LIM:LOW?": "-3.0"},
    )
    report = GPIBReadOnlyReader(session).read_telemetry()
    assert report.output_power.unit is PowerUnit.DBM
    assert report.input_power == EDFAOpticalPower(0, PowerUnit.DBM)
    assert report.minimum_input_power == EDFAOpticalPower(-3, PowerUnit.DBM)


def test_invalid_response_fails_closed_and_never_writes() -> None:
    session = _make_session(_replies(), **{"SOUR:POW?": "not a power"})
    with pytest.raises(EDFAProtocolError):
        GPIBReadOnlyReader(session).read_telemetry()
    with pytest.raises(EDFAProtocolError):
        GPIBReadOnlyReader(session)._query("SOUR:POW:STAT 1")
    assert session.calls == ["SOUR:POW:STAT?", "SOUR:POW?"]


def test_dummy_lifecycle_and_fault_injection() -> None:
    edfa = DummyEDFA()
    assert edfa.state is EDFAState.DISCONNECTED
    with pytest.raises(EDFAStateError):
        edfa.read_telemetry()
    edfa.connect()
    assert edfa.is_connected() and "SIMULATED" in edfa.identify()
    assert edfa.read_telemetry().output_power.value == 0.0
    with pytest.raises(EDFAStateError):
        edfa.connect()
    edfa.set_status_word((1 << 2) | (1 << 4))
    report = edfa.read_telemetry()
    assert report.status.interlock_open and report.status.input_power_low and report.input_power is None
    edfa.close()
    edfa.close()
    assert not edfa.is_connected()


@pytest.mark.parametrize(
    ("fail_op", "call_fn", "expected_state"),
    [
        ("read_telemetry", lambda e: e.read_telemetry(), EDFAState.ERROR),
        ("connect", lambda e: e.connect(), EDFAState.DISCONNECTED),
    ],
)
def test_dummy_error_and_recovery(fail_op: str, call_fn, expected_state: EDFAState) -> None:
    edfa = DummyEDFA(fail_operations={fail_op})
    if fail_op != "connect":
        edfa.connect()
    with pytest.raises(EDFACommunicationError):
        call_fn(edfa)
    assert edfa.state is expected_state
    if expected_state is EDFAState.ERROR:
        with pytest.raises(EDFAStateError):
            edfa.identify()
        edfa.close()
        assert edfa.state is EDFAState.DISCONNECTED


def test_model_validation_rejects_invalid_telemetry() -> None:
    now = datetime.now(UTC)
    for args in ((float("nan"), PowerUnit.W), (-1.0, PowerUnit.MW)):
        with pytest.raises(ValueError):
            EDFAOpticalPower(*args)
    with pytest.raises(ValueError):
        EDFATelemetry(EDFAStatus(0), EDFAOpticalPower(0, PowerUnit.W), -1.0, 25.0, now)
    assert parse_identity("IPG,EAD-2K-C,FA160101\r\n") == "IPG,EAD-2K-C,FA160101"
    with pytest.raises(EDFAProtocolError):
        parse_identity("\x00")
    with pytest.raises(ValueError, match="requires"):
        EDFATelemetry(EDFAStatus(0), None, 0.0, 25.0, now)
    with pytest.raises(ValueError, match="cannot also"):
        EDFATelemetry(
            EDFAStatus(0), EDFAOpticalPower(0.0, PowerUnit.W), 0.0, 25.0, now, output_power_non_numeric_reply="Off"
        )


def test_observed_edfa_2026_10_20_readonly_snapshot_without_seed_safety_inference() -> None:
    """Real reply fixture: status bit 4 remained clear below the input threshold."""
    session = _make_session(
        _replies(status=3145729),
        **{
            "*IDN?": "IPG EAD-2K-C, Rev 1.1.175",
            "SOUR:POW?": "Off",
            "SOUR:POW:SPO?": "0.2",
            "SOUR:CURR?": "0.021",
            "SOUR:TEMP:LEV?": "25.8",
            "INP?": "0.06",
            "INP:LIM:LOW?": "0.23",
        },
    )
    reader = GPIBReadOnlyReader(session)
    assert reader.identify() == "IPG EAD-2K-C, Rev 1.1.175"
    snapshot = reader.read_telemetry()
    assert snapshot.status.raw_word == 3145729 and snapshot.status.control_mode is EDFAControlMode.APC
    assert snapshot.status.agc_available and snapshot.status.input_monitor_available
    assert not snapshot.status.back_reflection_monitor_available and not snapshot.status.input_power_low
    assert snapshot.output_power is None and snapshot.output_power_non_numeric_reply == "Off"
    assert snapshot.input_power == EDFAOpticalPower(0.06, PowerUnit.MW)
    assert snapshot.minimum_input_power == EDFAOpticalPower(0.23, PowerUnit.MW)
    assert snapshot.power_setpoint == EDFAOpticalPower(0.2, PowerUnit.W)
    assert (snapshot.diode_current_a, snapshot.case_temperature_c, snapshot.back_reflection_percent_of_max) == (
        0.021,
        25.8,
        None,
    )
    assert snapshot.input_power.value < snapshot.minimum_input_power.value
    assert all(c.endswith("?") for c in session.calls)


@pytest.mark.parametrize("raw", ["1_000", "0.1_5", "2_5", "1e1_0", "1_000.0", "+1_0", "1e999"])
def test_number_parser_rejects_python_underscores_and_overflow(raw: str) -> None:
    with pytest.raises(EDFAProtocolError):
        parse_number(raw)
    with pytest.raises(EDFAProtocolError):
        parse_output_power(raw, PowerUnit.DBM)


def test_small_negative_linear_dark_offset_is_clamped_with_raw_offset_preserved() -> None:
    session = _make_session(_replies(), **{"INP?": "-0.01", "SOUR:POW?": "-0.001"})
    report = GPIBReadOnlyReader(session).read_telemetry()
    assert report.input_power is not None
    assert report.input_power.value == 0.0
    assert report.input_power.unit is PowerUnit.MW
    assert report.input_power.raw_negative_offset == pytest.approx(-0.01)
    assert report.input_power.is_dark_offset_clamped
    assert report.output_power is not None
    assert report.output_power.value == 0.0
    assert report.output_power.unit is PowerUnit.W
    assert report.output_power.raw_negative_offset == pytest.approx(-0.001)
    assert report.output_power.is_dark_offset_clamped


def test_out_of_bounds_negative_linear_replies_raise_protocol_error_not_bare_value_error() -> None:
    with pytest.raises(EDFAProtocolError):
        parse_output_power(str(LINEAR_DARK_OFFSET_FLOOR_W - 0.5), PowerUnit.W)
    with pytest.raises(EDFAProtocolError):
        parse_optical_power(str(LINEAR_DARK_OFFSET_FLOOR_MW - 0.5), PowerUnit.MW, allow_dark_offset=True)

    # Configured setpoints and limits are not photodiode dark offsets; any negative linear value is a protocol error.
    for command in ("SOUR:POW:SPO?", "INP:LIM:LOW?", "SOUR:CURR?", "SOUR:POW:BACK?"):
        session = _make_session(_replies(), **{command: "-0.01"})
        with pytest.raises(EDFAProtocolError):
            GPIBReadOnlyReader(session).read_telemetry()


def test_edfa_parser_fuzz_only_raises_protocol_error() -> None:
    import random
    import string

    rng = random.Random(7)
    alphabet = string.printable + "\x00\x7f\u00e9\u0661"
    samples = ["-0.001", "-0.05", "-0.051", "-1.0", "-50", "1_000", "0.1_5", "-0.0", "Off", "off"]
    samples.extend("".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12))) for _ in range(2500))
    for text in samples:
        for parser in (parse_number, parse_status, lambda s: parse_output_power(s, PowerUnit.W)):
            try:
                parser(text)
            except EDFAProtocolError:
                pass


def test_optical_power_model_rejects_bool_and_invalid_dark_offset_metadata() -> None:
    with pytest.raises(TypeError):
        EDFAOpticalPower(True, PowerUnit.W)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="linear"):
        EDFAOpticalPower(0.0, PowerUnit.DBM, raw_negative_offset=-0.01)
    with pytest.raises(ValueError, match="strictly negative"):
        EDFAOpticalPower(0.0, PowerUnit.MW, raw_negative_offset=0.0)
    with pytest.raises(ValueError, match="0.0"):
        EDFAOpticalPower(1.0, PowerUnit.MW, raw_negative_offset=-0.01)


def test_edfa_models_normalize_non_utc_aware_timestamps_to_utc() -> None:
    cest = timezone(timedelta(hours=2))
    dt_cest = datetime(2026, 12, 5, 14, 30, 0, tzinfo=cest)
    tel = EDFATelemetry(EDFAStatus(0), EDFAOpticalPower(0.0, PowerUnit.W), 0.0, 25.0, dt_cest)
    assert tel.acquired_at_utc.tzinfo is UTC
    assert tel.acquired_at_utc.strftime("%Y-%m-%d %H:%M:%S") == "2026-12-05 12:30:00"
    cfg = EDFAConfiguration(
        status=EDFAStatus(0),
        power_limit=EDFAOpticalPower(2.0, PowerUnit.W),
        diode_current_setpoint_a=0.5,
        diode_current_limit_a=1.0,
        acquired_at_utc=dt_cest,
    )
    assert cfg.acquired_at_utc.tzinfo is UTC
    assert cfg.acquired_at_utc.strftime("%Y-%m-%d %H:%M:%S") == "2026-12-05 12:30:00"


def test_readonly_allowlist_contains_only_documented_queries() -> None:
    expected = frozenset(
        {
            "*IDN?",
            "SOUR:POW:STAT?",
            "INP?",
            "INP:LIM:LOW?",
            "SOUR:POW?",
            "SOUR:POW:SPO?",
            "SOUR:POW:BACK?",
            "SOUR:CURR?",
            "SOUR:TEMP:LEV?",
            "SOUR:CURR:SPO?",
            "SOUR:CURR:LIM:HIGH?",
            "SOUR:GAIN:SPO?",
            "SOUR:GAIN:LIM:HIGH?",
            "SOUR:POW:LIM:HIGH?",
        }
    )
    assert _READ_QUERIES == expected
    assert all(cmd.endswith("?") for cmd in _READ_QUERIES)


def test_dummy_edfa_parity_off_reply_dark_offset_mid_snapshot_and_close_fault() -> None:
    edfa = DummyEDFA(output_off=True, input_dark_offset_mw=-0.01)
    edfa.connect()
    report = edfa.read_telemetry()
    assert report.output_power is None
    assert report.output_power_non_numeric_reply == "Off"
    assert report.input_power is not None
    assert report.input_power.value == 0.0
    assert report.input_power.raw_negative_offset == pytest.approx(-0.01)

    # Non-consistency transient bit change mid-snapshot succeeds cleanly.
    edfa.inject_mid_snapshot_status_word(report.status.raw_word | (1 << 5))
    report2 = edfa.read_telemetry()
    assert edfa.state is EDFAState.IDLE
    assert report2.output_power is None

    # Consistency-bit mutation mid-snapshot raises EDFAProtocolError and latches ERROR.
    edfa.inject_mid_snapshot_status_word(report.status.raw_word | (1 << 18))
    with pytest.raises(EDFAProtocolError, match="changed"):
        edfa.read_telemetry()
    assert edfa.state is EDFAState.ERROR

    # Close fault hook matches IPGEAD2KCGPIB failure & retry semantics.
    edfa.set_fail_operations({"close"})
    with pytest.raises(EDFACommunicationError, match="close"):
        edfa.close()
    assert edfa.state is EDFAState.ERROR
    edfa.set_fail_operations(())
    edfa.close()
    assert edfa.state is EDFAState.DISCONNECTED
    # Idempotent close when already disconnected never raises even if 'close' fault is re-enabled.
    edfa.set_fail_operations({"close"})
    edfa.close()
    assert edfa.state is EDFAState.DISCONNECTED


def test_dummy_edfa_mid_snapshot_configuration_mutation_requires_recovery() -> None:
    edfa = DummyEDFA(status_word=(1 << 0) | (1 << 20) | (1 << 21))
    edfa.connect()
    edfa.inject_mid_snapshot_status_word(1 << 0)  # Drops AGC capability bit 20 mid-readback.
    with pytest.raises(EDFAProtocolError, match="changed"):
        edfa.read_configuration()
    assert edfa.state is EDFAState.ERROR
    edfa.close()
    assert edfa.state is EDFAState.DISCONNECTED


# =============================================================================
# 2. GPIB VISA Transport, Address Validation & Session Ownership
# =============================================================================


class FakeSession:
    def __init__(
        self, replies=None, *, identity="IPG PHOTONICS,EAD-2K-C,FA160101", status=GOOD_STATUS, change_status=False
    ) -> None:
        self.timeout, self.write_termination, self.read_termination = 0, "sentinel", "sentinel"
        self.calls: list[str] = []
        self.replies, self.identity, self.status, self.change_status = replies, identity, status, change_status
        self.fail_query = self.fail_close = self.closed = False
        self.fail_command: str | None = None
        self.response_overrides: dict[str, str] = {}

    def query(self, message: str) -> str:
        if self.change_status and message == "SOUR:POW:STAT?" and message in self.calls:
            self.status |= 1 << 18
        self.calls.append(message)
        if self.fail_query or message == self.fail_command:
            raise OSError("simulated GPIB timeout")
        if message in self.response_overrides:
            return self.response_overrides[message]
        if self.replies is not None:
            return self.replies[message]
        defaults = {
            "*IDN?": self.identity,
            "SOUR:POW:STAT?": str(self.status),
            "SOUR:POW?": "0.0",
            "SOUR:POW:SPO?": "1.0",
            "SOUR:CURR?": "0.0",
            "SOUR:TEMP:LEV?": "28.9",
            "INP?": "1.0",
            "INP:LIM:LOW?": "0.5",
            "SOUR:POW:BACK?": "0",
            **EXTENDED_REPLIES,
        }
        return defaults[message]

    def close(self) -> None:
        if self.fail_close:
            raise OSError("simulated VISA close failure")
        self.closed = True


class FakeManager:
    def __init__(self, session: FakeSession | None = None) -> None:
        self.session = session or FakeSession()
        self.opened: list[str] = []
        self.closed = self.fail_open = self.fail_close = False

    def open_resource(self, resource_name: str) -> FakeSession:
        self.opened.append(resource_name)
        if self.fail_open:
            raise OSError("simulated VISA open failure")
        return self.session

    def close(self) -> None:
        if self.fail_close:
            raise OSError("simulated VISA manager close failure")
        self.closed = True


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "ASRL1::INSTR",
        "USB0::0x1313::0x80BB::INSTR",
        "GPIB0::INTFC",
        "GPIB0::0::INSTR",
        "GPIB0::31::INSTR",
        "GPIB0::10::INSTR;SOUR:POW:STAT 1",
        "GPIB0::10::INSTR\\n",
    ],
)
def test_only_explicit_gpib_primary_address_allowed(invalid: str) -> None:
    with pytest.raises(ValueError):
        IPGEAD2KCGPIB(invalid)


@pytest.mark.parametrize("timeout", [0, -1, True, 100.5, 60001])
def test_invalid_timeout_rejected(timeout: int) -> None:
    with pytest.raises(ValueError):
        IPGEAD2KCGPIB(RESOURCE, timeout_ms=timeout)


def test_construction_has_no_side_effects_and_connect_queries_only_identity() -> None:
    manager, factories = FakeManager(), []
    edfa = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: factories.append("called") or manager, timeout_ms=2500)
    assert not factories and not manager.opened and edfa.state is EDFAState.DISCONNECTED
    with pytest.raises(EDFAStateError):
        edfa.identify()
    edfa.connect()
    assert factories == ["called"] and manager.opened == [RESOURCE] and manager.session.calls == ["*IDN?"]
    assert (
        manager.session.timeout == 2500
        and manager.session.write_termination is None
        and manager.session.read_termination is None
    )
    assert edfa.identify() == "IPG PHOTONICS,EAD-2K-C,FA160101" and edfa.is_connected()
    with pytest.raises(EDFAStateError):
        edfa.connect()
    edfa.close()
    assert manager.session.closed and manager.closed and edfa.state is EDFAState.DISCONNECTED
    edfa.close()


def test_telemetry_query_sequence_status_recheck_and_no_extended_queries() -> None:
    session = _make_session(**{"SOUR:POW?": "Off"})
    edfa, manager = _connect_extended(session)
    report = edfa.read_telemetry()
    assert (
        edfa.state is EDFAState.IDLE and report.output_power is None and report.output_power_non_numeric_reply == "Off"
    )
    assert report.power_setpoint is not None and report.power_setpoint.value == 1.0
    assert report.input_power is not None and report.input_power.value == 1.0 and report.status.input_monitor_available
    assert session.calls.count("SOUR:POW:STAT?") == 2 and session.calls[0] == "*IDN?"
    assert not EXTENDED_READ_QUERIES.intersection(session.calls) and all(cmd.endswith("?") for cmd in session.calls)
    edfa.close()
    assert manager.closed and session.closed


def test_refuse_wrong_instrument_before_other_queries() -> None:
    session = FakeSession(identity="SOME OTHER INSTRUMENT")
    manager = FakeManager(session)
    with pytest.raises(EDFAProtocolError, match="identity"):
        IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: manager).connect()
    assert session.calls == ["*IDN?"] and session.closed and manager.closed


@pytest.mark.parametrize("fail_kind", ["open", "factory"])
def test_open_or_factory_failure_leaves_disconnected(fail_kind: str) -> None:
    manager = FakeManager()
    manager.fail_open = True
    factory = (
        (lambda: (_ for _ in ()).throw(OSError("VISA runtime unavailable")))
        if fail_kind == "factory"
        else (lambda: manager)
    )
    edfa = IPGEAD2KCGPIB(RESOURCE, manager_factory=factory)
    with pytest.raises(EDFACommunicationError):
        edfa.connect()
    assert edfa.state is EDFAState.DISCONNECTED
    if fail_kind == "open":
        assert manager.closed


@pytest.mark.parametrize(("mode", "exc"), [("io", EDFACommunicationError), ("protocol", EDFAProtocolError)])
def test_telemetry_failure_marks_error_and_requires_close(mode: str, exc: type[Exception]) -> None:
    session = FakeSession() if mode == "io" else _make_session(**{"SOUR:POW?": "oops"})
    edfa, _ = _connect_extended(session)
    if mode == "io":
        session.fail_query = True
    with pytest.raises(exc):
        edfa.read_telemetry()
    assert edfa.state is EDFAState.ERROR
    if mode == "io":
        for op in (edfa.identify, edfa.connect):
            with pytest.raises(EDFAStateError):
                op()
    edfa.close()
    assert edfa.state is EDFAState.DISCONNECTED


def test_import_and_missing_pyvisa_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded: list[str] = []
    monkeypatch.setattr(
        edfa_backend_module.importlib,
        "import_module",
        lambda name: (loaded.append(name), (_ for _ in ()).throw(AssertionError("PyVISA import must be lazy"))),
    )
    assert edfa_backend_module.IPGEAD2KCGPIB(RESOURCE).state is EDFAState.DISCONNECTED and not loaded

    monkeypatch.setattr(
        edfa_backend_module.importlib,
        "import_module",
        lambda _n: (_ for _ in ()).throw(ModuleNotFoundError("No module named pyvisa")),
    )
    edfa = edfa_backend_module.IPGEAD2KCGPIB(RESOURCE)
    with pytest.raises(EDFACommunicationError, match="PyVISA"):
        edfa.connect()
    assert edfa.state is EDFAState.DISCONNECTED


def test_telemetry_status_unit_change_is_rejected() -> None:
    session = FakeSession(change_status=True)
    edfa, _ = _connect_extended(session)
    with pytest.raises(EDFAProtocolError, match="status changed"):
        edfa.read_telemetry()
    assert edfa.state is EDFAState.ERROR
    assert session.calls.count("SOUR:POW:STAT?") == 2
    edfa.close()
    assert edfa.state is EDFAState.DISCONNECTED


@pytest.mark.parametrize("target", ["session", "manager"])
def test_close_failure_is_reported_and_can_be_retried(target: str) -> None:
    session = FakeSession()
    manager = FakeManager(session)
    (session if target == "session" else manager).fail_close = True
    edfa = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: manager)
    edfa.connect()
    with pytest.raises(EDFACommunicationError, match="release"):
        edfa.close()
    assert edfa.state is EDFAState.ERROR
    assert session.closed is (target == "manager")
    assert not manager.closed
    (session if target == "session" else manager).fail_close = False
    edfa.close()
    assert edfa.state is EDFAState.DISCONNECTED


@pytest.mark.parametrize(
    ("write_mode", "read_mode", "expected_write", "expected_read"),
    [("none", "none", None, None), ("lf", "cr", "\n", "\r"), ("crlf", "lf", "\r\n", "\n")],
)
def test_explicit_gpib_terminations_applied_before_identity_query(
    write_mode: str, read_mode: str, expected_write: str | None, expected_read: str | None
) -> None:
    session = FakeSession()
    edfa = IPGEAD2KCGPIB(
        RESOURCE,
        write_termination=write_mode,
        read_termination=read_mode,
        manager_factory=lambda: FakeManager(session),
    )
    edfa.connect()
    assert session.write_termination == expected_write
    assert session.read_termination == expected_read
    edfa.close()


@pytest.mark.parametrize("bad", ["LF", "\\n", "eoi", " ", "", "none\\n"])
def test_termination_configuration_is_allowlisted(bad: str) -> None:
    with pytest.raises(ValueError, match="termination"):
        IPGEAD2KCGPIB(RESOURCE, write_termination=bad)


@pytest.mark.parametrize("bad_case", ["gpib0::10::instr", "Gpib0::10::INSTR", "GPIB0::10::instr"])
def test_gpib_resource_regex_is_strictly_case_sensitive_matching_config_model(bad_case: str) -> None:
    with pytest.raises(ValueError, match="GPIB"):
        IPGEAD2KCGPIB(bad_case)


def test_small_negative_linear_dark_offset_keeps_transport_idle() -> None:
    session = FakeSession()
    session.response_overrides["INP?"] = "-0.01"
    session.response_overrides["SOUR:POW?"] = "-0.001"
    edfa = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: FakeManager(session))
    edfa.connect()
    report = edfa.read_telemetry()
    assert edfa.state is EDFAState.IDLE
    assert report.input_power is not None
    assert report.input_power.value == 0.0
    assert report.input_power.unit is PowerUnit.MW
    assert report.input_power.raw_negative_offset == pytest.approx(-0.01)
    assert report.output_power is not None
    assert report.output_power.value == 0.0
    assert report.output_power.unit is PowerUnit.W
    assert report.output_power.raw_negative_offset == pytest.approx(-0.001)
    assert session.calls.count("SOUR:POW:STAT?") == 2
    edfa.close()


def test_large_negative_linear_power_raises_protocol_error_not_communication_error() -> None:
    session = FakeSession()
    session.response_overrides["INP?"] = "-1.0"
    edfa = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: FakeManager(session))
    edfa.connect()
    with pytest.raises(EDFAProtocolError):
        edfa.read_telemetry()
    assert edfa.state is EDFAState.ERROR
    edfa.close()


def test_configurable_go_to_local_on_close_defaults_disabled_and_supports_modes() -> None:
    class RenSession(FakeSession):
        def __init__(self, *, fail_ren: bool = False) -> None:
            super().__init__()
            self.ren_calls: list[int] = []
            self.fail_ren = fail_ren
            self.events: list[str] = []

        def control_ren(self, mode: int) -> None:
            self.ren_calls.append(mode)
            self.events.append(f"ren:{mode}")
            if self.fail_ren:
                raise OSError("simulated VI_ERROR_INV_OBJECT")

        def close(self) -> None:
            self.events.append("close")
            super().close()

    # Default (NONE): never invokes control_ren() prior to Gate Q3-B qualification.
    s_none = RenSession()
    edfa_none = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: FakeManager(s_none))
    assert edfa_none.go_to_local_on_close is GPIBLocalOnCloseMode.NONE
    edfa_none.connect()
    edfa_none.close()
    assert s_none.ren_calls == []
    assert s_none.closed

    # ADDRESS_GTL: issues VI_GPIB_REN_ADDRESS_GTL (6) immediately before close().
    s_addr = RenSession()
    edfa_addr = IPGEAD2KCGPIB(
        RESOURCE,
        go_to_local_on_close="address_gtl",
        manager_factory=lambda: FakeManager(s_addr),
    )
    edfa_addr.connect()
    edfa_addr.close()
    assert s_addr.ren_calls == [VI_GPIB_REN_ADDRESS_GTL]
    assert s_addr.events == [f"ren:{VI_GPIB_REN_ADDRESS_GTL}", "close"]
    assert edfa_addr.last_go_to_local_error is None
    assert all(cmd.endswith("?") for cmd in s_addr.calls)

    # DEASSERT_GTL: issues VI_GPIB_REN_DEASSERT_GTL (2) immediately before close().
    s_deassert = RenSession()
    edfa_deassert = IPGEAD2KCGPIB(
        RESOURCE,
        go_to_local_on_close=GPIBLocalOnCloseMode.DEASSERT_GTL,
        manager_factory=lambda: FakeManager(s_deassert),
    )
    edfa_deassert.connect()
    edfa_deassert.close()
    assert s_deassert.ren_calls == [VI_GPIB_REN_DEASSERT_GTL]
    assert s_deassert.events == [f"ren:{VI_GPIB_REN_DEASSERT_GTL}", "close"]

    # control_ren() failure never prevents session/manager close.
    s_fail = RenSession(fail_ren=True)
    m_fail = FakeManager(s_fail)
    edfa_fail = IPGEAD2KCGPIB(
        RESOURCE,
        go_to_local_on_close=GPIBLocalOnCloseMode.ADDRESS_GTL,
        manager_factory=lambda: m_fail,
    )
    edfa_fail.connect()
    edfa_fail.close()
    assert s_fail.closed and m_fail.closed
    assert edfa_fail.state is EDFAState.DISCONNECTED
    assert edfa_fail.last_go_to_local_error is not None
    assert "VI_ERROR_INV_OBJECT" in edfa_fail.last_go_to_local_error

    # Missing control_ren() on session still closes cleanly and records diagnostic note.
    s_plain = FakeSession()
    m_plain = FakeManager(s_plain)
    edfa_plain = IPGEAD2KCGPIB(
        RESOURCE,
        go_to_local_on_close="address_gtl",
        manager_factory=lambda: m_plain,
    )
    edfa_plain.connect()
    edfa_plain.close()
    assert s_plain.closed and m_plain.closed
    assert edfa_plain.last_go_to_local_error is not None
    assert "control_ren" in edfa_plain.last_go_to_local_error

    # Failed identity check on connect() never issues GTL to an unidentified device.
    s_wrong = RenSession()
    s_wrong.identity = "UNRELATED INSTRUMENT"
    edfa_wrong = IPGEAD2KCGPIB(
        RESOURCE,
        go_to_local_on_close="deassert_gtl",
        manager_factory=lambda: FakeManager(s_wrong),
    )
    with pytest.raises(EDFAProtocolError, match="identity"):
        edfa_wrong.connect()
    assert s_wrong.ren_calls == []
    assert s_wrong.closed

    with pytest.raises(ValueError, match="go_to_local_on_close"):
        IPGEAD2KCGPIB(RESOURCE, go_to_local_on_close="invalid_mode")


# =============================================================================
# 3. Extended Configuration Readback & Qualification Allowlist
# =============================================================================


def _connect_extended(session: FakeSession) -> tuple[IPGEAD2KCGPIB, FakeManager]:
    manager = FakeManager(session)
    device = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: manager)
    device.connect()
    return device, manager


def test_extended_reader_all_five_commands_and_raw_replies() -> None:
    session = FakeSession(status=AGC_AVAILABLE)
    cfg = GPIBReadOnlyReader(session).read_configuration()
    assert cfg.power_limit == EDFAOpticalPower(2.0, PowerUnit.W)
    assert (cfg.diode_current_setpoint_a, cfg.diode_current_limit_a, cfg.gain_setpoint_db, cfg.gain_limit_db) == (
        0.25,
        1.2,
        15.5,
        30.0,
    )
    assert dict(cfg.raw_replies) == EXTENDED_REPLIES and {c for c, _ in cfg.raw_replies} == EXTENDED_READ_QUERIES
    assert session.calls == [
        "SOUR:POW:STAT?",
        "SOUR:POW:LIM:HIGH?",
        "SOUR:CURR:SPO?",
        "SOUR:CURR:LIM:HIGH?",
        "SOUR:GAIN:SPO?",
        "SOUR:GAIN:LIM:HIGH?",
    ]
    assert cfg.acquired_at_utc.utcoffset() is not None


def test_missing_agc_and_dbm_power_unit_in_configuration() -> None:
    no_agc = FakeSession(status=1 << 0)
    cfg = GPIBReadOnlyReader(no_agc).read_configuration()
    assert cfg.gain_setpoint_db is None and cfg.gain_limit_db is None and cfg.power_limit.value == 2.0
    assert all("GAIN" not in command for command in no_agc.calls)

    dbm = _make_session(status=AGC_AVAILABLE | (1 << 18), **{"SOUR:POW:LIM:HIGH?": "33.01"})
    assert GPIBReadOnlyReader(dbm).read_configuration().power_limit == EDFAOpticalPower(33.01, PowerUnit.DBM)


@pytest.mark.parametrize("bad", ["Off", "nan", "inf", "-inf", "error", "1.0 A", "", "1,2"])
def test_invalid_extended_response_is_an_error_not_a_missing_capability(bad: str) -> None:
    session = FakeSession(status=AGC_AVAILABLE)
    session.response_overrides["SOUR:CURR:SPO?"] = bad
    with pytest.raises(EDFAProtocolError):
        GPIBReadOnlyReader(session).read_configuration()
    assert session.calls[-1] == "SOUR:CURR:SPO?"
    assert "SOUR:GAIN:SPO?" not in session.calls


@pytest.mark.parametrize("command", ["*ESR?", "*OPC?", "*STB?", "*CLS", "SOUR:CURR 1", "SOUR:POW:STAT 1"])
def test_qualification_rejects_all_nonapproved_queries(command: str) -> None:
    session = FakeSession(status=AGC_AVAILABLE)
    with pytest.raises(EDFAProtocolError):
        GPIBReadOnlyReader(session).read_qualification_value(command)
    assert not session.calls


def test_physical_configuration_lifecycle_qualification_and_error_states() -> None:
    session = FakeSession(status=AGC_AVAILABLE)
    device, manager = _connect_extended(session)
    assert device.read_configuration().gain_limit_db == 30.0
    assert session.calls.count("SOUR:POW:STAT?") == 2 and device.state is EDFAState.IDLE
    raw, value, status = device.read_qualification_query("SOUR:CURR:SPO?")
    assert (raw, value) == ("0.25", 0.25) and status.raw_word == AGC_AVAILABLE
    assert session.calls[-2:] == ["SOUR:CURR:SPO?", "SOUR:POW:STAT?"]
    with pytest.raises(EDFAProtocolError):
        device.read_qualification_query("*ESR?")
    assert device.state is EDFAState.IDLE
    device.close()
    assert session.closed and manager.closed

    fail_s = FakeSession(status=AGC_AVAILABLE)
    fail_s.fail_command = "SOUR:CURR:SPO?"
    fail_d, fail_m = _connect_extended(fail_s)
    with pytest.raises(EDFACommunicationError, match="explicit recovery"):
        fail_d.read_configuration()
    assert fail_d.state is EDFAState.ERROR and "SOUR:GAIN:SPO?" not in fail_s.calls
    with pytest.raises(EDFAStateError):
        fail_d.read_configuration()
    fail_d.close()
    assert fail_m.closed and fail_s.closed

    bad_d, _ = _connect_extended(FakeSession(status=AGC_AVAILABLE, change_status=True))
    with pytest.raises(EDFAProtocolError, match="changed"):
        bad_d.read_configuration()
    assert bad_d.state is EDFAState.ERROR
    bad_d.close()


def test_simulator_gain_capability_and_fault_recovery() -> None:
    sim = DummyEDFA()
    sim.connect()
    assert sim.read_configuration().gain_setpoint_db is None and sim.read_configuration().gain_limit_db is None
    sim.set_status_word(AGC_AVAILABLE)
    conf = sim.read_configuration()
    assert (conf.gain_setpoint_db, conf.gain_limit_db, conf.power_limit.unit) == (15.0, 30.0, PowerUnit.W)
    sim.close()
    failing = DummyEDFA(fail_operations={"read_configuration"})
    failing.connect()
    with pytest.raises(EDFACommunicationError):
        failing.read_configuration()
    assert failing.state is EDFAState.ERROR
    failing.close()
    assert failing.state is EDFAState.DISCONNECTED


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"power_limit": EDFAOpticalPower(33, PowerUnit.DBM)}, "unit"),
        ({"diode_current_limit_a": float("nan")}, "finite"),
        ({"gain_limit_db": None}, "both"),
        ({"status": EDFAStatus(1 << 0)}, "capability"),
    ],
)
def test_configuration_model_rejects_inconsistent_units_and_values(override: dict, message: str) -> None:
    fields = {
        "status": EDFAStatus(AGC_AVAILABLE),
        "power_limit": EDFAOpticalPower(2.0, PowerUnit.W),
        "diode_current_setpoint_a": 0.5,
        "diode_current_limit_a": 1.0,
        "gain_setpoint_db": 15.0,
        "gain_limit_db": 30.0,
        "acquired_at_utc": datetime.now(UTC),
    }
    with pytest.raises(ValueError, match=message):
        EDFAConfiguration(**{**fields, **override})


# =============================================================================
# 4. Read-Only Commissioning Probe CLI
# =============================================================================


def _probe_config(physical: bool = True) -> AppConfig:
    return AppConfig(
        instruments=InstrumentsConfig(
            edfa_backend="physical" if physical else "simulation",
            edfa_gpib_resource_name=RESOURCE if physical else "",
        )
    )


def test_probe_preserves_primary_telemetry_error_when_close_also_fails(caplog) -> None:
    closed = []

    class DualFaultEDFA:
        def __init__(self, *args, **kwargs):
            pass

        def connect(self):
            pass

        def identify(self):
            return "IPG EAD-2K-C"

        def read_telemetry(self):
            raise EDFACommunicationError("ROOT CAUSE: GPIB telemetry query timed out")

        def close(self):
            closed.append(True)
            raise OSError("SECONDARY: VISA close failed")

    with (
        caplog.at_level("WARNING", logger="tools.edfa_readonly_probe"),
        pytest.raises(EDFACommunicationError, match="ROOT CAUSE"),
    ):
        run_edfa_probe(
            _probe_config(True), connect_readonly=True, operator_confirmed=True, backend_factory=DualFaultEDFA
        )

    assert closed == [True]
    assert any("SECONDARY: VISA close failed" in record.getMessage() for record in caplog.records)


def test_probe_propagates_close_error_when_telemetry_succeeded() -> None:
    class CloseOnlyFaultEDFA:
        def __init__(self, *args, **kwargs):
            pass

        def connect(self):
            pass

        def identify(self):
            return "IPG EAD-2K-C"

        def read_telemetry(self):
            return EDFATelemetry(
                status=EDFAStatus(0),
                output_power=EDFAOpticalPower(0.0, PowerUnit.W),
                diode_current_a=0.0,
                case_temperature_c=25.0,
                acquired_at_utc=datetime.now(UTC),
            )

        def close(self):
            raise OSError("close failed after healthy telemetry")

    with pytest.raises(OSError, match="close failed after healthy telemetry"):
        run_edfa_probe(
            _probe_config(True), connect_readonly=True, operator_confirmed=True, backend_factory=CloseOnlyFaultEDFA
        )


def test_probe_json_includes_raw_negative_offset_only_when_present() -> None:
    report = EDFATelemetry(
        status=EDFAStatus(0),
        output_power=EDFAOpticalPower(0.0, PowerUnit.W),
        input_power=EDFAOpticalPower.from_measured_linear_or_dbm(-0.01, PowerUnit.MW),
        diode_current_a=0.0,
        case_temperature_c=25.0,
        acquired_at_utc=datetime.now(UTC),
    )
    summary = summarize_telemetry(report)
    assert summary["input_power"] == {"value": 0.0, "unit": "mW", "raw_negative_offset": -0.01}
    assert summary["output_power"] == {"value": 0.0, "unit": "W"}
    assert "raw_negative_offset" not in summary["output_power"]

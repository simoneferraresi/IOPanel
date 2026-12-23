"""Zero-Qt read-only EDFA protocol, GPIB transport, extended readback, simulator, and probe CLI tests."""

from __future__ import annotations

import random
import string
from datetime import UTC, datetime, timedelta, timezone

import pytest

import hardware.ipg_ead2kc as edfa_backend_module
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
from logic.config_model import AppConfig, InstrumentsConfig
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


def _make_session(replies=None, *, status=GOOD_STATUS, change_status=False, **overrides) -> FakeSession:
    s = FakeSession(replies=replies, status=status, change_status=change_status)
    s.response_overrides.update(overrides)
    return s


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


def _connect(session: FakeSession) -> tuple[IPGEAD2KCGPIB, FakeManager]:
    manager = FakeManager(session)
    device = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: manager)
    device.connect()
    return device, manager


# =============================================================================
# 1. SCPI Parsers, Dark-Offset Clamping, Allowlist & Models
# =============================================================================


@pytest.mark.parametrize(
    ("fn", "raw"),
    [
        *(
            (parse_number, v)
            for v in (
                "",
                "\r\n",
                "nan",
                "inf",
                "-inf",
                "1,25",
                "1.0 W",
                "not a number",
                "1_000",
                "0.1_5",
                "1e1_0",
                "1e999",
            )
        ),
        *((parse_status, v) for v in ("-1", "4294967296", "0x8000", "1.25", "STA: something", "1\n2", "")),
        *(
            (lambda v: parse_output_power(v, PowerUnit.W), v)
            for v in ("Off!", "Output Off", "Error", "Disabled", "", "nan", "inf", "1_000", "1e999")
        ),
    ],
)
def test_scpi_parsers_reject_invalid_values_underscores_and_overflow(fn, raw: str) -> None:
    with pytest.raises(EDFAProtocolError):
        fn(raw)


def test_scpi_parsers_status_bits_models_and_utc_normalization() -> None:
    assert parse_number("2.31\r\n") == pytest.approx(2.31) and parse_number("-3.0") == pytest.approx(-3.0)
    for raw in ("123", "STA: 123", "sta:123\r\n"):
        assert parse_status(raw).raw_word == 123
    for raw in ("Off", "off", "OFF", " Off\r\n "):
        assert parse_output_power(raw, PowerUnit.W) == (None, "Off")
    assert parse_output_power("0.0", PowerUnit.W) == (EDFAOpticalPower(0.0, PowerUnit.W), None)
    assert parse_identity("IPG,EAD-2K-C,FA160101\r\n") == "IPG,EAD-2K-C,FA160101"
    with pytest.raises(EDFAProtocolError):
        parse_identity("\x00")

    word = sum(1 << i for i in (0, 2, 3, 4, 5, 6, 14, 17, 18, 20, 21, 22, 31))
    status = EDFAStatus(word)
    assert status.control_mode is EDFAControlMode.APC and status.known_fault_reported
    assert status.interlock_open and status.overtemperature and status.input_power_low
    assert status.emission_starting and status.three_second_startup and status.back_reflection_alarm
    assert status.logarithmic_power_units and status.input_monitor_available and status.agc_available
    assert status.unassigned_bits == 1 << 31
    assert EDFAStatus((1 << 0) | (1 << 16)).control_mode is None and EDFAStatus(0).control_mode is None
    for bad_word in (-1, 2**32, 1.0, True):
        with pytest.raises(ValueError):
            EDFAStatus(bad_word)  # type: ignore[arg-type]

    now = datetime.now(UTC)
    for args in ((float("nan"), PowerUnit.W), (-1.0, PowerUnit.MW)):
        with pytest.raises(ValueError):
            EDFAOpticalPower(*args)
    with pytest.raises(TypeError):
        EDFAOpticalPower(True, PowerUnit.W)  # type: ignore[arg-type]
    for kwargs, match in (
        ({"value": 0.0, "unit": PowerUnit.DBM, "raw_negative_offset": -0.01}, "linear"),
        ({"value": 0.0, "unit": PowerUnit.MW, "raw_negative_offset": 0.0}, "strictly negative"),
        ({"value": 1.0, "unit": PowerUnit.MW, "raw_negative_offset": -0.01}, "0.0"),
    ):
        with pytest.raises(ValueError, match=match):
            EDFAOpticalPower(**kwargs)

    with pytest.raises(ValueError):
        EDFATelemetry(EDFAStatus(0), EDFAOpticalPower(0, PowerUnit.W), -1.0, 25.0, now)
    with pytest.raises(ValueError, match="requires"):
        EDFATelemetry(EDFAStatus(0), None, 0.0, 25.0, now)
    with pytest.raises(ValueError, match="cannot also"):
        EDFATelemetry(
            EDFAStatus(0), EDFAOpticalPower(0.0, PowerUnit.W), 0.0, 25.0, now, output_power_non_numeric_reply="Off"
        )

    # Non-UTC aware timestamps normalize to UTC on both telemetry and configuration.
    dt_cest = datetime(2026, 12, 5, 14, 30, 0, tzinfo=timezone(timedelta(hours=2)))
    tel = EDFATelemetry(EDFAStatus(0), EDFAOpticalPower(0.0, PowerUnit.W), 0.0, 25.0, dt_cest)
    cfg = EDFAConfiguration(EDFAStatus(0), EDFAOpticalPower(2.0, PowerUnit.W), 0.5, 1.0, acquired_at_utc=dt_cest)
    assert (
        tel.acquired_at_utc.tzinfo is UTC and tel.acquired_at_utc.strftime("%Y-%m-%d %H:%M:%S") == "2026-12-05 12:30:00"
    )
    assert (
        cfg.acquired_at_utc.tzinfo is UTC and cfg.acquired_at_utc.strftime("%Y-%m-%d %H:%M:%S") == "2026-12-05 12:30:00"
    )


def test_edfa_parser_fuzz_only_raises_protocol_error() -> None:
    rng = random.Random(7)
    alphabet = string.printable + "\x00\x7f\u00e9\u0661"
    samples = ["-0.001", "-0.05", "-0.051", "-1.0", "-50", "1_000", "0.1_5", "-0.0", "Off", "off"]
    samples.extend("".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12))) for _ in range(250))
    for text in samples:
        for parser in (parse_number, parse_status, lambda s: parse_output_power(s, PowerUnit.W)):
            try:
                parser(text)
            except EDFAProtocolError:
                pass


def test_read_only_reader_allowlist_units_skip_monitors_and_observed_snapshot() -> None:
    expected_allowlist = frozenset(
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
    assert _READ_QUERIES == expected_allowlist and all(cmd.endswith("?") for cmd in _READ_QUERIES)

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

    # Skip unavailable monitors & preserve logarithmic dBm units.
    s_acc = _make_session(_replies(status=1 << 16))
    r_acc = GPIBReadOnlyReader(s_acc).read_telemetry()
    assert r_acc.status.control_mode is EDFAControlMode.ACC
    assert (r_acc.input_power, r_acc.minimum_input_power, r_acc.back_reflection_percent_of_max) == (None, None, None)
    assert "INP?" not in s_acc.calls and "SOUR:POW:BACK?" not in s_acc.calls

    s_dbm = _make_session(
        _replies(status=(1 << 18) | (1 << 21)),
        **{"SOUR:POW?": "33.0", "SOUR:POW:SPO?": "32.0", "INP?": "0.0", "INP:LIM:LOW?": "-3.0"},
    )
    r_dbm = GPIBReadOnlyReader(s_dbm).read_telemetry()
    assert r_dbm.output_power is not None and r_dbm.output_power.unit is PowerUnit.DBM
    assert r_dbm.input_power == EDFAOpticalPower(0, PowerUnit.DBM) and r_dbm.minimum_input_power == EDFAOpticalPower(
        -3, PowerUnit.DBM
    )

    # Invalid response & write attempt fail closed.
    s_bad = _make_session(_replies(), **{"SOUR:POW?": "not a power"})
    with pytest.raises(EDFAProtocolError):
        GPIBReadOnlyReader(s_bad).read_telemetry()
    with pytest.raises(EDFAProtocolError):
        GPIBReadOnlyReader(s_bad)._query("SOUR:POW:STAT 1")
    assert s_bad.calls == ["SOUR:POW:STAT?", "SOUR:POW?"]

    # Real 2026-10-20 reply fixture: status bit 4 clear despite input < threshold.
    s_obs = _make_session(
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
    snap = GPIBReadOnlyReader(s_obs).read_telemetry()
    assert snap.status.raw_word == 3145729 and snap.status.control_mode is EDFAControlMode.APC
    assert (
        snap.status.agc_available
        and snap.status.input_monitor_available
        and not snap.status.back_reflection_monitor_available
        and not snap.status.input_power_low
    )
    assert snap.output_power is None and snap.output_power_non_numeric_reply == "Off"
    assert snap.input_power == EDFAOpticalPower(0.06, PowerUnit.MW) and snap.minimum_input_power == EDFAOpticalPower(
        0.23, PowerUnit.MW
    )
    assert snap.input_power.value < snap.minimum_input_power.value and all(c.endswith("?") for c in s_obs.calls)


def test_dark_offset_clamping_and_out_of_bounds_negative_replies_across_reader_and_transport() -> None:
    # Small negative linear dark offset clamps to 0.0 with raw_negative_offset preserved & transport stays IDLE.
    s_dark = _make_session(**{"INP?": "-0.01", "SOUR:POW?": "-0.001"})
    edfa, _ = _connect(s_dark)
    rep = edfa.read_telemetry()
    assert edfa.state is EDFAState.IDLE and s_dark.calls.count("SOUR:POW:STAT?") == 2
    assert rep.input_power is not None and rep.input_power.value == 0.0 and rep.input_power.is_dark_offset_clamped
    assert rep.input_power.raw_negative_offset == pytest.approx(-0.01)
    assert (
        rep.output_power is not None
        and rep.output_power.value == 0.0
        and rep.output_power.raw_negative_offset == pytest.approx(-0.001)
    )
    edfa.close()

    # Large negative linear power or negative setpoints/limits raise EDFAProtocolError (never bare ValueError/comm).
    with pytest.raises(EDFAProtocolError):
        parse_output_power(str(LINEAR_DARK_OFFSET_FLOOR_W - 0.5), PowerUnit.W)
    with pytest.raises(EDFAProtocolError):
        parse_optical_power(str(LINEAR_DARK_OFFSET_FLOOR_MW - 0.5), PowerUnit.MW, allow_dark_offset=True)
    for command in ("SOUR:POW:SPO?", "INP:LIM:LOW?", "SOUR:CURR?", "SOUR:POW:BACK?"):
        with pytest.raises(EDFAProtocolError):
            GPIBReadOnlyReader(_make_session(_replies(), **{command: "-0.01"})).read_telemetry()

    edfa_bad, _ = _connect(_make_session(**{"INP?": "-1.0"}))
    with pytest.raises(EDFAProtocolError):
        edfa_bad.read_telemetry()
    assert edfa_bad.state is EDFAState.ERROR
    edfa_bad.close()


# =============================================================================
# 2. DummyEDFA Parity & Fault Injection
# =============================================================================


def test_dummy_edfa_lifecycle_dark_offset_mid_snapshot_config_and_close_fault() -> None:
    edfa = DummyEDFA()
    assert edfa.state is EDFAState.DISCONNECTED
    with pytest.raises(EDFAStateError):
        edfa.read_telemetry()
    edfa.connect()
    assert edfa.is_connected() and "SIMULATED" in edfa.identify()
    assert edfa.read_telemetry().output_power == EDFAOpticalPower(0.0, PowerUnit.W)
    assert edfa.read_configuration().gain_setpoint_db is None
    with pytest.raises(EDFAStateError):
        edfa.connect()
    edfa.set_status_word(AGC_AVAILABLE)
    conf = edfa.read_configuration()
    assert (conf.gain_setpoint_db, conf.gain_limit_db, conf.power_limit.unit) == (15.0, 30.0, PowerUnit.W)
    edfa.set_status_word((1 << 2) | (1 << 4))
    fault_rep = edfa.read_telemetry()
    assert fault_rep.status.interlock_open and fault_rep.status.input_power_low and fault_rep.input_power is None
    edfa.close()
    edfa.close()
    assert not edfa.is_connected()

    # Off reply, dark offset, transient vs consistency mid-snapshot mutation, and close fault retry.
    sim = DummyEDFA(output_off=True, input_dark_offset_mw=-0.01)
    sim.connect()
    r1 = sim.read_telemetry()
    assert r1.output_power is None and r1.output_power_non_numeric_reply == "Off"
    assert r1.input_power is not None and r1.input_power.raw_negative_offset == pytest.approx(-0.01)
    sim.inject_mid_snapshot_status_word(r1.status.raw_word | (1 << 5))
    assert sim.read_telemetry().output_power is None and sim.state is EDFAState.IDLE
    sim.inject_mid_snapshot_status_word(r1.status.raw_word | (1 << 18))
    with pytest.raises(EDFAProtocolError, match="changed"):
        sim.read_telemetry()
    assert sim.state is EDFAState.ERROR
    sim.set_fail_operations({"close"})
    with pytest.raises(EDFACommunicationError, match="close"):
        sim.close()
    assert sim.state is EDFAState.ERROR
    sim.set_fail_operations(())
    sim.close()
    assert sim.state is EDFAState.DISCONNECTED
    sim.set_fail_operations({"close"})
    sim.close()  # idempotent when already disconnected

    # Mid-snapshot configuration mutation requires recovery.
    sim_cfg = DummyEDFA(status_word=AGC_AVAILABLE)
    sim_cfg.connect()
    sim_cfg.inject_mid_snapshot_status_word(1 << 0)
    with pytest.raises(EDFAProtocolError, match="changed"):
        sim_cfg.read_configuration()
    assert sim_cfg.state is EDFAState.ERROR
    sim_cfg.close()


@pytest.mark.parametrize(
    ("fail_op", "call_fn", "expected_state"),
    [
        ("read_telemetry", lambda e: e.read_telemetry(), EDFAState.ERROR),
        ("read_configuration", lambda e: e.read_configuration(), EDFAState.ERROR),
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


# =============================================================================
# 3. GPIB VISA Transport, Address/Termination Validation, GTL & Extended Config
# =============================================================================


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
        "GPIB0::10::INSTR\n",
        "gpib0::10::instr",
        "Gpib0::10::INSTR",
        "GPIB0::10::instr",
    ],
)
def test_only_explicit_case_sensitive_gpib_primary_address_allowed(invalid: str) -> None:
    with pytest.raises(ValueError):
        IPGEAD2KCGPIB(invalid)


@pytest.mark.parametrize("timeout", [0, -1, True, 100.5, 60001])
def test_invalid_timeout_rejected(timeout: int) -> None:
    with pytest.raises(ValueError):
        IPGEAD2KCGPIB(RESOURCE, timeout_ms=timeout)


def test_gpib_transport_lifecycle_lazy_pyvisa_terminations_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    # Construction is side-effect-free & lazy PyVISA import.
    loaded: list[str] = []
    monkeypatch.setattr(
        edfa_backend_module.importlib,
        "import_module",
        lambda name: (loaded.append(name), (_ for _ in ()).throw(ModuleNotFoundError("No module named pyvisa")))[1],
    )
    lazy_edfa = IPGEAD2KCGPIB(RESOURCE)
    assert lazy_edfa.state is EDFAState.DISCONNECTED and not loaded
    with pytest.raises(EDFACommunicationError, match="PyVISA"):
        lazy_edfa.connect()
    assert lazy_edfa.state is EDFAState.DISCONNECTED
    monkeypatch.undo()

    # Normal connect/identify/telemetry/close lifecycle.
    manager, factories = FakeManager(_make_session(**{"SOUR:POW?": "Off"})), []
    edfa = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: factories.append("called") or manager, timeout_ms=2500)
    assert not factories and not manager.opened and edfa.state is EDFAState.DISCONNECTED
    with pytest.raises(EDFAStateError):
        edfa.identify()
    edfa.connect()
    assert factories == ["called"] and manager.opened == [RESOURCE] and manager.session.calls == ["*IDN?"]
    assert (manager.session.timeout, manager.session.write_termination, manager.session.read_termination) == (
        2500,
        None,
        None,
    )
    assert edfa.identify() == "IPG PHOTONICS,EAD-2K-C,FA160101" and edfa.is_connected()
    with pytest.raises(EDFAStateError):
        edfa.connect()
    rep = edfa.read_telemetry()
    assert rep.output_power is None and rep.output_power_non_numeric_reply == "Off"
    assert manager.session.calls.count("SOUR:POW:STAT?") == 2 and not EXTENDED_READ_QUERIES.intersection(
        manager.session.calls
    )
    edfa.close()
    assert manager.session.closed and manager.closed and edfa.state is EDFAState.DISCONNECTED
    edfa.close()

    # Wrong identity fails before other queries and closes handles.
    bad_s = FakeSession(identity="SOME OTHER INSTRUMENT")
    bad_m = FakeManager(bad_s)
    with pytest.raises(EDFAProtocolError, match="identity"):
        IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: bad_m).connect()
    assert bad_s.calls == ["*IDN?"] and bad_s.closed and bad_m.closed

    # Mid-telemetry status unit change enters ERROR.
    ch_s = FakeSession(change_status=True)
    ch_edfa, _ = _connect(ch_s)
    with pytest.raises(EDFAProtocolError, match="status changed"):
        ch_edfa.read_telemetry()
    assert ch_edfa.state is EDFAState.ERROR and ch_s.calls.count("SOUR:POW:STAT?") == 2
    ch_edfa.close()

    # Explicit termination allowlist.
    for w_mode, r_mode, exp_w, exp_r in (
        ("none", "none", None, None),
        ("lf", "cr", "\n", "\r"),
        ("crlf", "lf", "\r\n", "\n"),
    ):
        ts = FakeSession()
        te = IPGEAD2KCGPIB(
            RESOURCE, write_termination=w_mode, read_termination=r_mode, manager_factory=lambda s=ts: FakeManager(s)
        )
        te.connect()
        assert (ts.write_termination, ts.read_termination) == (exp_w, exp_r)
        te.close()
    for bad_term in ("LF", "\\n", "eoi", " ", "", "none\n"):
        with pytest.raises(ValueError, match="termination"):
            IPGEAD2KCGPIB(RESOURCE, write_termination=bad_term)


@pytest.mark.parametrize("fail_kind", ["open", "factory", "io", "protocol", "close_session", "close_manager"])
def test_gpib_transport_failure_recovery_states(fail_kind: str) -> None:
    if fail_kind in {"open", "factory"}:
        m = FakeManager()
        m.fail_open = True
        fac = (lambda: (_ for _ in ()).throw(OSError("VISA unavailable"))) if fail_kind == "factory" else (lambda: m)
        edfa = IPGEAD2KCGPIB(RESOURCE, manager_factory=fac)
        with pytest.raises(EDFACommunicationError):
            edfa.connect()
        assert edfa.state is EDFAState.DISCONNECTED and (fail_kind != "open" or m.closed)
    elif fail_kind in {"io", "protocol"}:
        s = FakeSession() if fail_kind == "io" else _make_session(**{"SOUR:POW?": "oops"})
        edfa, _ = _connect(s)
        s.fail_query = fail_kind == "io"
        with pytest.raises(EDFACommunicationError if fail_kind == "io" else EDFAProtocolError):
            edfa.read_telemetry()
        assert edfa.state is EDFAState.ERROR
        if fail_kind == "io":
            with pytest.raises(EDFAStateError):
                edfa.identify()
        edfa.close()
        assert edfa.state is EDFAState.DISCONNECTED
    else:
        s = FakeSession()
        m = FakeManager(s)
        (s if fail_kind == "close_session" else m).fail_close = True
        edfa = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: m)
        edfa.connect()
        with pytest.raises(EDFACommunicationError, match="release"):
            edfa.close()
        assert edfa.state is EDFAState.ERROR and s.closed is (fail_kind == "close_manager") and not m.closed
        (s if fail_kind == "close_session" else m).fail_close = False
        edfa.close()
        assert edfa.state is EDFAState.DISCONNECTED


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

    def _run(session: FakeSession, **kwargs) -> tuple[IPGEAD2KCGPIB, FakeManager]:
        m = FakeManager(session)
        e = IPGEAD2KCGPIB(RESOURCE, manager_factory=lambda: m, **kwargs)
        e.connect()
        e.close()
        return e, m

    s_none = RenSession()
    e_none, _ = _run(s_none)
    assert e_none.go_to_local_on_close is GPIBLocalOnCloseMode.NONE and s_none.ren_calls == [] and s_none.closed

    for mode_arg, exp_ren in (
        ("address_gtl", VI_GPIB_REN_ADDRESS_GTL),
        (GPIBLocalOnCloseMode.DEASSERT_GTL, VI_GPIB_REN_DEASSERT_GTL),
    ):
        s_gtl = RenSession()
        e_gtl, _ = _run(s_gtl, go_to_local_on_close=mode_arg)
        assert (
            s_gtl.ren_calls == [exp_ren]
            and s_gtl.events == [f"ren:{exp_ren}", "close"]
            and e_gtl.last_go_to_local_error is None
        )
        assert all(cmd.endswith("?") for cmd in s_gtl.calls)

    for s_obj, frag in ((RenSession(fail_ren=True), "VI_ERROR_INV_OBJECT"), (FakeSession(), "control_ren")):
        e_err, m_err = _run(s_obj, go_to_local_on_close=GPIBLocalOnCloseMode.ADDRESS_GTL)
        assert s_obj.closed and m_err.closed and e_err.state is EDFAState.DISCONNECTED
        assert e_err.last_go_to_local_error is not None and frag in e_err.last_go_to_local_error

    s_wrong = RenSession()
    s_wrong.identity = "UNRELATED INSTRUMENT"
    with pytest.raises(EDFAProtocolError, match="identity"):
        IPGEAD2KCGPIB(
            RESOURCE, go_to_local_on_close="deassert_gtl", manager_factory=lambda: FakeManager(s_wrong)
        ).connect()
    assert s_wrong.ren_calls == [] and s_wrong.closed
    with pytest.raises(ValueError, match="go_to_local_on_close"):
        IPGEAD2KCGPIB(RESOURCE, go_to_local_on_close="invalid_mode")


def test_extended_configuration_readback_qualification_and_model_validation() -> None:
    s = FakeSession(status=AGC_AVAILABLE)
    cfg = GPIBReadOnlyReader(s).read_configuration()
    assert cfg.power_limit == EDFAOpticalPower(2.0, PowerUnit.W)
    assert (cfg.diode_current_setpoint_a, cfg.diode_current_limit_a, cfg.gain_setpoint_db, cfg.gain_limit_db) == (
        0.25,
        1.2,
        15.5,
        30.0,
    )
    assert dict(cfg.raw_replies) == EXTENDED_REPLIES and {c for c, _ in cfg.raw_replies} == EXTENDED_READ_QUERIES
    assert s.calls == [
        "SOUR:POW:STAT?",
        "SOUR:POW:LIM:HIGH?",
        "SOUR:CURR:SPO?",
        "SOUR:CURR:LIM:HIGH?",
        "SOUR:GAIN:SPO?",
        "SOUR:GAIN:LIM:HIGH?",
    ]

    no_agc = FakeSession(status=1 << 0)
    c_no = GPIBReadOnlyReader(no_agc).read_configuration()
    assert c_no.gain_setpoint_db is None and c_no.gain_limit_db is None and all("GAIN" not in c for c in no_agc.calls)
    dbm = _make_session(status=AGC_AVAILABLE | (1 << 18), **{"SOUR:POW:LIM:HIGH?": "33.01"})
    assert GPIBReadOnlyReader(dbm).read_configuration().power_limit == EDFAOpticalPower(33.01, PowerUnit.DBM)

    for bad in ("Off", "nan", "inf", "-inf", "error", "1.0 A", "", "1,2"):
        bs = _make_session(status=AGC_AVAILABLE, **{"SOUR:CURR:SPO?": bad})
        with pytest.raises(EDFAProtocolError):
            GPIBReadOnlyReader(bs).read_configuration()
        assert bs.calls[-1] == "SOUR:CURR:SPO?" and "SOUR:GAIN:SPO?" not in bs.calls

    for cmd in ("*ESR?", "*OPC?", "*STB?", "*CLS", "SOUR:CURR 1", "SOUR:POW:STAT 1"):
        qs = FakeSession(status=AGC_AVAILABLE)
        with pytest.raises(EDFAProtocolError):
            GPIBReadOnlyReader(qs).read_qualification_value(cmd)
        assert not qs.calls

    # Physical configuration lifecycle, qualification, IO error & mid-read status change.
    ps = FakeSession(status=AGC_AVAILABLE)
    dev, mgr = _connect(ps)
    assert dev.read_configuration().gain_limit_db == 30.0 and ps.calls.count("SOUR:POW:STAT?") == 2
    assert dev.read_qualification_query("SOUR:CURR:SPO?")[:2] == ("0.25", 0.25)
    with pytest.raises(EDFAProtocolError):
        dev.read_qualification_query("*ESR?")
    assert dev.state is EDFAState.IDLE
    dev.close()
    assert ps.closed and mgr.closed

    fs = FakeSession(status=AGC_AVAILABLE)
    fs.fail_command = "SOUR:CURR:SPO?"
    fd, fm = _connect(fs)
    with pytest.raises(EDFACommunicationError, match="explicit recovery"):
        fd.read_configuration()
    assert fd.state is EDFAState.ERROR and "SOUR:GAIN:SPO?" not in fs.calls
    with pytest.raises(EDFAStateError):
        fd.read_configuration()
    fd.close()
    assert fm.closed and fs.closed

    bd, _ = _connect(FakeSession(status=AGC_AVAILABLE, change_status=True))
    with pytest.raises(EDFAProtocolError, match="changed"):
        bd.read_configuration()
    assert bd.state is EDFAState.ERROR
    bd.close()

    base = {
        "status": EDFAStatus(AGC_AVAILABLE),
        "power_limit": EDFAOpticalPower(2.0, PowerUnit.W),
        "diode_current_setpoint_a": 0.5,
        "diode_current_limit_a": 1.0,
        "gain_setpoint_db": 15.0,
        "gain_limit_db": 30.0,
        "acquired_at_utc": datetime.now(UTC),
    }
    for override, msg in (
        ({"power_limit": EDFAOpticalPower(33, PowerUnit.DBM)}, "unit"),
        ({"diode_current_limit_a": float("nan")}, "finite"),
        ({"gain_limit_db": None}, "both"),
        ({"status": EDFAStatus(1 << 0)}, "capability"),
    ):
        with pytest.raises(ValueError, match=msg):
            EDFAConfiguration(**{**base, **override})


# =============================================================================
# 4. Read-Only Commissioning Probe CLI (PR-14 / PR-15)
# =============================================================================


def test_edfa_probe_error_preservation_and_dark_offset_summary(caplog) -> None:
    cfg = AppConfig(instruments=InstrumentsConfig(edfa_backend="physical", edfa_gpib_resource_name=RESOURCE))

    def _backend(*, tel_exc=None, close_exc=None, closed_out=None):
        class _Probe:
            def __init__(self, *_a, **_k):
                pass

            def connect(self):
                pass

            def identify(self):
                return "IPG EAD-2K-C"

            def read_telemetry(self):
                if tel_exc is not None:
                    raise tel_exc
                return EDFATelemetry(EDFAStatus(0), EDFAOpticalPower(0.0, PowerUnit.W), 0.0, 25.0, datetime.now(UTC))

            def close(self):
                if closed_out is not None:
                    closed_out.append(True)
                if close_exc is not None:
                    raise close_exc

        return _Probe

    closed: list[bool] = []
    with (
        caplog.at_level("WARNING", logger="tools.edfa_readonly_probe"),
        pytest.raises(EDFACommunicationError, match="ROOT CAUSE"),
    ):
        run_edfa_probe(
            cfg,
            connect_readonly=True,
            operator_confirmed=True,
            backend_factory=_backend(
                tel_exc=EDFACommunicationError("ROOT CAUSE"), close_exc=OSError("SECONDARY"), closed_out=closed
            ),
        )
    assert closed == [True] and any("SECONDARY" in r.getMessage() for r in caplog.records)

    with pytest.raises(OSError, match="close failed after healthy telemetry"):
        run_edfa_probe(
            cfg,
            connect_readonly=True,
            operator_confirmed=True,
            backend_factory=_backend(close_exc=OSError("close failed after healthy telemetry")),
        )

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
    assert (
        summary["output_power"] == {"value": 0.0, "unit": "W"} and "raw_negative_offset" not in summary["output_power"]
    )


def test_default_manager_factory_surfaces_real_import_and_visa_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _missing_submod(_name: str):
        raise ModuleNotFoundError("No module named 'pyvisa.ctwrapper'")

    monkeypatch.setattr(edfa_backend_module.importlib, "import_module", _missing_submod)
    with (
        caplog.at_level("WARNING", logger="LabApp.IPGEAD2KC"),
        pytest.raises(EDFACommunicationError) as import_exc,
    ):
        edfa_backend_module._default_manager_factory()
    msg = str(import_exc.value)
    assert "ModuleNotFoundError" in msg and "pyvisa.ctwrapper" in msg
    assert "M2 does not modify" not in msg
    assert isinstance(import_exc.value.__cause__, ModuleNotFoundError)

    class _BrokenPyVisa:
        @staticmethod
        def ResourceManager():
            raise OSError("VI_ERROR_LIBRARY_NFOUND: visa64.dll missing")

    monkeypatch.setattr(edfa_backend_module.importlib, "import_module", lambda _name: _BrokenPyVisa)
    with (
        caplog.at_level("WARNING", logger="LabApp.IPGEAD2KC"),
        pytest.raises(EDFACommunicationError) as visa_exc,
    ):
        edfa_backend_module._default_manager_factory()
    visa_msg = str(visa_exc.value)
    assert "OSError" in visa_msg and "VI_ERROR_LIBRARY_NFOUND" in visa_msg
    assert isinstance(visa_exc.value.__cause__, OSError)

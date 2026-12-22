"""Zero-Qt, zero-private-poke hardware contract and simulator parity tests (Wave R3 / R-11)."""

from __future__ import annotations

import ast
import configparser
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hardware.camera_capabilities import ROI, FeatureCapability, _safe_call, inspect_feature, safe_call
from hardware.ct400_types import Enable, LaserInput, LaserSource
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_edfa import DummyEDFA
from hardware.dummy_piezo import DummyPiezo
from hardware.dummy_pm5020 import DummyPM5020
from hardware.edfa_types import (
    CONFIGURATION_CONSISTENCY_BITS,
    TELEMETRY_CONSISTENCY_BITS,
    EDFAConfiguration,
    EDFAOpticalPower,
    EDFAState,
    EDFAStateError,
    EDFAStatus,
    PowerUnit,
)
from hardware.interfaces import (
    AbstractPiezo,
    AbstractPM5020,
    CameraProtocol,
    SupportsCameraControls,
    SupportsPM5020OperatorRecovery,
)
from hardware.piezo import PiezoController
from hardware.piezo_ports import format_piezo_usb_bindings_ini
from hardware.pm5020 import TLPMXPM5020, PM5020CommunicationError, PM5020StateError
from hardware.pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020State,
    PowerChannel,
    PowerReading,
    resolve_burst_capacity,
    validate_burst_max_samples_arg,
)
from logic.device_lease_registry import DeviceLeaseRegistry, DeviceResource, LeaseState
from logic.pm5020_sync_handoff import (
    CLOSE_FOR_DISCONNECT,
    close_and_reconcile_monitor_backend,
    execute_operator_recovery,
)
from tests.pure_helpers import FakeTLPMX

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


# =============================================================================
# 1. DummyCT400 D4 Close & Context-Manager Laser-State Parity
# =============================================================================


def test_dummy_ct400_close_and_context_manager_preserve_laser_enabled_state() -> None:
    """D4: close() and context-manager exit stop scans and disconnect without altering laser_enabled."""
    dev = DummyCT400(scan_duration=0)
    dev.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10)
    dev.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, 1.0)
    dev.start_scan()
    assert dev.is_connected() and dev.is_scanning and dev.laser_enabled is True

    dev.close()
    assert not dev.is_connected() and not dev.is_scanning and dev.laser_enabled is True

    dev.cmd_laser(LaserInput.LI_1, Enable.DISABLE, 1550.0, 0.0)
    assert dev.laser_enabled is False

    with DummyCT400(scan_duration=0) as ctx_dev:
        ctx_dev.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10)
        ctx_dev.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, 2.0)
        ctx_dev.start_scan()
    assert not ctx_dev.is_connected() and not ctx_dev.is_scanning and ctx_dev.laser_enabled is True
    ctx_dev.cmd_laser(LaserInput.LI_1, Enable.DISABLE, 1550.0, 0.0)
    assert ctx_dev.laser_enabled is False

    err_dev = DummyCT400(scan_duration=0)
    err_dev.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10)
    err_dev.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, 1.5)
    err_dev.start_scan()
    with pytest.raises(RuntimeError, match="boom"), err_dev:
        raise RuntimeError("boom")
    assert not err_dev.is_connected() and not err_dev.is_scanning and err_dev.laser_enabled is True


# =============================================================================
# 2. CT400 / DummyCT400 Argument Validation Parity
# =============================================================================


@pytest.mark.parametrize(
    ("exc_type", "match", "invoke"),
    [
        (
            TypeError,
            "laser_input",
            lambda d: d.set_laser(True, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10),
        ),
        (
            TypeError,
            "enable",
            lambda d: d.set_laser(LaserInput.LI_1, np.bool_(True), 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10),
        ),
        (
            TypeError,
            "laser_type",
            lambda d: d.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, "Tunics", 1500.0, 1600.0, 10),
        ),
        (
            TypeError,
            "gpib_address",
            lambda d: d.set_laser(LaserInput.LI_1, Enable.ENABLE, True, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10),
        ),
        (
            ValueError,
            "gpib_address",
            lambda d: d.set_laser(LaserInput.LI_1, Enable.ENABLE, -1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10),
        ),
        (
            ValueError,
            "gpib_address",
            lambda d: d.set_laser(LaserInput.LI_1, Enable.ENABLE, 2**31, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10),
        ),
        (
            ValueError,
            "speed",
            lambda d: d.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 0),
        ),
        (
            TypeError,
            "speed",
            lambda d: d.set_laser(
                LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, np.bool_(True)
            ),
        ),
        (
            ValueError,
            "min_wavelength",
            lambda d: d.set_laser(
                LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, float("nan"), 1600.0, 10
            ),
        ),
        (
            ValueError,
            "max_wavelength",
            lambda d: d.set_laser(
                LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, float("inf"), 10
            ),
        ),
        (
            ValueError,
            "min_wavelength",
            lambda d: d.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1600.0, 1500.0, 10),
        ),
        (TypeError, "laser_input", lambda d: d.cmd_laser(1, Enable.ENABLE, 1550.0, 1.0)),
        (TypeError, "enable", lambda d: d.cmd_laser(LaserInput.LI_1, True, 1550.0, 1.0)),
        (ValueError, "wavelength", lambda d: d.cmd_laser(LaserInput.LI_1, Enable.ENABLE, float("nan"), 1.0)),
        (ValueError, "wavelength", lambda d: d.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 0.0, 1.0)),
        (TypeError, "power", lambda d: d.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, np.bool_(False))),
        (ValueError, "power", lambda d: d.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, -0.1)),
        (TypeError, "resolution_pm", lambda d: d.set_sampling_res(True)),
        (TypeError, "resolution_pm", lambda d: d.set_sampling_res(np.bool_(True))),
        (ValueError, "resolution_pm", lambda d: d.set_sampling_res(0)),
        (ValueError, "resolution_pm", lambda d: d.set_sampling_res(-1)),
        (ValueError, "resolution_pm", lambda d: d.set_sampling_res(2**32)),
        (TypeError, "det2", lambda d: d.set_detector_array(1, Enable.DISABLE, Enable.DISABLE, Enable.DISABLE)),
        (TypeError, "ext", lambda d: d.set_detector_array(Enable.ENABLE, Enable.DISABLE, Enable.DISABLE, False)),
        (TypeError, "Enable", lambda d: d.set_external_synchronization(True)),
        (ValueError, "laser_power", lambda d: d.set_scan(0.0, 1500.0, 1600.0)),
        (TypeError, "laser_power", lambda d: d.set_scan(True, 1500.0, 1600.0)),
        (ValueError, "min_wavelength", lambda d: d.set_scan(1.0, 1550.0, 1550.0)),
        (ValueError, "max_wavelength", lambda d: d.set_scan(1.0, 1500.0, float("inf"))),
        (TypeError, "num_points", lambda d: d.get_output_power_resampled(True)),
        (TypeError, "num_points", lambda d: d.get_output_power_resampled(np.bool_(True))),
        (ValueError, "non-negative", lambda d: d.get_output_power_resampled(-1)),
        (ValueError, "num_points", lambda d: d.get_output_power_resampled(2**31)),
    ],
)
def test_ct400_and_dummy_ct400_argument_validation_parity(exc_type, match, invoke) -> None:
    """DummyCT400 mirrors CT400 argument validation while permitting zero-power disable and zero-point reads."""
    dev = DummyCT400(scan_duration=0)
    with pytest.raises(exc_type, match=match):
        invoke(dev)

    # Boundary-valid operations remain accepted even on a fresh unconnected DummyCT400.
    dev.cmd_laser(LaserInput.LI_1, Enable.DISABLE, 1550.0, 0.0)
    assert dev.laser_enabled is False
    empty = dev.get_output_power_resampled(0)
    assert empty.shape == (0,) and empty.dtype == np.float64


# =============================================================================
# 3. PM5020 Recovery Protocol, Resource Validation, Burst Helpers & Context Mgr
# =============================================================================


def test_pm5020_recovery_protocol_resource_validation_and_context_manager_parity() -> None:
    """TLPMXPM5020 and DummyPM5020 share SupportsPM5020OperatorRecovery, resource validation, and context semantics."""
    physical = TLPMXPM5020(driver_factory=FakeTLPMX)
    sim = DummyPM5020()
    assert isinstance(physical, SupportsPM5020OperatorRecovery)
    assert isinstance(sim, SupportsPM5020OperatorRecovery)

    # Invalid non-None resource names rejected identically to TLPMXPM5020.
    for bad_resource in (123, True, "", "   ", "USB\0INSTR", "USB::µ"):
        with pytest.raises(ValueError):
            sim.connect(bad_resource)  # type: ignore[arg-type]
    assert not sim.is_connected() and sim.resource_name is None

    # Disconnected context manager raises PM5020StateError (matching TLPMXPM5020).
    with pytest.raises(PM5020StateError, match="Connect PM5020"), sim:
        pass

    # None resource remains accepted for simulator; valid ASCII is stripped into resource_name.
    sim.connect(None)
    assert sim.is_connected() and sim.resource_name is None
    sim.close()

    sim.connect("  USB0::0x1313::0x80BB::SIM::INSTR  ")
    assert sim.is_connected() and sim.resource_name == "USB0::0x1313::0x80BB::SIM::INSTR"
    with sim as entered:
        assert entered is sim and sim.is_connected()
    assert not sim.is_connected() and sim.resource_name is None

    # discard_after_operator_recovery requires strict operator_confirmed is True.
    sim.connect("USB0::SIM::IDLE")
    sim.configure_channel(PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0))
    sim.configure_burst(BurstAcquisitionConfig(max_samples=500))
    for unconfirmed in (False, 1):
        with pytest.raises(PM5020StateError, match="Explicit operator recovery confirmation"):
            sim.discard_after_operator_recovery(operator_confirmed=unconfirmed)  # type: ignore[arg-type]
    assert sim.is_connected() and sim.resource_name == "USB0::SIM::IDLE"
    assert PowerChannel.CH1 in sim.channel_configs and sim.burst_config is not None

    sim.discard_after_operator_recovery(operator_confirmed=True)
    assert sim.state is PM5020State.DISCONNECTED and not sim.is_connected()
    assert sim.resource_name is None and sim.channel_configs == {} and sim.burst_config is None

    # Also clears from ERROR state.
    err_sim = DummyPM5020(fail_operations={"read_power"})
    err_sim.connect("USB0::SIM::ERR")
    with pytest.raises(PM5020CommunicationError):
        err_sim.read_power(PowerChannel.CH1)
    assert err_sim.state is PM5020State.ERROR
    err_sim.discard_after_operator_recovery(operator_confirmed=True)
    assert err_sim.state is PM5020State.DISCONNECTED and err_sim.resource_name is None

    # Shared burst max_samples validation raises ValueError (incl. bool/float) BEFORE lock/state checks.
    assert validate_burst_max_samples_arg(None) is None
    assert validate_burst_max_samples_arg(1) == 1
    assert validate_burst_max_samples_arg(15_000) == 15_000
    for bad_max in (True, False, np.bool_(True), 1.5, 0, -1, 15_001):
        with pytest.raises(ValueError, match="15000"):
            validate_burst_max_samples_arg(bad_max)
        with pytest.raises(ValueError, match="15000"):
            sim.retrieve_burst(max_samples=bad_max)  # type: ignore[arg-type]

    cfg = BurstAcquisitionConfig(max_samples=500)
    assert resolve_burst_capacity(cfg, None) == 500
    assert resolve_burst_capacity(cfg, 250) == 250
    with pytest.raises(ValueError, match="exceed"):
        resolve_burst_capacity(cfg, 501)


# =============================================================================
# 4. PM5020 Operator Recovery via Structural Protocol (No physical_cls Param)
# =============================================================================


class _FailCloseDummyPM5020(DummyPM5020):
    def __init__(self, *, silent_sticky: bool = False) -> None:
        super().__init__()
        self.silent_sticky = silent_sticky
        self.discard_calls: list[bool] = []

    def close(self) -> None:
        if self.silent_sticky:
            return
        raise OSError("simulated uncloseable handle")

    def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None:
        self.discard_calls.append(operator_confirmed)
        super().discard_after_operator_recovery(operator_confirmed=operator_confirmed)


class _MinimalNoDiscardPM5020(AbstractPM5020):
    """Minimal AbstractPM5020 double intentionally omitting discard_after_operator_recovery."""

    def __init__(self) -> None:
        self.connected = True
        self.close_calls = 0

    def is_connected(self) -> bool:
        return self.connected

    @property
    def state(self) -> PM5020State:
        return PM5020State.ERROR if self.connected else PM5020State.DISCONNECTED

    def connect(self, resource_name: str | None = None) -> None:
        self.connected = True

    def configure_channel(self, channel: PowerChannel, config: ChannelConfig) -> None:
        pass

    def read_power(self, channel: PowerChannel) -> PowerReading:
        return PowerReading.now(channel, 1e-3)

    def configure_burst(self, config: BurstAcquisitionConfig) -> None:
        pass

    def start_burst(self) -> None:
        pass

    def retrieve_burst(self, *, max_samples=None, cancel_event=None) -> BurstPowerData:
        return BurstPowerData((1,), (1e-3,), (1e-6,))

    def close(self) -> None:
        self.close_calls += 1
        raise OSError("close failed")


def test_pm5020_sync_handoff_operator_recovery_uses_protocol_without_physical_cls() -> None:
    """execute_operator_recovery handles DummyPM5020, TLPMXPM5020, and non-protocol doubles uniformly."""
    # 1. DummyPM5020 with raising close() and with silent non-disconnecting close().
    for silent_sticky in (False, True):
        reg = DeviceLeaseRegistry()
        lease = reg.acquire("pm5020-owner-worker", (DeviceResource.PM5020,))
        sim = _FailCloseDummyPM5020(silent_sticky=silent_sticky)
        sim.connect("USB0::SIM::STUCK")
        rem, _ = close_and_reconcile_monitor_backend(sim, reg, lease, None, CLOSE_FOR_DISCONNECT)
        assert rem is lease and reg.snapshot_for(DeviceResource.PM5020).state is LeaseState.UNCERTAIN

        err = execute_operator_recovery(sim, lease, reg)
        assert err is None and sim.discard_calls == [True] and not sim.is_connected()
        assert sim.resource_name is None and reg.snapshot_for(DeviceResource.PM5020).state is None

    # 2. Physical TLPMXPM5020 with failing native close().
    reg_phys = DeviceLeaseRegistry()
    phys_lease = reg_phys.acquire("pm5020-owner-worker", (DeviceResource.PM5020,))
    phys = TLPMXPM5020(driver_factory=lambda: FakeTLPMX(fail_close=True))
    phys.connect("USB0::PHYS::STUCK")
    rem_p, close_err = close_and_reconcile_monitor_backend(phys, reg_phys, phys_lease, None, CLOSE_FOR_DISCONNECT)
    assert rem_p is phys_lease and close_err is not None
    assert reg_phys.snapshot_for(DeviceResource.PM5020).state is LeaseState.UNCERTAIN

    phys_err = execute_operator_recovery(phys, phys_lease, reg_phys)
    assert phys_err is None and not phys.is_connected() and phys.resource_name is None
    assert reg_phys.snapshot_for(DeviceResource.PM5020).state is None

    # 3. Minimal AbstractPM5020 double inherits concrete default discard_after_operator_recovery from AbstractPM5020.
    reg_min = DeviceLeaseRegistry()
    min_lease = reg_min.acquire("pm5020-owner-worker", (DeviceResource.PM5020,))
    minimal = _MinimalNoDiscardPM5020()
    assert isinstance(minimal, SupportsPM5020OperatorRecovery)
    with pytest.raises(PM5020StateError, match="Explicit operator recovery confirmation"):
        minimal.discard_after_operator_recovery(operator_confirmed=False)
    close_and_reconcile_monitor_backend(minimal, reg_min, min_lease, None, CLOSE_FOR_DISCONNECT)
    min_err = execute_operator_recovery(minimal, min_lease, reg_min)
    assert min_err is None and minimal.close_calls == 2
    assert reg_min.snapshot_for(DeviceResource.PM5020).state is None


# =============================================================================
# 5. EDFA Consistency Bitmasks, EDFAConfiguration Validation & Context Manager
# =============================================================================


def test_edfa_consistency_bitmasks_and_context_manager_parity() -> None:
    """Shared EDFA consistency bitmasks, np.bool_-rejecting config validation, and DummyEDFA context manager."""
    assert TELEMETRY_CONSISTENCY_BITS == (1 << 18) | (1 << 21) | (1 << 22)
    assert CONFIGURATION_CONSISTENCY_BITS == (TELEMETRY_CONSISTENCY_BITS | (1 << 0) | (1 << 9) | (1 << 16) | (1 << 20))

    agc_status = EDFAStatus((1 << 0) | (1 << 20))
    base: dict[str, Any] = {
        "status": agc_status,
        "power_limit": EDFAOpticalPower(2.0, PowerUnit.W),
        "diode_current_setpoint_a": 0.5,
        "diode_current_limit_a": 1.0,
        "gain_setpoint_db": 15.0,
        "gain_limit_db": 30.0,
        "acquired_at_utc": datetime.now(UTC),
    }
    valid_cfg = EDFAConfiguration(**base)
    assert valid_cfg.gain_limit_db == 30.0

    for field in ("diode_current_setpoint_a", "diode_current_limit_a", "gain_setpoint_db", "gain_limit_db"):
        for bad_bool in (True, False, np.bool_(True), np.bool_(False)):
            with pytest.raises(TypeError, match=field):
                EDFAConfiguration(**{**base, field: bad_bool})
        for non_finite in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValueError, match="finite"):
                EDFAConfiguration(**{**base, field: non_finite})

    for field in ("diode_current_setpoint_a", "diode_current_limit_a"):
        with pytest.raises(ValueError, match=field):
            EDFAConfiguration(**{**base, field: -0.01})

    # DummyEDFA context manager matches IPGEAD2KCGPIB: requires IDLE, closes on normal & error exit.
    edfa = DummyEDFA()
    with pytest.raises(EDFAStateError), edfa:
        pass

    edfa.connect()
    with edfa as entered:
        assert entered is edfa and edfa.state is EDFAState.IDLE
    assert edfa.state is EDFAState.DISCONNECTED

    err_edfa = DummyEDFA(fail_operations={"identify"})
    err_edfa.connect()
    with pytest.raises(RuntimeError):
        err_edfa.identify()
    assert err_edfa.state is EDFAState.ERROR
    with pytest.raises(EDFAStateError), err_edfa:
        pass
    err_edfa.close()
    assert err_edfa.state is EDFAState.DISCONNECTED


# =============================================================================
# 6. AbstractPiezo Context Manager & Piezo USB INI Formatter
# =============================================================================


def test_piezo_abstract_context_manager_and_ini_formatter() -> None:
    """AbstractPiezo provides __enter__/__exit__ to DummyPiezo and PiezoController; INI formatter validates safely."""
    assert issubclass(PiezoController, AbstractPiezo)
    assert PiezoController.__enter__ is AbstractPiezo.__enter__
    assert PiezoController.__exit__ is AbstractPiezo.__exit__

    with DummyPiezo(connected=True, port="SIM_CTX") as piezo:
        assert piezo.is_connected() and piezo.port == "SIM_CTX"
    assert not piezo.is_connected()

    exc_piezo = DummyPiezo(connected=True, port="SIM_EXC")
    assert exc_piezo.is_connected()
    with pytest.raises(RuntimeError, match="abort"), exc_piezo:
        raise RuntimeError("abort")
    assert not exc_piezo.is_connected()

    # Happy paths for format_piezo_usb_bindings_ini.
    assert format_piezo_usb_bindings_ini() == "piezo_left_usb_serial = \npiezo_right_usb_serial = "
    assert (
        format_piezo_usb_bindings_ini(left_usb_serial="  SER_L  ", right_usb_serial=" SER_R ")
        == "piezo_left_usb_serial = SER_L\npiezo_right_usb_serial = SER_R"
    )
    assert (
        format_piezo_usb_bindings_ini(left_usb_serial="ONE", include_section_header=True)
        == "[Instruments]\npiezo_left_usb_serial = ONE\npiezo_right_usb_serial = "
    )

    # Validation rejections.
    for bad_type in (123, None, True):
        with pytest.raises(TypeError, match="left_usb_serial"):
            format_piezo_usb_bindings_ini(left_usb_serial=bad_type)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="right_usb_serial"):
            format_piezo_usb_bindings_ini(right_usb_serial=bad_type)  # type: ignore[arg-type]

    for bad_char in ("ABC\nDEF", "ABC\rDEF", "ABC\0DEF"):
        with pytest.raises(ValueError, match="CR, LF, or NUL"):
            format_piezo_usb_bindings_ini(left_usb_serial=bad_char)
        with pytest.raises(ValueError, match="CR, LF, or NUL"):
            format_piezo_usb_bindings_ini(right_usb_serial=bad_char)

    for bad_interp in ("FT%01", "%(piezo_left_usb_serial)s", "%%"):
        with pytest.raises(ValueError, match="%"):
            format_piezo_usb_bindings_ini(left_usb_serial=bad_interp)
        with pytest.raises(ValueError, match="%"):
            format_piezo_usb_bindings_ini(right_usb_serial=bad_interp)

    with pytest.raises(ValueError, match="distinct"):
        format_piezo_usb_bindings_ini(left_usb_serial="  FTDI_01 ", right_usb_serial="ftdi_01")

    # Round-trip parity through configparser.ConfigParser (default BasicInterpolation, matching config_model.py).
    for left_in, right_in, exp_left, exp_right in (
        ("  SER_L-01  ", " SER_R:02 ", "SER_L-01", "SER_R:02"),
        ("ONE", "", "ONE", ""),
        ("", "", "", ""),
    ):
        ini_text = format_piezo_usb_bindings_ini(
            left_usb_serial=left_in,
            right_usb_serial=right_in,
            include_section_header=True,
        )
        parser = configparser.ConfigParser()
        parser.read_string(ini_text)
        parsed = dict(parser.items("Instruments"))
        assert parsed == {
            "piezo_left_usb_serial": exp_left,
            "piezo_right_usb_serial": exp_right,
        }


# =============================================================================
# 7. camera_capabilities Public safe_call & inspect_feature Parity
# =============================================================================


class _CustomObj:
    pass


class _StubFeature:
    def __init__(
        self,
        *,
        value: Any = None,
        readable: bool = True,
        writable: bool = True,
        bounds: Any = None,
        range_error: Exception | None = None,
        increment: Any = None,
        unit: Any = None,
        entries: Any = None,
        values: Any = None,
    ) -> None:
        self.val = value
        self.readable = readable
        self.writable = writable
        self.bounds = bounds
        self.range_error = range_error
        self.increment = increment
        self.unit = unit
        self.entries = entries
        self.values = values

    def is_readable(self) -> bool:
        return self.readable

    def is_writeable(self) -> bool:
        return self.writable

    def get(self) -> Any:
        return self.val

    def get_range(self) -> Any:
        if self.range_error is not None:
            raise self.range_error
        return self.bounds

    def get_increment(self) -> Any:
        return self.increment

    def get_unit(self) -> Any:
        return self.unit

    def get_available_entries(self) -> Any:
        return self.entries

    def get_available_values(self) -> Any:
        return self.values


class _StubDevice:
    def __init__(self, features: dict[str, Any]) -> None:
        self.features = features

    def get_feature_by_name(self, name: str) -> Any:
        if name not in self.features:
            raise KeyError(name)
        return self.features[name]


def test_camera_capabilities_public_safe_call_and_inspect_feature_parity() -> None:
    """safe_call is public (with _safe_call compat alias) and inspect_feature handles all GenICam variants."""
    assert safe_call is _safe_call

    target = type(
        "Target",
        (),
        {
            "ok": lambda _s: 42,
            "not_callable": 99,
            "boom": lambda _s: (_ for _ in ()).throw(RuntimeError("boom")),
        },
    )()
    assert safe_call(target, "ok") == 42
    assert safe_call(target, "missing", "fallback") == "fallback"
    assert safe_call(target, "not_callable", "fallback") == "fallback"
    assert safe_call(target, "boom", "fallback") == "fallback"

    device = _StubDevice(
        {
            "EnumEntries": _StubFeature(value="Continuous", entries=("Continuous", "SingleFrame")),
            "EnumValues": _StubFeature(value="Off", entries=None, values=("Off", "On")),
            "BoolFeat": _StubFeature(value=True, writable=False),
            "IntFeat": _StubFeature(value=128, bounds=(16, 1024), increment=16, unit="px"),
            "FloatFeat": _StubFeature(value=10.5, bounds=(1.0, 100.0), unit="ms"),
            "CustomFeat": _StubFeature(value=_CustomObj()),
            "NotReadable": _StubFeature(value=10, readable=False),
            "ValueNone": _StubFeature(value=None, readable=True),
            "RangeError": _StubFeature(value=5.0, range_error=RuntimeError("no range")),
            "MissingRange": _StubFeature(value=7, bounds=None),
        }
    )

    missing = inspect_feature(device, ("MissingAlias",))
    assert missing == FeatureCapability(name="MissingAlias", available=False, readable=False, writable=False)

    enum_e = inspect_feature(device, ("EnumEntries",))
    assert enum_e.value_type == "enum" and enum_e.values == ("Continuous", "SingleFrame") and enum_e.error is None

    enum_v = inspect_feature(device, ("EnumValues",))
    assert enum_v.value_type == "enum" and enum_v.values == ("Off", "On")

    bool_cap = inspect_feature(device, ("BoolFeat",))
    assert bool_cap.value_type == "boolean" and bool_cap.readable and not bool_cap.writable and bool_cap.error is None

    int_cap = inspect_feature(device, ("IntFeat",))
    assert (int_cap.value_type, int_cap.minimum, int_cap.maximum, int_cap.increment, int_cap.unit, int_cap.error) == (
        "integer",
        16,
        1024,
        16,
        "px",
        None,
    )

    float_cap = inspect_feature(device, ("FloatFeat",))
    assert (float_cap.value_type, float_cap.minimum, float_cap.maximum, float_cap.unit, float_cap.error) == (
        "float",
        1.0,
        100.0,
        "ms",
        None,
    )

    custom_cap = inspect_feature(device, ("CustomFeat",))
    assert custom_cap.value_type == "_CustomObj" and custom_cap.error is None

    not_readable = inspect_feature(device, ("NotReadable",))
    assert not_readable.available and not not_readable.readable and not_readable.value is None

    val_none = inspect_feature(device, ("ValueNone",))
    assert val_none.available and not val_none.readable and val_none.error == "value unreadable"

    range_err = inspect_feature(device, ("RangeError",))
    assert range_err.error == "range unreadable: no range" and range_err.minimum is None

    missing_range = inspect_feature(device, ("MissingRange",))
    assert missing_range.error == "numeric range unavailable" and missing_range.maximum is None


# =============================================================================
# 8. Zero-Qt CameraProtocol & SupportsCameraControls Structural + AST R-24 Gap
# =============================================================================


class _PureFullCameraDouble:
    """Zero-Qt pure-Python double satisfying both CameraProtocol and SupportsCameraControls."""

    identifier = "SIM_0"
    camera_name = "Pure Double"
    flip_horizontal = False
    flip_handled_by_viewport = True
    pixel_format = "Mono8"
    is_mono: bool | None = True
    is_streaming = False
    is_simulated = True
    exposure_us = 10000.0
    gamma = 1.0
    gain_db = 0.0
    is_auto_exposure_on = False
    is_auto_gain_on = False

    def open(self) -> bool:
        return True

    def close(self) -> None:
        pass

    def recover_once(self) -> bool:
        return True

    def cancel_discovery(self) -> None:
        pass

    def clear_discovery_cancel(self) -> None:
        pass

    def get_feature_range(self, feature_name: str) -> tuple[Any, Any] | None:
        return None

    def get_feature_capability(self, feature_name: str) -> FeatureCapability | None:
        return None

    def is_feature_writable(self, feature_name: str) -> bool:
        return False

    def get_control_metadata(self, *, refresh: bool = False) -> dict[str, Any] | None:
        return None

    def get_view_mode_geometry(self, *, refresh: bool = False) -> dict[str, dict[str, Any]] | None:
        return None

    def get_cached_roi(self) -> ROI | None:
        return None

    def get_exposure(self) -> float:
        return self.exposure_us

    def get_gain(self) -> float:
        return self.gain_db

    def get_gamma(self) -> float:
        return self.gamma

    def get_capabilities(self, *, refresh: bool = False) -> dict[str, Any] | None:
        return None

    def get_roi(self) -> ROI | None:
        return None

    def set_roi(self, roi: ROI) -> bool:
        return False

    def apply_view_mode(self, width: int, height: int, maximize_rate: bool = True) -> dict[str, Any]:
        return {}

    def restore_view_mode_baseline(self, baseline: dict[str, Any], *, restart_streaming: bool = False) -> None:
        pass

    def get_frame_rate_capability(self) -> dict[str, Any] | None:
        return None

    def set_frame_rate(self, value_fps: float) -> bool:
        return False

    def set_exposure(self, value_us: float) -> bool:
        return False

    def set_gain(self, value_db: float) -> bool:
        return False

    def set_gamma(self, value: float) -> bool:
        return False

    def set_auto_exposure_once(self) -> bool:
        return False

    def set_auto_gain_once(self) -> bool:
        return False


def _ast_declared_class_members(source_path: Path, class_name: str) -> set[str]:
    tree = ast.parse(source_path.read_text(encoding="utf-8-sig"), filename=str(source_path))
    class_node = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    members: set[str] = set()
    for item in class_node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not item.name.startswith("_"):
                members.add(item.name)
            if item.name == "__init__":
                for stmt in ast.walk(item):
                    if isinstance(stmt, ast.Assign):
                        for target in stmt.targets:
                            if (
                                isinstance(target, ast.Attribute)
                                and isinstance(target.value, ast.Name)
                                and target.value.id == "self"
                                and not target.attr.startswith("_")
                            ):
                                members.add(target.attr)
                    elif (
                        isinstance(stmt, ast.AnnAssign)
                        and isinstance(stmt.target, ast.Attribute)
                        and isinstance(stmt.target.value, ast.Name)
                        and stmt.target.value.id == "self"
                        and not stmt.target.attr.startswith("_")
                    ):
                        members.add(stmt.target.attr)
        elif isinstance(item, ast.Assign):
            for target in item.targets:
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    members.add(target.id)
        elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            if not item.target.id.startswith("_"):
                members.add(item.target.id)
    return members


def _ast_imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def _ast_class_bases(source_path: Path, class_name: str) -> set[str]:
    tree = ast.parse(source_path.read_text(encoding="utf-8-sig"), filename=str(source_path))
    class_node = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    return {ast.unparse(base) for base in class_node.bases}


def test_camera_protocols_zero_qt_structural_and_ast_r24_contract() -> None:
    """CameraProtocol & SupportsCameraControls stay zero-Qt and close all R-24 BaseQtCamera/driver gaps."""
    interfaces_imports = _ast_imported_roots(REPOSITORY_ROOT / "hardware" / "interfaces.py")
    assert interfaces_imports.isdisjoint({"PySide6", "shiboken6", "pyqtgraph", "OpenGL", "ui", "app", "app_settings"})
    assert CameraProtocol.__module__ == "hardware.interfaces"
    assert SupportsCameraControls.__module__ == "hardware.interfaces"

    camera_members = {name for name in vars(CameraProtocol) if not name.startswith("_")}
    control_members = {name for name in vars(SupportsCameraControls) if not name.startswith("_")}
    assert camera_members == {
        "identifier",
        "camera_name",
        "flip_horizontal",
        "flip_handled_by_viewport",
        "pixel_format",
        "is_mono",
        "is_streaming",
        "is_simulated",
        "open",
        "close",
        "recover_once",
        "cancel_discovery",
        "clear_discovery_cancel",
    }
    assert len(camera_members) == 13
    assert len(control_members) == 26

    full_double = _PureFullCameraDouble()
    assert isinstance(full_double, CameraProtocol)
    assert isinstance(full_double, SupportsCameraControls)

    class _IncompleteCamera:
        identifier = "X"

    assert not isinstance(_IncompleteCamera(), CameraProtocol)
    assert not isinstance(_IncompleteCamera(), SupportsCameraControls)

    camera_path = REPOSITORY_ROOT / "hardware" / "camera.py"
    sim_path = REPOSITORY_ROOT / "hardware" / "simulated_camera.py"
    base_members = _ast_declared_class_members(camera_path, "BaseQtCamera")
    vimba_members = _ast_declared_class_members(camera_path, "VimbaCam")
    sim_own_members = _ast_declared_class_members(sim_path, "SimulatedCamera")

    assert "BaseQtCamera" in _ast_class_bases(camera_path, "VimbaCam")
    assert "BaseQtCamera" in _ast_class_bases(sim_path, "SimulatedCamera")
    assert "VimbaCam" not in _ast_class_bases(sim_path, "SimulatedCamera")

    # Zero CameraProtocol gap on both VimbaCam and SimulatedCamera; zero VmbPy control leak onto SimulatedCamera.
    assert camera_members - (base_members | vimba_members) == set()
    assert camera_members - (base_members | sim_own_members) == set()
    assert control_members - (base_members | vimba_members) == set()
    assert not (control_members & (base_members | sim_own_members))

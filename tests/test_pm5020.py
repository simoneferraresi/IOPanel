"""Zero-Qt PM5020 TLPMX driver, verified-DLL SHA-256 gate, burst protocol, and DummyPM5020 tests."""

from __future__ import annotations

import sys
import tempfile
from ctypes import c_double, c_uint16
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread

import pytest
from pydantic import ValidationError

from hardware import pm5020_sdk_loader
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020 import (
    TLPMXPM5020,
    PM5020AcquisitionError,
    PM5020Cancelled,
    PM5020CommunicationError,
    PM5020DependencyError,
    PM5020Error,
    PM5020StateError,
    ViBoolean,
)
from hardware.pm5020_sdk_loader import (
    KNOWN_BROKEN_PM5020_DLL_X64_SHA256,
    VERIFIED_PM5020_DLL_X64_SHA256,
    file_sha256,
    load_thorlabs_factory,
    replace_staged_file,
)
from hardware.pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020State,
    PowerChannel,
    PowerReading,
    coerce_power_channel,
)
from logic.config_model import AppConfig
from tests.pure_helpers import FakeTLPMX


class BlockingFakeTLPMX(FakeTLPMX):
    def __init__(self) -> None:
        super().__init__(sample_count=3)
        self.retrieval_entered = Event()
        self.release_retrieval = Event()

    def getBurstArraySamples(self, start, count, timestamps, ch1, ch2):
        self.retrieval_entered.set()
        assert self.release_retrieval.wait(timeout=3)
        return super().getBurstArraySamples(start, count, timestamps, ch1, ch2)


def driver_for(fake: FakeTLPMX | None = None) -> tuple[TLPMXPM5020, FakeTLPMX]:
    instance = fake or FakeTLPMX()
    return TLPMXPM5020(driver_factory=lambda: instance), instance


def _make_connected_backend(backend: str, *, sample_count: int = 400):
    if backend == "physical":
        fake = FakeTLPMX(sample_count=sample_count)
        meter, _ = driver_for(fake)
        meter.connect("USB0::TEST::INSTR")
        return meter, fake
    meter = DummyPM5020(burst_sample_count=sample_count)
    meter.connect()
    return meter, None


def _patch_sdk_loader(monkeypatch, loader, sha256: str = VERIFIED_PM5020_DLL_X64_SHA256) -> None:
    monkeypatch.setattr(pm5020_sdk_loader, "load_thorlabs_factory", loader)
    monkeypatch.setattr(pm5020_sdk_loader, "file_sha256", lambda _path: sha256)


# =============================================================================
# 1. SDK Loader, Verified DLL/Wrapper SHA-256 Gate & Handle Lifetime
# =============================================================================


def test_backend_import_is_vendor_driver_free_and_missing_or_partial_sdk_rejected(monkeypatch):
    monkeypatch.setattr(
        pm5020_sdk_loader.importlib, "import_module", lambda _n: pytest.fail("Implicit imports are not allowed")
    )
    with pytest.raises(PM5020DependencyError, match="explicitly configured"):
        load_thorlabs_factory(None, None)
    monkeypatch.setattr(
        pm5020_sdk_loader,
        "load_thorlabs_factory",
        lambda *_args: pytest.fail("Missing verified DLL must not load the SDK"),
    )
    for kwargs in ({}, {"dll_path": "vendor.dll"}, {"wrapper_path": "vendor.py"}):
        meter = TLPMXPM5020(**kwargs)
        assert not meter.is_connected()
        with pytest.raises(PM5020DependencyError, match="explicitly configured"):
            meter.connect("USB0::0x1313::0x80BB::SERIAL::INSTR")
        assert not meter.is_connected()


@pytest.mark.parametrize("mode", ["normal", "fail_open", "fail_close"])
def test_dll_search_handles_release_order_and_failed_native_cleanup(monkeypatch, mode):
    events: list[str] = []
    fake = FakeTLPMX(fail_open=mode == "fail_open", fail_close_once=mode == "fail_close")
    actual_close = fake.close
    fake.close = lambda: (events.append("driver.close"), actual_close())[1]  # type: ignore[method-assign]
    handles = (
        tuple(type("H", (), {"close": (lambda _s, n=name: events.append(n))})() for name in ("stage", "vendor"))
        if mode == "normal"
        else (type("H", (), {"close": lambda _s: events.append("handle.close")})(),)
    )
    _patch_sdk_loader(monkeypatch, lambda _w, _d, **_kw: (lambda: fake, handles))
    meter = TLPMXPM5020(wrapper_path="vendor.py", dll_path="native.dll", wrapper_sha256=VERIFIED_PM5020_DLL_X64_SHA256)
    if mode == "fail_open":
        with pytest.raises(PM5020CommunicationError, match="Could not open"):
            meter.connect("USB0::TEST::INSTR")
        assert events == ["driver.close", "handle.close"] and not meter.is_connected()
        assert meter.state is PM5020State.DISCONNECTED
    elif mode == "normal":
        meter.connect("USB0::TEST::INSTR")
        assert events == []
        meter.close()
        meter.close()
        assert events == ["driver.close", "vendor", "stage"]
    else:
        meter.connect("USB0::TEST::INSTR")
        with pytest.raises(PM5020CommunicationError, match="Failed to close"):
            meter.close()
        assert events == ["driver.close"] and meter.is_connected() and meter.state is PM5020State.ERROR
        meter.close()
        assert events == ["driver.close", "driver.close", "handle.close"]
        assert not meter.is_connected() and meter.state is PM5020State.DISCONNECTED


def test_configured_sdk_files_staged_cache_invalidates_and_missing_reported(tmp_path, monkeypatch):
    wrapper, dll = tmp_path / "vendor" / "TLPMX.py", tmp_path / "bin" / "TLPMX_64.dll"
    wrapper.parent.mkdir()
    dll.parent.mkdir()
    wrapper.write_text("class TLPMX:\n    pass\n", encoding="utf-8")
    dll.write_bytes(b"native-sdk-v1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))

    factory, _ = load_thorlabs_factory(
        wrapper, dll, expected_wrapper_sha256=file_sha256(wrapper), expected_dll_sha256=file_sha256(dll)
    )
    module = sys.modules[factory.__module__]
    staged_dir = Path(module.__file__).parent
    assert (staged_dir / "TLPMX.py").read_bytes() == wrapper.read_bytes()
    assert (staged_dir / "TLPMX_64.dll").read_bytes() == dll.read_bytes()

    dll.write_bytes(b"native-sdk-v2")
    replacement_factory, _ = load_thorlabs_factory(
        wrapper, dll, expected_wrapper_sha256=file_sha256(wrapper), expected_dll_sha256=file_sha256(dll)
    )
    replacement_module = sys.modules[replacement_factory.__module__]
    assert replacement_module.__file__ != module.__file__
    assert (Path(replacement_module.__file__).parent / "TLPMX_64.dll").read_bytes() == dll.read_bytes()

    for missing in (wrapper, dll):
        backup = missing.read_bytes()
        missing.unlink()
        with pytest.raises(PM5020DependencyError, match="was not found"):
            load_thorlabs_factory(wrapper, dll)
        missing.write_bytes(backup)


@pytest.mark.parametrize("dll_version", ["verified", "known-broken", "unverified"])
def test_physical_pm5020_requires_verified_dll_before_any_native_connection(monkeypatch, dll_version):
    fake, load_calls = FakeTLPMX(sample_count=205), []
    hashes = {
        "verified": VERIFIED_PM5020_DLL_X64_SHA256,
        "known-broken": KNOWN_BROKEN_PM5020_DLL_X64_SHA256,
        "unverified": "0" * 64,
    }
    _patch_sdk_loader(
        monkeypatch, lambda _w, _d, **_kw: load_calls.append(True) or (lambda: fake, None), hashes[dll_version]
    )
    meter = TLPMXPM5020(
        wrapper_path="vendor-wrapper.py",
        dll_path="vendor-native.dll",
        wrapper_sha256=VERIFIED_PM5020_DLL_X64_SHA256,
    )
    if dll_version == "verified":
        meter.connect("USB0::TEST::INSTR")
        assert load_calls == [True]
        meter.configure_channel(PowerChannel.CH1, ChannelConfig())
        assert meter.read_power(PowerChannel.CH1).power_w == pytest.approx(0.02)
        meter.configure_burst(BurstAcquisitionConfig())
        meter.close()
    else:
        with pytest.raises(PM5020DependencyError, match=dll_version):
            meter.connect("USB0::TEST::INSTR")
        assert load_calls == [] and fake.calls == [] and not meter.is_connected()


def test_wrapper_sha256_pinning_rejects_tampered_and_unpinned_wrapper_before_exec(tmp_path, monkeypatch):
    marker, wrapper, dll = tmp_path / "executed.marker", tmp_path / "TLPMX.py", tmp_path / "TLPMX_64.dll"
    wrapper.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('RAN', encoding='utf-8')\nclass TLPMX:\n    pass\n",
        encoding="utf-8",
    )
    dll.write_bytes(b"placeholder-dll")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    real_sha = pm5020_sdk_loader.file_sha256
    monkeypatch.setattr(
        pm5020_sdk_loader,
        "file_sha256",
        lambda p: VERIFIED_PM5020_DLL_X64_SHA256 if p == dll else real_sha(p),
    )

    with pytest.raises(PM5020DependencyError, match="pm5020_wrapper_sha256"):
        TLPMXPM5020(wrapper_path=wrapper, dll_path=dll).connect("USB0::TEST::INSTR")
    with pytest.raises(PM5020DependencyError, match="unverified Python wrapper"):
        TLPMXPM5020(wrapper_path=wrapper, dll_path=dll, wrapper_sha256="a" * 64).connect("USB0::TEST::INSTR")
    with pytest.raises(PM5020DependencyError, match="pm5020_wrapper_sha256"):
        load_thorlabs_factory(wrapper, dll)
    assert not marker.exists()


def test_staging_rehashes_temporary_file_before_replace_and_refuses_tempdir_fallback(tmp_path, monkeypatch):
    wrapper, dll = tmp_path / "TLPMX.py", tmp_path / "TLPMX_64.dll"
    wrapper.write_text("class TLPMX:\n    pass\n", encoding="utf-8")
    dll.write_bytes(b"dll-bytes")
    wrapper_sha, dll_sha = file_sha256(wrapper), file_sha256(dll)

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    temp_stage = tmp_path / "shared_tmp"
    temp_stage.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_stage))
    with pytest.raises(PM5020DependencyError, match="LOCALAPPDATA"):
        load_thorlabs_factory(wrapper, dll, expected_wrapper_sha256=wrapper_sha, expected_dll_sha256=dll_sha)
    assert list(temp_stage.iterdir()) == []

    monkeypatch.setenv("LOCALAPPDATA", "relative/cache")
    with pytest.raises(PM5020DependencyError, match="absolute path"):
        load_thorlabs_factory(wrapper, dll, expected_wrapper_sha256=wrapper_sha, expected_dll_sha256=dll_sha)

    stage_dir = tmp_path / "stage"
    stage_dir.mkdir()
    target = stage_dir / "TLPMX.py"
    monkeypatch.setattr(
        pm5020_sdk_loader.shutil,
        "copyfile",
        lambda _s, dst: dst.write_text("class TLPMX:\n    tampered = True\n", encoding="utf-8"),
    )
    with pytest.raises(PM5020DependencyError, match="failed SHA-256 verification before activation"):
        replace_staged_file(wrapper, target, wrapper_sha)
    assert not target.exists() and list(stage_dir.glob("*.tmp")) == []


def test_config_model_pm5020_wrapper_sha256_validation_preserves_extra_forbid():
    assert (
        AppConfig.from_ini_dict({"Instruments": {"pm5020_backend": "simulation"}}).instruments.pm5020_wrapper_sha256
        == ""
    )
    valid_digest = "ABCDEF0123456789" * 4
    cfg_valid = AppConfig.from_ini_dict({"Instruments": {"pm5020_wrapper_sha256": f"  {valid_digest}  "}})
    assert cfg_valid.instruments.pm5020_wrapper_sha256 == valid_digest.lower()
    for bad in ("not-a-sha256", "g" * 64):
        with pytest.raises(ValidationError, match="pm5020_wrapper_sha256"):
            AppConfig.from_ini_dict({"Instruments": {"pm5020_wrapper_sha256": bad}})
    with pytest.raises(ValidationError):
        AppConfig.from_ini_dict({"Instruments": {"pm5020_wrapper_sha256_typo": "0" * 64}})


# =============================================================================
# 2. Physical TLPMX Connection, Channel Configuration, Status Codes & Burst
# =============================================================================


@pytest.mark.parametrize("resource", [None, "", "   ", "USB\0INSTR", "USB::µ"])
def test_physical_backend_rejects_invalid_resource_names_before_driver_creation(resource):
    created: list[bool] = []
    meter = TLPMXPM5020(driver_factory=lambda: created.append(True))
    with pytest.raises(ValueError):
        meter.connect(resource)
    assert created == []


def test_physical_connection_failure_and_load_guidance():
    failed, recovered = FakeTLPMX(fail_open=True), FakeTLPMX()
    instances = [failed, recovered]
    meter = TLPMXPM5020(driver_factory=lambda: instances.pop(0))
    with pytest.raises(PM5020CommunicationError, match="device unavailable"):
        meter.connect("USB0::CUSTOM::INSTR")
    assert failed.close_calls == 1 and not meter.is_connected()
    meter.connect("USB0::CUSTOM::INSTR")
    assert meter.is_connected() and meter.resource_name == "USB0::CUSTOM::INSTR"
    assert next(c for c in recovered.calls if c[0] == "open")[1].value == b"USB0::CUSTOM::INSTR"
    meter.close()
    meter.close()
    assert not meter.is_connected()

    broken = TLPMXPM5020(driver_factory=lambda: (_ for _ in ()).throw(OSError("TLPMX_64.dll not found")))
    with pytest.raises(PM5020DependencyError, match="matching 32-bit or 64-bit architecture"):
        broken.connect("USB0::TEST::INSTR")


def test_physical_channel_configuration_and_single_power_read_use_watts():
    meter, fake = driver_for()
    meter.connect("USB0::TEST::INSTR")
    meter.configure_channel(
        PowerChannel.CH2,
        ChannelConfig(wavelength_nm=1550, auto_range=False, power_range_w=800e-9, input_filter_enabled=False),
    )
    reading = meter.read_power(PowerChannel.CH2)
    assert (
        reading.channel is PowerChannel.CH2
        and reading.power_w == pytest.approx(8e-7)
        and reading.acquired_at_utc.tzinfo is not None
    )
    expected_calls = [
        "setFreqMode",
        "setPowerAutoRange",
        "setPowerRange",
        "setWavelength",
        "setInputFilterState",
        "measPower",
    ]
    assert [call[0] for call in fake.calls][1:7] == expected_calls
    checks = (
        (0, 2, ViBoolean, 1),
        (0, 3, ViBoolean, 0),
        (1, 1, c_uint16, 0),
        (1, 2, c_uint16, 2),
        (2, 1, ViBoolean, 0),
        (2, 2, c_uint16, 2),
        (3, 1, c_double, pytest.approx(800e-9)),
        (3, 2, c_uint16, 2),
        (5, 1, ViBoolean, 0),
        (5, 2, c_uint16, 2),
    )
    for idx, arg_idx, typ, val in checks:
        assert isinstance(fake.calls[idx][arg_idx], typ) and fake.calls[idx][arg_idx].value == val
    meter.close()


@pytest.mark.parametrize(
    ("fail_op", "action", "match"),
    [
        ("measPower", lambda m: m.read_power(PowerChannel.CH2), "Could not read PM5020 channel 2: measPower failed"),
        ("setFreqMode", lambda m: m.configure_channel(PowerChannel.CH1, ChannelConfig()), "setFreqMode failed"),
    ],
)
def test_physical_operation_failure_enters_error_and_recovers_after_close(fail_op, action, match):
    fake = FakeTLPMX()
    meter, _ = driver_for(fake)
    assert meter.state is PM5020State.DISCONNECTED and not meter.is_ready
    meter.connect("USB0::TEST::INSTR")
    assert meter.state is PM5020State.IDLE and meter.is_ready
    fake.fail_operation = fail_op
    with pytest.raises(PM5020CommunicationError, match=match):
        action(meter)
    assert meter.state is PM5020State.ERROR and meter.is_connected() and not meter.is_ready
    with pytest.raises(PM5020StateError):
        meter.read_power(PowerChannel.CH1)
    meter.close()
    meter.close()
    assert fake.close_calls == 1 and meter.state is PM5020State.DISCONNECTED
    fake.fail_operation = None
    meter.connect("USB0::TEST::INSTR")
    assert meter.state is PM5020State.IDLE and meter.read_power(PowerChannel.CH1).power_w == pytest.approx(0.02)
    meter.close()


def test_status_is_observable_during_blocked_retrieval_while_io_remains_serialized():
    fake = BlockingFakeTLPMX()
    meter, _ = driver_for(fake)
    meter.connect("USB0::TEST::INSTR")
    meter.configure_burst(BurstAcquisitionConfig(chunk_size=3))
    meter.start_burst()
    retrieval_result, thread_errors, read_started, read_finished = [], [], Event(), Event()

    def run_op(fn):
        try:
            return fn()
        except PM5020Error as exc:
            thread_errors.append(exc)

    retrieval = Thread(target=lambda: retrieval_result.append(run_op(meter.retrieve_burst)))
    retrieval.start()
    assert fake.retrieval_entered.wait(timeout=2)
    assert meter.state is PM5020State.RETRIEVING and not meter.is_ready

    reader = Thread(
        target=lambda: (read_started.set(), run_op(lambda: (meter.read_power(PowerChannel.CH1), read_finished.set())))
    )
    reader.start()
    assert read_started.wait(timeout=2)
    fake.release_retrieval.set()
    retrieval.join(timeout=2)
    reader.join(timeout=2)
    assert not retrieval.is_alive() and not reader.is_alive() and read_finished.is_set() and not thread_errors
    assert retrieval_result[0].sample_count == 3 and meter.state is PM5020State.IDLE
    meter.close()


def test_physical_burst_single_call_full_15000_capacity_and_truncation_rejection():
    meter, fake = driver_for()
    meter.connect("USB0::TEST::INSTR")
    meter.configure_burst(BurstAcquisitionConfig(chunk_size=100))
    meter.start_burst()
    with pytest.raises(PM5020StateError, match="busy or requires recovery"):
        meter.read_power(PowerChannel.CH1)
    result = meter.retrieve_burst()
    assert (
        result.sample_count == 205
        and result.timestamps_ticks[:3] == (1000, 1001, 1002)
        and result.timestamps_ticks[-1] == 1204
    )
    assert result.power_ch1_w[120] == pytest.approx(0.12) and result.power_ch2_w[204] == pytest.approx(204e-6)
    assert [call[1:] for call in fake.calls if call[0] == "getBurstArraySamples"] == [(0, 205, 205)]
    trigger = next(call for call in fake.calls if call[0] == "confBurstArrayMeasTrigger")
    assert tuple(value.value for value in trigger[1:]) == (3, 0, 1, 1)
    meter.close()

    # Full 15,000-sample burst capacity in one native call.
    full_meter, full_fake = driver_for(FakeTLPMX(sample_count=15_000))
    full_meter.connect("USB0::TEST::INSTR")
    full_meter.configure_burst(BurstAcquisitionConfig(max_samples=15_000))
    full_meter.start_burst()
    full_res = full_meter.retrieve_burst()
    assert full_res.sample_count == 15_000 and full_res.timestamps_ticks[-1] == 15_999
    assert [call[1:3] for call in full_fake.calls if call[0] == "getBurstArraySamples"] == [(0, 15_000)]
    full_meter.close()

    # Old 100-sample vendor DLL truncation enters ERROR and requires close.
    class TruncatedVendorBurst(FakeTLPMX):
        def getBurstArraySamples(self, start, count, timestamps, ch1, ch2):
            rc = super().getBurstArraySamples(start, count, timestamps, ch1, ch2)
            tail = count.value - 100
            timestamps[100 : count.value] = [0] * tail
            ch1[100 : count.value] = [0.0] * tail
            ch2[100 : count.value] = [0.0] * tail
            return rc

    trunc_meter, trunc_fake = driver_for(TruncatedVendorBurst(sample_count=330))
    trunc_meter.connect("USB0::TEST::INSTR")
    trunc_meter.configure_burst(BurstAcquisitionConfig())
    trunc_meter.start_burst()
    with pytest.raises(PM5020AcquisitionError, match="timestamps are repeated or non-increasing"):
        trunc_meter.retrieve_burst()
    assert [call[1:3] for call in trunc_fake.calls if call[0] == "getBurstArraySamples"] == [(0, 330)]
    assert trunc_meter.state is PM5020State.ERROR
    with pytest.raises(PM5020StateError):
        trunc_meter.read_power(PowerChannel.CH1)
    trunc_meter.close()
    assert trunc_meter.state is PM5020State.DISCONNECTED


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_physical_reading_raises_acquisition_error_and_enters_error_state(bad_value):
    meter, _ = driver_for(FakeTLPMX(power_reading=bad_value))
    meter.connect("USB0::TEST::INSTR")
    with pytest.raises(PM5020AcquisitionError, match=r"non-finite|finite") as excinfo:
        meter.read_power(PowerChannel.CH1)
    assert isinstance(excinfo.value, PM5020Error) and meter.state is PM5020State.ERROR
    assert meter.is_connected() and not meter.is_ready
    with pytest.raises(PM5020StateError):
        meter.read_power(PowerChannel.CH1)
    meter.close()
    assert meter.state is PM5020State.DISCONNECTED


def test_physical_close_failure_retains_handle_until_confirmed_or_operator_discard():
    fake = FakeTLPMX(fail_close=True)
    meter, _ = driver_for(fake)
    meter.connect("USB0::TEST::INSTR")
    with pytest.raises(PM5020CommunicationError, match="VI_ERROR_CONN_LOST"):
        meter.close()
    assert meter.state is PM5020State.ERROR and meter.is_connected() and meter._driver is fake
    with pytest.raises(PM5020StateError, match="already connected"):
        meter.connect("USB0::TEST::INSTR")
    with pytest.raises(PM5020StateError, match="operator recovery confirmation"):
        meter.discard_after_operator_recovery(operator_confirmed=False)
    assert meter.state is PM5020State.ERROR and meter._driver is fake
    meter.discard_after_operator_recovery(operator_confirmed=True)
    assert meter.state is PM5020State.DISCONNECTED and not meter.is_connected() and meter._driver is None


@pytest.mark.parametrize(
    ("failing_method", "stage"),
    [
        ("open", "open"),
        ("setFreqMode", "cfg"),
        ("setPowerAutoRange", "cfg"),
        ("setPowerRange", "cfg"),
        ("setWavelength", "cfg"),
        ("setInputFilterState", "cfg"),
        ("measPower", "read"),
        ("confBurstArrayMeasPowerChannel", "burst_cfg"),
        ("confBurstArrayMeasTrigger", "burst_cfg"),
        ("startBurstArrayMeasurement", "burst_start"),
        ("getBurstArraySamplesCount", "burst_get"),
        ("getBurstArraySamples", "burst_get"),
        ("close", "close"),
    ],
)
def test_nonzero_tlpmx_status_code_is_rejected(failing_method, stage):
    meter, _ = driver_for(FakeTLPMX(sample_count=3, status_error_method=failing_method))
    if stage == "open":
        with pytest.raises(PM5020CommunicationError, match="non-zero status code"):
            meter.connect("USB0::TEST::INSTR")
        assert not meter.is_connected()
        return

    meter.connect("USB0::TEST::INSTR")
    if stage in {"burst_start", "burst_get"}:
        meter.configure_burst(BurstAcquisitionConfig())
    if stage == "burst_get":
        meter.start_burst()
    actions = {
        "cfg": lambda: meter.configure_channel(
            PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0, auto_range=False, power_range_w=1e-3)
        ),
        "read": lambda: meter.read_power(PowerChannel.CH1),
        "burst_cfg": lambda: meter.configure_burst(BurstAcquisitionConfig()),
        "burst_start": meter.start_burst,
        "burst_get": meter.retrieve_burst,
        "close": meter.close,
    }
    with pytest.raises(PM5020CommunicationError, match="non-zero status code"):
        actions[stage]()
    assert meter.state is PM5020State.ERROR
    if stage == "close":
        assert meter.is_connected()
        meter.discard_after_operator_recovery(operator_confirmed=True)
    else:
        meter.close()


def test_uint32_burst_timestamp_rollover_accepted_and_backward_or_duplicate_rejected():
    wrap = (0xFFFFFFF0, 0xFFFFFFF8, 0x00000000, 0x00000008)
    meter, _ = driver_for(FakeTLPMX(timestamps=wrap))
    meter.connect("USB0::TEST::INSTR")
    meter.configure_burst(BurstAcquisitionConfig())
    meter.start_burst()
    assert meter.retrieve_burst().timestamps_ticks == wrap and meter.state is PM5020State.IDLE
    meter.close()

    for invalid_ticks in ((0xFFFFFFF0, 0xFFFFFFF0), (1000, 999), (500, 0)):
        bad_meter, _ = driver_for(FakeTLPMX(timestamps=invalid_ticks))
        bad_meter.connect("USB0::TEST::INSTR")
        bad_meter.configure_burst(BurstAcquisitionConfig())
        bad_meter.start_burst()
        with pytest.raises(PM5020AcquisitionError, match="repeated or non-increasing"):
            bad_meter.retrieve_burst()
        assert bad_meter.state is PM5020State.ERROR
        bad_meter.close()


# =============================================================================
# 3. Unified Physical & Simulator Burst Capacity / Recovery Contract
# =============================================================================


@pytest.mark.parametrize("backend", ["physical", "simulator"])
@pytest.mark.parametrize("capacity", [None, 500, 1000])
def test_burst_capacity_defaults_to_configuration_and_accepts_explicit_limits(backend, capacity):
    sample_count = 999 if capacity is None else 400
    meter, _ = _make_connected_backend(backend, sample_count=sample_count)
    try:
        meter.configure_burst(BurstAcquisitionConfig(max_samples=1000, chunk_size=100))
        meter.start_burst()
        result = meter.retrieve_burst() if capacity is None else meter.retrieve_burst(max_samples=capacity)
        assert result.sample_count == sample_count and meter.state is PM5020State.IDLE
    finally:
        meter.close()


@pytest.mark.parametrize("backend", ["physical", "simulator"])
@pytest.mark.parametrize("capacity", [0, -1, 1001, 15_001, True, 1.5])
def test_invalid_burst_capacity_is_rejected_before_retrieval_and_stays_armed(backend, capacity):
    meter, fake = _make_connected_backend(backend, sample_count=1)
    try:
        meter.configure_burst(BurstAcquisitionConfig(max_samples=1000, chunk_size=100))
        meter.start_burst()
        calls_before = len(fake.calls) if fake is not None else 0
        with pytest.raises(ValueError):
            meter.retrieve_burst(max_samples=capacity)
        assert (fake is None or len(fake.calls) == calls_before) and meter.state is PM5020State.ARMED
    finally:
        meter.close()


@pytest.mark.parametrize("backend", ["physical", "simulator"])
@pytest.mark.parametrize(
    ("sample_count", "max_samples", "match"),
    [(401, 400, "exceeding capacity 400"), (0, None, None), (15_001, None, None)],
)
def test_burst_rejects_invalid_or_oversized_sample_counts(backend, sample_count, max_samples, match):
    meter, fake = _make_connected_backend(backend, sample_count=sample_count)
    try:
        meter.configure_burst(BurstAcquisitionConfig(max_samples=1000 if max_samples else 15_000))
        meter.start_burst()
        with pytest.raises(PM5020AcquisitionError, match=match):
            meter.retrieve_burst() if max_samples is None else meter.retrieve_burst(max_samples=max_samples)
        assert meter.state is PM5020State.ERROR
        if max_samples is not None and fake is not None:
            assert [call[0] for call in fake.calls].count("getBurstArraySamples") == 0
        with pytest.raises(PM5020StateError, match="recovery"):
            meter.read_power(PowerChannel.CH1)
    finally:
        meter.close()


@pytest.mark.parametrize("backend", ["physical", "simulator"])
def test_burst_cancellation_and_failures_require_close_then_allow_reconnect(backend):
    fake = FakeTLPMX() if backend == "physical" else None
    meter = driver_for(fake)[0] if fake else DummyPM5020(fail_operations={"read_power"})
    connect_args = ("USB0::TEST::INSTR",) if fake else ()
    meter.connect(*connect_args)
    if backend == "simulator":
        with pytest.raises(PM5020CommunicationError, match="Simulated PM5020 read_power"):
            meter.read_power(PowerChannel.CH1)
        assert meter.state is PM5020State.ERROR
        with pytest.raises(PM5020StateError):
            meter.read_power(PowerChannel.CH2)
        meter.close()
        assert meter.state is PM5020State.DISCONNECTED
        meter.connect(*connect_args)

    cancel = Event()
    cancel.set()
    cases: list[tuple[str | None, object, type[Exception], str | None]] = [
        (None, lambda: meter.retrieve_burst(cancel_event=cancel), PM5020Cancelled, None)
    ]
    if fake is not None:
        cases.append(
            ("getBurstArraySamples", meter.retrieve_burst, PM5020CommunicationError, "getBurstArraySamples failed")
        )
    for fail_op, action, exc_cls, match in cases:
        meter.configure_burst(BurstAcquisitionConfig())
        meter.start_burst()
        if fake is not None and fail_op is not None:
            fake.fail_operation = fail_op
        with pytest.raises(exc_cls, match=match):
            action()  # type: ignore[operator]
        assert meter.state is PM5020State.ERROR
        meter.close()
        if fake is not None:
            fake.fail_operation = None
        meter.connect(*connect_args)
    assert meter.is_connected()
    meter.close()


# =============================================================================
# 4. Simulator-Specific Configuration, Data Models & Strict Bool Rejection
# =============================================================================


def test_simulator_lifecycle_burst_repeatability_and_concurrency_guard():
    data = BurstPowerData((0,), (1e-3,), (2e-9,))
    assert data.power_ch1_w == (1e-3,) and data.power_ch2_w == (2e-9,)
    meter = DummyPM5020(burst_sample_count=205)
    assert not meter.is_connected() and meter.state is PM5020State.DISCONNECTED
    meter.connect()
    assert meter.is_connected() and meter.state is PM5020State.IDLE
    ch1, ch2 = meter.read_power(PowerChannel.CH1), meter.read_power(PowerChannel.CH2)
    assert ch1.power_w == pytest.approx(0.01) and ch2.power_w == pytest.approx(8e-7)
    assert ch1.acquired_at_utc.tzinfo is not None

    meter.configure_burst(BurstAcquisitionConfig(chunk_size=100))
    meter.start_burst()
    with pytest.raises(PM5020StateError, match="busy"):
        meter.read_power(PowerChannel.CH1)
    first = meter.retrieve_burst()
    meter.configure_burst(BurstAcquisitionConfig(chunk_size=100))
    meter.start_burst()
    second = meter.retrieve_burst()
    assert first == second and first.sample_count == 205
    assert first.timestamps_ticks == tuple(i * 1000 for i in range(205))
    assert first.power_ch1_w[0] == pytest.approx(0.01) and first.power_ch2_w[0] == pytest.approx(8e-7)
    assert first.power_ch1_w[-1] != first.power_ch1_w[0]
    assert meter.read_power(PowerChannel.CH1).power_w == pytest.approx(0.01)
    meter.close()
    meter.close()
    assert not meter.is_connected()


@pytest.mark.parametrize(
    ("cls", "kwargs", "match"),
    [
        (ChannelConfig, {"auto_range": False}, "power_range_w is required"),
        (ChannelConfig, {"wavelength_nm": 0}, "positive finite"),
        (BurstPowerData, {"timestamps_ticks": (0, 1), "power_ch1_w": (1.0,), "power_ch2_w": (2.0, 3.0)}, "counts"),
        (BurstPowerData, {"timestamps_ticks": (-1,), "power_ch1_w": (1.0,), "power_ch2_w": (2.0,)}, "unsigned 32-bit"),
        (BurstAcquisitionConfig, {"max_samples": 10, "chunk_size": 11}, "chunk_size"),
    ],
)
def test_data_models_reject_invalid_configurations(cls, kwargs, match):
    with pytest.raises(ValueError, match=match):
        cls(**kwargs)


@pytest.mark.parametrize(
    ("kwargs", "ok_ch", "ok_val", "err_ch", "err_match"),
    [
        ({}, PowerChannel.CH1, 0.01, None, None),
        ({}, PowerChannel.CH2, 8e-7, None, None),
        ({"available_channels": set()}, None, None, PowerChannel.CH1, "No simulated sensor"),
        ({"power_levels_w": {}}, None, None, PowerChannel.CH1, "No simulated power level"),
        ({"available_channels": {PowerChannel.CH1}}, PowerChannel.CH1, 0.01, PowerChannel.CH2, "No simulated sensor"),
        (
            {"available_channels": {PowerChannel.CH2}, "power_levels_w": {PowerChannel.CH2: 2e-6}},
            PowerChannel.CH2,
            2e-6,
            None,
            None,
        ),
        (
            {"power_levels_w": {PowerChannel.CH1: 0.03}},
            PowerChannel.CH1,
            0.03,
            PowerChannel.CH2,
            "No simulated power level",
        ),
    ],
)
def test_simulator_empty_and_partial_configurations_are_preserved(kwargs, ok_ch, ok_val, err_ch, err_match):
    meter = DummyPM5020(**kwargs)
    meter.connect()
    if ok_ch is not None:
        assert meter.read_power(ok_ch).power_w == pytest.approx(ok_val)
    if err_ch is not None:
        with pytest.raises(PM5020CommunicationError, match=err_match):
            meter.read_power(err_ch)
        assert meter.state is PM5020State.ERROR
        with pytest.raises(PM5020StateError):
            meter.read_power(PowerChannel.CH1)


def test_pm5020_types_and_backends_reject_python_and_numpy_bool_and_invalid_channels():
    import numpy as np

    assert coerce_power_channel(np.int64(1)) is PowerChannel.CH1
    assert coerce_power_channel(np.int32(2)) is PowerChannel.CH2
    for invalid_value in ("NOT_A_VALID_CHANNEL", 1.0, 1.5, None, 0, 3):
        with pytest.raises(ValueError):
            coerce_power_channel(invalid_value)

    now = datetime.now(UTC)
    phys_meter, fake = driver_for()
    phys_meter.connect("USB0::TEST::INSTR")
    calls_before = len(fake.calls)
    sim_meter = DummyPM5020()
    sim_meter.connect()
    try:
        for flag in (True, False, np.bool_(True), np.bool_(False)):
            for call in (
                lambda f=flag: ChannelConfig(wavelength_nm=f),  # type: ignore[arg-type]
                lambda f=flag: ChannelConfig(auto_range=False, power_range_w=f),  # type: ignore[arg-type]
                lambda f=flag: ChannelConfig(frequency_mode=f),  # type: ignore[arg-type]
                lambda f=flag: BurstAcquisitionConfig(channels=(f,)),  # type: ignore[arg-type]
                lambda f=flag: BurstAcquisitionConfig(trigger_source=f),  # type: ignore[arg-type]
                lambda f=flag: BurstAcquisitionConfig(initial_delay_counts=f),  # type: ignore[arg-type]
                lambda f=flag: BurstAcquisitionConfig(samples_per_trigger=f),  # type: ignore[arg-type]
                lambda f=flag: BurstAcquisitionConfig(averaging_count=f),  # type: ignore[arg-type]
                lambda f=flag: BurstAcquisitionConfig(max_samples=f),  # type: ignore[arg-type]
                lambda f=flag: BurstAcquisitionConfig(chunk_size=f),  # type: ignore[arg-type]
                lambda f=flag: coerce_power_channel(f),
                lambda f=flag: PowerReading(f, 1e-3, now),  # type: ignore[arg-type]
                lambda f=flag: PowerReading(PowerChannel.CH1, f, now),  # type: ignore[arg-type]
                lambda f=flag: PowerReading.now(PowerChannel.CH1, f),  # type: ignore[arg-type]
                lambda f=flag: PowerReading.now(f, 1e-3),  # type: ignore[arg-type]
                lambda f=flag: BurstPowerData((f,), (1e-3,), (1e-6,)),  # type: ignore[arg-type]
                lambda f=flag: BurstPowerData((10,), (f,), (1e-6,)),  # type: ignore[arg-type]
                lambda f=flag: BurstPowerData((10,), (1e-3,), (f,)),  # type: ignore[arg-type]
                lambda f=flag: phys_meter.read_power(f),  # type: ignore[arg-type]
                lambda f=flag: phys_meter.configure_channel(f, ChannelConfig()),  # type: ignore[arg-type]
                lambda f=flag: DummyPM5020(power_levels_w={f: 0.01}),  # type: ignore[dict-item]
                lambda f=flag: DummyPM5020(available_channels={f}),  # type: ignore[arg-type]
                lambda f=flag: sim_meter.read_power(f),  # type: ignore[arg-type]
                lambda f=flag: sim_meter.configure_channel(f, ChannelConfig()),  # type: ignore[arg-type]
                lambda f=flag: sim_meter.set_power_level(f, 0.02),  # type: ignore[arg-type]
            ):
                with pytest.raises(TypeError):
                    call()

        assert len(fake.calls) == calls_before and phys_meter.state is PM5020State.IDLE

        for invalid_ch in ("NOT_A_VALID_CHANNEL", 1.0, None, 3):
            for call in (
                lambda c=invalid_ch: sim_meter.read_power(c),  # type: ignore[arg-type]
                lambda c=invalid_ch: sim_meter.configure_channel(c, ChannelConfig()),  # type: ignore[arg-type]
                lambda c=invalid_ch: sim_meter.set_power_level(c, 0.02),  # type: ignore[arg-type]
            ):
                with pytest.raises(ValueError):
                    call()

        sim_meter.set_power_level(np.int64(1), 0.025)  # type: ignore[arg-type]
        reading = sim_meter.read_power(np.int64(1))  # type: ignore[arg-type]
        assert reading.channel is PowerChannel.CH1 and reading.power_w == pytest.approx(0.025)
    finally:
        phys_meter.close()
        sim_meter.close()


def test_perf_a3_pm5020_trace_buffer_250k_capacity_memory_and_export_parity() -> None:
    """PERF-A3 Part 1 (D1): 8h @ 8Hz zero drops, <= 6.5 MiB RAM, FIFO wrap > 250k, column vs tuple export parity."""
    import io
    from datetime import timedelta

    import numpy as np

    from logic.export_file_io import write_csv_chunks
    from logic.io.atomic_io import StreamingSha256Writer
    from logic.pm5020_trace_buffer import MAX_PM5020_TRACE_SAMPLES, PM5020TraceSampleBuffer
    from logic.pm5020_trace_export import (
        PM5020TraceRecording,
        build_pm5020_trace_export_from_columns,
        build_pm5020_trace_export_v1,
    )

    assert MAX_PM5020_TRACE_SAMPLES == 250_000
    buf = PM5020TraceSampleBuffer()
    assert buf.maxlen == 250_000 and buf.capacity == 0 and buf.nbytes == 0

    t0 = datetime(2026, 12, 1, 8, 0, 0, tzinfo=UTC)
    r_ch1 = PowerReading(PowerChannel.CH1, 1.25e-3, t0)
    r_ch2 = PowerReading(PowerChannel.CH2, 3.5e-7, t0 + timedelta(milliseconds=62))
    eight_hours_samples = 230_400
    for idx in range(eight_hours_samples):
        buf.append((r_ch1 if (idx & 1) == 0 else r_ch2, idx * 0.125))

    max_budget_bytes = int(6.5 * 1024 * 1024)
    assert len(buf) == eight_hours_samples
    assert buf.dropped_count == 0
    assert buf.capacity <= MAX_PM5020_TRACE_SAMPLES
    assert buf.nbytes <= max_budget_bytes

    snap = buf.snapshot_columns()
    assert len(snap) == eight_hours_samples and snap.dropped_count == 0
    assert snap.nbytes <= max_budget_bytes
    assert all(not arr.flags.writeable for arr in (snap.elapsed_s, snap.acquired_at_us, snap.power_w, snap.channel_ids))

    # Overflow above 250,000 samples wraps FIFO while keeping memory strictly bounded.
    extra = 20_005
    for idx in range(eight_hours_samples, eight_hours_samples + extra):
        evicted = buf.append((r_ch1 if (idx & 1) == 0 else r_ch2, idx * 0.125))
        assert evicted == (idx >= MAX_PM5020_TRACE_SAMPLES)
    total_pushed = eight_hours_samples + extra
    expected_dropped = total_pushed - MAX_PM5020_TRACE_SAMPLES
    assert len(buf) == MAX_PM5020_TRACE_SAMPLES
    assert buf.dropped_count == expected_dropped
    assert buf.nbytes <= max_budget_bytes
    wrapped = buf.snapshot_columns()
    assert float(wrapped.elapsed_s[0]) == pytest.approx(expected_dropped * 0.125)
    assert float(wrapped.elapsed_s[-1]) == pytest.approx((total_pushed - 1) * 0.125)

    # Byte-exact CSV export parity between column buffer path and compatibility tuple recording path.
    configs = (
        (PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0, input_filter_enabled=True)),
        (PowerChannel.CH2, ChannelConfig(wavelength_nm=775.0)),
    )
    small_buf = PM5020TraceSampleBuffer(maxlen=32)
    samples = tuple(
        (
            PowerReading(
                PowerChannel.CH1 if i % 2 == 0 else PowerChannel.CH2,
                (i + 1) * 1e-4,
                t0 + timedelta(milliseconds=125 * i),
            ),
            i * 0.125,
        )
        for i in range(12)
    )
    for item in samples:
        small_buf.append(item)

    rec = PM5020TraceRecording(
        samples=samples,
        channel_configs=configs,
        started_at_utc=t0,
        completed_at_utc=t0 + timedelta(seconds=2),
        backend="simulation",
        initial_poll_interval_ms=125,
        final_poll_interval_ms=125,
    )
    p_tuple = build_pm5020_trace_export_v1(rec, comment="parity-a3")
    p_cols = build_pm5020_trace_export_from_columns(
        small_buf.snapshot_columns(),
        channel_configs=configs,
        started_at_utc=t0,
        completed_at_utc=t0 + timedelta(seconds=2),
        backend="simulation",
        initial_poll_interval_ms=125,
        final_poll_interval_ms=125,
        comment="parity-a3",
    )
    buf_tuple, buf_cols = io.BytesIO(), io.BytesIO()
    write_csv_chunks(StreamingSha256Writer(buf_tuple), p_tuple.csv_data, header=p_tuple.csv_header)
    write_csv_chunks(StreamingSha256Writer(buf_cols), p_cols.csv_data, header=p_cols.csv_header)
    assert buf_cols.getvalue() == buf_tuple.getvalue()
    np.testing.assert_array_equal(p_cols.mat_data["sample_channel_id"], p_tuple.mat_data["sample_channel_id"])

    # Invalid append inputs must fail before mutating ring invariants on both non-full and full buffers.
    with pytest.raises(ValueError):
        small_buf.append((r_ch1, "not-a-float"))  # type: ignore[arg-type]
    assert len(small_buf) == 12 and small_buf.dropped_count == 0

    full_buf = PM5020TraceSampleBuffer(maxlen=2)
    full_buf.append((r_ch1, 0.0))
    full_buf.append((r_ch2, 0.25))
    with pytest.raises(ValueError):
        full_buf.append((r_ch1, "bad-elapsed"))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        full_buf.append((r_ch1, None))  # type: ignore[arg-type]
    assert len(full_buf) == 2 and full_buf.dropped_count == 0
    full_snap = full_buf.snapshot_columns()
    assert full_snap.elapsed_s.tolist() == [0.0, 0.25]


def test_perf_a3_part2_pm5020_units_masked_dbm_subnormal_overflow_and_250k_parity() -> None:
    """PERF-A3 Part 2 / S-MAJOR-1: masked NaN-preserving vectorized dBm & exact scalar<->array parity."""
    import math
    import time
    import warnings

    import numpy as np

    from logic.pm5020_units import (
        DISPLAY_UNITS,
        MIN_NORMAL_WATTS,
        ConfigurationRequest,
        convert_power,
        convert_power_array,
        format_power,
    )

    assert DISPLAY_UNITS == ("W", "mW", "µW", "nW", "dBm")
    assert MIN_NORMAL_WATTS == float(np.finfo(np.float64).tiny)
    req = ConfigurationRequest(1, 2, 3, ((PowerChannel.CH1, ChannelConfig()),))
    assert req.generation == 1 and req.request_id == 2 and req.settings_revision == 3

    edge_values = [
        -1.0,
        -0.0,
        0.0,
        5e-324,  # IEEE-754 positive subnormal: MUST mask to None/NaN in dBm (never -3203.06 dBm!).
        MIN_NORMAL_WATTS * 0.5,  # Largest subnormal below tiny.
        MIN_NORMAL_WATTS,  # Smallest normal float64: valid finite dBm.
        1e-12,
        1e-9,
        1e-6,
        1e-3,
        1.0,
        1e3,
        1e305,  # Overflows in nW (1e305 * 1e9 = inf) -> must mask to None/NaN.
        math.nan,
        math.inf,
        -math.inf,
    ]
    raw = np.array(edge_values, dtype=np.float64)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for unit in (*DISPLAY_UNITS, "invalid_unit"):
            vec = convert_power_array(raw, unit)
            assert vec.dtype == np.float64 and vec.shape == raw.shape
            for idx, val in enumerate(edge_values):
                scalar = convert_power(val, unit)
                elem = float(vec[idx])
                if scalar is None:
                    assert math.isnan(elem), (unit, val, scalar, elem)
                else:
                    assert elem == pytest.approx(scalar, rel=1e-12, abs=0.0), (unit, val, scalar, elem)
    assert not caught, f"Unexpected warnings during vectorized unit conversion: {[str(w.message) for w in caught]}"

    # Explicit edge assertions for subnormal dBm, linear nW overflow, bool/string scalar rejection, and formatting.
    assert convert_power(5e-324, "dBm") is None
    assert convert_power(-0.0, "dBm") is None
    assert convert_power(0.0, "dBm") is None
    assert convert_power(MIN_NORMAL_WATTS, "dBm") == pytest.approx(10.0 * math.log10(MIN_NORMAL_WATTS) + 30.0)
    assert convert_power(1e305, "nW") is None
    assert convert_power(1e305, "W") == 1e305
    assert convert_power(True, "mW") is None  # type: ignore[arg-type]
    assert convert_power("not-a-number", "mW") is None  # type: ignore[arg-type]
    assert format_power(1e-3, "dBm") == "0.000 dBm"
    assert format_power(5e-324, "dBm") == "—"
    assert format_power(1e305, "nW") == "—"
    assert format_power(1.25e-3, "mW") == "1.25 mW"

    # 250k vectorized throughput check (zero warnings, bounded wall time, exact NaN preservation).
    bulk = np.linspace(-1e-6, 1e-2, 250_000, dtype=np.float64)
    bulk[0] = 5e-324
    bulk[1] = np.nan
    bulk[2] = np.inf
    t0 = time.perf_counter()
    dbm_bulk = convert_power_array(bulk, "dBm")
    elapsed_s = time.perf_counter() - t0
    assert dbm_bulk.shape == (250_000,) and elapsed_s < 2.0
    assert np.isnan(dbm_bulk[0]) and np.isnan(dbm_bulk[1]) and np.isnan(dbm_bulk[2])
    assert float(dbm_bulk[-1]) == pytest.approx(10.0)


def test_convert_power_formatting_and_invalid_units() -> None:
    from logic.pm5020_units import convert_power, format_power

    for power_w, unit, expected in (
        (1.0, "W", 1.0),
        (1e-3, "mW", 1.0),
        (1e-6, "µW", 1.0),
        (1e-9, "nW", 1.0),
        (1e-3, "dBm", 0.0),
        (1e-6, "dBm", -30.0),
        (1e-15, "nW", 1e-6),
        (1e100, "mW", 1e103),
    ):
        assert convert_power(power_w, unit) == pytest.approx(expected)
    for bad in (0.0, -1.0, float("nan"), float("inf"), "invalid"):
        assert convert_power(bad, "dBm") is None and format_power(bad, "dBm") == "—"  # type: ignore[arg-type]
    assert convert_power(1.0, "mW-ish") is None

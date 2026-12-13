"""Zero-Qt PM5020 TLPMX driver, verified-DLL SHA-256 gate, burst protocol, and DummyPM5020 tests."""

from __future__ import annotations

import sys
from ctypes import c_bool, c_double, c_uint16
from pathlib import Path
from threading import Event, Thread

import pytest

from hardware import pm5020
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020 import (
    TLPMXPM5020,
    PM5020AcquisitionError,
    PM5020Cancelled,
    PM5020CommunicationError,
    PM5020DependencyError,
    PM5020Error,
    PM5020StateError,
    _load_thorlabs_factory,
)
from hardware.pm5020_types import BurstAcquisitionConfig, BurstPowerData, ChannelConfig, PM5020State, PowerChannel


class FakeTLPMX:
    def __init__(self, *, sample_count: int = 205, fail_open: bool = False):
        self.sample_count = sample_count
        self.fail_open = fail_open
        self.calls: list[tuple] = []
        self.close_calls = 0
        self.fail_operation: str | None = None

    def _record(self, name: str, *args):
        self.calls.append((name, *args))
        if self.fail_operation == name:
            raise RuntimeError(f"{name} failed")

    def open(self, resource, query, reset):
        self._record("open", resource, query, reset)
        if self.fail_open:
            raise RuntimeError("device unavailable")

    def close(self):
        self.close_calls += 1
        self._record("close")

    _PASSTHROUGH = frozenset(
        (
            "setFreqMode",
            "setPowerAutoRange",
            "setPowerRange",
            "setWavelength",
            "setInputFilterState",
            "confBurstArrayMeasPowerChannel",
            "confBurstArrayMeasTrigger",
            "startBurstArrayMeasurement",
        )
    )

    def __getattr__(self, name: str):
        if name in self._PASSTHROUGH:
            return lambda *args: self._record(name, *args)
        raise AttributeError(name)

    def measPower(self, output, channel):
        self._record("measPower", channel)
        output._obj.value = 0.02 if channel.value == 1 else 8e-7

    def getBurstArraySamplesCount(self, output):
        self._record("getBurstArraySamplesCount")
        output._obj.value = self.sample_count

    def getBurstArraySamples(self, start, count, timestamps, ch1, ch2):
        self._record("getBurstArraySamples", start.value, count.value, len(timestamps))
        for i in range(count.value):
            index = start.value + i
            timestamps[i] = 1000 + index
            ch1[i] = index / 1000
            ch2[i] = index / 1_000_000


class BlockingFakeTLPMX(FakeTLPMX):
    def __init__(self):
        super().__init__(sample_count=3)
        self.retrieval_entered = Event()
        self.release_retrieval = Event()

    def getBurstArraySamples(self, start, count, timestamps, ch1, ch2):
        self.retrieval_entered.set()
        assert self.release_retrieval.wait(timeout=3)
        super().getBurstArraySamples(start, count, timestamps, ch1, ch2)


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


# =============================================================================
# 1. SDK Loader, Verified DLL SHA-256 Gate & Handle Lifetime
# =============================================================================


def test_backend_import_is_vendor_driver_free_and_missing_sdk_is_reported(monkeypatch):
    monkeypatch.setattr(pm5020.importlib, "import_module", lambda _n: pytest.fail("Implicit imports are not allowed"))
    with pytest.raises(PM5020DependencyError, match="explicitly configured"):
        pm5020._load_thorlabs_factory(None, None)
    monkeypatch.setattr(
        pm5020, "_load_thorlabs_factory", lambda *_args: pytest.fail("Missing verified DLL must not load the SDK")
    )
    meter = TLPMXPM5020()
    assert not meter.is_connected()
    with pytest.raises(PM5020DependencyError, match="explicitly configured"):
        meter.connect("USB0::0x1313::0x80BB::SERIAL::INSTR")
    assert not meter.is_connected()


@pytest.mark.parametrize("missing_path", ["wrapper", "dll"])
def test_partial_sdk_paths_are_rejected_without_import(missing_path, monkeypatch):
    monkeypatch.setattr(
        pm5020.importlib,
        "import_module",
        lambda _name: pytest.fail("Partially configured SDK must not fall back to global import"),
    )
    meter = TLPMXPM5020(**({"dll_path": "vendor.dll"} if missing_path == "wrapper" else {"wrapper_path": "vendor.py"}))
    with pytest.raises(PM5020DependencyError, match="explicitly configured"):
        meter.connect("USB0::TEST::INSTR")


def _patch_sdk_loader(monkeypatch, loader, sha256: str = pm5020._VERIFIED_PM5020_DLL_X64_SHA256) -> None:
    monkeypatch.setattr(pm5020, "_load_thorlabs_factory", loader)
    monkeypatch.setattr(pm5020, "_file_sha256", lambda _path: sha256)


def test_dll_search_handles_release_order_and_failed_native_cleanup(monkeypatch):
    events = []
    fake = FakeTLPMX()
    actual_close = fake.close
    fake.close = lambda: (events.append("driver.close"), actual_close())

    class Handle:
        def __init__(self, name):
            self.name = name

        def close(self):
            events.append(self.name)

    _patch_sdk_loader(monkeypatch, lambda _w, _d: (lambda: fake, (Handle("stage"), Handle("vendor"))))
    meter = TLPMXPM5020(wrapper_path="vendor.py", dll_path="native.dll")
    meter.connect("USB0::TEST::INSTR")
    assert events == []
    meter.close()
    meter.close()
    assert events == ["driver.close", "vendor", "stage"]


@pytest.mark.parametrize("fail_during", ["open", "close"])
def test_dll_search_handles_release_after_failed_native_cleanup(monkeypatch, fail_during):
    events = []
    fake = FakeTLPMX(fail_open=fail_during == "open")
    actual_close = fake.close

    def driver_close():
        events.append("driver.close")
        actual_close()
        if fail_during == "close":
            raise RuntimeError("native close failed")

    fake.close = driver_close
    _patch_sdk_loader(
        monkeypatch,
        lambda _w, _d: (lambda: fake, (type("H", (), {"close": lambda _s: events.append("handle.close")})(),)),
    )
    meter = TLPMXPM5020(wrapper_path="vendor.py", dll_path="native.dll")
    if fail_during == "open":
        with pytest.raises(PM5020CommunicationError, match="Could not open"):
            meter.connect("USB0::TEST::INSTR")
    else:
        meter.connect("USB0::TEST::INSTR")
        with pytest.raises(PM5020CommunicationError, match="Failed to close"):
            meter.close()
    assert events == ["driver.close", "handle.close"] and not meter.is_connected()


def test_configured_sdk_files_are_staged_together_and_cache_invalidates(tmp_path, monkeypatch):
    wrapper, dll = tmp_path / "vendor" / "TLPMX.py", tmp_path / "bin" / "TLPMX_64.dll"
    wrapper.parent.mkdir()
    dll.parent.mkdir()
    wrapper.write_text("class TLPMX:\n    pass\n", encoding="utf-8")
    dll.write_bytes(b"native-sdk-v1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))

    factory, _ = _load_thorlabs_factory(wrapper, dll)
    module = sys.modules[factory.__module__]
    staged_dir = Path(module.__file__).parent
    assert (staged_dir / "TLPMX.py").read_bytes() == wrapper.read_bytes()
    assert (staged_dir / "TLPMX_64.dll").read_bytes() == dll.read_bytes()

    dll.write_bytes(b"native-sdk-v2")
    replacement_factory, _ = _load_thorlabs_factory(wrapper, dll)
    replacement_module = sys.modules[replacement_factory.__module__]
    assert replacement_module.__file__ != module.__file__
    assert (Path(replacement_module.__file__).parent / "TLPMX_64.dll").read_bytes() == dll.read_bytes()


@pytest.mark.parametrize("missing", ["wrapper", "dll"])
def test_configured_sdk_loader_reports_missing_source_file(tmp_path, missing):
    wrapper, dll = tmp_path / "TLPMX.py", tmp_path / "TLPMX_64.dll"
    wrapper.write_text("class TLPMX:\n    pass\n", encoding="utf-8")
    dll.write_bytes(b"test")
    (wrapper if missing == "wrapper" else dll).unlink()
    with pytest.raises(PM5020DependencyError, match="was not found"):
        _load_thorlabs_factory(wrapper, dll)


@pytest.mark.parametrize("dll_version", ["verified", "known-broken", "unverified"])
def test_physical_pm5020_requires_verified_dll_before_any_native_connection(monkeypatch, dll_version):
    fake, load_calls = FakeTLPMX(sample_count=205), []
    hashes = {
        "verified": pm5020._VERIFIED_PM5020_DLL_X64_SHA256,
        "known-broken": pm5020._KNOWN_BROKEN_PM5020_DLL_X64_SHA256,
        "unverified": "0" * 64,
    }
    _patch_sdk_loader(monkeypatch, lambda _w, _d: load_calls.append(True) or (lambda: fake, None), hashes[dll_version])
    meter = TLPMXPM5020(wrapper_path="vendor-wrapper.py", dll_path="vendor-native.dll")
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


# =============================================================================
# 2. Physical TLPMX Connection, Channel Configuration & Burst Retrieval
# =============================================================================


@pytest.mark.parametrize("resource", [None, "", "   ", "USB\0INSTR", "USB::µ"])
def test_physical_backend_rejects_invalid_resource_names_before_driver_creation(resource):
    created = []
    meter = TLPMXPM5020(driver_factory=lambda: created.append(True))
    with pytest.raises(ValueError):
        meter.connect(resource)
    assert created == []


def test_physical_connection_failure_closes_partial_session_and_can_reconnect():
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


def test_native_driver_load_failure_has_sdk_and_bitness_guidance():
    meter = TLPMXPM5020(driver_factory=lambda: (_ for _ in ()).throw(OSError("TLPMX_64.dll not found")))
    with pytest.raises(PM5020DependencyError, match="matching 32-bit or 64-bit architecture"):
        meter.connect("USB0::TEST::INSTR")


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
    assert fake.calls[1][1] == 0 and isinstance(fake.calls[1][2], c_uint16) and fake.calls[1][2].value == 2
    assert isinstance(fake.calls[2][1], c_bool) and fake.calls[2][1].value is False and fake.calls[2][2].value == 2
    assert isinstance(fake.calls[3][1], c_double) and fake.calls[3][1].value == pytest.approx(800e-9)
    assert fake.calls[3][2].value == 2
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


def test_physical_burst_uses_one_native_call_and_includes_both_channels():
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


def test_physical_burst_single_call_handles_full_15000_sample_capacity():
    meter, fake = driver_for(FakeTLPMX(sample_count=15_000))
    meter.connect("USB0::TEST::INSTR")
    meter.configure_burst(BurstAcquisitionConfig(max_samples=15_000))
    meter.start_burst()
    result = meter.retrieve_burst()
    assert result.sample_count == 15_000
    assert result.timestamps_ticks[-1] == 15_999
    assert [call[1:3] for call in fake.calls if call[0] == "getBurstArraySamples"] == [(0, 15_000)]
    meter.close()


def test_physical_burst_rejects_old_100_sample_truncation_and_requires_close():
    class TruncatedVendorBurst(FakeTLPMX):
        def getBurstArraySamples(self, start, count, timestamps, ch1, ch2):
            super().getBurstArraySamples(start, count, timestamps, ch1, ch2)
            for i in range(100, count.value):
                timestamps[i] = 0
                ch1[i] = 0.0
                ch2[i] = 0.0

    meter, fake = driver_for(TruncatedVendorBurst(sample_count=330))
    meter.connect("USB0::TEST::INSTR")
    meter.configure_burst(BurstAcquisitionConfig())
    meter.start_burst()
    with pytest.raises(PM5020AcquisitionError, match="timestamps are repeated or non-increasing"):
        meter.retrieve_burst()
    assert [call[1:3] for call in fake.calls if call[0] == "getBurstArraySamples"] == [(0, 330)]
    assert meter.state is PM5020State.ERROR
    with pytest.raises(PM5020StateError):
        meter.read_power(PowerChannel.CH1)
    meter.close()
    assert meter.state is PM5020State.DISCONNECTED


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
    for _prep, action, exc_cls, match in (
        *(((), lambda: meter.retrieve_burst(cancel_event=cancel), PM5020Cancelled, None),),
        *(
            (
                (
                    "getBurstArraySamples",
                    lambda: meter.retrieve_burst(),
                    PM5020CommunicationError,
                    "getBurstArraySamples failed",
                ),
            )
            if fake is not None
            else ()
        ),
    ):
        meter.configure_burst(BurstAcquisitionConfig())
        meter.start_burst()
        if fake is not None and isinstance(_prep, str):
            fake.fail_operation = _prep
        with pytest.raises(exc_cls, match=match):
            action()
        assert meter.state is PM5020State.ERROR
        meter.close()
        if fake is not None:
            fake.fail_operation = None
        meter.connect(*connect_args)

    assert meter.is_connected()
    meter.close()


# =============================================================================
# 4. Simulator-Specific Configuration & Data Models
# =============================================================================


def test_simulator_connect_read_disconnect_and_repeat_close():
    data = BurstPowerData((0,), (1e-3,), (2e-9,))
    assert data.power_ch1_w == (1e-3,) and data.power_ch2_w == (2e-9,)
    meter = DummyPM5020()
    assert not meter.is_connected() and meter.state is PM5020State.DISCONNECTED
    meter.connect()
    assert meter.is_connected() and meter.state is PM5020State.IDLE
    ch1, ch2 = meter.read_power(PowerChannel.CH1), meter.read_power(PowerChannel.CH2)
    assert ch1.power_w == pytest.approx(0.01) and ch2.power_w == pytest.approx(8e-7)
    assert ch1.acquired_at_utc.tzinfo is not None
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


def test_simulator_burst_is_repeatable_and_includes_partial_final_chunk():
    meter = DummyPM5020(burst_sample_count=205)
    meter.connect()
    meter.configure_burst(BurstAcquisitionConfig(chunk_size=100))
    meter.start_burst()
    first = meter.retrieve_burst()
    meter.configure_burst(BurstAcquisitionConfig(chunk_size=100))
    meter.start_burst()
    second = meter.retrieve_burst()
    assert first == second and first.sample_count == 205
    assert first.timestamps_ticks == tuple(i * 1000 for i in range(205))
    assert first.power_ch1_w[0] == pytest.approx(0.01) and first.power_ch2_w[0] == pytest.approx(8e-7)
    assert first.power_ch1_w[-1] != first.power_ch1_w[0]


def test_monitoring_and_burst_acquisition_cannot_use_the_same_device_concurrently():
    meter = DummyPM5020()
    meter.connect()
    meter.configure_burst(BurstAcquisitionConfig())
    meter.start_burst()
    with pytest.raises(PM5020StateError, match="busy"):
        meter.read_power(PowerChannel.CH1)
    burst = meter.retrieve_burst()
    assert burst.sample_count == 257
    assert meter.read_power(PowerChannel.CH1).power_w == pytest.approx(0.01)

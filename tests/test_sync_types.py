"""Zero-Qt, zero-private-poke tests for logic.sync_types and unified S-MAJOR-3 scan invariants."""

from __future__ import annotations

import threading
from datetime import UTC, datetime

import numpy as np
import pytest

from hardware.ct400 import CT400
from hardware.ct400_types import (
    CT400ScanResultKind,
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    PowerData,
    ScanWaitResult,
)
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.interfaces import AbstractCT400
from hardware.pm5020 import TLPMXPM5020
from hardware.pm5020_types import BurstPowerData, PM5020State
from logic.simulated_synchronized_acquisition import (
    SimulatedSynchronizedCoordinator,
    configure_ct400_for_synchronized_scan,
    disable_ct400_laser_safe_state,
    execute_ct400_synchronized_scan,
)
from logic.sync_types import (
    CT400ScanPhaseHooks,
    CT400SynchronizedPhaseResult,
    OneShotScanStopGuard,
    SimulatedSynchronizedCapture,
    SimulatedSyncSettings,
    SynchronizedAcquisitionCancelled,
    SynchronizedAcquisitionError,
    synthetic_ct400_sync_text,
)
from logic.trigger_sync_alignment import align_ct400_burst, parse_ct400_sync_text


class _PublicFakeCT400(AbstractCT400):
    """Minimal public-only AbstractCT400 double for S-MAJOR-3 matrix tests."""

    def __init__(
        self,
        *,
        fail_on: dict[str, BaseException] | None = None,
        scan_result: ScanWaitResult | None = None,
        fail_second_disable: bool = False,
    ) -> None:
        self.events: list[str] = []
        self.fail_on: dict[str, BaseException] = dict(fail_on or {})
        self.scan_result = scan_result or ScanWaitResult(0, "")
        self.fail_second_disable = fail_second_disable
        self.disable_count = 0
        self.stop_calls = 0
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    def set_laser(self, laser_input, enable, gpib_address, laser_type, min_wavelength, max_wavelength, speed) -> None:
        self.events.append("set_laser")

    def cmd_laser(self, laser_input, enable, wavelength, power) -> None:
        self.events.append(f"cmd_laser({enable.name})")
        if enable is Enable.DISABLE:
            self.disable_count += 1
            if self.fail_second_disable and self.disable_count >= 2:
                raise RuntimeError("final disable comms lost")

    def set_sampling_res(self, resolution_pm: int) -> None:
        self.events.append("set_sampling_res")

    def set_detector_array(self, det2, det3, det4, ext) -> None:
        self.events.append("set_detector_array")

    def set_external_synchronization(self, enable: Enable) -> None:
        key = f"ext_sync({enable.name})"
        self.events.append(key)
        if key in self.fail_on:
            raise self.fail_on[key]

    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        self.events.append("set_scan")

    def start_scan(self) -> None:
        self.events.append("start_scan")
        if "start_scan" in self.fail_on:
            raise self.fail_on["start_scan"]

    def stop_scan(self) -> None:
        self.stop_calls += 1
        self.events.append("stop_scan")
        if "stop_scan" in self.fail_on:
            raise self.fail_on["stop_scan"]

    def scan_wait_end(self) -> ScanWaitResult:
        self.events.append("scan_wait_end")
        if "scan_wait_end" in self.fail_on:
            raise self.fail_on.pop("scan_wait_end")
        return self.scan_result

    def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]:
        self.events.append("get_data_points")
        wl = np.linspace(1545.0, 1555.0, 5, dtype=np.float64)
        return wl, np.full((len(dets_used), 5), -25.0, dtype=np.float64)

    def get_all_powers(self) -> PowerData:
        return PowerData(pout=-20.0, detectors={Detector.DE_1: -25.0})

    def close(self) -> None:
        self.connected = False


def test_simulated_sync_settings_validation_and_effective_defaults() -> None:
    defaults = SimulatedSyncSettings()
    assert defaults.effective_laser_min_wavelength_nm == 1545.0
    assert defaults.effective_laser_max_wavelength_nm == 1555.0
    assert defaults.effective_disable_wavelength_nm == 1545.0
    assert defaults.effective_disable_power_mw == 1.0
    assert defaults.detector_array_enables() == (Enable.DISABLE, Enable.DISABLE, Enable.DISABLE, Enable.DISABLE)

    custom = SimulatedSyncSettings(
        start_nm=1546.0,
        stop_nm=1554.0,
        detectors=(Detector.DE_1, Detector.DE_2, Detector.DE_4),
        laser_min_wavelength_nm=1540.0,
        laser_max_wavelength_nm=1560.0,
        safe_disable_wavelength_nm=1530.0,
        safe_disable_power_mw=2.5,
    )
    assert custom.effective_laser_min_wavelength_nm == 1540.0
    assert custom.effective_laser_max_wavelength_nm == 1560.0
    assert custom.effective_disable_wavelength_nm == 1530.0
    assert custom.effective_disable_power_mw == 2.5
    assert custom.detector_array_enables() == (Enable.ENABLE, Enable.DISABLE, Enable.ENABLE, Enable.DISABLE)

    # All 7 float fields reject bool with TypeError.
    for field_name in (
        "start_nm",
        "stop_nm",
        "laser_power_mw",
        "laser_min_wavelength_nm",
        "laser_max_wavelength_nm",
        "safe_disable_wavelength_nm",
        "safe_disable_power_mw",
    ):
        for flag in (True, False):
            with pytest.raises(TypeError, match="not bool"):
                SimulatedSyncSettings(**{field_name: flag})  # type: ignore[arg-type]

    # Int fields reject bool, float, and out-of-range values with ValueError.
    for kwargs in (
        {"speed_nm_s": 9},
        {"speed_nm_s": 101},
        {"speed_nm_s": True},
        {"speed_nm_s": 20.0},
        {"resolution_pm": 0},
        {"resolution_pm": 251},
        {"resolution_pm": False},
        {"gpib_address": -1},
        {"gpib_address": 31},
        {"gpib_address": True},
        {"start_nm": 0.0, "stop_nm": 1550.0},
        {"start_nm": 1555.0, "stop_nm": 1545.0},
        {"start_nm": float("nan")},
        {"stop_nm": float("inf")},
        {"laser_power_mw": 0.5},
        {"laser_power_mw": 10.5},
        {"laser_power_mw": float("nan")},
        {"detectors": ()},
        {"detectors": (Detector.DE_1, Detector.DE_1)},
        {"detectors": (Detector.DE_5,)},
        {"detectors": (Detector.POUT,)},
        {"detectors": (1,)},
        {"laser_min_wavelength_nm": 0.0},
        {"laser_min_wavelength_nm": float("nan")},
        {"laser_max_wavelength_nm": -1.0},
        {"laser_max_wavelength_nm": float("inf")},
        {"laser_min_wavelength_nm": 1546.0},
        {"laser_max_wavelength_nm": 1554.0},
        {"safe_disable_wavelength_nm": 0.0},
        {"safe_disable_wavelength_nm": float("nan")},
        {"safe_disable_power_mw": 0.5},
        {"safe_disable_power_mw": 11.0},
        {"safe_disable_power_mw": float("inf")},
    ):
        with pytest.raises(ValueError):
            SimulatedSyncSettings(**kwargs)  # type: ignore[arg-type]

    # Enum fields reject wrong types with TypeError.
    with pytest.raises(TypeError, match="LaserInput"):
        SimulatedSyncSettings(laser_input=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="LaserSource"):
        SimulatedSyncSettings(laser_type=0)  # type: ignore[arg-type]


def test_simulated_synchronized_capture_copy_isolation_ndim_and_timing_flag() -> None:
    pulses = parse_ct400_sync_text("0 1545.0\n1 1550.0\n2 1555.0\n")
    burst = BurstPowerData((1000, 2000, 3000), (1e-3, 2e-3, 3e-3), (1e-6, 2e-6, 3e-6))
    aligned = align_ct400_burst(pulses, burst, index_base=0)

    wl_backing = np.array([1545.0, 1550.0, 1555.0], dtype=np.float64)
    det_backing = np.asfortranarray(np.array([[-30.0, -29.0, -28.0]], dtype=np.float64))
    wl_ro_view = wl_backing.view()
    wl_ro_view.setflags(write=False)

    cap = SimulatedSynchronizedCapture(
        settings=SimulatedSyncSettings(),
        status=ScanWaitResult(0, ""),
        pm_burst=burst,
        sync_text="0 1545.0\n1 1550.0\n2 1555.0\n",
        pulses=pulses,
        aligned=aligned,
        ct400_wavelengths_nm=wl_ro_view,
        ct400_detector_data=det_backing,
        completed_at_utc=datetime.now(UTC),
    )
    assert cap.timing_qualified is False
    assert cap.ct400_wavelengths_nm.flags.c_contiguous and not cap.ct400_wavelengths_nm.flags.writeable
    assert cap.ct400_detector_data.flags.c_contiguous and not cap.ct400_detector_data.flags.writeable

    wl_backing[0] = -999.0
    det_backing[0, 0] = -888.0
    assert cap.ct400_wavelengths_nm[0] == 1545.0
    assert cap.ct400_detector_data[0, 0] == -30.0

    with pytest.raises(ValueError, match="1D"):
        SimulatedSynchronizedCapture(
            settings=SimulatedSyncSettings(),
            status=ScanWaitResult(0, ""),
            pm_burst=burst,
            sync_text="0 1545.0\n1 1550.0\n",
            pulses=pulses,
            aligned=aligned,
            ct400_wavelengths_nm=np.zeros((2, 2), dtype=np.float64),
            ct400_detector_data=np.zeros((1, 2), dtype=np.float64),
            completed_at_utc=datetime.now(UTC),
        )
    with pytest.raises(ValueError, match="2D"):
        SimulatedSynchronizedCapture(
            settings=SimulatedSyncSettings(),
            status=ScanWaitResult(0, ""),
            pm_burst=burst,
            sync_text="0 1545.0\n1 1550.0\n",
            pulses=pulses,
            aligned=aligned,
            ct400_wavelengths_nm=np.zeros(2, dtype=np.float64),
            ct400_detector_data=np.zeros(2, dtype=np.float64),
            completed_at_utc=datetime.now(UTC),
        )


def test_one_shot_scan_stop_guard_concurrency_errors_and_reset() -> None:
    with pytest.raises(TypeError, match="callable"):
        OneShotScanStopGuard("not-callable")  # type: ignore[arg-type]

    calls = 0
    entered = threading.Event()
    release = threading.Event()
    should_fail = False

    def stop_fn() -> None:
        nonlocal calls
        calls += 1
        entered.set()
        release.wait(timeout=2.0)
        if should_fail:
            raise RuntimeError("stop transport fault")

    guard = OneShotScanStopGuard(stop_fn)

    # Pre-run cancel is a strict no-op.
    guard.cancel()
    assert not guard.is_cancelled and calls == 0

    # Pre-scan cancel sets cancel_event without calling stop_fn.
    guard.begin_run()
    guard.cancel()
    assert guard.is_cancelled and guard.cancel_event.is_set() and calls == 0

    # Concurrent multi-thread cancel invokes stop_fn strictly once and latches error without raising.
    should_fail = True
    guard.begin_run()
    assert not guard.is_cancelled and guard.await_stop_error() == ""
    guard.set_scan_active(True)

    barrier = threading.Barrier(6)
    errors_from_cancel: list[BaseException] = []

    def worker() -> None:
        barrier.wait(timeout=2.0)
        try:
            guard.cancel()
        except BaseException as exc:  # noqa: BLE001
            errors_from_cancel.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    assert entered.wait(timeout=2.0)
    release.set()
    for t in threads:
        t.join(timeout=2.0)
        assert not t.is_alive()

    assert errors_from_cancel == []
    assert calls == 1
    assert guard.is_cancelled
    assert guard.await_stop_error() == "stop transport fault"

    # end_run prevents subsequent cancel calls; begin_run resets cleanly for next run.
    guard.end_run()
    should_fail = False
    guard.begin_run()
    assert not guard.is_cancelled and guard.await_stop_error() == ""
    guard.set_scan_active(True)
    guard.cancel()
    assert calls == 2 and guard.await_stop_error() == ""


def test_unified_ct400_phase_s_major_3_invariants_and_hooks_contract() -> None:
    settings = SimulatedSyncSettings()
    sync_text = synthetic_ct400_sync_text(first_index=0, point_count=5)

    # (a) ENABLE raises -> finally STILL attempts DISABLE and laser DISABLE.
    ct_a = _PublicFakeCT400(fail_on={"ext_sync(ENABLE)": RuntimeError("enable fault")})
    res_a, err_a, clean_fail_a = execute_ct400_synchronized_scan(
        ct_a,
        settings,
        cancel_event=threading.Event(),
        hooks=CT400ScanPhaseHooks(sync_text_source=lambda: sync_text),
    )
    assert res_a is None and "enable fault" in err_a and clean_fail_a is False
    assert "ext_sync(DISABLE)" in ct_a.events and ct_a.events[-1] == "cmd_laser(DISABLE)"

    # (b) BaseException (KeyboardInterrupt) runs full safe-state unwind AND propagates.
    unwind_log: list[str] = []
    ct_b = _PublicFakeCT400(fail_on={"scan_wait_end": KeyboardInterrupt("operator abort")})
    with pytest.raises(KeyboardInterrupt, match="operator abort"):
        execute_ct400_synchronized_scan(
            ct_b,
            settings,
            cancel_event=threading.Event(),
            hooks=CT400ScanPhaseHooks(
                on_unwind=lambda exc, _errs: unwind_log.append(type(exc).__name__ if exc is not None else "None"),
                sync_text_source=lambda: sync_text,
            ),
        )
    assert unwind_log == ["KeyboardInterrupt"]
    assert ct_b.stop_calls == 1
    assert ct_b.events[-2:] == ["ext_sync(DISABLE)", "cmd_laser(DISABLE)"]

    # (c) Exact ordering: before_sync_enable -> ext_sync(ENABLE) -> ... -> after_ct400_data -> on_unwind -> DISABLE -> laser DISABLE.
    ct_c = _PublicFakeCT400()
    seen_phases: list[CT400SynchronizedPhaseResult] = []
    res_c, err_c, clean_fail_c = execute_ct400_synchronized_scan(
        ct_c,
        settings,
        cancel_event=threading.Event(),
        hooks=CT400ScanPhaseHooks(
            before_sync_enable=lambda: ct_c.events.append("hook.before_sync_enable"),
            after_ct400_data=lambda phase: (seen_phases.append(phase), ct_c.events.append("hook.after_ct400_data"))[1],
            on_unwind=lambda _exc, _errs: ct_c.events.append("hook.on_unwind"),
            sync_text_source=lambda: sync_text,
        ),
    )
    assert res_c is not None and err_c == "" and clean_fail_c is False and len(seen_phases) == 1
    assert ct_c.events == [
        "cmd_laser(DISABLE)",
        "set_laser",
        "set_sampling_res",
        "set_detector_array",
        "set_scan",
        "hook.before_sync_enable",
        "ext_sync(ENABLE)",
        "start_scan",
        "scan_wait_end",
        "get_data_points",
        "hook.after_ct400_data",
        "hook.on_unwind",
        "ext_sync(DISABLE)",
        "cmd_laser(DISABLE)",
    ]

    # (d) Enclosing except + final laser-disable failure sets quarantine_required and attaches unique notes.
    class _FailFinalDisableDummyCT(DummyCT400):
        def __init__(self, *, fail_scan: bool = False) -> None:
            super().__init__(
                scan_duration=0, scan_error="DSP fault" if fail_scan else "", scan_result_code=2 if fail_scan else 0
            )
            self.disables = 0

        def cmd_laser(self, laser_input, enable, wavelength, power) -> None:
            super().cmd_laser(laser_input, enable, wavelength, power)
            if enable is Enable.DISABLE:
                self.disables += 1
                if self.disables >= 2:
                    raise RuntimeError("disable comms dropped")

    ct_d1 = _FailFinalDisableDummyCT(fail_scan=False)
    pm_d1 = DummyPM5020(burst_sample_count=257)
    ct_d1.set_laser(LaserInput.LI_1, Enable.DISABLE, 1, LaserSource.LS_TunicsPlus, 1545, 1555, 10)
    pm_d1.connect()
    coord_d1 = SimulatedSynchronizedCoordinator(ct_d1, pm_d1, lambda: synthetic_ct400_sync_text())
    try:
        raise RuntimeError("unrelated outer exception")
    except RuntimeError:
        with pytest.raises(SynchronizedAcquisitionError, match="DISABLE safe state"):
            coord_d1.run()
    assert coord_d1.quarantine_required and "DISABLE safe state" in coord_d1.quarantine_reason

    ct_d2 = _FailFinalDisableDummyCT(fail_scan=True)
    pm_d2 = DummyPM5020(burst_sample_count=257)
    ct_d2.set_laser(LaserInput.LI_1, Enable.DISABLE, 1, LaserSource.LS_TunicsPlus, 1545, 1555, 10)
    pm_d2.connect()
    coord_d2 = SimulatedSynchronizedCoordinator(ct_d2, pm_d2, lambda: synthetic_ct400_sync_text())
    with pytest.raises(SynchronizedAcquisitionError, match="raw code 2") as exc_info:
        coord_d2.run()
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("DISABLE safe state" in note for note in notes)
    assert len(notes) == len(set(notes))
    assert coord_d2.quarantine_required and pm_d2.state is PM5020State.DISCONNECTED

    # (e) Hard physical driver MRO refusal (base classes and subclasses) unconditionally raises TypeError.
    class _SubCT400(CT400):
        pass

    class _SubPM5020(TLPMXPM5020):
        pass

    for phys_ct in (CT400.__new__(CT400), _SubCT400.__new__(_SubCT400)):
        with pytest.raises(TypeError, match="hard-gated off"):
            execute_ct400_synchronized_scan(phys_ct, settings, cancel_event=threading.Event())
        with pytest.raises(TypeError, match="hard-gated off"):
            configure_ct400_for_synchronized_scan(phys_ct, settings)
        with pytest.raises(TypeError, match="hard-gated off"):
            disable_ct400_laser_safe_state(phys_ct, settings)
    phys_pm = _SubPM5020.__new__(_SubPM5020)
    with pytest.raises(TypeError, match="physical hardware"):
        SimulatedSynchronizedCoordinator(DummyCT400(), phys_pm)  # type: ignore[arg-type]

    # (f) hooks vs legacy kwargs parity and mutual exclusion / validation TypeErrors.
    active_states_hooks: list[bool] = []
    active_states_legacy: list[bool] = []
    ct_f1, ct_f2 = _PublicFakeCT400(), _PublicFakeCT400()
    r1, e1, cf1 = execute_ct400_synchronized_scan(
        ct_f1,
        settings,
        cancel_event=threading.Event(),
        hooks=CT400ScanPhaseHooks(
            on_scan_active_changed=active_states_hooks.append,
            sync_text_source=lambda: sync_text,
        ),
    )
    r2, e2, cf2 = execute_ct400_synchronized_scan(
        ct_f2,
        settings,
        cancel_event=threading.Event(),
        on_scan_active_changed=active_states_legacy.append,
        sync_text_source=lambda: sync_text,
    )
    assert r1 is not None and r2 is not None and e1 == e2 == "" and cf1 is cf2 is False
    assert active_states_hooks == active_states_legacy == [True, False]
    assert r1.status.kind is r2.status.kind is CT400ScanResultKind.SUCCESS

    with pytest.raises(TypeError, match="not both"):
        execute_ct400_synchronized_scan(
            _PublicFakeCT400(),
            settings,
            cancel_event=threading.Event(),
            hooks=CT400ScanPhaseHooks(),
            sync_text_source=lambda: sync_text,
        )
    with pytest.raises(TypeError, match="Unexpected keyword"):
        execute_ct400_synchronized_scan(
            _PublicFakeCT400(),
            settings,
            cancel_event=threading.Event(),
            unknown_hook=lambda: None,  # type: ignore[call-arg]
        )
    with pytest.raises(TypeError, match="CT400ScanPhaseHooks"):
        execute_ct400_synchronized_scan(
            _PublicFakeCT400(),
            settings,
            cancel_event=threading.Event(),
            hooks="bad",  # type: ignore[arg-type]
        )


def test_cancelled_before_setup_does_not_touch_laser() -> None:
    ct = _PublicFakeCT400()
    ev = threading.Event()
    ev.set()
    res, err, cleanup_failed = execute_ct400_synchronized_scan(ct, SimulatedSyncSettings(), cancel_event=ev)
    assert res is None and "Cancelled" in err and cleanup_failed is False
    assert ct.events == []
    assert issubclass(SynchronizedAcquisitionCancelled, SynchronizedAcquisitionError)


def test_unwind_still_closes_armed_pm5020_when_trigger_listener_detach_raises() -> None:
    """Trigger-listener detach failure must be isolated so self._pm.close() always runs during unwind."""

    class _DetachFailingDummyCT(DummyCT400):
        def __init__(self, *, fail_scan: bool) -> None:
            super().__init__(
                scan_duration=0,
                scan_error="scan abort" if fail_scan else "",
                scan_result_code=2 if fail_scan else 0,
            )

        def set_trigger_listener(self, listener) -> None:
            if listener is None:
                raise RuntimeError("trigger listener detach fault")
            super().set_trigger_listener(listener)

    # Scan fails while PM5020 is still ARMED -> listener detach raises, yet PM5020 MUST still be closed & quarantined.
    ct = _DetachFailingDummyCT(fail_scan=True)
    pm = DummyPM5020(burst_sample_count=257)
    ct.set_laser(LaserInput.LI_1, Enable.DISABLE, 1, LaserSource.LS_TunicsPlus, 1545, 1555, 10)
    pm.connect()
    coord = SimulatedSynchronizedCoordinator(ct, pm)
    with pytest.raises(SynchronizedAcquisitionError, match="raw code 2") as exc_info:
        coord.run()
    assert pm.state is PM5020State.DISCONNECTED
    assert coord.quarantine_required is True
    assert "trigger listener detach fault" in coord.quarantine_reason
    notes = getattr(exc_info.value, "__notes__", ())
    assert any("trigger listener detach fault" in note for note in notes)

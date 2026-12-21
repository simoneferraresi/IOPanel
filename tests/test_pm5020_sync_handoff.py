"""Zero-Qt, zero-private-poke tests for logic.pm5020_sync_handoff."""

from __future__ import annotations

import logging

from hardware.dummy_pm5020 import DummyPM5020
from hardware.interfaces import AbstractPM5020
from hardware.pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020State,
    PowerChannel,
    PowerReading,
)
from logic.device_lease_registry import DeviceLeaseRegistry, DeviceResource, LeaseState
from logic.pm5020_sync_handoff import (
    CLOSE_FOR_DISCONNECT,
    CLOSE_FOR_SHUTDOWN,
    PM5020SyncHandoff,
    SyncArmRequest,
    SyncQuiesceContext,
    activity_for_pm5020_state,
    apply_monitor_channel_configs,
    check_monitor_backend_access,
    close_and_reconcile_monitor_backend,
    execute_operator_recovery,
    poll_monitor_channels,
    validate_monitor_interval_update,
    validate_operator_recovery_request,
    validate_pm5020_connect_request,
)


class _NonDummyBackend(AbstractPM5020):
    """Minimal public AbstractPM5020 double (not DummyPM5020) for refusal/recovery tests."""

    def __init__(self, *, fail_close: bool = False, stay_connected: bool = False, fail_discard: bool = False) -> None:
        self.fail_close = fail_close
        self.stay_connected = stay_connected
        self.fail_discard = fail_discard
        self.connected = True
        self.current_state = PM5020State.IDLE
        self.discard_calls: list[bool] = []

    def is_connected(self) -> bool:
        return self.connected

    @property
    def state(self) -> PM5020State:
        return self.current_state

    def connect(self, resource_name: str | None = None) -> None:
        self.connected = True
        self.current_state = PM5020State.IDLE

    def configure_channel(self, channel: PowerChannel, config: ChannelConfig) -> None:
        pass

    def read_power(self, channel: PowerChannel) -> PowerReading:
        return PowerReading.now(channel, 1e-3)

    def configure_burst(self, config: BurstAcquisitionConfig) -> None:
        pass

    def start_burst(self) -> None:
        self.current_state = PM5020State.ARMED

    def retrieve_burst(self, *, max_samples=None, cancel_event=None) -> BurstPowerData:
        return BurstPowerData((1000,), (1e-3,), (1e-6,))

    def close(self) -> None:
        if self.fail_close:
            self.current_state = PM5020State.ERROR
            raise OSError("close hardware fault")
        if not self.stay_connected:
            self.connected = False
            self.current_state = PM5020State.DISCONNECTED

    def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None:
        self.discard_calls.append(operator_confirmed)
        if self.fail_discard:
            raise RuntimeError("discard fault")
        self.connected = False
        self.current_state = PM5020State.DISCONNECTED


class _StickyDummyPM5020(DummyPM5020):
    """DummyPM5020 subclass whose close() can fail or leave is_connected() True."""

    def __init__(
        self, *, fail_close: bool = False, stay_connected: bool = False, stay_idle_on_arm: bool = False
    ) -> None:
        super().__init__()
        self.fail_close = fail_close
        self.stay_connected = stay_connected
        self.stay_idle_on_arm = stay_idle_on_arm

    def is_connected(self) -> bool:
        if self.stay_connected:
            return True
        return super().is_connected()

    def close(self) -> None:
        if self.fail_close:
            raise OSError("simulated close error")
        if not self.stay_connected:
            super().close()

    def start_burst(self) -> None:
        if self.stay_idle_on_arm:
            return
        super().start_burst()


def _quiesce_ctx(
    *,
    gen: int = 0,
    backend: AbstractPM5020 | None = None,
    poll_busy: bool = False,
    release_fn=None,
    stopped: list[bool] | None = None,
) -> SyncQuiesceContext:
    return SyncQuiesceContext(
        connection_generation=gen,
        backend=backend,
        stop_timer=lambda: stopped.append(True) if stopped is not None else None,
        is_poll_in_progress=lambda: poll_busy,
        release_connection_lease=release_fn or (lambda: None),
    )


def test_quiesce_refusals_failures_and_happy_paths() -> None:
    handoff = PM5020SyncHandoff()

    # 1. Early refusals without quarantine.
    r_disabled = handoff.quiesce(1, 0, _quiesce_ctx())
    assert not r_disabled.ok and r_disabled.quarantine_message == "" and "cannot hand off" in r_disabled.error

    handoff.allow_simulation()
    r_stale = handoff.quiesce(1, 2, _quiesce_ctx(gen=0))
    assert not r_stale.ok and r_stale.quarantine_message == "" and "Stale" in r_stale.error

    # 2. Physical backend / poll-in-progress / close failure / unconfirmed close / lease-release failure quarantine.
    r_phys = handoff.quiesce(1, 0, _quiesce_ctx(backend=_NonDummyBackend()))
    assert not r_phys.ok and "Physical PM5020 handoff is prohibited" in r_phys.error and r_phys.quarantine_message

    r_poll = handoff.quiesce(1, 0, _quiesce_ctx(poll_busy=True))
    assert not r_poll.ok and "poll still in progress" in r_poll.error and r_poll.quarantine_message

    fail_pm = _StickyDummyPM5020(fail_close=True)
    fail_pm.connect()
    r_close = handoff.quiesce(1, 0, _quiesce_ctx(backend=fail_pm))
    assert not r_close.ok and "simulated close error" in r_close.error and r_close.quarantine_message
    assert handoff.token is None

    sticky_pm = _StickyDummyPM5020(stay_connected=True)
    sticky_pm.connect()
    r_sticky = handoff.quiesce(1, 0, _quiesce_ctx(backend=sticky_pm))
    assert not r_sticky.ok and "could not confirm disconnection" in r_sticky.error and r_sticky.quarantine_message
    assert handoff.token is None

    def _fail_release() -> None:
        raise RuntimeError("lease release failed")

    r_rel = handoff.quiesce(1, 0, _quiesce_ctx(release_fn=_fail_release))
    assert not r_rel.ok and "lease release failed" in r_rel.error and r_rel.quarantine_message
    assert handoff.token is None

    # 3. Happy path closes DummyPM5020, releases lease, latches token & generation; duplicate quiesce refused.
    ok_pm = DummyPM5020()
    ok_pm.connect()
    stopped: list[bool] = []
    released: list[bool] = []
    r_ok = handoff.quiesce(
        7,
        3,
        _quiesce_ctx(gen=3, backend=ok_pm, release_fn=lambda: released.append(True), stopped=stopped),
    )
    assert r_ok.ok and r_ok.clear_backend and r_ok.error == "" and r_ok.quarantine_message == ""
    assert not ok_pm.is_connected() and stopped == [True] and released == [True]
    assert handoff.token == 7 and handoff.generation == 3

    r_dup = handoff.quiesce(8, 3, _quiesce_ctx(gen=3))
    assert not r_dup.ok and r_dup.quarantine_message == "" and "cannot hand off" in r_dup.error


def test_arm_validation_lease_gates_channel_sorting_and_failure_retention() -> None:
    registry = DeviceLeaseRegistry()
    lease = registry.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
    cfg = BurstAcquisitionConfig()

    handoff = PM5020SyncHandoff()
    handoff.allow_simulation()
    handoff.token, handoff.generation = 10, 1

    # 1. Stale token/generation rejected without touching lease or factory.
    factory_calls = 0

    def _counting_factory() -> DummyPM5020:
        nonlocal factory_calls
        factory_calls += 1
        return DummyPM5020()

    r_stale = handoff.arm(99, 1, SyncArmRequest(lease, cfg, (), registry, _counting_factory, None))
    assert not r_stale.ok and "Stale" in r_stale.error and not r_stale.backend_assigned and factory_calls == 0

    # 2. Invalid config / simulation disabled rejected before lease or factory mutation.
    r_cfg = handoff.arm(10, 1, SyncArmRequest(lease, "bad", (), registry, _counting_factory, None))  # type: ignore[arg-type]
    assert not r_cfg.ok and handoff.lease is None and not r_cfg.backend_assigned and factory_calls == 0

    # 3. Lease gate: wrong owner, cancelled lease, uncertain lease all leave lease=None and backend_assigned=False.
    other_reg = DeviceLeaseRegistry()
    wrong_owner_lease = other_reg.acquire("pm5020-owner-worker", (DeviceResource.PM5020,))
    r_wrong = handoff.arm(10, 1, SyncArmRequest(wrong_owner_lease, cfg, (), other_reg, _counting_factory, None))
    assert not r_wrong.ok and "Missing active synchronized PM reservation" in r_wrong.error
    assert handoff.lease is None and factory_calls == 0

    cancel_reg = DeviceLeaseRegistry()
    cancel_lease = cancel_reg.acquire("synchronized-acquisition", (DeviceResource.PM5020,))
    cancel_reg.request_cancel(cancel_lease)
    r_cancel = handoff.arm(10, 1, SyncArmRequest(cancel_lease, cfg, (), cancel_reg, _counting_factory, None))
    assert not r_cancel.ok and handoff.lease is None and factory_calls == 0

    # 4. Existing current_backend rejected without overwriting it.
    r_busy = handoff.arm(10, 1, SyncArmRequest(lease, cfg, (), registry, _counting_factory, DummyPM5020()))
    assert not r_busy.ok and "already owns a backend" in r_busy.error and not r_busy.backend_assigned

    # 5. Non-DummyPM5020 factory result rejected without backend_assigned.
    r_non_dummy = handoff.arm(10, 1, SyncArmRequest(lease, cfg, (), registry, _NonDummyBackend, None))
    assert not r_non_dummy.ok and "DummyPM5020" in r_non_dummy.error and not r_non_dummy.backend_assigned

    # 6. Post-factory failure (not ARMED) returns created backend with backend_assigned=True for cleanup.
    handoff.lease = None
    unarmed_pm = _StickyDummyPM5020(stay_idle_on_arm=True)
    r_unarmed = handoff.arm(10, 1, SyncArmRequest(lease, cfg, (), registry, lambda: unarmed_pm, None))
    assert not r_unarmed.ok and "ARMED" in r_unarmed.error
    assert r_unarmed.backend_assigned and r_unarmed.backend is unarmed_pm

    # 7. Invalid ChannelConfig fails after factory and retains backend.
    handoff.lease = None
    bad_ch_pm = DummyPM5020()
    r_bad_ch = handoff.arm(
        10,
        1,
        SyncArmRequest(lease, cfg, ((PowerChannel.CH1, "not-a-config"),), registry, lambda: bad_ch_pm, None),  # type: ignore[arg-type]
    )
    assert not r_bad_ch.ok and "ChannelConfig" in r_bad_ch.error and r_bad_ch.backend is bad_ch_pm

    # 8. Happy path sorts applied_channel_configs deterministically by channel value (CH1, CH2).
    handoff.lease = None
    ch2_cfg = ChannelConfig(wavelength_nm=775.0)
    ch1_cfg = ChannelConfig(wavelength_nm=1550.0)
    r_ok = handoff.arm(
        10,
        1,
        SyncArmRequest(
            lease,
            cfg,
            ((PowerChannel.CH2, ch2_cfg), (PowerChannel.CH1, ch1_cfg)),
            registry,
            lambda: DummyPM5020(require_external_triggers=True),
            None,
        ),
    )
    assert r_ok.ok and r_ok.backend_assigned and r_ok.backend is not None
    assert r_ok.backend.state is PM5020State.ARMED
    assert [ch for ch, _ in handoff.applied_channel_configs] == [PowerChannel.CH1, PowerChannel.CH2]
    assert handoff.applied_channel_configs[0][1].wavelength_nm == 1550.0
    assert handoff.applied_channel_configs[1][1].wavelength_nm == 775.0


def test_deliver_triggers_retrieve_cleanup_and_recover_paths() -> None:
    registry = DeviceLeaseRegistry()
    lease = registry.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
    handoff = PM5020SyncHandoff()
    handoff.allow_simulation()
    handoff.token, handoff.generation = 4, 2

    arm = handoff.arm(
        4,
        2,
        SyncArmRequest(
            lease,
            BurstAcquisitionConfig(),
            (),
            registry,
            lambda: DummyPM5020(require_external_triggers=True),
            None,
        ),
    )
    assert arm.ok and arm.backend is not None
    backend = arm.backend

    # Stale trigger delivery is ignored; missing backend latches error.
    handoff.deliver_triggers(999, 2, 10, backend=backend, lease_registry=registry)
    assert handoff.trigger_delivery_error == ""
    handoff.deliver_triggers(4, 2, 10, backend=None, lease_registry=registry)
    assert "Missing simulated PM backend" in handoff.trigger_delivery_error

    # Retrieve propagates latched trigger_delivery_error before calling retrieve_burst.
    r_latched = handoff.retrieve(4, 2, backend=backend, lease_registry=registry)
    assert r_latched.data is None and "Missing simulated PM backend" in r_latched.error

    # Clear error and verify happy trigger delivery + retrieval.
    handoff.trigger_delivery_error = ""
    handoff.deliver_triggers(4, 2, 12, backend=backend, lease_registry=registry)
    assert handoff.trigger_delivery_error == ""
    r_data = handoff.retrieve(4, 2, backend=backend, lease_registry=registry)
    assert r_data.error == "" and r_data.data is not None and r_data.data.sample_count == 12

    # Partial accept (now IDLE, not ARMED) latches mismatch error.
    handoff.deliver_triggers(4, 2, 5, backend=backend, lease_registry=registry)
    assert "accepted 0 of 5" in handoff.trigger_delivery_error

    # Stale retrieve returns explicit error.
    r_stale_ret = handoff.retrieve(999, 2, backend=backend, lease_registry=registry)
    assert r_stale_ret.data is None and "Stale/unowned" in r_stale_ret.error

    # Stale cleanup returns None.
    assert handoff.cleanup(999, 2, backend=backend, stop_timer=lambda: None) is None

    # Cleanup close failure retains token, lease, and applied_channel_configs.
    stuck = _StickyDummyPM5020(fail_close=True)
    stuck.connect()
    c_fail = handoff.cleanup(4, 2, backend=stuck, stop_timer=lambda: None)
    assert c_fail is not None and not c_fail.ok and "simulated close error" in c_fail.error
    assert handoff.token == 4 and handoff.lease is lease

    # Happy cleanup clears state and closes backend.
    stopped: list[bool] = []
    c_ok = handoff.cleanup(4, 2, backend=backend, stop_timer=lambda: stopped.append(True))
    assert c_ok is not None and c_ok.ok and c_ok.clear_backend and stopped == [True]
    assert not backend.is_connected() and handoff.token is None and handoff.lease is None
    assert handoff.trigger_delivery_error == "" and handoff.applied_channel_configs == ()

    # Recover: operator_confirmed=False (and non-bool 1) is a strict no-op.
    handoff.token, handoff.generation, handoff.lease = 5, 3, lease
    wedged = _NonDummyBackend(fail_close=True)
    assert handoff.recover(False, backend=wedged, stop_timer=lambda: stopped.append(False)) is False
    assert handoff.recover(1, backend=wedged, stop_timer=lambda: stopped.append(False)) is False  # type: ignore[arg-type]
    assert handoff.token == 5 and wedged.discard_calls == []

    # Recover: operator_confirmed=True falls back to discard_after_operator_recovery and clears state.
    assert handoff.recover(True, backend=wedged, stop_timer=lambda: stopped.append(True)) is True
    assert wedged.discard_calls == [True] and not wedged.is_connected()
    assert handoff.token is None and handoff.generation == 0 and handoff.lease is None


def test_pure_monitor_validation_and_recovery_helpers() -> None:
    assert validate_pm5020_connect_request(True, False, "Simulator", "") == (
        "PM5020 is reserved for synchronized acquisition",
        True,
    )
    assert validate_pm5020_connect_request(False, True, "Simulator", "") == (
        "Disconnect the current PM5020 before connecting again.",
        False,
    )
    assert validate_pm5020_connect_request(False, False, "Unknown", "") == (
        "Select Simulator or Physical PM5020.",
        True,
    )
    assert validate_pm5020_connect_request(False, False, "Physical PM5020", "   ") == (
        "Enter the PM5020 USB/VISA resource identifier.",
        True,
    )
    assert validate_pm5020_connect_request(False, False, "Simulator", "") is None

    assert activity_for_pm5020_state(None, quarantined=False) == "Disconnected"
    assert activity_for_pm5020_state(None, quarantined=True) == "Recovery required"
    idle_pm = DummyPM5020()
    idle_pm.connect()
    assert activity_for_pm5020_state(idle_pm, quarantined=False) == "Connected / idle"

    # Out-of-range interval short-circuits before evaluating is_session_active.
    checked: list[bool] = []
    err = validate_monitor_interval_update(interval_ms=100, is_session_active=lambda: checked.append(True) or True)
    assert err is not None and "250 and 5000" in err and checked == []
    assert validate_monitor_interval_update(interval_ms=500, is_session_active=lambda: False) is not None
    assert validate_monitor_interval_update(interval_ms=500, is_session_active=lambda: True) is None

    assert check_monitor_backend_access(False, False, idle_pm) is not None
    assert check_monitor_backend_access(True, True, idle_pm) is not None
    assert check_monitor_backend_access(True, False, None) is not None
    assert check_monitor_backend_access(True, False, idle_pm) is None

    reg = DeviceLeaseRegistry()
    conn_lease = reg.acquire("pm5020-owner-worker", (DeviceResource.PM5020,))
    bad_pm = _NonDummyBackend(fail_close=True)
    rem_lease, close_err = close_and_reconcile_monitor_backend(bad_pm, reg, conn_lease, None, CLOSE_FOR_DISCONNECT)
    assert rem_lease is conn_lease and close_err is not None
    snap = reg.snapshot_for(DeviceResource.PM5020)
    assert snap.state is LeaseState.UNCERTAIN

    assert validate_operator_recovery_request(True, True, True, None) == (
        "PM5020 is reserved for synchronized acquisition.",
        False,
    )
    assert validate_operator_recovery_request(False, False, True, None) == (
        "External operator must confirm PM5020 recovery explicitly.",
        True,
    )
    assert validate_operator_recovery_request(False, True, False, snap) == (
        f"PM5020 is quarantined by {snap.owner}; confirm recovery from that workflow.",
        True,
    )
    assert validate_operator_recovery_request(False, True, True, None) is None

    rec_err = execute_operator_recovery(bad_pm, conn_lease, reg, physical_cls=_NonDummyBackend)
    assert rec_err is None and bad_pm.discard_calls == [True]
    assert reg.snapshot_for(DeviceResource.PM5020).state is None

    # Shutdown close reconciles cleanly when backend closes cleanly.
    ok_lease = reg.acquire("pm5020-owner-worker", (DeviceResource.PM5020,))
    rem2, err2 = close_and_reconcile_monitor_backend(idle_pm, reg, ok_lease, None, CLOSE_FOR_SHUTDOWN)
    assert rem2 is None and err2 is None and not idle_pm.is_connected()


def test_empty_message_exceptions_and_unconditional_shutdown_verify_logging(caplog) -> None:
    """Empty-message exceptions fall back to class name, and shutdown logs verify failure even when sync_lease is None."""

    class _EmptyTimeoutDummy(DummyPM5020):
        def configure_channel(self, channel: PowerChannel, config: ChannelConfig) -> None:
            raise TimeoutError()

        def read_power(self, channel: PowerChannel) -> PowerReading:
            raise TimeoutError()

        def retrieve_burst(self, *, max_samples=None, cancel_event=None) -> BurstPowerData:
            raise TimeoutError()

        def close(self) -> None:
            raise OSError()

    err_pm = _EmptyTimeoutDummy()
    err_pm.connect()
    assert apply_monitor_channel_configs(err_pm, ((PowerChannel.CH1, ChannelConfig()),), lambda: None) == "TimeoutError"
    assert (
        poll_monitor_channels(err_pm, (PowerChannel.CH1,), is_active=lambda: True, on_reading=lambda _r: None)
        == "TimeoutError"
    )

    reg = DeviceLeaseRegistry()
    sync_lease = reg.acquire("synchronized-acquisition", (DeviceResource.PM5020,))
    handoff = PM5020SyncHandoff()
    handoff.allow_simulation()
    handoff.token, handoff.generation, handoff.lease = 1, 0, sync_lease
    ret = handoff.retrieve(1, 0, backend=err_pm, lease_registry=reg)
    assert ret.data is None and ret.error == "TimeoutError"
    clean = handoff.cleanup(1, 0, backend=err_pm, stop_timer=lambda: None)
    assert clean is not None and not clean.ok and clean.error == "OSError"

    # Unverified shutdown state must log exception traceback even when sync_lease is None.
    class _UnverifiablePM(_NonDummyBackend):
        def is_connected(self) -> bool:
            raise RuntimeError("visa query failed")

    reg2 = DeviceLeaseRegistry()
    conn_lease = reg2.acquire("pm5020-owner-worker", (DeviceResource.PM5020,))
    unverifiable = _UnverifiablePM()
    with caplog.at_level(logging.ERROR, logger="LabApp.pm5020_monitor"):
        rem, close_err = close_and_reconcile_monitor_backend(unverifiable, reg2, conn_lease, None, CLOSE_FOR_SHUTDOWN)
    assert rem is conn_lease and close_err is None
    assert reg2.snapshot_for(DeviceResource.PM5020).state is LeaseState.UNCERTAIN
    shutdown_records = [r for r in caplog.records if "PM5020 shutdown state could not be verified" in r.getMessage()]
    assert len(shutdown_records) == 1 and shutdown_records[0].exc_info is not None

    # Normal disconnect does NOT log traceback on unverified state, while still quarantining the lease.
    caplog.clear()
    reg3 = DeviceLeaseRegistry()
    conn_lease3 = reg3.acquire("pm5020-owner-worker", (DeviceResource.PM5020,))
    with caplog.at_level(logging.ERROR, logger="LabApp.pm5020_monitor"):
        rem3, close_err3 = close_and_reconcile_monitor_backend(
            unverifiable, reg3, conn_lease3, None, CLOSE_FOR_DISCONNECT
        )
    assert rem3 is conn_lease3 and close_err3 is None
    assert reg3.snapshot_for(DeviceResource.PM5020).state is LeaseState.UNCERTAIN
    assert [r for r in caplog.records if "disconnect state could not be verified" in r.getMessage()] == []

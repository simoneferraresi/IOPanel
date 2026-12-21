"""Pure zero-Qt tests for logic.ct400_state_machine (all 10 states, atomic lease-first S-MAJOR-8)."""

from __future__ import annotations

from typing import override

import numpy as np
import pytest

from hardware.ct400_types import Detector, Enable, LaserInput, LaserSource, PowerData, ScanWaitResult
from hardware.dummy_ct400 import DummyCT400
from hardware.interfaces import AbstractCT400
from logic.ct400_state_machine import (
    ConnectActionKind,
    CT400ConnectionSnapshot,
    CT400OperationState,
    CT400StateMachine,
    CT400Status,
)
from logic.device_lease_registry import (
    DeviceBusyError,
    DeviceLeaseError,
    DeviceLeaseRegistry,
    DeviceRecoveryRequired,
    DeviceResource,
    LeaseState,
)


class _PhysicalStubCT400(AbstractCT400):
    """Minimal non-simulated CT400 stub for pure state-machine verification."""

    @override
    def is_connected(self) -> bool:
        return True

    @override
    def set_laser(
        self,
        laser_input: LaserInput,
        enable: Enable,
        gpib_address: int,
        laser_type: LaserSource,
        min_wavelength: float,
        max_wavelength: float,
        speed: int,
    ) -> None:
        return None

    @override
    def cmd_laser(self, laser_input: LaserInput, enable: Enable, wavelength: float, power: float) -> None:
        return None

    @override
    def set_sampling_res(self, resolution_pm: int) -> None:
        return None

    @override
    def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None:
        return None

    @override
    def set_external_synchronization(self, enable: Enable) -> None:
        return None

    @override
    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        return None

    @override
    def start_scan(self) -> None:
        return None

    @override
    def stop_scan(self) -> None:
        return None

    @override
    def scan_wait_end(self) -> ScanWaitResult:
        return ScanWaitResult(0, "")

    @override
    def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]:
        return np.array([]), np.empty((len(dets_used), 0))

    @override
    def get_all_powers(self) -> PowerData:
        return PowerData(pout=-20.0, detectors={Detector.DE_1: -30.0})

    @override
    def close(self) -> None:
        return None


def _state_signature(fsm: CT400StateMachine) -> tuple[object, ...]:
    return (
        fsm.visual_state,
        fsm.operation_state,
        fsm.operation_lease,
        fsm.connection_configured,
        fsm.scan_state_uncertain,
        fsm.uncertain_reason,
        fsm.recovery_disconnect_completed,
        fsm.recovery_input_matches,
        fsm.connected_laser_input,
        fsm.cleanup_laser_input,
        fsm.connected_speed_nm_s,
        fsm.operation_token,
        fsm.snapshot(),
    )


def test_enum_members_and_initial_state() -> None:
    assert len(CT400Status) == 10
    assert len(CT400OperationState) == 6
    registry = DeviceLeaseRegistry()
    fsm = CT400StateMachine(registry, default_speed_nm_s=12)
    assert fsm.visual_state is CT400Status.UNKNOWN
    assert fsm.operation_state is CT400OperationState.IDLE
    assert fsm.effective_next_connect_speed_nm_s == 12
    assert not fsm.is_connected and not fsm.has_unresolved_laser_state
    assert not fsm.is_connect_action_enabled()
    snap = fsm.snapshot()
    assert isinstance(snap, CT400ConnectionSnapshot)
    assert snap.device is None and snap.operation_state_name == "IDLE" and snap.next_connect_speed_nm_s == 12

    fsm.set_next_connect_speed_override(5)
    assert fsm.effective_next_connect_speed_nm_s == 5 and fsm.snapshot().next_connect_speed_nm_s == 5
    fsm.set_next_connect_speed_override(None)
    assert fsm.effective_next_connect_speed_nm_s == 12
    for bad_speed in (0, 101, True, 1.5):
        with pytest.raises(ValueError):
            fsm.set_next_connect_speed_override(bad_speed)  # type: ignore[arg-type]


def test_happy_path_connect_scan_disconnect_and_stale_token_rejection() -> None:
    registry = DeviceLeaseRegistry()
    device = _PhysicalStubCT400()
    fsm = CT400StateMachine(registry, default_speed_nm_s=10)
    fsm.set_device(device, initial_status=CT400Status.DISCONNECTED)
    assert fsm.is_connect_action_enabled()

    decision = fsm.resolve_connect_action(True, requested_input=LaserInput.LI_2)
    assert (
        decision.kind is ConnectActionKind.CONNECT
        and decision.laser_input is LaserInput.LI_2
        and decision.connect_speed_nm_s == 10
    )

    token = fsm.begin_connect(speed_nm_s=7)
    assert fsm.visual_state is CT400Status.CONNECTING
    assert fsm.operation_state is CT400OperationState.CONNECTING
    assert not fsm.is_connect_action_enabled()
    assert registry.snapshot_for(DeviceResource.CT400).owner == "ct400-connecting"

    # Stale token completion is ignored without mutating state.
    assert fsm.complete_connect(LaserInput.LI_2, token=token + 99) is False
    assert fsm.visual_state is CT400Status.CONNECTING

    assert fsm.complete_connect(LaserInput.LI_2, token=token) is True
    assert fsm.visual_state is CT400Status.CONNECTED
    assert fsm.operation_state is CT400OperationState.IDLE
    assert fsm.connected_laser_input is LaserInput.LI_2
    assert fsm.cleanup_laser_input is LaserInput.LI_2
    assert fsm.connected_speed_nm_s == 7
    assert registry.snapshot_for(DeviceResource.CT400).owner is None
    assert fsm.is_connect_action_enabled()

    # Exclusive scan operation acquires & releases CT400 lease cleanly.
    assert fsm.set_operation_state(CT400OperationState.SCANNING) is CT400OperationState.SCANNING
    assert registry.snapshot_for(DeviceResource.CT400).owner == "ct400-scanning"
    assert not fsm.is_connect_action_enabled()
    with pytest.raises(DeviceLeaseError, match="complete its current operation"):
        fsm.set_operation_state(CT400OperationState.MONITORING)
    assert fsm.set_operation_state(CT400OperationState.IDLE) is CT400OperationState.IDLE
    assert registry.snapshot_for(DeviceResource.CT400).owner is None

    # Clean disconnect releases lease and clears connection fields.
    disc_decision = fsm.resolve_connect_action(False)
    assert disc_decision.kind is ConnectActionKind.DISCONNECT and disc_decision.laser_input is LaserInput.LI_2
    disc_token = fsm.begin_disconnect()
    assert fsm.visual_state is CT400Status.DISCONNECTING
    assert fsm.complete_disconnect(success=True, token=disc_token) is True
    assert fsm.visual_state is CT400Status.DISCONNECTED
    assert not fsm.has_unresolved_laser_state
    assert fsm.connected_laser_input is None and fsm.cleanup_laser_input is None
    assert registry.snapshot_for(DeviceResource.CT400).owner is None


def test_fail_connect_disconnect_unconfirmed_and_error_reset_states() -> None:
    registry = DeviceLeaseRegistry()
    device = _PhysicalStubCT400()
    fsm = CT400StateMachine(registry)
    fsm.set_device(device, initial_status=CT400Status.DISCONNECTED)

    tok = fsm.begin_connect()
    assert fsm.fail_connect(token=tok) is True
    assert fsm.visual_state is CT400Status.ERROR and fsm.operation_state is CT400OperationState.IDLE
    assert fsm.reset_error_visual_state() is CT400Status.DISCONNECTED

    # Connect then fail disconnect -> DISCONNECT_UNCONFIRMED retains cleanup input for retry.
    tok2 = fsm.begin_connect()
    assert fsm.complete_connect(LaserInput.LI_1, token=tok2) is True
    dtok = fsm.begin_disconnect()
    assert fsm.complete_disconnect(success=False, token=dtok) is True
    assert fsm.visual_state is CT400Status.DISCONNECT_UNCONFIRMED
    assert fsm.connected_laser_input is None and fsm.cleanup_laser_input is LaserInput.LI_1
    assert fsm.is_connect_action_enabled()

    blocked = fsm.resolve_connect_action(True, requested_input=LaserInput.LI_2)
    assert blocked.kind is ConnectActionKind.BLOCKED_UNRESOLVED and blocked.status is CT400Status.DISCONNECT_UNCONFIRMED
    retry = fsm.resolve_connect_action(False)
    assert retry.kind is ConnectActionKind.DISCONNECT and retry.laser_input is LaserInput.LI_1

    # Error reset with unresolved state returns DISCONNECT_UNCONFIRMED, never DISCONNECTED.
    fsm.set_visual_state(CT400Status.ERROR)
    assert fsm.reset_error_visual_state() is CT400Status.DISCONNECT_UNCONFIRMED


def test_quarantined_scan_recovery_flow_and_atomic_lease_first_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = DeviceLeaseRegistry()
    device = _PhysicalStubCT400()
    fsm = CT400StateMachine(registry)
    fsm.set_device(device, initial_status=CT400Status.DISCONNECTED)

    tok = fsm.begin_connect()
    assert fsm.complete_connect(LaserInput.LI_1, token=tok) is True
    fsm.set_operation_state(CT400OperationState.SCANNING)

    # Mark uncertain during scan: lease is quarantined in registry FIRST.
    assert fsm.mark_scan_state_uncertain("ScanStop timed out", issue_laser_input=LaserInput.LI_1) is (
        CT400Status.SCAN_STATE_UNCERTAIN
    )
    assert registry.snapshot_for(DeviceResource.CT400).state is LeaseState.UNCERTAIN
    assert fsm.connected_laser_input is None and fsm.cleanup_laser_input is LaserInput.LI_1

    # Finishing scan back to IDLE keeps the lease quarantined.
    fsm.set_operation_state(CT400OperationState.IDLE)
    assert fsm.operation_lease is not None
    assert registry.snapshot_for(DeviceResource.CT400).state is LeaseState.UNCERTAIN
    assert fsm.is_connect_action_enabled()

    # Non-recovery operations are refused while quarantined.
    with pytest.raises(DeviceLeaseError, match="quarantined"):
        fsm.set_operation_state(CT400OperationState.SCANNING)

    # Recovery disconnect reuses quarantined lease and moves to RECOVERY_CONFIRMATION_REQUIRED (still quarantined!).
    assert fsm.resolve_connect_action(False).kind is ConnectActionKind.DISCONNECT
    dtok = fsm.begin_disconnect()
    assert fsm.complete_disconnect(success=True, token=dtok) is True
    assert fsm.visual_state is CT400Status.RECOVERY_CONFIRMATION_REQUIRED
    assert fsm.recovery_disconnect_completed is True
    assert fsm.operation_lease is not None
    assert registry.snapshot_for(DeviceResource.CT400).state is LeaseState.UNCERTAIN

    # Resolve connect action while awaiting confirmation: unchecked -> info, checked -> prompt.
    assert fsm.resolve_connect_action(False).kind is ConnectActionKind.RECOVERY_CONFIRMATION_INFO
    assert fsm.resolve_connect_action(True).kind is ConnectActionKind.PROMPT_SAFE_STATE_CONFIRMATION

    # Unconfirmed recovery fails closed with zero mutation.
    before_unconfirmed = _state_signature(fsm)
    with pytest.raises(DeviceRecoveryRequired):
        fsm.confirm_safe_state_recovery(operator_confirmed=False)
    assert _state_signature(fsm) == before_unconfirmed

    # S-MAJOR-8: if lease_registry.confirm_recovery raises, ZERO internal FSM fields may mutate!
    before_failure = _state_signature(fsm)
    with monkeypatch.context() as mp:
        mp.setattr(
            registry,
            "confirm_recovery",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeviceLeaseError("injected confirm failure")),
        )
        with pytest.raises(DeviceLeaseError, match="injected confirm failure"):
            fsm.confirm_safe_state_recovery(operator_confirmed=True)
    assert _state_signature(fsm) == before_failure
    assert fsm.scan_state_uncertain is True
    assert fsm.recovery_disconnect_completed is True
    assert fsm.visual_state is CT400Status.RECOVERY_CONFIRMATION_REQUIRED
    assert registry.snapshot_for(DeviceResource.CT400).state is LeaseState.UNCERTAIN

    # Real operator-confirmed recovery clears lease first, then all FSM quarantine fields.
    assert fsm.confirm_safe_state_recovery(operator_confirmed=True) is CT400Status.DISCONNECTED
    assert fsm.operation_lease is None and not fsm.scan_state_uncertain and not fsm.has_unresolved_laser_state
    assert registry.snapshot_for(DeviceResource.CT400).owner is None


def test_atomic_rollback_on_acquire_mark_uncertain_and_release_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = DeviceLeaseRegistry()
    device = _PhysicalStubCT400()
    fsm = CT400StateMachine(registry)
    fsm.set_device(device, initial_status=CT400Status.DISCONNECTED)

    # 1. Lease busy externally -> begin_connect raises DeviceBusyError with zero FSM mutation.
    ext_lease = registry.acquire("synchronized-acquisition", (DeviceResource.CT400,))
    before_busy = _state_signature(fsm)
    assert fsm.resolve_connect_action(True).kind is ConnectActionKind.LEASE_OCCUPIED
    with pytest.raises(DeviceBusyError):
        fsm.begin_connect()
    assert _state_signature(fsm) == before_busy
    registry.release(ext_lease, operations_complete=True)

    # 2. Lease release error during complete_connect -> ZERO FSM connection fields mutated.
    tok = fsm.begin_connect()
    before_release_err = _state_signature(fsm)
    with monkeypatch.context() as mp:
        mp.setattr(
            registry,
            "release",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeviceLeaseError("injected release failure")),
        )
        with pytest.raises(DeviceLeaseError, match="injected release failure"):
            fsm.complete_connect(LaserInput.LI_1, token=tok)
    assert _state_signature(fsm) == before_release_err
    assert fsm.complete_connect(LaserInput.LI_1, token=tok) is True

    # 3. Lease mark_uncertain error during mark_scan_state_uncertain -> ZERO FSM quarantine fields mutated.
    fsm.set_operation_state(CT400OperationState.SCANNING)
    before_mark_err = _state_signature(fsm)
    with monkeypatch.context() as mp:
        mp.setattr(
            registry,
            "mark_uncertain",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeviceLeaseError("injected quarantine failure")),
        )
        with pytest.raises(DeviceLeaseError, match="injected quarantine failure"):
            fsm.mark_scan_state_uncertain("cleanup failed", issue_laser_input=LaserInput.LI_1)
    assert _state_signature(fsm) == before_mark_err
    fsm.set_operation_state(CT400OperationState.IDLE)


def test_input_mismatch_blocks_automatic_recovery_and_alignment_authorization() -> None:
    registry = DeviceLeaseRegistry()
    physical = _PhysicalStubCT400()
    fsm = CT400StateMachine(registry)

    # Unavailable / shutdown / simulated resolve_connect_action checks.
    assert fsm.resolve_connect_action(True, shutdown_requested=True).kind is ConnectActionKind.IGNORE
    assert fsm.resolve_connect_action(True).kind is ConnectActionKind.UNAVAILABLE

    sim = DummyCT400(scan_duration=0)
    fsm.set_device(sim, initial_status=CT400Status.DISCONNECTED)
    assert not fsm.is_connect_action_enabled()
    assert fsm.resolve_connect_action(True).kind is ConnectActionKind.UNAVAILABLE
    assert fsm.is_alignment_authorized(configured_simulation=True, alignment_device=sim) is True
    assert fsm.is_alignment_authorized(configured_simulation=False, alignment_device=sim) is False
    assert fsm.is_alignment_authorized(configured_simulation=True, campaign_active=True, alignment_device=sim) is False
    assert (
        fsm.is_alignment_authorized(configured_simulation=True, alignment_device=sim, shutdown_requested=True) is False
    )

    # Physical alignment requires exact connected input match and clean idle lease.
    fsm.set_device(physical, initial_status=CT400Status.DISCONNECTED)
    assert fsm.resolve_connect_action(False).kind is ConnectActionKind.ALREADY_DISCONNECTED
    assert not fsm.is_alignment_authorized(selected_input=LaserInput.LI_1, alignment_device=physical)
    tok = fsm.begin_connect()
    assert fsm.resolve_connect_action(True).kind is ConnectActionKind.BUSY
    assert fsm.complete_connect(LaserInput.LI_2, token=tok) is True
    assert fsm.is_alignment_authorized(selected_input=LaserInput.LI_2, alignment_device=physical) is True
    assert fsm.is_alignment_authorized(selected_input=LaserInput.LI_1, alignment_device=physical) is False
    assert fsm.is_alignment_authorized(selected_input=LaserInput.LI_2, alignment_device=sim) is False

    # Input mismatch during uncertain scan blocks automatic disconnect recovery.
    fsm.set_operation_state(CT400OperationState.SCANNING)
    fsm.mark_scan_state_uncertain("scan mismatch", issue_laser_input=LaserInput.LI_3)
    fsm.set_operation_state(CT400OperationState.IDLE)
    assert not fsm.is_connect_action_enabled()
    assert fsm.resolve_connect_action(False).kind is ConnectActionKind.BLOCKED_INPUT_MISMATCH
    assert not fsm.is_alignment_authorized(selected_input=LaserInput.LI_2, alignment_device=physical)
    with pytest.raises(DeviceLeaseError, match="automatic recovery is blocked"):
        fsm.begin_disconnect()


def test_idle_mark_scan_state_uncertain_quarantines_lease_allows_recovery_and_rolls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = DeviceLeaseRegistry()
    device = _PhysicalStubCT400()
    fsm = CT400StateMachine(registry)
    fsm.set_device(device, initial_status=CT400Status.DISCONNECTED)

    tok = fsm.begin_connect()
    assert fsm.complete_connect(LaserInput.LI_1, token=tok) is True
    assert fsm.operation_state is CT400OperationState.IDLE and fsm.operation_lease is None

    # 1. Externally busy CT400 rejects IDLE quarantine with zero FSM mutation.
    ext_lease = registry.acquire("external-shg", (DeviceResource.CT400,))
    before_busy = _state_signature(fsm)
    with pytest.raises(DeviceBusyError):
        fsm.mark_scan_state_uncertain("late safety fault", issue_laser_input=LaserInput.LI_1)
    assert _state_signature(fsm) == before_busy
    busy_snap = registry.snapshot_for(DeviceResource.CT400)
    assert busy_snap.owner == "external-shg" and busy_snap.state is LeaseState.RESERVED
    registry.release(ext_lease, operations_complete=True)

    # 2. mark_uncertain failure rolls back both the newly acquired quarantine lease and FSM state.
    before_mark_err = _state_signature(fsm)
    with monkeypatch.context() as mp:
        mp.setattr(
            registry,
            "mark_uncertain",
            lambda *_a, **_kw: (_ for _ in ()).throw(DeviceLeaseError("injected idle quarantine failure")),
        )
        with pytest.raises(DeviceLeaseError, match="injected idle quarantine failure"):
            fsm.mark_scan_state_uncertain("late safety fault", issue_laser_input=LaserInput.LI_1)
    assert _state_signature(fsm) == before_mark_err
    clean_snap = registry.snapshot_for(DeviceResource.CT400)
    assert clean_snap.owner is None and clean_snap.state is None

    # 3. IDLE quarantine acquires ct400-quarantine lease, blocks external callers, and allows recovery disconnect.
    assert (
        fsm.mark_scan_state_uncertain("late safety fault", issue_laser_input=LaserInput.LI_1)
        is CT400Status.SCAN_STATE_UNCERTAIN
    )
    quarantined_snap = registry.snapshot_for(DeviceResource.CT400)
    assert quarantined_snap.owner == "ct400-quarantine"
    assert quarantined_snap.state is LeaseState.UNCERTAIN
    assert quarantined_snap.reason == "late safety fault"
    assert fsm.operation_lease is not None and fsm.operation_lease.owner == "ct400-quarantine"
    with pytest.raises(DeviceBusyError):
        registry.acquire("external-shg", (DeviceResource.CT400,))

    assert fsm.is_connect_action_enabled()
    recovery_decision = fsm.resolve_connect_action(False)
    assert recovery_decision.kind is ConnectActionKind.DISCONNECT and recovery_decision.laser_input is LaserInput.LI_1
    dtok = fsm.begin_disconnect()
    assert fsm.complete_disconnect(success=True, token=dtok) is True
    assert fsm.visual_state is CT400Status.RECOVERY_CONFIRMATION_REQUIRED
    assert registry.snapshot_for(DeviceResource.CT400).state is LeaseState.UNCERTAIN
    assert fsm.confirm_safe_state_recovery(operator_confirmed=True) is CT400Status.DISCONNECTED
    assert fsm.operation_lease is None and registry.snapshot_for(DeviceResource.CT400).owner is None

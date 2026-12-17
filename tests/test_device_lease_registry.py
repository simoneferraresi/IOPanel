"""Pure Python device-lease registry and synchronized owner acknowledgment tests; never starts an instrument."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from logic.device_lease_registry import (
    DeviceBusyError,
    DeviceLease,
    DeviceLeaseError,
    DeviceLeaseRegistry,
    DeviceRecoveryRequired,
    DeviceResource,
    GPIBArbitrationPolicy,
    LeaseState,
)
from logic.synchronized_owner_leases import SynchronizedOwnerLeases

# =============================================================================
# 1. Atomic Multi-Resource Lease Registry
# =============================================================================


def test_atomic_multi_resource_reservation_disjoint_owners_and_no_partial_claim():
    registry = DeviceLeaseRegistry()
    ct = registry.acquire("ct400-monitor", (DeviceResource.CT400,))
    with pytest.raises(DeviceBusyError, match="ct400"):
        registry.acquire("partial-attempt", (DeviceResource.CT400, DeviceResource.PM5020))
    # Failed multi-device acquisition must leave PM5020 unclaimed.
    assert registry.snapshot()[1].owner is None
    pm = registry.acquire("pm-monitor", (DeviceResource.PM5020,))
    with pytest.raises(DeviceBusyError, match="ct400"):
        registry.acquire("coordinated", (DeviceResource.CT400, DeviceResource.PM5020))
    assert {entry.owner for entry in registry.snapshot()} == {"ct400-monitor", "pm-monitor"}
    registry.release(ct, operations_complete=True)
    registry.release(pm, operations_complete=True)
    joined = registry.acquire("coordinated", (DeviceResource.CT400, DeviceResource.PM5020))
    assert joined.resources == frozenset({DeviceResource.CT400, DeviceResource.PM5020})
    assert all(item.owner == "coordinated" for item in registry.snapshot())
    registry.release(joined, operations_complete=True)
    assert all(item.owner is None for item in registry.snapshot())


def test_complete_acknowledgement_required_and_stale_tokens_cannot_release():
    registry = DeviceLeaseRegistry()
    lease = registry.acquire("scan", (DeviceResource.CT400,))
    with pytest.raises(DeviceLeaseError, match="confirmed complete"):
        registry.release(lease)
    forged = DeviceLease(lease.sequence, lease.owner, lease.resources)
    with pytest.raises(DeviceLeaseError, match="Stale"):
        registry.release(forged, operations_complete=True)
    other_registry = DeviceLeaseRegistry()
    with pytest.raises(DeviceLeaseError, match="foreign"):
        other_registry.release(lease, operations_complete=True)
    registry.release(lease, operations_complete=True)
    with pytest.raises(DeviceLeaseError, match="Stale"):
        registry.request_cancel(lease)
    fresh = registry.acquire("scan", (DeviceResource.CT400,))
    assert fresh.sequence > lease.sequence
    registry.release(fresh, operations_complete=True)


def test_cancel_never_releases_devices_or_grants_competing_owner():
    registry = DeviceLeaseRegistry()
    lease = registry.acquire("capture", (DeviceResource.CT400, DeviceResource.PM5020))
    registry.request_cancel(lease)
    assert registry.cancellation_requested(lease)
    assert all(entry.cancel_requested for entry in registry.snapshot())
    with pytest.raises(DeviceBusyError):
        registry.acquire("other", (DeviceResource.CT400,))
    registry.release(lease, operations_complete=True)
    assert not any(entry.cancel_requested for entry in registry.snapshot())


def test_unknown_driver_outcome_quarantines_all_resources_without_timeout_release():
    registry = DeviceLeaseRegistry()
    lease = registry.acquire("capture", (DeviceResource.CT400, DeviceResource.PM5020))
    registry.mark_uncertain(lease, "native scan wait ended without an acknowledged result")
    assert all(item.state is LeaseState.UNCERTAIN for item in registry.snapshot())
    assert all(item.reason and "native scan" in item.reason for item in registry.snapshot())
    with pytest.raises(DeviceRecoveryRequired):
        registry.release(lease, operations_complete=True)
    with pytest.raises(DeviceRecoveryRequired):
        registry.confirm_recovery(lease)
    with pytest.raises(DeviceBusyError):
        registry.acquire("monitor", (DeviceResource.PM5020,))
    registry.confirm_recovery(lease, operator_confirmed=True)
    assert all(item.state is None for item in registry.snapshot())


def test_recovery_confirmation_cannot_bypass_normal_completed_reservation():
    registry = DeviceLeaseRegistry()
    lease = registry.acquire("normal", (DeviceResource.CT400,))
    with pytest.raises(DeviceLeaseError, match="Only an uncertain"):
        registry.confirm_recovery(lease, operator_confirmed=True)
    with pytest.raises(ValueError, match="reason"):
        registry.mark_uncertain(lease, " ")
    registry.release(lease, operations_complete=True)


@pytest.mark.parametrize(
    ("owner", "resources", "error"),
    [
        ("", (DeviceResource.CT400,), ValueError),
        ("   ", (DeviceResource.CT400,), ValueError),
        ("a", (), ValueError),
        ("a", (DeviceResource.CT400, DeviceResource.CT400), ValueError),
        ("a", ("ct400",), TypeError),
        ("a", None, ValueError),
    ],
)
def test_invalid_lease_requests_are_rejected_without_reserving(owner, resources, error):
    registry = DeviceLeaseRegistry()
    with pytest.raises(error):
        registry.acquire(owner, resources)
    assert all(entry.owner is None for entry in registry.snapshot())


def test_parallel_claim_race_has_exactly_one_success():
    registry = DeviceLeaseRegistry()
    barrier = Barrier(4)

    def contest(i: int):
        barrier.wait(timeout=3)
        try:
            return registry.acquire(f"worker-{i}", (DeviceResource.CT400, DeviceResource.PM5020))
        except DeviceBusyError:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        leases = tuple(pool.map(contest, range(4)))
    winning = [item for item in leases if item is not None]
    assert len(winning) == 1
    assert all(item.lease_sequence == winning[0].sequence for item in registry.snapshot())
    registry.release(winning[0], operations_complete=True)
    assert all(item.lease_sequence is None for item in registry.snapshot())


def test_edfa_resource_lifecycle_and_snapshot_visibility():
    registry = DeviceLeaseRegistry()
    # Default snapshot keeps core CT400/PM5020 entries while snapshot_for / include_all expose EDFA.
    assert tuple(item.resource for item in registry.snapshot()) == (DeviceResource.CT400, DeviceResource.PM5020)
    assert tuple(item.resource for item in registry.snapshot(include_all=True)) == (
        DeviceResource.CT400,
        DeviceResource.PM5020,
        DeviceResource.EDFA,
    )
    assert registry.snapshot_for(DeviceResource.EDFA).owner is None

    edfa_lease = registry.acquire("edfa-readonly-monitor", (DeviceResource.EDFA,))
    assert DeviceResource.EDFA in {item.resource for item in registry.snapshot()}
    assert registry.snapshot_for(DeviceResource.EDFA).owner == "edfa-readonly-monitor"
    assert registry.snapshot_for(DeviceResource.EDFA).state is LeaseState.RESERVED

    # USB PM5020 remains independent of GPIB EDFA under every policy.
    pm_lease = registry.acquire("pm5020-monitor", (DeviceResource.PM5020,))
    registry.release(pm_lease, operations_complete=True)

    registry.mark_uncertain(edfa_lease, "EDFA VISA session close unconfirmed")
    assert registry.snapshot_for(DeviceResource.EDFA).state is LeaseState.UNCERTAIN
    with pytest.raises(DeviceRecoveryRequired):
        registry.release(edfa_lease, operations_complete=True)
    registry.confirm_recovery(edfa_lease, operator_confirmed=True)
    assert registry.snapshot_for(DeviceResource.EDFA).owner is None


def test_gpib_arbitration_policy_unqualified_fails_closed_until_topology_configured():
    registry = DeviceLeaseRegistry()
    assert registry.gpib_arbitration_policy is GPIBArbitrationPolicy.UNQUALIFIED

    with pytest.raises(DeviceBusyError, match="Q0-B"):
        registry.acquire("combined", (DeviceResource.CT400, DeviceResource.EDFA))

    ct = registry.acquire("ct400-scan", (DeviceResource.CT400,))
    with pytest.raises(DeviceBusyError, match="Q0-B"):
        registry.acquire("edfa-monitor", (DeviceResource.EDFA,))
    with pytest.raises(DeviceBusyError, match="Cannot change GPIB arbitration policy"):
        registry.configure_gpib_arbitration(GPIBArbitrationPolicy.ISOLATED)
    registry.release(ct, operations_complete=True)

    edfa = registry.acquire("edfa-monitor", (DeviceResource.EDFA,))
    with pytest.raises(DeviceBusyError, match="Q0-B"):
        registry.acquire("ct400-scan", (DeviceResource.CT400,))
    registry.release(edfa, operations_complete=True)


def test_gpib_arbitration_policy_isolated_topology1_and_shared_topology2():
    # Topology 1 (ISOLATED): CT400 internal GPIB master is isolated from host GPIB0.
    isolated = DeviceLeaseRegistry(gpib_arbitration_policy=GPIBArbitrationPolicy.ISOLATED)
    ct_iso = isolated.acquire("ct400-scan", (DeviceResource.CT400,))
    edfa_iso = isolated.acquire("edfa-monitor", (DeviceResource.EDFA,))
    assert isolated.snapshot_for(DeviceResource.CT400).owner == "ct400-scan"
    assert isolated.snapshot_for(DeviceResource.EDFA).owner == "edfa-monitor"
    isolated.release(ct_iso, operations_complete=True)
    isolated.release(edfa_iso, operations_complete=True)

    # Reconfigure dynamically to Topology 2 (SHARED_GPIB0) once idle.
    isolated.configure_gpib_arbitration(GPIBArbitrationPolicy.SHARED_GPIB0)
    assert isolated.gpib_arbitration_policy is GPIBArbitrationPolicy.SHARED_GPIB0
    ct_shared = isolated.acquire("ct400-scan", (DeviceResource.CT400,))
    with pytest.raises(DeviceBusyError, match="shared GPIB0"):
        isolated.acquire("edfa-monitor", (DeviceResource.EDFA,))
    isolated.release(ct_shared, operations_complete=True)

    edfa_shared = isolated.acquire("edfa-monitor", (DeviceResource.EDFA,))
    isolated.mark_uncertain(edfa_shared, "GPIB0 bus recovery pending")
    with pytest.raises(DeviceBusyError, match="shared GPIB0"):
        isolated.acquire("ct400-scan", (DeviceResource.CT400,))
    isolated.confirm_recovery(edfa_shared, operator_confirmed=True)

    # Single atomic owner claiming both serializes its own GPIB0 operations cleanly.
    serialized = isolated.acquire("gpib0-serialized", (DeviceResource.CT400, DeviceResource.EDFA))
    isolated.release(serialized, operations_complete=True)


def test_gpib_arbitration_custom_hook_receives_immutable_snapshots():
    observed: list[tuple[frozenset[DeviceResource], str | None]] = []

    def custom_hook(requested, snapshots):
        observed.append((requested, snapshots[DeviceResource.CT400].owner))
        with pytest.raises(TypeError):
            snapshots[DeviceResource.EDFA] = snapshots[DeviceResource.CT400]  # type: ignore[index]
        if DeviceResource.EDFA in requested and snapshots[DeviceResource.CT400].owner == "ct400-scan":
            return "host GPIB0 busy with CT400 sweep"
        return None

    registry = DeviceLeaseRegistry(gpib_arbitration_hook=custom_hook, tracked_resources=DeviceResource)
    assert tuple(item.resource for item in registry.snapshot()) == (
        DeviceResource.CT400,
        DeviceResource.PM5020,
        DeviceResource.EDFA,
    )
    ct = registry.acquire("ct400-scan", (DeviceResource.CT400,))
    with pytest.raises(DeviceBusyError, match="host GPIB0 busy"):
        registry.acquire("edfa-monitor", (DeviceResource.EDFA,))
    registry.release(ct, operations_complete=True)
    edfa = registry.acquire("edfa-monitor", (DeviceResource.EDFA,))
    registry.release(edfa, operations_complete=True)
    assert any(res == frozenset({DeviceResource.EDFA}) and owner == "ct400-scan" for res, owner in observed)


def test_gpib_arbitration_validates_types():
    with pytest.raises(TypeError):
        DeviceLeaseRegistry(gpib_arbitration_policy="isolated")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        DeviceLeaseRegistry(gpib_arbitration_hook="not-callable")  # type: ignore[arg-type]
    registry = DeviceLeaseRegistry()
    with pytest.raises(TypeError):
        registry.snapshot_for("edfa")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        registry.configure_gpib_arbitration("shared_gpib0")  # type: ignore[arg-type]


# =============================================================================
# 2. Synchronized Owner Leases & Arm-Before-Scan Gate
# =============================================================================


def test_reserve_claims_both_resources_atomically():
    registry = DeviceLeaseRegistry()
    protocol = SynchronizedOwnerLeases(registry)
    blocked = registry.acquire("monitor", (DeviceResource.PM5020,))
    with pytest.raises(DeviceBusyError):
        protocol.reserve(ct400_generation=1, pm5020_generation=1)
    assert registry.snapshot()[0].owner is None
    registry.release(blocked, operations_complete=True)
    request = protocol.reserve(ct400_generation=3, pm5020_generation=4)
    assert all(entry.lease_sequence == request.lease.sequence for entry in registry.snapshot())


def test_arm_must_precede_ct400_start_even_after_ct400_owner_acks():
    protocol = SynchronizedOwnerLeases(DeviceLeaseRegistry())
    request = protocol.reserve(ct400_generation=5, pm5020_generation=6)
    assert protocol.acknowledge_ct400_ready(request, generation=5)
    assert not protocol.may_start_ct400(request)
    with pytest.raises(DeviceLeaseError, match="quiescence"):
        protocol.acknowledge_pm_armed(request, generation=6)
    assert protocol.acknowledge_pm_quiesced(request, generation=6)
    assert protocol.acknowledge_pm_armed(request, generation=6)
    assert protocol.may_start_ct400(request)


def _ack_both_complete(protocol, request, *, ct_gen: int, pm_gen: int) -> None:
    protocol.acknowledge_ct400_complete(request, generation=ct_gen)
    protocol.acknowledge_pm_complete(request, generation=pm_gen)


def test_pending_cancellation_does_not_release_or_allow_scan_start():
    registry = DeviceLeaseRegistry()
    protocol = SynchronizedOwnerLeases(registry)
    request = protocol.reserve(ct400_generation=5, pm5020_generation=6)
    protocol.acknowledge_ct400_ready(request, generation=5)
    protocol.acknowledge_pm_quiesced(request, generation=6)
    protocol.acknowledge_pm_armed(request, generation=6)
    assert protocol.cancel(request) and not protocol.may_start_ct400(request)
    with pytest.raises(DeviceBusyError):
        registry.acquire("other", (DeviceResource.PM5020,))
    with pytest.raises(DeviceLeaseError, match="Both instrument owners"):
        protocol.release_after_cleanup(request)
    _ack_both_complete(protocol, request, ct_gen=5, pm_gen=6)
    protocol.release_after_cleanup(request)
    assert all(item.owner is None for item in registry.snapshot())


def test_stale_generation_and_request_callbacks_cannot_unlock_devices():
    protocol = SynchronizedOwnerLeases(DeviceLeaseRegistry())
    first = protocol.reserve(ct400_generation=5, pm5020_generation=6)
    assert not protocol.acknowledge_pm_quiesced(first, generation=7)
    assert not protocol.acknowledge_ct400_complete(first, generation=4) and not protocol.acknowledge_pm_complete(
        first, generation=7
    )
    with pytest.raises(DeviceLeaseError, match="Both"):
        protocol.release_after_cleanup(first)
    _ack_both_complete(protocol, first, ct_gen=5, pm_gen=6)
    protocol.release_after_cleanup(first)
    second = protocol.reserve(ct400_generation=5, pm5020_generation=6)
    assert second.request_id != first.request_id
    assert not protocol.acknowledge_ct400_complete(first, generation=5) and not protocol.cancel(first)
    with pytest.raises(DeviceLeaseError, match="Stale"):
        protocol.release_after_cleanup(first)
    assert protocol.active_request is second


def test_timeout_quarantines_both_until_explicit_operator_recovery():
    registry = DeviceLeaseRegistry()
    protocol = SynchronizedOwnerLeases(registry)
    request = protocol.reserve(ct400_generation=0, pm5020_generation=0)
    protocol.quarantine(request, "owner callback timed out")
    assert all(snapshot.state is LeaseState.UNCERTAIN for snapshot in registry.snapshot())
    _ack_both_complete(protocol, request, ct_gen=0, pm_gen=0)
    with pytest.raises(DeviceRecoveryRequired):
        protocol.release_after_cleanup(request)
    with pytest.raises(DeviceBusyError):
        registry.acquire("new", (DeviceResource.CT400,))
    assert not protocol.may_start_ct400(request)
    with pytest.raises(DeviceRecoveryRequired):
        protocol.confirm_operator_recovery(request)
    protocol.confirm_operator_recovery(request, operator_confirmed=True)
    assert protocol.active_request is None and all(snapshot.owner is None for snapshot in registry.snapshot())


@pytest.mark.parametrize(("ct", "pm"), [(-1, 0), (0, -1), (True, 0), (0, "1")])
def test_generation_input_validation(ct, pm):
    with pytest.raises(ValueError):
        SynchronizedOwnerLeases(DeviceLeaseRegistry()).reserve(ct400_generation=ct, pm5020_generation=pm)

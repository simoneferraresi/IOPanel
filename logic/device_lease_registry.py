"""M4-E2A: fail-closed *logical* reservations for CT400, PM5020, and EDFA.

No instrument APIs, Qt, native DLLs, waits or polling. A reservation is NOT a
driver mutex: all live call sites must opt in before cross-panel exclusivity
can be claimed. GPIB0 coexistence between CT400 and EDFA is governed by a
configurable policy/hook so bench Topology 1 vs Topology 2 is never hardcoded
prior to Gate Q0-B / Q3-C lab qualification.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from threading import Event, Lock
from types import MappingProxyType


class DeviceResource(str, Enum):
    CT400 = "ct400"
    PM5020 = "pm5020"
    EDFA = "edfa"


class GPIBArbitrationPolicy(str, Enum):
    """Configurable GPIB0 bus coexistence policy pending Gate Q0-B / Q3-C qualification.

    UNQUALIFIED: Bench GPIB0 cabling topology has not yet been certified. Fails closed
        against concurrent or combined CT400 + EDFA reservations until Topology 1
        (ISOLATED) or Topology 2 (SHARED_GPIB0) is configured.
    ISOLATED: Topology 1 — Tunics laser uses CT400 internal rear-panel GPIB master;
        EDFA uses host GPIB0. Concurrent CT400 and EDFA leases are permitted.
    SHARED_GPIB0: Topology 2 — CT400/Tunics and EDFA share host NI-488.2 GPIB0.
        Separate concurrent CT400 and EDFA leases are mutually exclusive.
    """

    UNQUALIFIED = "unqualified"
    ISOLATED = "isolated"
    SHARED_GPIB0 = "shared_gpib0"


class LeaseState(str, Enum):
    RESERVED = "reserved"
    UNCERTAIN = "uncertain"


class DeviceLeaseError(RuntimeError):
    """Invalid, conflicting, or unsafe lease operation."""


class DeviceBusyError(DeviceLeaseError):
    """At least one requested instrument already belongs to another operation."""


class DeviceRecoveryRequired(DeviceLeaseError):
    """Reservation cannot be released until recovery is explicitly confirmed."""


@dataclass(frozen=True, slots=True, eq=False)
class DeviceLease:
    """Identity-bearing capability. Copying its fields cannot forge the owner."""

    sequence: int
    owner: str
    resources: frozenset[DeviceResource]


@dataclass(frozen=True, slots=True)
class ResourceSnapshot:
    resource: DeviceResource
    owner: str | None
    lease_sequence: int | None
    state: LeaseState | None
    cancel_requested: bool
    reason: str | None


@dataclass(slots=True)
class _LeaseRecord:
    lease: DeviceLease
    cancel: Event
    state: LeaseState = LeaseState.RESERVED
    reason: str | None = None


GPIBArbitrationHook = Callable[
    [frozenset[DeviceResource], Mapping[DeviceResource, ResourceSnapshot]],
    str | None,
]

_DEFAULT_SNAPSHOT_RESOURCES: tuple[DeviceResource, ...] = (
    DeviceResource.CT400,
    DeviceResource.PM5020,
)
_GPIB_COEXISTENCE_PAIR: frozenset[DeviceResource] = frozenset(
    {DeviceResource.CT400, DeviceResource.EDFA},
)


class DeviceLeaseRegistry:
    """Nonblocking atomic multi-device claims with explicit completion/recovery.

    A client must call release(..., operations_complete=True) *only after* its
    native operations and owner-thread cleanup have definitively finished.
    Cancellation is a request, not permission to release. Uncertain device
    state retains ownership until an external operator confirms recovery.
    """

    def __init__(
        self,
        *,
        gpib_arbitration_policy: GPIBArbitrationPolicy = GPIBArbitrationPolicy.UNQUALIFIED,
        gpib_arbitration_hook: GPIBArbitrationHook | None = None,
        tracked_resources: Iterable[DeviceResource] | None = None,
    ) -> None:
        if not isinstance(gpib_arbitration_policy, GPIBArbitrationPolicy):
            raise TypeError("gpib_arbitration_policy must be a GPIBArbitrationPolicy")
        if gpib_arbitration_hook is not None and not callable(gpib_arbitration_hook):
            raise TypeError("gpib_arbitration_hook must be callable or None")
        self._lock = Lock()
        self._next_sequence = 1
        self._leases: dict[int, _LeaseRecord] = {}
        self._occupied: dict[DeviceResource, int] = {}
        self._gpib_arbitration_policy = gpib_arbitration_policy
        self._gpib_arbitration_hook = gpib_arbitration_hook
        if tracked_resources is None:
            self._tracked_resources: tuple[DeviceResource, ...] = _DEFAULT_SNAPSHOT_RESOURCES
        else:
            validated = self._resources(tracked_resources)
            self._tracked_resources = tuple(resource for resource in DeviceResource if resource in validated)

    @property
    def gpib_arbitration_policy(self) -> GPIBArbitrationPolicy:
        with self._lock:
            return self._gpib_arbitration_policy

    def configure_gpib_arbitration(
        self,
        policy: GPIBArbitrationPolicy,
        *,
        hook: GPIBArbitrationHook | None = None,
    ) -> None:
        """Update the shared-GPIB0 arbitration policy when CT400 and EDFA are idle."""
        if not isinstance(policy, GPIBArbitrationPolicy):
            raise TypeError("policy must be a GPIBArbitrationPolicy")
        if hook is not None and not callable(hook):
            raise TypeError("hook must be callable or None")
        with self._lock:
            active_gpib = _GPIB_COEXISTENCE_PAIR.intersection(self._occupied)
            if active_gpib:
                names = ", ".join(sorted(item.value for item in active_gpib))
                raise DeviceBusyError(f"Cannot change GPIB arbitration policy while {names} lease is active")
            self._gpib_arbitration_policy = policy
            self._gpib_arbitration_hook = hook

    @staticmethod
    def _resources(value: Iterable[DeviceResource]) -> frozenset[DeviceResource]:
        try:
            selected = tuple(value)
        except TypeError as exc:
            raise ValueError("resources must be an iterable of DeviceResource") from exc
        if not selected:
            raise ValueError("At least one device resource must be requested")
        if any(type(item) is not DeviceResource for item in selected):
            raise TypeError("Only DeviceResource members are accepted")
        if len(set(selected)) != len(selected):
            raise ValueError("Duplicate device resources are not allowed")
        return frozenset(selected)

    def acquire(self, owner: str, resources: Iterable[DeviceResource]) -> DeviceLease:
        """Acquire all requested devices together, or acquire none; never wait."""
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("A nonempty operation owner is required")
        requested = self._resources(resources)
        with self._lock:
            busy = requested.intersection(self._occupied)
            if busy:
                names = ", ".join(sorted(item.value for item in busy))
                raise DeviceBusyError(f"Device reservation denied: {names} already owned")
            self._check_gpib_arbitration_locked(requested)
            lease = DeviceLease(self._next_sequence, owner.strip(), requested)
            self._next_sequence += 1
            self._leases[lease.sequence] = _LeaseRecord(lease=lease, cancel=Event())
            for resource in requested:
                self._occupied[resource] = lease.sequence
            return lease

    def _check_gpib_arbitration_locked(self, requested: frozenset[DeviceResource]) -> None:
        if self._gpib_arbitration_hook is not None:
            current = MappingProxyType({res: self._snapshot_resource_locked(res) for res in DeviceResource})
            denial = self._gpib_arbitration_hook(requested, current)
            if denial is not None:
                reason = (
                    denial.strip()
                    if isinstance(denial, str) and denial.strip()
                    else "GPIB bus arbitration policy denied reservation"
                )
                raise DeviceBusyError(f"Device reservation denied: {reason}")
            return
        policy = self._gpib_arbitration_policy
        if policy is GPIBArbitrationPolicy.ISOLATED:
            return
        if policy is GPIBArbitrationPolicy.SHARED_GPIB0:
            if DeviceResource.CT400 in requested and DeviceResource.EDFA in self._occupied:
                raise DeviceBusyError(
                    "Device reservation denied: ct400 conflicts with active edfa lease on shared GPIB0 bus (Topology 2)"
                )
            if DeviceResource.EDFA in requested and DeviceResource.CT400 in self._occupied:
                raise DeviceBusyError(
                    "Device reservation denied: edfa conflicts with active ct400 lease on shared GPIB0 bus (Topology 2)"
                )
            return
        # GPIBArbitrationPolicy.UNQUALIFIED: fail closed until Gate Q0-B / Q3-C certifies Topology 1 or 2.
        if _GPIB_COEXISTENCE_PAIR.issubset(requested) or (
            (DeviceResource.CT400 in requested and DeviceResource.EDFA in self._occupied)
            or (DeviceResource.EDFA in requested and DeviceResource.CT400 in self._occupied)
        ):
            raise DeviceBusyError(
                "Device reservation denied: concurrent ct400 and edfa reservations require "
                "GPIB0 topology qualification (Gate Q0-B / Q3-C)"
            )

    def _record(self, lease: DeviceLease) -> _LeaseRecord:
        if not isinstance(lease, DeviceLease):
            raise DeviceLeaseError("A valid DeviceLease token is required")
        record = self._leases.get(lease.sequence)
        if record is None or record.lease is not lease:
            raise DeviceLeaseError("Stale, released or foreign device lease token")
        return record

    def request_cancel(self, lease: DeviceLease) -> None:
        """Acknowledge an intent to stop. Never abandon a native operation."""
        with self._lock:
            self._record(lease).cancel.set()

    def cancellation_requested(self, lease: DeviceLease) -> bool:
        with self._lock:
            return self._record(lease).cancel.is_set()

    def mark_uncertain(self, lease: DeviceLease, reason: str) -> None:
        """Quarantine all leased devices after unknown native/cleanup outcome."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("An explicit recovery reason is required")
        with self._lock:
            record = self._record(lease)
            record.state = LeaseState.UNCERTAIN
            record.reason = reason.strip()
            record.cancel.set()

    def release(self, lease: DeviceLease, *, operations_complete: bool = False) -> None:
        """Release only after all owner-thread operations have completed.

        Never release on timeout; use mark_uncertain and operator recovery.
        """
        with self._lock:
            record = self._record(lease)
            if record.state is LeaseState.UNCERTAIN:
                raise DeviceRecoveryRequired("Device state uncertain: operator-confirmed recovery required")
            if operations_complete is not True:
                raise DeviceLeaseError("Native operations must be confirmed complete before releasing a lease")
            self._release_record(record)

    def confirm_recovery(self, lease: DeviceLease, *, operator_confirmed: bool = False) -> None:
        """Release quarantined resources only after external physical recovery.

        The boolean is a declaration by the caller, NOT device verification.
        This method must never be called automatically on timeout or errors.
        """
        with self._lock:
            record = self._record(lease)
            if record.state is not LeaseState.UNCERTAIN:
                raise DeviceLeaseError("Only an uncertain lease can be released by recovery confirmation")
            if operator_confirmed is not True:
                raise DeviceRecoveryRequired("External operator must confirm recovery explicitly")
            self._release_record(record)

    def _release_record(self, record: _LeaseRecord) -> None:
        lease = record.lease
        for resource in lease.resources:
            if self._occupied.get(resource) != lease.sequence:
                raise DeviceLeaseError("Inconsistent resource ownership; refusing partial release")
        for resource in lease.resources:
            del self._occupied[resource]
        del self._leases[lease.sequence]

    def _snapshot_resource_locked(self, resource: DeviceResource) -> ResourceSnapshot:
        lease_id = self._occupied.get(resource)
        if lease_id is None:
            return ResourceSnapshot(resource, None, None, None, False, None)
        record = self._leases[lease_id]
        return ResourceSnapshot(
            resource,
            record.lease.owner,
            lease_id,
            record.state,
            record.cancel.is_set(),
            record.reason,
        )

    def snapshot_for(self, resource: DeviceResource) -> ResourceSnapshot:
        """Thread-safe immutable snapshot for a single DeviceResource."""
        if type(resource) is not DeviceResource:
            raise TypeError("resource must be a DeviceResource")
        with self._lock:
            return self._snapshot_resource_locked(resource)

    def snapshot(self, *, include_all: bool = False) -> tuple[ResourceSnapshot, ...]:
        """Thread-safe immutable UI-readable state. No instrument activity.

        By default, reports core synchronized resources (CT400, PM5020), any
        configured tracked_resources, and any currently occupied resource (such
        as an active or quarantined EDFA lease). Pass include_all=True to always
        include every DeviceResource member.
        """
        with self._lock:
            if include_all:
                resources: Iterable[DeviceResource] = DeviceResource
            else:
                resources = (
                    resource
                    for resource in DeviceResource
                    if resource in self._tracked_resources or resource in self._occupied
                )
            return tuple(self._snapshot_resource_locked(resource) for resource in resources)

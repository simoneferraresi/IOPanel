"""Application service container, widget factories, and thread-safe CT400 safe-state handle (Layer 4)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast, overload

from app_settings import AppSettings
from config_model import AppConfig, ScanDefaults
from hardware.ct400_types import Enable, LaserInput
from hardware.interfaces import AbstractCT400, is_non_simulated_ct400
from logic.device_lease_registry import DeviceLeaseRegistry
from logic.laser_power import resolve_safe_disable_parameters
from logic.shutdown_coordinator import PendingCloseFlag, ShutdownCoordinator
from logic.synchronized_owner_leases import SynchronizedOwnerLeases

if TYPE_CHECKING:
    from logic.task_runner import TaskRunner

logger = logging.getLogger("LabApp.shell.app_services")

__all__ = [
    "AppServices",
    "CT400SafeStateHandle",
    "Ct400FsmAttr",
    "EmergencySafeStateCoordinator",
    "ForwardAttr",
    "ForwardMethod",
    "InitTaskRegistry",
    "LazyTabAttr",
    "PendingFlagAttr",
    "UiWidgetFactories",
]

_UNSET: Any = object()


@dataclass(frozen=True, slots=True)
class UiWidgetFactories:
    """Explicit UI widget and startup seams injected into ``MainWindow`` (no modal/dialog DI)."""

    histogram_widget_cls: Callable[..., Any] | None = None
    histogram_control_cls: Callable[..., Any] | None = None
    log_console_cls: Callable[..., Any] | None = None
    enable_vimba_startup: bool = True
    enable_lazy_init_timer: bool = True


class InitTaskRegistry:
    """Public read/tracking facade around active deferred hardware initialization tasks."""

    def __init__(self) -> None:
        self._tasks: set[TaskRunner] = set()

    @property
    def backing_set(self) -> set[TaskRunner]:
        """Return the underlying task set for compatibility shims during staged extraction."""
        return self._tasks

    @property
    def has_active(self) -> bool:
        return bool(self._tasks)

    @property
    def count(self) -> int:
        return len(self._tasks)

    def add(self, task: TaskRunner) -> None:
        self._tasks.add(task)

    def discard(self, task: object) -> None:
        cast(set[object], self._tasks).discard(task)

    def remove(self, task: object) -> None:
        cast(set[object], self._tasks).remove(task)

    def clear(self) -> None:
        self._tasks.clear()

    def contains(self, task: object) -> bool:
        return task in self._tasks

    def snapshot(self) -> tuple[TaskRunner, ...]:
        return tuple(self._tasks)


class CT400SafeStateHandle:
    """Plain non-``QObject`` lock-protected mirror for cross-thread emergency laser safe-state.

    Safe to invoke from ``sys.excepthook``, ``threading.excepthook``, ``atexit``, or
    ``aboutToQuit`` on any thread: never touches Qt widgets or ``QObject`` wrappers.
    """

    def __init__(
        self,
        *,
        shutdown_coordinator: ShutdownCoordinator,
        scan_defaults: ScanDefaults,
    ) -> None:
        self._shutdown_coordinator = shutdown_coordinator
        self._state_lock = threading.Lock()
        self._emergency_lock = threading.Lock()
        self._device: AbstractCT400 | None = None
        self._cleanup_laser_input: LaserInput | None = None
        self._connection_configured: bool = False
        self._is_connected_state: bool = False
        self._scan_defaults: ScanDefaults = scan_defaults

    @property
    def lock(self) -> threading.Lock:
        """Non-blocking mutual-exclusion lock guarding emergency disable execution."""
        return self._emergency_lock

    def sync_state(
        self,
        *,
        device: Any = _UNSET,
        cleanup_laser_input: Any = _UNSET,
        connection_configured: Any = _UNSET,
        is_connected_state: Any = _UNSET,
        scan_defaults: Any = _UNSET,
    ) -> None:
        """Atomically mirror one or more CT400 safe-state fields."""
        with self._state_lock:
            if device is not _UNSET:
                self._device = device
            if cleanup_laser_input is not _UNSET:
                self._cleanup_laser_input = cleanup_laser_input
            if connection_configured is not _UNSET:
                self._connection_configured = bool(connection_configured)
            if is_connected_state is not _UNSET:
                self._is_connected_state = bool(is_connected_state)
            if scan_defaults is not _UNSET:
                self._scan_defaults = scan_defaults

    def snapshot(
        self,
    ) -> tuple[AbstractCT400 | None, LaserInput | None, bool, bool, ScanDefaults]:
        """Return an atomic tuple of mirrored safe-state fields."""
        with self._state_lock:
            return (
                self._device,
                self._cleanup_laser_input,
                self._connection_configured,
                self._is_connected_state,
                self._scan_defaults,
            )

    def reset(self, *, scan_defaults: ScanDefaults | None = None) -> None:
        """Clear mirrored device/connection fields for test reuse."""
        with self._state_lock:
            self._device = None
            self._cleanup_laser_input = None
            self._connection_configured = False
            self._is_connected_state = False
            if scan_defaults is not None:
                self._scan_defaults = scan_defaults

    def emergency_disable_laser(self) -> bool:
        """Best-effort, widget-free laser safe-state disable for abnormal exits or crashes."""
        if not self._shutdown_coordinator.can_run_emergency_safe_state:
            return False
        if not self._emergency_lock.acquire(blocking=False):
            logger.warning("Emergency hardware safe-state cleanup already in progress; skipping duplicate call.")
            return False
        try:
            return self._run_emergency_disable_locked()
        except Exception:
            logger.exception("Emergency hardware safe-state CT400 laser disable failed.")
            return False
        finally:
            self._emergency_lock.release()

    def _run_emergency_disable_locked(self) -> bool:
        if not self._shutdown_coordinator.can_run_emergency_safe_state:
            return False
        device, laser_input, configured, connected, scan_defaults = self.snapshot()
        if device is None or not is_non_simulated_ct400(device):
            return False
        if not (connected or configured):
            return False
        if hasattr(device, "handle") and getattr(device, "handle", None) is None:
            return False
        if laser_input is None:
            logger.critical(
                "Emergency hardware safe-state: CT400 laser input is unknown; "
                "verify laser emission manually using the laboratory safe-state procedure."
            )
            return False
        disable_params = resolve_safe_disable_parameters(scan_defaults)
        device.cmd_laser(
            laser_input=laser_input,
            enable=Enable.DISABLE,
            wavelength=disable_params.wavelength_nm,
            power=disable_params.power_mw,
        )
        logger.warning(
            "Emergency hardware safe-state disabled CT400 input %s at %.3f nm / %.3f mW.",
            laser_input.name,
            disable_params.wavelength_nm,
            disable_params.power_mw,
        )
        return True


EmergencySafeStateCoordinator = CT400SafeStateHandle


@dataclass(slots=True)
class AppServices:
    """Plain-Python dependency container shared across ``MainWindow`` and ``ui/shell/`` controllers."""

    config: AppConfig
    settings: AppSettings
    device_lease_registry: DeviceLeaseRegistry
    synchronized_owner_leases: SynchronizedOwnerLeases
    shutdown_coordinator: ShutdownCoordinator
    factories: UiWidgetFactories
    init_tasks: InitTaskRegistry
    ct400_safe_state: CT400SafeStateHandle

    @classmethod
    def create(
        cls,
        config: AppConfig,
        *,
        settings: AppSettings | None = None,
        factories: UiWidgetFactories | None = None,
        shutdown_coordinator: ShutdownCoordinator | None = None,
        device_lease_registry: DeviceLeaseRegistry | None = None,
    ) -> AppServices:
        resolved_settings = settings if settings is not None else AppSettings()
        resolved_factories = factories if factories is not None else UiWidgetFactories()
        resolved_shutdown = shutdown_coordinator if shutdown_coordinator is not None else ShutdownCoordinator()
        resolved_leases = device_lease_registry if device_lease_registry is not None else DeviceLeaseRegistry()
        return cls(
            config=config,
            settings=resolved_settings,
            device_lease_registry=resolved_leases,
            synchronized_owner_leases=SynchronizedOwnerLeases(resolved_leases),
            shutdown_coordinator=resolved_shutdown,
            factories=resolved_factories,
            init_tasks=InitTaskRegistry(),
            ct400_safe_state=CT400SafeStateHandle(
                shutdown_coordinator=resolved_shutdown,
                scan_defaults=config.scan_defaults,
            ),
        )


class ForwardAttr[T]:
    """Typed descriptor forwarding compatibility attributes onto a shell controller or sub-object."""

    def __init__(self, path: str, attr: str, *, read_only: bool = False) -> None:
        self._parts = tuple(path.split("."))
        self._attr = attr
        self._read_only = read_only

    def _resolve_owner(self, obj: Any) -> Any:
        owner = obj
        for part in self._parts:
            owner = getattr(owner, part)
        return owner

    @overload
    def __get__(self, obj: None, owner: type) -> ForwardAttr[T]: ...

    @overload
    def __get__(self, obj: Any, owner: type) -> T: ...

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        return self if obj is None else getattr(self._resolve_owner(obj), self._attr)

    def __set__(self, obj: Any, value: T) -> None:
        if self._read_only:
            raise AttributeError(f"Attribute {self._attr!r} is read-only")
        setattr(self._resolve_owner(obj), self._attr, value)


class ForwardMethod:
    """Non-data descriptor forwarding compatibility methods onto a shell controller (monkeypatch-friendly)."""

    def __init__(self, path: str, method: str) -> None:
        self._parts = tuple(path.split("."))
        self._method = method

    def _resolve_owner(self, obj: Any) -> Any:
        owner = obj
        for part in self._parts:
            owner = getattr(owner, part)
        return owner

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        return self if obj is None else getattr(self._resolve_owner(obj), self._method)

    def __call__(self, obj: Any, *args: Any, **kwargs: Any) -> Any:
        return getattr(self._resolve_owner(obj), self._method)(*args, **kwargs)


class Ct400FsmAttr[T]:
    """Typed descriptor forwarding CT400 FSM fields with safe-state mirror synchronization."""

    def __init__(self, target: str, field_name: str) -> None:
        self._target = target
        self._field_name = field_name

    @overload
    def __get__(self, obj: None, owner: type) -> Ct400FsmAttr[T]: ...

    @overload
    def __get__(self, obj: Any, owner: type) -> T: ...

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        return self if obj is None else getattr(obj, self._target).get_fsm_field(self._field_name)

    def __set__(self, obj: Any, value: T) -> None:
        getattr(obj, self._target).set_fsm_field(self._field_name, value)


class PendingFlagAttr:
    """Typed descriptor forwarding one ``PendingCloseFlag`` onto ``ShutdownCoordinator``."""

    def __init__(self, flag: PendingCloseFlag) -> None:
        self._flag = flag

    @overload
    def __get__(self, obj: None, owner: type) -> PendingFlagAttr: ...

    @overload
    def __get__(self, obj: Any, owner: type) -> bool: ...

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        return self if obj is None else obj.shutdown_coordinator.is_pending(self._flag)

    def __set__(self, obj: Any, value: bool) -> None:
        obj.shutdown_coordinator.set_pending(self._flag, bool(value))


class LazyTabAttr[T]:
    """Typed descriptor materializing a deferred tab on first access."""

    def __init__(self, target: str, index: int, attr: str) -> None:
        self._target = target
        self._index = index
        self._attr = attr

    @overload
    def __get__(self, obj: None, owner: type) -> LazyTabAttr[T]: ...

    @overload
    def __get__(self, obj: Any, owner: type) -> T: ...

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        if obj is None:
            return self
        registry = getattr(obj, self._target)
        registry.ensure_tab(self._index)
        value = getattr(registry, self._attr)
        assert value is not None
        return value

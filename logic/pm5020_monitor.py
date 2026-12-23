"""Serialized PM5020 monitoring worker and display-unit helpers."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence

from PySide6.QtCore import QTimer, Signal, Slot

from hardware.dummy_pm5020 import DummyPM5020
from hardware.interfaces import AbstractPM5020
from hardware.pm5020_types import BurstAcquisitionConfig, ChannelConfig, PM5020State, PowerChannel, coerce_power_channel
from logic import device_lease_registry as _dlr
from logic import pm5020_sync_handoff as _h
from logic.pm5020_units import DISPLAY_UNITS, ConfigurationRequest, convert_power, format_power
from logic.task_runner import BaseWorker

logger = logging.getLogger("LabApp.pm5020_monitor")
__all__ = ["DISPLAY_UNITS", "ConfigurationRequest", "PM5020MonitorWorker", "convert_power", "format_power"]


class _UnsetType:
    pass


_UNSET = _UnsetType()


class PM5020MonitorWorker(BaseWorker):
    """Long-lived service worker; the backend is created and used only in its thread."""

    instrument_state = Signal(object)
    activity_state = Signal(str)
    connection_generation_changed = Signal(int)
    reading_ready = Signal(object, float)
    error_occurred = Signal(str)
    shutdown_complete = Signal()
    configuration_result = Signal(int, int, int, bool, str)
    monitoring_started = Signal(int, int)
    monitor_interval_result = Signal(int, int, int, bool, str)
    synchronized_quiesced = Signal(int, int, bool, str)
    synchronized_armed = Signal(int, int, bool, str)
    synchronized_data = Signal(int, int, object, str)
    synchronized_cleaned = Signal(int, int, bool, str)
    recovery_completed = Signal(int, bool, str)

    def __init__(
        self,
        *,
        physical_factory: Callable[[], AbstractPM5020] | None = None,
        simulator_factory: Callable[[], AbstractPM5020] = DummyPM5020,
        wrapper_path: str | None = None,
        dll_path: str | None = None,
        wrapper_sha256: str | None = None,
        lease_registry: _dlr.DeviceLeaseRegistry | None = None,
    ) -> None:
        super().__init__()
        self._physical_factory, self._simulator_factory = physical_factory, simulator_factory
        self._wrapper_path, self._dll_path, self._wrapper_sha256 = wrapper_path, dll_path, wrapper_sha256
        self._lease_registry = lease_registry if lease_registry is not None else _dlr.DeviceLeaseRegistry()
        self._connection_lease: _dlr.DeviceLease | None = None
        self._backend: AbstractPM5020 | None = None
        self._timer: QTimer | None = None
        self._monitoring = self._paused = self._poll_in_progress = False
        self._monitor_started_at, self._channels = 0.0, (PowerChannel.CH1, PowerChannel.CH2)
        self._connection_generation, self._monitor_session_id, self.sync_handoff = 0, 0, _h.PM5020SyncHandoff()

    @property
    def lease_registry(self) -> _dlr.DeviceLeaseRegistry:
        return self._lease_registry

    @property
    def connection_generation(self) -> int:
        return self._connection_generation

    @property
    def backend(self) -> AbstractPM5020 | None:
        return self._backend

    @property
    def poll_timer(self) -> QTimer | None:
        return self._timer

    def set_backend_factories(
        self,
        *,
        simulator_factory: Callable[[], AbstractPM5020] | _UnsetType = _UNSET,
        physical_factory: Callable[[], AbstractPM5020] | None | _UnsetType = _UNSET,
    ) -> None:
        """Override simulator and/or physical PM5020 backend factories before connecting."""
        if not isinstance(simulator_factory, _UnsetType):
            self._simulator_factory = simulator_factory
        if not isinstance(physical_factory, _UnsetType):
            self._physical_factory = physical_factory

    @property
    def has_synchronized_state(self) -> bool:
        """Whether the owner thread still retains any synchronized token, lease, or backend."""
        return bool(
            self.sync_handoff.token is not None or self.sync_handoff.lease is not None or self._backend is not None
        )

    def allow_simulated_sync(self) -> None:
        """Configured before QThread startup; never authorizes a physical PM5020."""
        if self._timer is not None or self._backend is not None:
            raise RuntimeError("Synchronized mode must be configured before worker startup")
        self.sync_handoff.allow_simulation()

    @Slot(int, int)
    def quiesce_for_synchronized(self, token: int, generation: int) -> None:
        """Queued on the PM owner thread: stop/drain, close and release monitor lease."""
        ctx = _h.SyncQuiesceContext(
            self._connection_generation,
            self._backend,
            self._stop_timer,
            lambda: self._poll_in_progress,
            self._release_connection_lease,
        )
        res = self.sync_handoff.quiesce(token, generation, ctx)
        if res.ok:
            self._backend = None
            self._emit_state("Disconnected")
            self.synchronized_quiesced.emit(token, generation, True, "")
            return
        if res.quarantine_message:
            _h.mark_leases_uncertain(self._lease_registry, self._connection_lease, None, res.quarantine_message)
            self._emit_state()
            self.error_occurred.emit(res.quarantine_message)
        self.synchronized_quiesced.emit(token, generation, False, res.error)

    @Slot(int, int, object, object)
    @Slot(int, int, object, object, object)
    def arm_synchronized(
        self,
        token: int,
        generation: int,
        lease: _dlr.DeviceLease,
        config: BurstAcquisitionConfig,
        channel_configs: Sequence[tuple[PowerChannel, ChannelConfig]] = (),
    ) -> None:
        """Arm ONLY the DummyPM5020 on the permanent PM owner QThread."""
        req = _h.SyncArmRequest(
            lease, config, channel_configs, self._lease_registry, self._simulator_factory, self._backend
        )
        res = self.sync_handoff.arm(token, generation, req)
        if res.backend_assigned:
            self._backend = res.backend
        if res.ok:
            self._publish_state()
        self.synchronized_armed.emit(token, generation, res.ok, res.error)

    @Slot(int, int, int)
    def deliver_synchronized_triggers(self, token: int, generation: int, pulse_count: int) -> None:
        """Deliver simulated CT400 trigger pulses on the PM owner thread while ARMED."""
        self.sync_handoff.deliver_triggers(
            token, generation, pulse_count, backend=self._backend, lease_registry=self._lease_registry
        )

    @Slot(int, int)
    def retrieve_synchronized(self, token: int, generation: int) -> None:
        res = self.sync_handoff.retrieve(token, generation, backend=self._backend, lease_registry=self._lease_registry)
        self.synchronized_data.emit(token, generation, res.data, res.error)

    @Slot(int, int)
    def cleanup_synchronized(self, token: int, generation: int) -> None:
        res = self.sync_handoff.cleanup(token, generation, backend=self._backend, stop_timer=self._stop_timer)
        if res is None:
            return
        if res.ok:
            self._backend = None
            self._emit_state("Disconnected")
        self.synchronized_cleaned.emit(token, generation, res.ok, res.error)

    @Slot(bool)
    def recover_synchronized(self, operator_confirmed: bool) -> None:
        """Clear wedged synchronized PM state on the owner thread after operator confirmation."""
        if self.sync_handoff.recover(operator_confirmed, backend=self._backend, stop_timer=self._stop_timer):
            self._backend = None
            self._emit_state("Disconnected")

    def bind_lease_registry(self, registry: _dlr.DeviceLeaseRegistry) -> None:
        """Bind MainWindow registry before starting this owner thread."""
        if self._backend is not None or self._timer is not None or self._connection_lease is not None:
            raise RuntimeError("Cannot change registry after PM5020 worker initialization")
        self._lease_registry = registry

    def _release_connection_lease(self) -> None:
        if self._connection_lease is not None:
            self._lease_registry.release(self._connection_lease, operations_complete=True)
            self._connection_lease = None

    def pm5020_lease_snapshot(self) -> _dlr.ResourceSnapshot | None:
        """Return the current immutable PM5020 lease snapshot without device I/O."""
        return self._lease_registry.snapshot_for(_dlr.DeviceResource.PM5020)

    def _is_quarantined(self) -> bool:
        return _h.quarantine_reason_from_snapshot(self.pm5020_lease_snapshot()) is not None

    def _recovery_or_disconnected(self) -> str:
        return "Recovery required" if (self._connected() or self._is_quarantined()) else "Disconnected"

    @Slot()
    def initialize(self) -> None:
        self._timer = QTimer(self)
        self._timer.setSingleShot(False)
        self._timer.timeout.connect(self._poll)
        self.instrument_state.emit(PM5020State.DISCONNECTED)
        self.activity_state.emit(self._recovery_or_disconnected())

    def _reject_connect_request(self, message: str, *, announce_connecting: bool = True) -> None:
        if announce_connecting:
            self.activity_state.emit("Connecting")
        self._emit_state()
        self.error_occurred.emit(message)

    def _connect_selected_backend(self, mode: str, resource_name: str) -> None:
        if mode == "Simulator":
            self._backend = self._simulator_factory()
            self._backend.connect(None)
            return
        if self._physical_factory is not None:
            self._backend = self._physical_factory()
        else:
            from hardware.pm5020 import TLPMXPM5020

            self._backend = TLPMXPM5020(
                wrapper_path=self._wrapper_path, dll_path=self._dll_path, wrapper_sha256=self._wrapper_sha256
            )
        self._backend.connect(resource_name.strip())

    def _handle_connect_failure(self, exc: Exception) -> None:
        logger.error("PM5020 connection failed", exc_info=exc)
        msg = f"PM5020 connection failed: {exc}"
        self._connection_lease = _h.reconcile_monitor_leases_after_close(
            self._lease_registry,
            self._connection_lease,
            None,
            self._connected,
            (msg, "PM5020 connection state could not be verified"),
        )
        state = PM5020State.DISCONNECTED if self._backend is None else self._backend.state
        self._emit_state(
            "Recovery required" if (state is PM5020State.ERROR or self._is_quarantined()) else "Disconnected"
        )
        self.error_occurred.emit(msg)

    @Slot(str, str, int)
    def connect_instrument(self, mode: str, resource_name: str, generation: int) -> None:
        if rej := _h.validate_pm5020_connect_request(
            self.sync_handoff.token is not None, self._connected(), mode, resource_name
        ):
            self._reject_connect_request(rej[0], announce_connecting=rej[1])
            return
        self.activity_state.emit("Connecting")
        try:
            if self._is_quarantined():
                raise _dlr.DeviceRecoveryRequired("PM5020 is quarantined until explicit recovery")
            if self._connection_lease is None:
                self._connection_lease = self._lease_registry.acquire(
                    "pm5020-owner-worker", (_dlr.DeviceResource.PM5020,)
                )
            self._connect_selected_backend(mode, resource_name)
            self._connection_generation = generation
            self.connection_generation_changed.emit(generation)
            self._emit_state("Connected / idle")
        except Exception as exc:  # noqa: BLE001 - vendor wrappers may raise arbitrary exceptions.
            self._handle_connect_failure(exc)

    @Slot(object)
    def configure_channels(self, request: ConfigurationRequest) -> None:
        if self.sync_handoff.token is not None or request.generation != self._connection_generation:
            return
        if (backend := self._ready_backend()) is None:
            self.configuration_result.emit(
                request.generation, request.request_id, request.settings_revision, False, "PM5020 is not ready."
            )
            return
        if (err := _h.apply_monitor_channel_configs(backend, request.channel_configs, self._publish_state)) is not None:
            self._publish_state()
            self.configuration_result.emit(
                request.generation, request.request_id, request.settings_revision, False, err
            )
            self.error_occurred.emit(f"Channel configuration failed: {err}")
            return
        self.activity_state.emit("Connected / idle")
        self.configuration_result.emit(request.generation, request.request_id, request.settings_revision, True, "")

    @Slot(object)
    def set_channels(self, channels: Sequence[PowerChannel]) -> None:
        if self.sync_handoff.token is None:
            self._channels = tuple(coerce_power_channel(channel) for channel in channels)

    def _begin_polling(self, interval_ms: int, *, emit_started: bool) -> None:
        assert self._timer is not None
        self._timer.start(max(250, min(5000, int(interval_ms))))
        if emit_started:
            self.monitoring_started.emit(self._connection_generation, self._monitor_session_id)
        self.activity_state.emit("Monitoring")
        self._poll()

    @Slot(int)
    def start_monitoring(self, interval_ms: int) -> None:
        if self.sync_handoff.token is not None or self._ready_backend() is None or self._timer is None:
            return
        if not self._channels:
            self.error_occurred.emit("Enable at least one channel for monitoring.")
            return
        self._monitoring, self._paused = True, False
        self._monitor_started_at, self._monitor_session_id = time.monotonic(), self._monitor_session_id + 1
        self._begin_polling(interval_ms, emit_started=True)

    @Slot()
    def pause_monitoring(self) -> None:
        if self.sync_handoff.token is None and self._monitoring and self._timer is not None:
            self._timer.stop()
            self._paused = True
            self.activity_state.emit("Paused")

    @Slot(int)
    def resume_monitoring(self, interval_ms: int) -> None:
        if self.sync_handoff.token is not None or not self._monitoring or not self._paused or self._timer is None:
            return
        if self._ready_backend() is not None:
            self._paused = False
            self._begin_polling(interval_ms, emit_started=False)

    @Slot(int, int, int, int)
    def update_monitor_interval(self, generation: int, session_id: int, request_id: int, interval_ms: int) -> None:
        """Update the active worker timer without restarting its monitoring session."""
        if self.sync_handoff.token is not None:
            return
        same = (generation, session_id) == (self._connection_generation, self._monitor_session_id)
        live = same and self._monitoring and not self._paused and self._timer is not None
        if (
            err := _h.validate_monitor_interval_update(
                interval_ms=interval_ms, is_session_active=lambda: live and self._ready_backend() is not None
            )
        ) is not None:
            self.monitor_interval_result.emit(generation, session_id, request_id, False, err)
            return
        assert self._timer is not None
        self._timer.setInterval(interval_ms)
        self.monitor_interval_result.emit(generation, session_id, request_id, True, "")

    @Slot()
    def stop_monitoring(self) -> None:
        if self.sync_handoff.token is None:
            self._stop_timer()
            self.activity_state.emit(_h.activity_for_pm5020_state(self._backend, quarantined=self._is_quarantined()))

    @Slot(int)
    def disconnect_instrument(self, generation: int) -> None:
        if self.sync_handoff.token is not None:
            return
        self._connection_generation = generation
        self._stop_timer()
        if self._backend is not None:
            self.activity_state.emit("Disconnecting")
        self._connection_lease, close_err = _h.close_and_reconcile_monitor_backend(
            self._backend, self._lease_registry, self._connection_lease, None, _h.CLOSE_FOR_DISCONNECT
        )
        self.connection_generation_changed.emit(generation)
        self._emit_state(self._recovery_or_disconnected())
        err = close_err if close_err is not None else _h.quarantine_reason_from_snapshot(self.pm5020_lease_snapshot())
        if err is not None:
            self.error_occurred.emit(err)

    def _emit_recovery_done(self, generation: int, ok: bool, message: str, *, emit_error: bool = False) -> None:
        self.recovery_completed.emit(generation, ok, message)
        if emit_error:
            self.error_occurred.emit(message)

    @Slot(int, bool)
    def confirm_operator_recovery(self, generation: int, operator_confirmed: bool) -> None:
        """Clear a quarantined PM5020 owner lease ONLY after explicit operator confirmation."""
        if self.sync_handoff.token is None and operator_confirmed is True:
            self._stop_timer()
        snap = None if self._connection_lease is not None else self.pm5020_lease_snapshot()
        if rej := _h.validate_operator_recovery_request(
            self.sync_handoff.token is not None, operator_confirmed, self._connection_lease is not None, snap
        ):
            self._emit_recovery_done(generation, False, rej[0], emit_error=rej[1])
            return
        assert self._connection_lease is not None
        self.activity_state.emit("Disconnecting")
        if (
            err := _h.execute_operator_recovery(self._backend, self._connection_lease, self._lease_registry)
        ) is not None:
            self._emit_state(self._recovery_or_disconnected())
            self._emit_recovery_done(generation, False, err, emit_error=True)
            return
        self._connection_lease = self._backend = None
        self._connection_generation = generation
        self.connection_generation_changed.emit(generation)
        self._emit_state("Disconnected")
        self._emit_recovery_done(generation, True, "")

    @Slot()
    def shutdown(self) -> None:
        if self.sync_handoff.token is not None:
            self.cleanup_synchronized(self.sync_handoff.token, self.sync_handoff.generation)
        self._stop_timer()
        self._connection_lease, _ = _h.close_and_reconcile_monitor_backend(
            self._backend,
            self._lease_registry,
            self._connection_lease,
            self.sync_handoff.lease,
            _h.CLOSE_FOR_SHUTDOWN,
        )
        self._publish_state()
        self.shutdown_complete.emit()
        self.finished.emit()

    @Slot()
    def _poll(self) -> None:
        if self._poll_in_progress or not self._monitoring or self._paused or (backend := self._ready_backend()) is None:
            return
        self._poll_in_progress = True
        self.activity_state.emit("Busy with acquisition")
        try:
            active_cb = lambda: self._monitoring and not self._paused
            read_cb = lambda r: (
                self.reading_ready.emit(r, time.monotonic() - self._monitor_started_at),
                self._publish_state(),
            )
            if (
                err := _h.poll_monitor_channels(backend, self._channels, is_active=active_cb, on_reading=read_cb)
            ) is not None:
                self._stop_timer()
                self._publish_state()
                if backend.state is not PM5020State.ERROR and not self._is_quarantined():
                    self.activity_state.emit("Connected / idle")
                self.error_occurred.emit(f"PM5020 measurement failed: {err}")
            elif self._monitoring and not self._paused:
                self.activity_state.emit("Monitoring")
        finally:
            self._poll_in_progress = False

    def _ready_backend(self) -> AbstractPM5020 | None:
        err = _h.check_monitor_backend_access(self._connection_lease is not None, self._is_quarantined(), self._backend)
        if err is not None:
            self.error_occurred.emit(err)
            return None
        assert self._backend is not None
        self._publish_state()
        if not self._backend.is_ready:
            self._stop_timer()
            self.activity_state.emit("Recovery required" if self._backend.state is PM5020State.ERROR else "Busy")
            if self._backend.state is PM5020State.ERROR:
                self.error_occurred.emit("The PM5020 requires recovery. Disconnect it, then reconnect deliberately.")
            return None
        return self._backend

    def _connected(self) -> bool:
        return self._backend is not None and self._backend.is_connected()

    def _stop_timer(self) -> None:
        self._monitoring = self._paused = False
        if self._timer is not None:
            self._timer.stop()

    def _emit_state(self, activity: str | None = None) -> None:
        self._publish_state()
        self.activity_state.emit(
            activity or _h.activity_for_pm5020_state(self._backend, quarantined=self._is_quarantined())
        )

    def _publish_state(self) -> None:
        state = PM5020State.DISCONNECTED if self._backend is None else self._backend.state
        self.instrument_state.emit(state)
        if state is PM5020State.ERROR:
            self._stop_timer()
            self.activity_state.emit("Recovery required")

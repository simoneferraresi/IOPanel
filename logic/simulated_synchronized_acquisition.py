"""M4-E1: supervised-design synchronized coordinator, *simulators only*.

Refuses physical drivers (``CT400`` and ``TLPMXPM5020``) until Gate Q2-E passes.
No Qt, Thorlabs DLL, CT400 DLL, or EDFA operations are performed here.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Event, Lock
from typing import Unpack

from hardware.ct400_types import Enable
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.interfaces import AbstractCT400, AbstractPM5020
from hardware.pm5020_types import BurstAcquisitionConfig, ChannelConfig, PM5020State, PowerChannel
from logic import sync_types as _st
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
from logic.trigger_sync_alignment import DEFAULT_TICK_STEP_RELATIVE_TOLERANCE, align_ct400_burst, parse_ct400_sync_text

logger = logging.getLogger("LabApp.SimulatedSync")
_CT400_GATE_MSG = "Physical CT400 hardware is hard-gated off until Gate Q2-E qualification passes"


def disable_ct400_laser_safe_state(ct400: AbstractCT400, settings: SimulatedSyncSettings) -> None:
    """Command CT400 laser DISABLE using the configured safe-state parameters."""
    if _st.is_forbidden_physical_driver(ct400):
        raise TypeError(_CT400_GATE_MSG)
    ct400.cmd_laser(
        laser_input=settings.laser_input,
        enable=Enable.DISABLE,
        wavelength=settings.effective_disable_wavelength_nm,
        power=settings.effective_disable_power_mw,
    )


def configure_ct400_for_synchronized_scan(
    ct400: AbstractCT400, settings: SimulatedSyncSettings, *, disable_laser_first: bool = True
) -> None:
    """Apply hardware-safe CT400 pre-scan parking, speed, detectors, and scan bounds."""
    if _st.is_forbidden_physical_driver(ct400):
        raise TypeError(_CT400_GATE_MSG)
    if disable_laser_first:
        disable_ct400_laser_safe_state(ct400, settings)
    ct400.set_laser(
        settings.laser_input,
        Enable.ENABLE,
        settings.gpib_address,
        settings.laser_type,
        settings.effective_laser_min_wavelength_nm,
        settings.effective_laser_max_wavelength_nm,
        settings.speed_nm_s,
    )
    ct400.set_sampling_res(settings.resolution_pm)
    ct400.set_detector_array(*settings.detector_array_enables())
    ct400.set_scan(settings.laser_power_mw, settings.start_nm, settings.stop_nm)


def _set_scan_active(state: _st.CT400PhaseState, hooks: CT400ScanPhaseHooks, active: bool) -> None:
    state.scan_active = active
    if hooks.on_scan_active_changed is not None:
        hooks.on_scan_active_changed(active)


def _wait_and_read_ct400_phase(
    ct400: AbstractCT400,
    settings: SimulatedSyncSettings,
    cancel_event: Event,
    state: _st.CT400PhaseState,
    hooks: CT400ScanPhaseHooks,
) -> CT400SynchronizedPhaseResult:
    status = ct400.scan_wait_end()
    _set_scan_active(state, hooks, False)
    stop_err = hooks.await_stop_error() if hooks.await_stop_error is not None else ""
    _st.validate_ct400_scan_status(status, cancelled=cancel_event.is_set(), stop_error=stop_err)
    wl, det = ct400.get_data_points(list(settings.detectors))
    if hooks.sync_text_source is not None:
        sync_text = hooks.sync_text_source()
        emitted = ct400.last_emitted_trigger_count if isinstance(ct400, DummyCT400) else 0
    elif isinstance(ct400, DummyCT400):
        sync_text, emitted = ct400.last_sync_text, ct400.last_emitted_trigger_count
    else:
        raise SynchronizedAcquisitionError("Non-dummy CT400 requires an explicit sync_text_source")
    return _st.build_ct400_phase_result(status, wl, det, sync_text=sync_text, emitted_trigger_count=emitted)


def _cleanup_after_scan_failure(
    ct400: AbstractCT400, state: _st.CT400PhaseState, hooks: CT400ScanPhaseHooks, exc: BaseException
) -> None:
    if not state.scan_active:
        return
    try:
        (hooks.issue_stop or ct400.stop_scan)()
        ct400.scan_wait_end()
    except Exception as cleanup_exc:  # noqa: BLE001 - preserve original failure
        msg = f"CT400 stop/wait cleanup failed: {cleanup_exc}"
        _st.append_unique_error(state.cleanup_errors, msg)
        _st.attach_unique_notes(exc, (msg,))
    finally:
        _set_scan_active(state, hooks, False)


def _finalize_ct400_safe_state(
    ct400: AbstractCT400,
    settings: SimulatedSyncSettings,
    state: _st.CT400PhaseState,
    hooks: CT400ScanPhaseHooks,
    pending_exc: BaseException | None,
) -> None:
    errs = state.cleanup_errors
    if hooks.await_stop_error is not None and (stop_err := hooks.await_stop_error()):
        _st.append_unique_error(errs, f"CT400 stop_scan failed: {stop_err}")
    if (unwind := hooks.on_unwind) is not None:
        _st.run_cleanup_step(errs, "Synchronized unwind hook failed", lambda: unwind(pending_exc, errs))
    if state.sync_attempted:
        _st.run_cleanup_step(
            errs, "Could not disable CT400 sync output", lambda: ct400.set_external_synchronization(Enable.DISABLE)
        )
    if state.laser_touched:
        _st.run_cleanup_step(
            errs,
            "Could not park CT400 laser in DISABLE safe state",
            lambda: disable_ct400_laser_safe_state(ct400, settings),
        )
    if errs:
        if pending_exc is None:
            raise SynchronizedAcquisitionError("; ".join(errs))
        _st.attach_unique_notes(pending_exc, errs)


def _run_ct400_synchronized_phase(
    ct400: AbstractCT400,
    settings: SimulatedSyncSettings,
    *,
    cancel_event: Event,
    hooks: CT400ScanPhaseHooks,
    cleanup_errors: list[str] | None = None,
) -> CT400SynchronizedPhaseResult:
    """Unified CT400 synchronized scan state machine shared by M4-E1 and M4-E2B."""
    if _st.is_forbidden_physical_driver(ct400):
        raise TypeError(_CT400_GATE_MSG)
    state = _st.CT400PhaseState(cleanup_errors=cleanup_errors if cleanup_errors is not None else [])
    pending_exc: BaseException | None = None
    try:
        _st.check_not_cancelled(cancel_event, "Cancelled before CT400 configuration")
        state.laser_touched = True
        configure_ct400_for_synchronized_scan(ct400, settings, disable_laser_first=True)
        if hooks.before_sync_enable is not None:
            hooks.before_sync_enable()
        _st.check_not_cancelled(cancel_event, "Cancelled before CT400 sync enable")
        state.sync_attempted = True
        ct400.set_external_synchronization(Enable.ENABLE)
        _st.check_not_cancelled(cancel_event, "Cancelled before CT400 scan")
        ct400.start_scan()
        _set_scan_active(state, hooks, True)
        if cancel_event.is_set():
            (hooks.issue_stop or ct400.stop_scan)()
        phase_result = _wait_and_read_ct400_phase(ct400, settings, cancel_event, state, hooks)
        if hooks.after_ct400_data is not None:
            hooks.after_ct400_data(phase_result)
        return phase_result
    except BaseException as exc:
        pending_exc = exc
        _cleanup_after_scan_failure(ct400, state, hooks, exc)
        raise
    finally:
        _finalize_ct400_safe_state(ct400, settings, state, hooks, pending_exc)


def execute_ct400_synchronized_scan(
    ct400: AbstractCT400,
    settings: SimulatedSyncSettings,
    *,
    cancel_event: Event,
    hooks: CT400ScanPhaseHooks | None = None,
    **legacy_hooks: Unpack[_st.LegacyScanPhaseHooks],
) -> tuple[CT400SynchronizedPhaseResult | None, str, bool]:
    """Run one CT400 synchronized scan phase using strictly ``AbstractCT400`` public methods."""
    if _st.is_forbidden_physical_driver(ct400):
        raise TypeError(_CT400_GATE_MSG)
    resolved_hooks = _st.resolve_scan_phase_hooks(hooks, legacy_hooks)
    cleanup_errors: list[str] = []
    try:
        result = _run_ct400_synchronized_phase(
            ct400, settings, cancel_event=cancel_event, hooks=resolved_hooks, cleanup_errors=cleanup_errors
        )
    except Exception as exc:  # noqa: BLE001 - retain partial native outcome as a failed run.
        return None, _st.format_phase_failure_message(exc, cleanup_errors), bool(cleanup_errors)
    return result, "", False


class _AbstractSynchronizedCoordinator:
    """Hardware-safe synchronized acquisition state machine over AbstractCT400 + AbstractPM5020."""

    def __init__(
        self,
        ct400: AbstractCT400,
        pm5020: AbstractPM5020,
        sync_text_source: Callable[[], str] | None = None,
        *,
        settings: SimulatedSyncSettings | None = None,
        burst_config: BurstAcquisitionConfig | None = None,
        max_tick_step_relative_deviation: float | None = DEFAULT_TICK_STEP_RELATIVE_TOLERANCE,
    ) -> None:
        if _st.is_forbidden_physical_driver(ct400) or _st.is_forbidden_physical_driver(pm5020):
            raise TypeError("Physical CT400/PM5020 hardware is hard-gated off until Gate Q2-E qualification passes")
        if not isinstance(ct400, AbstractCT400) or not isinstance(pm5020, AbstractPM5020):
            raise TypeError("Synchronized coordinator requires AbstractCT400 and AbstractPM5020 instances")
        if sync_text_source is not None and not callable(sync_text_source):
            raise TypeError("sync_text_source must supply archived-format CT400 sync text")
        if sync_text_source is None and not isinstance(ct400, DummyCT400):
            raise TypeError("sync_text_source is required when ct400 is not DummyCT400")
        self._ct, self._pm, self._sync_text_source = ct400, pm5020, sync_text_source
        self.settings, self.burst_config = settings or SimulatedSyncSettings(), burst_config or BurstAcquisitionConfig()
        self.max_tick_step_relative_deviation = max_tick_step_relative_deviation
        self._run_lock, self._stop_guard = Lock(), OneShotScanStopGuard(self._ct.stop_scan)
        self.quarantine_required, self.quarantine_reason = False, ""

    def cancel(self) -> None:
        """Request cancellation safely using one-shot guarded ``AbstractCT400.stop_scan()``."""
        self._stop_guard.cancel()

    def _arm_pm5020_and_couple_triggers(self, listener_attached: list[bool]) -> None:
        _st.check_not_cancelled(self._stop_guard.cancel_event, "Cancelled before PM5020 configuration")
        self._pm.configure_burst(self.burst_config)
        _st.check_not_cancelled(self._stop_guard.cancel_event, "Cancelled before PM5020 arming")
        self._pm.start_burst()
        if self._pm.state is not PM5020State.ARMED:
            raise SynchronizedAcquisitionError("PM5020 did not enter ARMED state")
        _st.check_not_cancelled(self._stop_guard.cancel_event, "Cancelled before CT400 sync enable")
        if self._sync_text_source is None and isinstance(self._ct, DummyCT400) and isinstance(self._pm, DummyPM5020):
            self._ct.set_trigger_listener(self._pm.receive_simulated_triggers)
            listener_attached[0] = True

    def _retrieve_and_build_capture(self, phase: CT400SynchronizedPhaseResult) -> SimulatedSynchronizedCapture:
        pulses = parse_ct400_sync_text(phase.sync_text)
        burst = self._pm.retrieve_burst(cancel_event=self._stop_guard.cancel_event)
        _st.check_not_cancelled(self._stop_guard.cancel_event, "Cancelled during PM5020 retrieval")
        aligned = align_ct400_burst(
            pulses, burst, index_base=0, max_tick_step_relative_deviation=self.max_tick_step_relative_deviation
        )
        pm_cfg: tuple[tuple[PowerChannel, ChannelConfig], ...] = (
            tuple(sorted(self._pm.channel_configs.items(), key=lambda i: i[0].value))
            if isinstance(self._pm, DummyPM5020)
            else ()
        )
        meta = _st.CaptureAssemblyMetadata(
            datetime.now(UTC),
            bool(self._ct.is_simulated and self._pm.is_simulated),
            self.burst_config,
            pm_cfg,
            self.max_tick_step_relative_deviation,
        )
        return SimulatedSynchronizedCapture.from_phase_result(
            self.settings, phase, pm_burst=burst, pulses=pulses, aligned=aligned, metadata=meta
        )

    def _unwind_pm5020_and_listener(
        self, listener_attached: bool, pending_exc: BaseException | None, cleanup_errors: list[str]
    ) -> None:
        self._stop_guard.end_run()
        if listener_attached and isinstance(ct := self._ct, DummyCT400):
            _st.run_cleanup_step(
                cleanup_errors,
                "Could not detach CT400 simulated trigger listener",
                lambda: ct.set_trigger_listener(None),
            )
        if self._pm.state in (PM5020State.ARMED, PM5020State.RETRIEVING, PM5020State.ERROR):
            try:
                self._pm.close()
            except Exception as cleanup_exc:  # noqa: BLE001 - cleanup must preserve original failure
                msg = f"PM5020 recovery close failed: {cleanup_exc}"
                _st.append_unique_error(cleanup_errors, msg)
                if pending_exc is not None:
                    _st.attach_unique_notes(pending_exc, (msg,))

    def run(self) -> SimulatedSynchronizedCapture:
        """Execute synchronously; callers may run this on their own worker thread."""
        if not self._run_lock.acquire(blocking=False):
            raise SynchronizedAcquisitionError("A synchronized simulated acquisition is already running")
        self._stop_guard.begin_run()
        self.quarantine_required, self.quarantine_reason = False, ""
        listener_attached, cleanup_errors, captured = [False], [], []
        try:
            if not self._ct.is_connected() or not self._pm.is_ready:
                raise SynchronizedAcquisitionError("Both simulators must be connected and PM5020 idle")
            hooks = CT400ScanPhaseHooks(
                lambda: self._arm_pm5020_and_couple_triggers(listener_attached),
                lambda phase: captured.append(self._retrieve_and_build_capture(phase)),
                lambda exc, errs: self._unwind_pm5020_and_listener(listener_attached[0], exc, errs),
                self._stop_guard.set_scan_active,
                self._stop_guard.issue_stop_once,
                self._stop_guard.await_stop_error,
                self._sync_text_source,
            )
            _run_ct400_synchronized_phase(
                self._ct,
                self.settings,
                cancel_event=self._stop_guard.cancel_event,
                hooks=hooks,
                cleanup_errors=cleanup_errors,
            )
            return captured[0]
        finally:
            self._stop_guard.end_run()
            if cleanup_errors:
                self.quarantine_required, self.quarantine_reason = True, "; ".join(cleanup_errors)
            self._run_lock.release()


class SimulatedSynchronizedCoordinator(_AbstractSynchronizedCoordinator):
    """Run one coordinated scan with connected *Dummy* devices exclusively."""

    def __init__(
        self,
        ct400: DummyCT400,
        pm5020: DummyPM5020,
        sync_text_source: Callable[[], str] | None = None,
        *,
        settings: SimulatedSyncSettings | None = None,
        burst_config: BurstAcquisitionConfig | None = None,
        max_tick_step_relative_deviation: float | None = DEFAULT_TICK_STEP_RELATIVE_TOLERANCE,
    ) -> None:
        if not isinstance(ct400, DummyCT400) or not isinstance(pm5020, DummyPM5020):
            raise TypeError("M4-E1 accepts DummyCT400 and DummyPM5020 only; physical hardware is prohibited")
        super().__init__(
            ct400,
            pm5020,
            sync_text_source,
            settings=settings,
            burst_config=burst_config,
            max_tick_step_relative_deviation=max_tick_step_relative_deviation,
        )


__all__ = [
    "CT400ScanPhaseHooks",
    "CT400SynchronizedPhaseResult",
    "OneShotScanStopGuard",
    "SimulatedSyncSettings",
    "SimulatedSynchronizedCapture",
    "SimulatedSynchronizedCoordinator",
    "SynchronizedAcquisitionCancelled",
    "SynchronizedAcquisitionError",
    "configure_ct400_for_synchronized_scan",
    "disable_ct400_laser_safe_state",
    "execute_ct400_synchronized_scan",
    "synthetic_ct400_sync_text",
]

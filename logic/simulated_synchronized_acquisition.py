"""M4-E1: supervised-design synchronized coordinator, *simulators only*.

This module refuses physical hardware drivers (`CT400` and `TLPMXPM5020`). It
exercises ordering, laser safe-state parking, and failure recovery before a
separate physical-ownership/timeout qualification (Gate Q2-E).
No Qt, Thorlabs DLL, CT400 DLL or EDFA operations are performed here.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Event, Lock

import numpy as np

from hardware.ct400_types import (
    CT400ScanResultKind,
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    ScanWaitResult,
)
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.interfaces import AbstractCT400, AbstractPM5020
from hardware.pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020State,
    PowerChannel,
)
from logic.trigger_sync_alignment import (
    DEFAULT_TICK_STEP_RELATIVE_TOLERANCE,
    SynchronizedBurst,
    SyncPulse,
    align_ct400_burst,
    parse_ct400_sync_text,
)

logger = logging.getLogger("LabApp.SimulatedSync")

_FORBIDDEN_PHYSICAL_DRIVERS: frozenset[tuple[str, str]] = frozenset(
    {
        ("hardware.ct400", "CT400"),
        ("hardware.pm5020", "TLPMXPM5020"),
    }
)


def _is_forbidden_physical_driver(device: object) -> bool:
    """Return True if *device* is a physical CT400 or TLPMXPM5020 driver instance."""
    return any((cls.__module__, cls.__name__) in _FORBIDDEN_PHYSICAL_DRIVERS for cls in type(device).__mro__)


def _to_readonly_float64(data: object, *, ndim: int, name: str) -> np.ndarray:
    """Convert array-like data to a read-only float64 view without unnecessary copies."""
    arr = np.asarray(data, dtype=np.float64)
    if arr.ndim != ndim:
        raise ValueError(f"{name} must be a {ndim}D float64 array, got shape {arr.shape}")
    if arr.flags.writeable:
        view = arr.view()
        view.flags.writeable = False
        return view
    return arr


class SynchronizedAcquisitionError(RuntimeError):
    """Simulated coordinated scan could not produce a valid result."""


class SynchronizedAcquisitionCancelled(SynchronizedAcquisitionError):
    """Operator cancellation; partial measurements must not be exported."""


@dataclass(frozen=True, slots=True)
class SimulatedSyncSettings:
    start_nm: float = 1545.0
    stop_nm: float = 1555.0
    speed_nm_s: int = 10
    laser_power_mw: float = 1.0
    resolution_pm: int = 50
    detectors: tuple[Detector, ...] = (Detector.DE_1,)
    laser_input: LaserInput = LaserInput.LI_1
    gpib_address: int = 10
    laser_type: LaserSource = LaserSource.LS_TunicsPlus
    laser_min_wavelength_nm: float | None = None
    laser_max_wavelength_nm: float | None = None
    safe_disable_wavelength_nm: float | None = None
    safe_disable_power_mw: float | None = None

    def __post_init__(self) -> None:
        for field_name, value in (
            ("start_nm", self.start_nm),
            ("stop_nm", self.stop_nm),
            ("laser_power_mw", self.laser_power_mw),
            ("laser_min_wavelength_nm", self.laser_min_wavelength_nm),
            ("laser_max_wavelength_nm", self.laser_max_wavelength_nm),
            ("safe_disable_wavelength_nm", self.safe_disable_wavelength_nm),
            ("safe_disable_power_mw", self.safe_disable_power_mw),
        ):
            if isinstance(value, bool):
                raise TypeError(f"{field_name} must be a finite number, not bool")
        if not (math.isfinite(self.start_nm) and math.isfinite(self.stop_nm) and 0 < self.start_nm < self.stop_nm):
            raise ValueError("A finite increasing positive wavelength range is required")
        if type(self.speed_nm_s) is not int or not 10 <= self.speed_nm_s <= 100:
            raise ValueError("CT400 speed must be an integer within 10–100 nm/s")
        if not math.isfinite(self.laser_power_mw) or not 1 <= self.laser_power_mw <= 10:
            raise ValueError("CT400 laser power must be within 1–10 mW")
        if type(self.resolution_pm) is not int or not 1 <= self.resolution_pm <= 250:
            raise ValueError("CT400 resolution must be an integer within 1–250 pm")
        if (
            not self.detectors
            or any(
                type(item) is not Detector or item not in tuple(Detector(i) for i in range(1, 5))
                for item in self.detectors
            )
            or len(set(self.detectors)) != len(self.detectors)
        ):
            raise ValueError("Select one or more unique CT400 detectors DE_1–DE_4")
        if not isinstance(self.laser_input, LaserInput):
            raise TypeError("laser_input must be a LaserInput enum value")
        if type(self.gpib_address) is not int or not 0 <= self.gpib_address <= 30:
            raise ValueError("gpib_address must be an integer within 0–30")
        if not isinstance(self.laser_type, LaserSource):
            raise TypeError("laser_type must be a LaserSource enum value")
        if self.laser_min_wavelength_nm is not None and (
            not math.isfinite(self.laser_min_wavelength_nm) or self.laser_min_wavelength_nm <= 0
        ):
            raise ValueError("laser_min_wavelength_nm must be positive and finite")
        if self.laser_max_wavelength_nm is not None and (
            not math.isfinite(self.laser_max_wavelength_nm) or self.laser_max_wavelength_nm <= 0
        ):
            raise ValueError("laser_max_wavelength_nm must be positive and finite")
        if (
            self.effective_laser_min_wavelength_nm > self.start_nm
            or self.effective_laser_max_wavelength_nm < self.stop_nm
        ):
            raise ValueError("Laser operating wavelength bounds must contain [start_nm, stop_nm]")
        if self.safe_disable_wavelength_nm is not None and (
            not math.isfinite(self.safe_disable_wavelength_nm) or self.safe_disable_wavelength_nm <= 0
        ):
            raise ValueError("safe_disable_wavelength_nm must be positive and finite")
        if self.safe_disable_power_mw is not None and (
            not math.isfinite(self.safe_disable_power_mw) or not 1 <= self.safe_disable_power_mw <= 10
        ):
            raise ValueError("safe_disable_power_mw must be within 1–10 mW")

    @property
    def effective_laser_min_wavelength_nm(self) -> float:
        return self.start_nm if self.laser_min_wavelength_nm is None else float(self.laser_min_wavelength_nm)

    @property
    def effective_laser_max_wavelength_nm(self) -> float:
        return self.stop_nm if self.laser_max_wavelength_nm is None else float(self.laser_max_wavelength_nm)

    @property
    def effective_disable_wavelength_nm(self) -> float:
        return self.start_nm if self.safe_disable_wavelength_nm is None else float(self.safe_disable_wavelength_nm)

    @property
    def effective_disable_power_mw(self) -> float:
        return self.laser_power_mw if self.safe_disable_power_mw is None else float(self.safe_disable_power_mw)


@dataclass(frozen=True, slots=True)
class SimulatedSynchronizedCapture:
    settings: SimulatedSyncSettings
    status: ScanWaitResult
    pm_burst: BurstPowerData
    sync_text: str
    pulses: tuple[SyncPulse, ...]
    aligned: SynchronizedBurst
    ct400_wavelengths_nm: np.ndarray
    ct400_detector_data: np.ndarray
    completed_at_utc: datetime
    simulated: bool = True
    index_base: int = 0
    timing_qualified: bool = False
    burst_config: BurstAcquisitionConfig | None = None
    pm5020_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()
    tick_step_relative_tolerance: float | None = DEFAULT_TICK_STEP_RELATIVE_TOLERANCE

    def __post_init__(self) -> None:
        wavelengths = _to_readonly_float64(self.ct400_wavelengths_nm, ndim=1, name="ct400_wavelengths_nm")
        detectors = _to_readonly_float64(self.ct400_detector_data, ndim=2, name="ct400_detector_data")
        object.__setattr__(self, "ct400_wavelengths_nm", wavelengths)
        object.__setattr__(self, "ct400_detector_data", detectors)


@dataclass(frozen=True, slots=True)
class CT400SynchronizedPhaseResult:
    """Result returned by the shared CT400 synchronized scan phase (no tuple boxing)."""

    status: ScanWaitResult
    wavelengths_nm: np.ndarray
    detector_data: np.ndarray
    sync_text: str
    emitted_trigger_count: int


def configure_ct400_for_synchronized_scan(
    ct400: AbstractCT400,
    settings: SimulatedSyncSettings,
    *,
    disable_laser_first: bool = True,
) -> None:
    """Apply hardware-safe CT400 pre-scan parking, speed, detectors, and scan bounds."""
    if _is_forbidden_physical_driver(ct400):
        raise TypeError("Physical CT400 hardware is hard-gated off until Gate Q2-E qualification passes")
    if disable_laser_first:
        ct400.cmd_laser(
            laser_input=settings.laser_input,
            enable=Enable.DISABLE,
            wavelength=settings.effective_disable_wavelength_nm,
            power=settings.effective_disable_power_mw,
        )
    ct400.set_laser(
        laser_input=settings.laser_input,
        enable=Enable.ENABLE,
        gpib_address=settings.gpib_address,
        laser_type=settings.laser_type,
        min_wavelength=settings.effective_laser_min_wavelength_nm,
        max_wavelength=settings.effective_laser_max_wavelength_nm,
        speed=settings.speed_nm_s,
    )
    ct400.set_sampling_res(settings.resolution_pm)
    selected = set(settings.detectors)
    ct400.set_detector_array(
        Enable.ENABLE if Detector.DE_2 in selected else Enable.DISABLE,
        Enable.ENABLE if Detector.DE_3 in selected else Enable.DISABLE,
        Enable.ENABLE if Detector.DE_4 in selected else Enable.DISABLE,
        Enable.DISABLE,
    )
    ct400.set_scan(settings.laser_power_mw, settings.start_nm, settings.stop_nm)


def disable_ct400_laser_safe_state(ct400: AbstractCT400, settings: SimulatedSyncSettings) -> None:
    """Command CT400 laser DISABLE using the configured safe-state parameters."""
    if _is_forbidden_physical_driver(ct400):
        raise TypeError("Physical CT400 hardware is hard-gated off until Gate Q2-E qualification passes")
    ct400.cmd_laser(
        laser_input=settings.laser_input,
        enable=Enable.DISABLE,
        wavelength=settings.effective_disable_wavelength_nm,
        power=settings.effective_disable_power_mw,
    )


def execute_ct400_synchronized_scan(
    ct400: AbstractCT400,
    settings: SimulatedSyncSettings,
    *,
    cancel_event: Event,
    on_scan_active_changed: Callable[[bool], None] | None = None,
    issue_stop: Callable[[], None] | None = None,
    await_stop_error: Callable[[], str] | None = None,
    sync_text_source: Callable[[], str] | None = None,
) -> tuple[CT400SynchronizedPhaseResult | None, str, bool]:
    """Run one CT400 synchronized scan phase (after PM5020 is already ARMED).

    Uses strictly :class:`AbstractCT400` public methods (never ``_is_scanning``
    or ``is_scanning``). Returns ``(result, error_message, cleanup_failed)``.
    """
    if _is_forbidden_physical_driver(ct400):
        raise TypeError("Physical CT400 hardware is hard-gated off until Gate Q2-E qualification passes")
    result: CT400SynchronizedPhaseResult | None = None
    error = ""
    cleanup_failed = False
    sync_enabled = False
    started = False
    laser_touched = False

    def _set_scan_active(active: bool) -> None:
        nonlocal started
        started = active
        if on_scan_active_changed is not None:
            on_scan_active_changed(active)

    def _request_stop() -> None:
        if issue_stop is not None:
            issue_stop()
        else:
            ct400.stop_scan()

    try:
        if cancel_event.is_set():
            raise SynchronizedAcquisitionCancelled("Cancelled before CT setup")
        laser_touched = True
        configure_ct400_for_synchronized_scan(ct400, settings, disable_laser_first=True)
        if cancel_event.is_set():
            raise SynchronizedAcquisitionCancelled("Cancelled before CT sync enable")
        ct400.set_external_synchronization(Enable.ENABLE)
        sync_enabled = True
        if cancel_event.is_set():
            raise SynchronizedAcquisitionCancelled("Cancelled before CT scan start")
        ct400.start_scan()
        _set_scan_active(True)
        if cancel_event.is_set():
            _request_stop()
        status = ct400.scan_wait_end()
        _set_scan_active(False)
        stop_err = await_stop_error() if await_stop_error is not None else ""
        if stop_err:
            cleanup_failed = True
            raise SynchronizedAcquisitionError(f"CT stop_scan failed: {stop_err}")
        if cancel_event.is_set() or status.kind is CT400ScanResultKind.USER_CANCELLED:
            raise SynchronizedAcquisitionCancelled("Synchronized CT scan cancelled")
        if status.kind not in (CT400ScanResultKind.SUCCESS, CT400ScanResultKind.WARNING):
            raise SynchronizedAcquisitionError(
                f"CT scan returned vendor code {status.raw_code}: {status.error_message}"
            )
        wavelengths, detector_data = ct400.get_data_points(list(settings.detectors))
        wavelengths_arr = _to_readonly_float64(wavelengths, ndim=1, name="wavelengths")
        detector_arr = _to_readonly_float64(detector_data, ndim=2, name="detector_data")
        if sync_text_source is not None:
            sync_text = sync_text_source()
            emitted_triggers = ct400.last_emitted_trigger_count if isinstance(ct400, DummyCT400) else 0
        elif isinstance(ct400, DummyCT400):
            sync_text = ct400.last_sync_text
            emitted_triggers = ct400.last_emitted_trigger_count
        else:
            raise SynchronizedAcquisitionError("Non-dummy CT400 requires an explicit sync_text_source")
        result = CT400SynchronizedPhaseResult(
            status=status,
            wavelengths_nm=wavelengths_arr,
            detector_data=detector_arr,
            sync_text=sync_text,
            emitted_trigger_count=emitted_triggers,
        )
    except Exception as exc:  # noqa: BLE001 - retain partial native outcome as a failed run.
        error = str(exc)
        if started:
            try:
                _request_stop()
                ct400.scan_wait_end()
            except Exception as cleanup_exc:  # noqa: BLE001 - refuse confirmed cleanup.
                cleanup_failed = True
                error += f"; CT stop/wait cleanup failed: {cleanup_exc}"
            finally:
                _set_scan_active(False)
    finally:
        stop_err = await_stop_error() if await_stop_error is not None else ""
        if stop_err and f"CT stop_scan failed: {stop_err}" not in error:
            cleanup_failed = True
            msg = f"CT stop_scan failed: {stop_err}"
            error = f"{error}; {msg}" if error else msg
        if sync_enabled:
            try:
                ct400.set_external_synchronization(Enable.DISABLE)
            except Exception as cleanup_exc:  # noqa: BLE001 - never report an unsafe cleanup as success.
                cleanup_failed = True
                error = (
                    f"{error}; CT sync disable failed: {cleanup_exc}"
                    if error
                    else f"CT sync disable failed: {cleanup_exc}"
                )
        if laser_touched:
            try:
                disable_ct400_laser_safe_state(ct400, settings)
            except Exception as cleanup_exc:  # noqa: BLE001 - unconfirmed laser disable must quarantine.
                cleanup_failed = True
                msg = f"CT laser disable cleanup failed: {cleanup_exc}"
                error = f"{error}; {msg}" if error else msg

    return (None if error else result), error, cleanup_failed


class _AbstractSynchronizedCoordinator:
    """Hardware-safe synchronized acquisition state machine over AbstractCT400 + AbstractPM5020.

    Always refuses physical ``CT400`` and ``TLPMXPM5020`` drivers until Gate Q2-E
    qualification passes. Enforces deterministic hardware-safe ordering:
    ``cmd_laser(DISABLE) -> configure CT400 (incl. speed) -> arm PM5020 ->
    enable CT400 sync -> start scan -> wait -> read CT400 -> retrieve PM5020 ->
    disable CT400 sync -> cmd_laser(DISABLE)``.
    """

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
        if _is_forbidden_physical_driver(ct400) or _is_forbidden_physical_driver(pm5020):
            raise TypeError("Physical CT400/PM5020 hardware is hard-gated off until Gate Q2-E qualification passes")
        if not isinstance(ct400, AbstractCT400) or not isinstance(pm5020, AbstractPM5020):
            raise TypeError("Synchronized coordinator requires AbstractCT400 and AbstractPM5020 instances")
        if sync_text_source is not None and not callable(sync_text_source):
            raise TypeError("sync_text_source must supply archived-format CT400 sync text")
        if sync_text_source is None and not isinstance(ct400, DummyCT400):
            raise TypeError("sync_text_source is required when ct400 is not DummyCT400")
        self._ct = ct400
        self._pm = pm5020
        self._sync_text_source = sync_text_source
        self.settings = settings or SimulatedSyncSettings()
        self.burst_config = burst_config or BurstAcquisitionConfig()
        self.max_tick_step_relative_deviation = max_tick_step_relative_deviation
        self._run_lock = Lock()
        self._stop_call_lock = Lock()
        self._scan_state_lock = Lock()
        self._cancel_event = Event()
        self._run_active = False
        self._scan_started = False
        self._stop_issued = False
        self._stop_error = ""
        self.quarantine_required = False
        self.quarantine_reason = ""

    def _set_scan_started(self, active: bool) -> None:
        with self._scan_state_lock:
            self._scan_started = active

    def _issue_stop_once(self) -> None:
        with self._stop_call_lock:
            with self._scan_state_lock:
                if not self._scan_started or self._stop_issued:
                    return
                self._stop_issued = True
            try:
                self._ct.stop_scan()
            except Exception as exc:
                logger.exception("CT400 stop_scan failed during synchronized cancellation")
                with self._scan_state_lock:
                    self._stop_error = str(exc)

    def _await_stop_error(self) -> str:
        with self._stop_call_lock, self._scan_state_lock:
            return self._stop_error

    def cancel(self) -> None:
        """Request cancellation safely using one-shot guarded AbstractCT400.stop_scan()."""
        with self._scan_state_lock:
            if not self._run_active:
                return
            self._cancel_event.set()
        self._issue_stop_once()

    def run(self) -> SimulatedSynchronizedCapture:
        """Execute synchronously; callers may run this on their own worker thread."""
        if not self._run_lock.acquire(blocking=False):
            raise SynchronizedAcquisitionError("A synchronized simulated acquisition is already running")
        with self._scan_state_lock:
            self._cancel_event.clear()
            self._scan_started = False
            self._stop_issued = False
            self._stop_error = ""
            self._run_active = True
        self.quarantine_required = False
        self.quarantine_reason = ""
        sync_attempted = False
        laser_touched = False
        listener_attached = False
        run_exc: BaseException | None = None
        quarantine_reasons: list[str] = []
        try:
            if not self._ct.is_connected() or not self._pm.is_ready:
                raise SynchronizedAcquisitionError("Both simulators must be connected and PM5020 idle")
            if self._cancel_event.is_set():
                raise SynchronizedAcquisitionCancelled("Cancelled before configuration")

            settings = self.settings
            # 1. Initial safe-state parking and CT400 configuration (including speed_nm_s).
            laser_touched = True
            configure_ct400_for_synchronized_scan(self._ct, settings, disable_laser_first=True)
            if self._cancel_event.is_set():
                raise SynchronizedAcquisitionCancelled("Cancelled before PM5020 configuration")

            # 2. Configure and ARM PM5020 BEFORE enabling CT400 external trigger output.
            self._pm.configure_burst(self.burst_config)
            if self._cancel_event.is_set():
                raise SynchronizedAcquisitionCancelled("Cancelled before PM5020 arming")
            self._pm.start_burst()
            if self._pm.state is not PM5020State.ARMED:
                raise SynchronizedAcquisitionError("PM5020 did not enter ARMED state")
            if self._cancel_event.is_set():
                raise SynchronizedAcquisitionCancelled("Cancelled before CT400 sync enable")

            # Couple simulated CT400 trigger pulses to DummyPM5020 when using dynamic mode.
            if (
                self._sync_text_source is None
                and isinstance(self._ct, DummyCT400)
                and isinstance(self._pm, DummyPM5020)
            ):
                self._ct.set_trigger_listener(self._pm.receive_simulated_triggers)
                listener_attached = True

            # 3. Enable CT400 external synchronization ONLY after PM5020 is ARMED.
            sync_attempted = True
            self._ct.set_external_synchronization(Enable.ENABLE)
            if self._cancel_event.is_set():
                raise SynchronizedAcquisitionCancelled("Cancelled before CT400 scan")

            # 4. Execute CT400 scan and wait for completion.
            self._ct.start_scan()
            self._set_scan_started(True)
            if self._cancel_event.is_set():
                self._issue_stop_once()
            status = self._ct.scan_wait_end()
            self._set_scan_started(False)
            stop_err = self._await_stop_error()
            if stop_err:
                raise SynchronizedAcquisitionError(f"CT400 stop_scan failed: {stop_err}")
            if self._cancel_event.is_set() or status.kind is CT400ScanResultKind.USER_CANCELLED:
                raise SynchronizedAcquisitionCancelled("CT400 synchronized scan cancelled")
            if status.kind not in (CT400ScanResultKind.SUCCESS, CT400ScanResultKind.WARNING):
                raise SynchronizedAcquisitionError(
                    f"CT400 scan failed: raw code {status.raw_code}; {status.error_message}"
                )

            # 5. Read CT400 processed arrays (no tuple boxing) and retrieve PM5020 burst.
            wavelengths, detector_data = self._ct.get_data_points(list(settings.detectors))
            if self._sync_text_source is not None:
                sync_text = self._sync_text_source()
            elif isinstance(self._ct, DummyCT400):
                sync_text = self._ct.last_sync_text
            else:
                raise SynchronizedAcquisitionError("Missing CT400 sync text source")
            pulses = parse_ct400_sync_text(sync_text)
            burst = self._pm.retrieve_burst(cancel_event=self._cancel_event)
            if self._cancel_event.is_set():
                raise SynchronizedAcquisitionCancelled("Cancelled during PM5020 retrieval")
            aligned = align_ct400_burst(
                pulses,
                burst,
                index_base=0,
                max_tick_step_relative_deviation=self.max_tick_step_relative_deviation,
            )
            pm_configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()
            if isinstance(self._pm, DummyPM5020):
                pm_configs = tuple(sorted(self._pm.channel_configs.items(), key=lambda item: item[0].value))
            return SimulatedSynchronizedCapture(
                settings=settings,
                status=status,
                pm_burst=burst,
                sync_text=sync_text,
                pulses=pulses,
                aligned=aligned,
                ct400_wavelengths_nm=_to_readonly_float64(wavelengths, ndim=1, name="ct400_wavelengths_nm"),
                ct400_detector_data=_to_readonly_float64(detector_data, ndim=2, name="ct400_detector_data"),
                completed_at_utc=datetime.now(UTC),
                simulated=bool(self._ct.is_simulated and self._pm.is_simulated),
                burst_config=self.burst_config,
                pm5020_channel_configs=pm_configs,
                tick_step_relative_tolerance=self.max_tick_step_relative_deviation,
            )
        except BaseException as exc:
            run_exc = exc
            with self._scan_state_lock:
                scan_active = self._scan_started
            if scan_active:
                try:
                    self._issue_stop_once()
                    self._ct.scan_wait_end()
                except Exception as cleanup_exc:  # noqa: BLE001 - preserve original failure
                    quarantine_reasons.append(f"CT400 stop/wait cleanup failed: {cleanup_exc}")
                    exc.add_note(f"Simulated CT400 stop/wait cleanup also failed: {cleanup_exc}")
                finally:
                    self._set_scan_started(False)
            if self._pm.state in (PM5020State.ARMED, PM5020State.RETRIEVING, PM5020State.ERROR):
                try:
                    self._pm.close()
                except Exception as cleanup_exc:  # noqa: BLE001 - cleanup must preserve original failure
                    quarantine_reasons.append(f"PM5020 recovery close failed: {cleanup_exc}")
                    exc.add_note(f"Simulated PM5020 recovery close also failed: {cleanup_exc}")
            raise
        finally:
            cleanup_errors: list[str] = []
            try:
                with self._scan_state_lock:
                    self._run_active = False
                    self._scan_started = False
                stop_err = self._await_stop_error()
                if stop_err:
                    cleanup_errors.append(f"CT400 stop_scan failed: {stop_err}")
                if listener_attached and isinstance(self._ct, DummyCT400):
                    self._ct.set_trigger_listener(None)
                if sync_attempted:
                    try:
                        self._ct.set_external_synchronization(Enable.DISABLE)
                    except Exception as cleanup_exc:
                        cleanup_errors.append(f"Could not disable CT400 sync output: {cleanup_exc}")
                        logger.exception("Simulated trigger-output cleanup failed")
                if laser_touched:
                    try:
                        disable_ct400_laser_safe_state(self._ct, self.settings)
                    except Exception as cleanup_exc:
                        cleanup_errors.append(f"Could not park CT400 laser in DISABLE safe state: {cleanup_exc}")
                        logger.exception("Simulated CT400 final laser-disable cleanup failed")
                if quarantine_reasons or cleanup_errors:
                    all_reasons = [*quarantine_reasons, *cleanup_errors]
                    self.quarantine_required = True
                    self.quarantine_reason = "; ".join(all_reasons)
                    if run_exc is None:
                        raise SynchronizedAcquisitionError(self.quarantine_reason)
                    for note in cleanup_errors:
                        run_exc.add_note(note)
            finally:
                self._run_lock.release()


class SimulatedSynchronizedCoordinator(_AbstractSynchronizedCoordinator):
    """Run one coordinated scan with connected *Dummy* devices exclusively.

    The caller is responsible for preconnecting simulators. When
    ``sync_text_source`` is omitted, ``DummyCT400`` dynamically synthesizes sync
    rows matching scan span/resolution (only when external synchronization is
    enabled) and delivers coupled trigger pulses to ``DummyPM5020`` only while
    it is ``ARMED``. Physical hardware is strictly prohibited.
    """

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


def synthetic_ct400_sync_text(
    *,
    first_index: int = 14,
    point_count: int = 240,
    start_nm: float = 1545.0,
    stop_nm: float = 1555.0,
) -> str:
    """Build an *explicitly synthetic* vendor-style file for offline testing.

    These are fake pulse positions, not asserted physical CT400/PM5020 timing.
    The count/indices must fit the separately configured dummy PM buffer.
    """
    if type(first_index) is not int or first_index < 0 or type(point_count) is not int or point_count < 2:
        raise ValueError("Invalid synthetic sync index range")
    if not (math.isfinite(start_nm) and math.isfinite(stop_nm) and 0 < start_nm < stop_nm):
        raise ValueError("Invalid synthetic wavelength range")
    return "".join(
        f"{first_index + i} {start_nm + (stop_nm - start_nm) * i / (point_count - 1):.9f}\n" for i in range(point_count)
    )

"""Physical Thorlabs PM5020 adapter with lazy vendor loading and serialized access."""

from __future__ import annotations

import itertools
import logging
import threading
from collections.abc import Callable
from ctypes import byref, c_double, c_float, c_uint16, c_uint32, create_string_buffer
from pathlib import Path
from threading import Event
from typing import Any, override

from hardware import pm5020_sdk_loader
from hardware.interfaces import AbstractPM5020
from hardware.pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020AcquisitionError,
    PM5020Cancelled,
    PM5020CommunicationError,
    PM5020DependencyError,
    PM5020Error,
    PM5020State,
    PM5020StateError,
    PowerChannel,
    PowerReading,
    coerce_power_channel,
    resolve_burst_capacity,
    validate_burst_max_samples_arg,
    validate_visa_resource_name,
)

logger = logging.getLogger("LabApp.PM5020")

# Compatibility aliases for callers/diagnostics inspecting the verified PM5020 SDK loader.
_VERIFIED_PM5020_DLL_X64_SHA256 = pm5020_sdk_loader.VERIFIED_PM5020_DLL_X64_SHA256
_KNOWN_BROKEN_PM5020_DLL_X64_SHA256 = pm5020_sdk_loader.KNOWN_BROKEN_PM5020_DLL_X64_SHA256
_file_sha256 = pm5020_sdk_loader.file_sha256
_load_thorlabs_factory = pm5020_sdk_loader.load_thorlabs_factory
_replace_staged_file = pm5020_sdk_loader.replace_staged_file

# IVI/VISA visatype.h defines ViBoolean as 16-bit unsigned integer (VI_TRUE=1, VI_FALSE=0).
ViBoolean = c_uint16


def _check_tlpmx_status(operation: str, status: object) -> None:
    """Reject non-zero VISA/TLPMX status codes returned without raising."""
    if status is None:
        return
    raw = getattr(status, "value", status)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise TypeError(f"TLPMX.{operation} returned unexpected status {status!r}")
    if raw != 0:
        raise RuntimeError(f"TLPMX.{operation} returned non-zero status code {raw}")


def _uint32_tick_delta(previous: int, current: int) -> int:
    """Compute modular unsigned 32-bit delta from previous to current tick."""
    return (current - previous) & 0xFFFFFFFF


def _timestamps_strictly_increasing_u32(timestamps: tuple[int, ...]) -> bool:
    """Validate forward tick monotonicity across unsigned 32-bit counter rollover."""
    return all(0 < _uint32_tick_delta(old, new) < 0x80000000 for old, new in itertools.pairwise(timestamps))


class TLPMXPM5020(AbstractPM5020):
    """PM5020 backend using Thorlabs' locally installed ``TLPMX`` wrapper.

    The wrapper is imported only by :meth:`connect`. Every vendor call is made
    while holding one I/O lock. A separate state lock lets observers inspect
    transitions during blocking native calls. An armed or failed burst reserves
    the device until retrieval succeeds or the caller closes the connection.
    """

    def __init__(
        self,
        driver_factory: Callable[[], Any] | None = None,
        *,
        wrapper_path: str | Path | None = None,
        dll_path: str | Path | None = None,
        wrapper_sha256: str | None = None,
    ):
        self._driver_factory = driver_factory
        self._wrapper_path = Path(wrapper_path).expanduser() if wrapper_path else None
        self._dll_path = Path(dll_path).expanduser() if dll_path else None
        self._wrapper_sha256 = (
            wrapper_sha256.strip() if isinstance(wrapper_sha256, str) and wrapper_sha256.strip() else None
        )
        self._dll_directory_handle: Any | None = None
        self._driver: Any | None = None
        self._state = PM5020State.DISCONNECTED
        self._state_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._burst_config: BurstAcquisitionConfig | None = None
        self.resource_name: str | None = None

    def _release_dll_directory_handles(self) -> None:
        """Release DLL search paths after native session cleanup, including failures."""
        handles, self._dll_directory_handle = self._dll_directory_handle, None
        pm5020_sdk_loader.release_dll_directory_handles(handles)

    @override
    def is_connected(self) -> bool:
        return self.state is not PM5020State.DISCONNECTED

    @property
    @override
    def state(self) -> PM5020State:
        with self._state_lock:
            return self._state

    def _set_state(self, state: PM5020State) -> None:
        with self._state_lock:
            self._state = state

    def _resolve_driver_factory(self) -> Callable[[], Any]:
        if self._driver_factory is not None:
            return self._driver_factory
        if self._wrapper_path is None or self._dll_path is None:
            raise PM5020DependencyError(
                "Physical PM5020 requires explicitly configured pm5020_wrapper_path and pm5020_dll_path"
            )
        verified_wrapper_sha, verified_dll_sha = pm5020_sdk_loader.require_verified_pm5020_sdk(
            self._dll_path,
            self._wrapper_path,
            wrapper_sha256=self._wrapper_sha256,
        )
        try:
            factory, self._dll_directory_handle = pm5020_sdk_loader.load_thorlabs_factory(
                self._wrapper_path,
                self._dll_path,
                expected_wrapper_sha256=verified_wrapper_sha,
                expected_dll_sha256=verified_dll_sha,
            )
        except PM5020DependencyError:
            raise
        except (ImportError, AttributeError, OSError) as exc:
            raise PM5020DependencyError(
                "Could not load the Thorlabs PM5020 SDK. Configure valid pm5020_wrapper_path, "
                "pm5020_wrapper_sha256, and pm5020_dll_path values in config.ini, install the "
                "Thorlabs VISA runtime, and use a Python process with matching 32-bit or 64-bit "
                f"architecture. Details: {exc}"
            ) from exc
        return factory

    def _cleanup_failed_open(self, driver: Any | None) -> None:
        try:
            if driver is not None:
                try:
                    _check_tlpmx_status("close", driver.close())
                except Exception:
                    logger.exception("Failed to close a PM5020 session after connection failure")
        finally:
            self._release_dll_directory_handles()

    def _open_native_session(
        self,
        factory: Callable[[], Any],
        encoded_resource: bytes,
        resource_name: str,
    ) -> Any:
        driver = None
        try:
            driver = factory()
            _check_tlpmx_status(
                "open",
                driver.open(create_string_buffer(encoded_resource), ViBoolean(1), ViBoolean(0)),
            )
        except Exception as exc:
            self._cleanup_failed_open(driver)
            if driver is None and isinstance(exc, OSError):
                raise PM5020DependencyError(
                    "Could not load the staged Thorlabs native TLPMX DLL or one of its dependencies. "
                    "Check the configured SDK paths, install the Thorlabs VISA runtime, and ensure "
                    "the DLL architecture matches Python (matching 32-bit or 64-bit architecture)."
                ) from exc
            raise PM5020CommunicationError(f"Could not open PM5020 resource {resource_name!r}: {exc}") from exc
        return driver

    @override
    def connect(self, resource_name: str | None = None) -> None:
        normalized = validate_visa_resource_name(resource_name, allow_none=False)
        encoded_resource = normalized.encode("ascii")
        with self._io_lock:
            if self._driver is not None:
                raise PM5020StateError("PM5020 is already connected; close it before reconnecting")
            factory = self._resolve_driver_factory()
            self._driver = self._open_native_session(factory, encoded_resource, normalized)
            self._set_state(PM5020State.IDLE)
            self._burst_config = None
            self.resource_name = normalized
            logger.info("Connected to PM5020 at VISA resource %s", normalized)

    @override
    def configure_channel(self, channel: PowerChannel, config: ChannelConfig) -> None:
        channel = coerce_power_channel(channel)
        with self._io_lock:
            driver = self._require_idle()
            try:
                _check_tlpmx_status(
                    "setFreqMode",
                    driver.setFreqMode(c_uint16(config.frequency_mode), c_uint16(channel.value)),
                )
                _check_tlpmx_status(
                    "setPowerAutoRange",
                    driver.setPowerAutoRange(ViBoolean(1 if config.auto_range else 0), c_uint16(channel.value)),
                )
                if config.power_range_w is not None and not config.auto_range:
                    _check_tlpmx_status(
                        "setPowerRange",
                        driver.setPowerRange(c_double(config.power_range_w), c_uint16(channel.value)),
                    )
                if config.wavelength_nm is not None:
                    _check_tlpmx_status(
                        "setWavelength",
                        driver.setWavelength(c_double(config.wavelength_nm), c_uint16(channel.value)),
                    )
                _check_tlpmx_status(
                    "setInputFilterState",
                    driver.setInputFilterState(
                        ViBoolean(1 if config.input_filter_enabled else 0),
                        c_uint16(channel.value),
                    ),
                )
            except Exception as exc:
                self._set_state(PM5020State.ERROR)
                raise PM5020CommunicationError(f"Could not configure PM5020 channel {channel.value}: {exc}") from exc

    @override
    def read_power(self, channel: PowerChannel) -> PowerReading:
        channel = coerce_power_channel(channel)
        with self._io_lock:
            driver = self._require_idle()
            power_w = c_double()
            try:
                _check_tlpmx_status("measPower", driver.measPower(byref(power_w), c_uint16(channel.value)))
                try:
                    return PowerReading.now(channel, power_w.value)
                except ValueError as exc:
                    raise PM5020AcquisitionError(
                        f"PM5020 channel {channel.value} returned a non-finite or invalid power reading "
                        f"({power_w.value!r}): {exc}"
                    ) from exc
            except PM5020AcquisitionError:
                self._set_state(PM5020State.ERROR)
                raise
            except Exception as exc:
                self._set_state(PM5020State.ERROR)
                raise PM5020CommunicationError(f"Could not read PM5020 channel {channel.value}: {exc}") from exc

    @override
    def configure_burst(self, config: BurstAcquisitionConfig) -> None:
        if set(config.channels) != {PowerChannel.CH1, PowerChannel.CH2}:
            raise ValueError("PM5020 burst acquisition must configure both CH1 and CH2")
        with self._io_lock:
            driver = self._require_idle()
            try:
                for channel in config.channels:
                    _check_tlpmx_status(
                        "confBurstArrayMeasPowerChannel",
                        driver.confBurstArrayMeasPowerChannel(c_uint16(channel.value)),
                    )
                _check_tlpmx_status(
                    "confBurstArrayMeasTrigger",
                    driver.confBurstArrayMeasTrigger(
                        c_uint32(config.trigger_source),
                        c_uint32(config.initial_delay_counts),
                        c_uint32(config.samples_per_trigger),
                        c_uint32(config.averaging_count),
                    ),
                )
            except Exception as exc:
                self._set_state(PM5020State.ERROR)
                raise PM5020CommunicationError(f"Could not configure PM5020 burst acquisition: {exc}") from exc
            self._burst_config = config

    @override
    def start_burst(self) -> None:
        with self._io_lock:
            driver = self._require_idle()
            if self._burst_config is None:
                raise PM5020StateError("Configure burst acquisition before arming it")
            try:
                _check_tlpmx_status("startBurstArrayMeasurement", driver.startBurstArrayMeasurement())
            except Exception as exc:
                self._set_state(PM5020State.ERROR)
                raise PM5020CommunicationError(f"Could not arm PM5020 burst acquisition: {exc}") from exc
            self._set_state(PM5020State.ARMED)

    def _require_armed_burst(self) -> tuple[Any, BurstAcquisitionConfig]:
        driver = self._driver
        if driver is None:
            raise PM5020StateError("PM5020 is not connected")
        if self.state is not PM5020State.ARMED:
            raise PM5020StateError("PM5020 burst acquisition is not armed")
        config = self._burst_config
        if config is None:
            raise PM5020StateError("Burst configuration is unavailable")
        return driver, config

    @staticmethod
    def _read_native_burst_samples(
        driver: Any,
        effective_capacity: int,
        cancel_event: Event | None,
    ) -> BurstPowerData:
        if cancel_event is not None and cancel_event.is_set():
            raise PM5020Cancelled("PM5020 burst retrieval cancelled before sample-count query")
        count = c_uint32()
        _check_tlpmx_status("getBurstArraySamplesCount", driver.getBurstArraySamplesCount(byref(count)))
        sample_count = count.value
        if sample_count == 0:
            raise PM5020AcquisitionError("PM5020 reported zero burst samples")
        if sample_count > effective_capacity:
            raise PM5020AcquisitionError(
                f"PM5020 reported {sample_count} samples, exceeding capacity {effective_capacity}"
            )

        # Validated vendor DLL: fetch the full reported buffer in one call.
        # This allocates at most three arrays of 15,000 32-bit values.
        if cancel_event is not None and cancel_event.is_set():
            raise PM5020Cancelled("PM5020 burst retrieval cancelled before native array read")
        time_buffer = (c_uint32 * sample_count)()
        ch1_buffer = (c_float * sample_count)()
        ch2_buffer = (c_float * sample_count)()
        _check_tlpmx_status(
            "getBurstArraySamples",
            driver.getBurstArraySamples(
                c_uint32(0),
                c_uint32(sample_count),
                time_buffer,
                ch1_buffer,
                ch2_buffer,
            ),
        )
        try:
            result = BurstPowerData(tuple(time_buffer), tuple(ch1_buffer), tuple(ch2_buffer))
        except ValueError as exc:
            raise PM5020AcquisitionError(f"PM5020 returned invalid burst data: {exc}") from exc
        if not _timestamps_strictly_increasing_u32(result.timestamps_ticks):
            raise PM5020AcquisitionError(
                "PM5020 burst timestamps are repeated or non-increasing; "
                "possible outdated Thorlabs native DLL or invalid capture. "
                "Discard this burst and reconnect before retrying."
            )
        return result

    @override
    def retrieve_burst(
        self,
        *,
        max_samples: int | None = None,
        cancel_event: Event | None = None,
    ) -> BurstPowerData:
        validated_max = validate_burst_max_samples_arg(max_samples)
        with self._io_lock:
            driver, config = self._require_armed_burst()
            effective_capacity = resolve_burst_capacity(config, validated_max)
            self._set_state(PM5020State.RETRIEVING)
            try:
                result = self._read_native_burst_samples(driver, effective_capacity, cancel_event)
            except PM5020Error:
                self._set_state(PM5020State.ERROR)
                raise
            except Exception as exc:
                self._set_state(PM5020State.ERROR)
                raise PM5020CommunicationError(f"Could not retrieve PM5020 burst data: {exc}") from exc
            self._set_state(PM5020State.IDLE)
            return result

    @override
    def close(self) -> None:
        with self._io_lock:
            driver = self._driver
            if driver is None:
                self._burst_config = None
                self.resource_name = None
                self._set_state(PM5020State.DISCONNECTED)
                self._release_dll_directory_handles()
                return
            try:
                _check_tlpmx_status("close", driver.close())
            except Exception as exc:
                self._set_state(PM5020State.ERROR)
                logger.exception("Failed to close PM5020 session")
                raise PM5020CommunicationError(f"Failed to close PM5020 session: {exc}") from exc
            self._driver = None
            self._burst_config = None
            self.resource_name = None
            self._set_state(PM5020State.DISCONNECTED)
            self._release_dll_directory_handles()

    @override
    def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None:
        """Release a permanently uncloseable handle ONLY after explicit operator recovery confirmation."""
        if operator_confirmed is not True:
            raise PM5020StateError("Explicit operator recovery confirmation is required to discard an unclosed handle")
        with self._io_lock:
            self._driver = None
            self._burst_config = None
            self.resource_name = None
            self._set_state(PM5020State.DISCONNECTED)
            self._release_dll_directory_handles()

    def _require_idle(self) -> Any:
        if self._driver is None:
            raise PM5020StateError("PM5020 is not connected")
        state = self.state
        if state is not PM5020State.IDLE:
            raise PM5020StateError(f"PM5020 is busy or requires recovery (state: {state.name.lower()})")
        return self._driver

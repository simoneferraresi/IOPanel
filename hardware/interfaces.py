from abc import ABC, abstractmethod
from dataclasses import dataclass
from threading import Event
from types import TracebackType
from typing import Any, ClassVar, Protocol, Self, Unpack, runtime_checkable

import numpy as np

from .camera_capabilities import ROI, FeatureCapability

# Import the new, clean types file, including structured errors.
from .ct400_types import (
    CT400LaserConfig,
    CT400LaserConfigKwargs,
    Detector,
    Enable,
    LaserInput,
    PowerData,
    ScanWaitResult,
)
from .edfa_types import EDFAConfiguration, EDFAState, EDFAStateError, EDFATelemetry
from .pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020State,
    PM5020StateError,
    PowerChannel,
    PowerReading,
)


class AbstractCT400(ABC):
    """
    Defines the abstract interface for a CT400-like device.
    All public methods that the UI interacts with must be defined here.
    """

    @property
    def is_simulated(self) -> bool:
        """Whether this CT400 backend is a software simulator rather than physical hardware."""
        return False

    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def set_laser(
        self,
        *args: Any,
        config: CT400LaserConfig | None = None,
        **kwargs: Unpack[CT400LaserConfigKwargs],
    ) -> None: ...

    @abstractmethod
    def cmd_laser(
        self,
        laser_input: LaserInput,
        enable: Enable,
        wavelength: float,
        power: float,
    ) -> None: ...

    @abstractmethod
    def set_sampling_res(self, resolution_pm: int) -> None: ...

    @abstractmethod
    def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None: ...

    @abstractmethod
    def set_external_synchronization(self, enable: Enable) -> None:
        """Configure the CT400 trigger output; not an optical emission control."""

    @abstractmethod
    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None: ...

    @abstractmethod
    def start_scan(self) -> None: ...

    @abstractmethod
    def stop_scan(self) -> None: ...

    @abstractmethod
    def scan_wait_end(self) -> ScanWaitResult:
        """
        Blocks until the CT400 scan finishes and returns its documented result.

        This method now fully encapsulates the underlying C-style error buffer,
        making the interface safer and cleaner.

        Returns:
            The raw vendor return code and decoded tcError text. Unknown codes
            are preserved and classified as unexpected by ScanWaitResult.
        """

    @abstractmethod
    def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]: ...

    def get_output_power_resampled(self, num_points: int) -> np.ndarray | None:
        """Wavelength-aligned CT400 laser-path output power, if supported.

        None means that this backend cannot supply the channel; it is not
        interchangeable with the instantaneous final Pout reading.
        """
        return None

    @abstractmethod
    def get_all_powers(self) -> PowerData: ...

    @abstractmethod
    def close(self) -> None: ...

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


@dataclass(frozen=True)
class CT400SafetyIssue:
    """Non-simulated CT400 outcome (scan, monitor, or alignment) requiring operator recovery."""

    device: AbstractCT400
    laser_input: LaserInput | None
    reason: str
    failed_stages: tuple[str, ...]
    cleanup_failed: bool
    source: str = "scan"


def is_simulated_ct400(device: object | None) -> bool:
    """Return True when *device* declares itself a software simulator."""
    if device is None:
        return False
    return bool(getattr(device, "is_simulated", False))


def is_non_simulated_ct400(device: object | None) -> bool:
    """Return True when *device* is a non-simulated CT400-like backend."""
    return device is not None and not is_simulated_ct400(device)


class AbstractPM5020(ABC):
    """Small shared contract for the PM5020 hardware and simulated backends."""

    @property
    def is_simulated(self) -> bool:
        """Whether this PM5020 backend is a software simulator rather than physical hardware."""
        return False

    @abstractmethod
    def is_connected(self) -> bool: ...

    @property
    @abstractmethod
    def state(self) -> PM5020State: ...

    @property
    def is_ready(self) -> bool:
        """Whether ordinary power readings are currently permitted."""
        return self.state is PM5020State.IDLE

    @abstractmethod
    def connect(self, resource_name: str | None = None) -> None: ...

    @abstractmethod
    def configure_channel(self, channel: PowerChannel, config: ChannelConfig) -> None: ...

    @abstractmethod
    def read_power(self, channel: PowerChannel) -> PowerReading: ...

    @abstractmethod
    def configure_burst(self, config: BurstAcquisitionConfig) -> None: ...

    @abstractmethod
    def start_burst(self) -> None: ...

    @abstractmethod
    def retrieve_burst(
        self,
        *,
        max_samples: int | None = None,
        cancel_event: Event | None = None,
    ) -> BurstPowerData: ...

    @abstractmethod
    def close(self) -> None: ...

    def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None:
        """Release an uncloseable handle only after explicit operator recovery confirmation."""
        if operator_confirmed is not True:
            raise PM5020StateError("Explicit operator recovery confirmation is required to discard an unclosed handle")

    def __enter__(self) -> Self:
        if not self.is_connected():
            raise PM5020StateError("Connect PM5020 before entering its context manager")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


@runtime_checkable
class SupportsPM5020OperatorRecovery(Protocol):
    """Structural contract for PM5020 backends supporting operator-confirmed handle discard."""

    def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None: ...


class AbstractEDFA(ABC):
    """Read-only amplifier contract. Connecting does not authorize emission."""

    @property
    def is_simulated(self) -> bool:
        """Whether this EDFA backend is a software simulator rather than physical hardware."""
        return False

    @property
    @abstractmethod
    def state(self) -> EDFAState: ...

    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def identify(self) -> str: ...

    @abstractmethod
    def read_telemetry(self) -> EDFATelemetry: ...

    @abstractmethod
    def read_configuration(self) -> EDFAConfiguration: ...

    @abstractmethod
    def close(self) -> None: ...

    def __enter__(self) -> Self:
        if self.state is not EDFAState.IDLE:
            raise EDFAStateError(f"EDFA is not ready for queries ({self.state.name.lower()})")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class AbstractPiezo(ABC):
    """Shared contract for 3-axis piezo controllers (hardware MDT69xB and simulators)."""

    VOLTS_PER_NM: ClassVar[float] = 0.0037
    volts_per_nm: float
    port: str | None
    device_id: str | None
    discovered_port: str | None

    @property
    def is_simulated(self) -> bool:
        """Whether this piezo backend is a software simulator rather than physical hardware."""
        return False

    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def connect(self, port: str, baud_rate: int = 115200, timeout: int = 3) -> None: ...

    @abstractmethod
    def disconnect(self) -> None: ...

    def close(self) -> None:
        """Alias for :meth:`disconnect` providing uniform lifecycle parity across instruments."""
        self.disconnect()

    @abstractmethod
    def get_id(self) -> str: ...

    @abstractmethod
    def get_min_voltage(self, axis: str) -> float: ...

    @abstractmethod
    def get_max_voltage(self, axis: str) -> float: ...

    @abstractmethod
    def get_voltage(self, axis: str) -> float: ...

    @abstractmethod
    def set_voltage(self, axis: str, voltage: float) -> None: ...

    @abstractmethod
    def move_nm(self, axis: str, distance_nm: float) -> None: ...

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def is_simulated_piezo(device: object | None) -> bool:
    """Return True when *device* declares itself a simulated piezo backend."""
    if device is None:
        return False
    return bool(getattr(device, "is_simulated", False))


@runtime_checkable
class CameraProtocol(Protocol):
    """Zero-Qt structural contract shared by physical and simulated camera backends."""

    @property
    def identifier(self) -> str: ...

    @property
    def camera_name(self) -> str: ...

    @property
    def flip_horizontal(self) -> bool: ...

    @property
    def flip_handled_by_viewport(self) -> bool: ...

    @property
    def pixel_format(self) -> str: ...

    @property
    def is_mono(self) -> bool | None: ...

    @property
    def is_streaming(self) -> bool: ...

    @property
    def is_simulated(self) -> bool: ...

    def open(self) -> bool: ...

    def close(self) -> None: ...

    def recover_once(self) -> bool: ...

    def cancel_discovery(self) -> None: ...

    def clear_discovery_cancel(self) -> None: ...


@runtime_checkable
class SupportsCameraControls(Protocol):
    """Zero-Qt structural contract for cameras exposing GenICam feature/ROI controls."""

    @property
    def exposure_us(self) -> float: ...

    @property
    def gamma(self) -> float: ...

    @property
    def gain_db(self) -> float: ...

    @property
    def is_auto_exposure_on(self) -> bool: ...

    @property
    def is_auto_gain_on(self) -> bool: ...

    def get_feature_range(self, feature_name: str) -> tuple[Any, Any] | None: ...

    def get_feature_capability(self, feature_name: str) -> FeatureCapability | None: ...

    def is_feature_writable(self, feature_name: str) -> bool: ...

    def get_control_metadata(self, *, refresh: bool = False) -> dict[str, Any] | None: ...

    def get_view_mode_geometry(self, *, refresh: bool = False) -> dict[str, dict[str, Any]] | None: ...

    def get_cached_roi(self) -> ROI | None: ...

    def get_exposure(self) -> float: ...

    def get_gain(self) -> float: ...

    def get_gamma(self) -> float: ...

    def get_capabilities(self, *, refresh: bool = False) -> dict[str, Any] | None: ...

    def get_roi(self) -> ROI | None: ...

    def set_roi(self, roi: ROI) -> bool: ...

    def apply_view_mode(self, width: int, height: int, maximize_rate: bool = True) -> dict[str, Any]: ...

    def restore_view_mode_baseline(self, baseline: dict[str, Any], *, restart_streaming: bool = False) -> None: ...

    def get_frame_rate_capability(self) -> dict[str, Any] | None: ...

    def set_frame_rate(self, value_fps: float) -> bool: ...

    def set_exposure(self, value_us: float) -> bool: ...

    def set_gain(self, value_db: float) -> bool: ...

    def set_gamma(self, value: float) -> bool: ...

    def set_auto_exposure_once(self) -> bool: ...

    def set_auto_gain_once(self) -> bool: ...

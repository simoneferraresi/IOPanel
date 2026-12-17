from abc import ABC, abstractmethod
from dataclasses import dataclass
from threading import Event
from typing import ClassVar

import numpy as np

# Import the new, clean types file, including structured errors.
from .ct400_types import (
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    PowerData,
    ScanWaitResult,
)
from .edfa_types import EDFAConfiguration, EDFAState, EDFATelemetry
from .pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020State,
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
        laser_input: LaserInput,
        enable: Enable,
        gpib_address: int,
        laser_type: LaserSource,
        min_wavelength: float,
        max_wavelength: float,
        speed: int,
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


def is_simulated_piezo(device: object | None) -> bool:
    """Return True when *device* declares itself a simulated piezo backend."""
    if device is None:
        return False
    return bool(getattr(device, "is_simulated", False))

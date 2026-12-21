"""Layer 3C narrow host protocols breaking the MainWindow <-> panel TYPE_CHECKING cycle."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from PySide6.QtCore import SignalInstance

    from config_model import AppConfig
    from hardware.interfaces import AbstractCT400
    from hardware.pm5020_types import ChannelConfig, PowerChannel
    from logic.ct400_state_machine import CT400ConnectionSnapshot
    from logic.pm5020_monitor import PM5020MonitorWorker
    from logic.synchronized_owner_leases import SynchronizedOwnerLeases


class CalibrationBlockableProtocol(Protocol):
    """Minimal monitor-panel surface used by CT400 supervised calibration."""

    def set_calibration_blocked(self, blocked: bool) -> None: ...


class PM5020PanelProtocol(Protocol):
    """Narrow public surface of PM5020Panel consumed by SimulatedSHGPanel."""

    @property
    def backend_mode(self) -> str: ...

    @property
    def worker(self) -> PM5020MonitorWorker: ...

    @property
    def sync_arm_requested(self) -> SignalInstance: ...

    @property
    def sync_triggers_delivered(self) -> SignalInstance: ...

    @property
    def sync_retrieve_requested(self) -> SignalInstance: ...

    @property
    def sync_cleanup_requested(self) -> SignalInstance: ...

    def synchronized_channel_configs(self) -> tuple[tuple[PowerChannel, ChannelConfig], ...]: ...

    def begin_synchronized_handoff(self, token: int) -> int: ...

    def finish_synchronized_handoff(self) -> None: ...

    def request_synchronized_recovery(self, operator_confirmed: bool = True) -> None: ...

    def refresh_after_external_recovery(self) -> None: ...


class MainWindowHostProtocol(Protocol):
    """Narrow public host surface consumed by SimulatedSHGPanel and CT400SupervisedCampaignDialog.

    Lives in Layer 3C ``ui/host_protocols.py`` so Layer 3A ``ui/primitives/*`` stays
    zero-hardware/zero-config and sibling panels never import ``ui.main_window``.
    """

    @property
    def config(self) -> AppConfig: ...

    @property
    def ct400_device(self) -> AbstractCT400 | None: ...

    @property
    def synchronized_owner_leases(self) -> SynchronizedOwnerLeases: ...

    @property
    def pm5020_panel(self) -> PM5020PanelProtocol: ...

    @property
    def control_panel(self) -> Any: ...

    @property
    def histogram_control(self) -> CalibrationBlockableProtocol: ...

    def ct400_connection_snapshot(self) -> CT400ConnectionSnapshot: ...

    def initialized_pm5020_panel(self) -> PM5020PanelProtocol | None: ...

    def is_ct400_available_for_new_operation(self) -> bool: ...

    def is_ct400_campaign_active(self) -> bool: ...

    def is_edfa_disconnected(self) -> bool: ...

    def is_shutdown_requested(self) -> bool: ...

    def is_shutdown_in_progress(self) -> bool: ...

    def is_shutdown_complete(self) -> bool: ...

    def begin_synchronized_acquisition_ui(self) -> None: ...

    def restore_synchronized_ct400_ui(self) -> None: ...

    def refresh_synchronized_status_ui(self, *, refresh_ct400_visuals: bool = False) -> None: ...

    def set_ct400_next_connect_speed_override(self, speed_nm_s: int | None) -> None: ...

    def request_deferred_close(self) -> None: ...

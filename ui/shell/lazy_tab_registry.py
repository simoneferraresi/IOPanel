"""Deferred tab registry and sole function-scoped importer of inactive MainWindow tabs (Layer 4)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtCore import QObject, QSignalBlocker, Slot
from PySide6.QtWidgets import QHBoxLayout, QLabel, QTabWidget, QWidget

from logic.matlab_engine_manager import MatlabEngineManager, MatlabEngineState
from logic.scan_settings import ScanSettings
from ui.shell.app_services import AppServices

if TYPE_CHECKING:
    from ui.alignment_panel import AlignmentPanel
    from ui.ct400_scan_panel import CT400ControlPanel
    from ui.edfa_panel import EDFAReadOnlyPanel
    from ui.host_protocols import MainWindowHostProtocol
    from ui.plots.scan_plot_widget import PlotWidget
    from ui.pm5020_panel import PM5020Panel
    from ui.shg_synchronized_panel import SimulatedSHGPanel

logger = logging.getLogger("LabApp.shell.lazy_tab_registry")

__all__ = [
    "DEFERRED_TAB_LABELS",
    "LazyTabBindings",
    "LazyTabHooks",
    "LazyTabRegistry",
]

DEFERRED_TAB_LABELS: tuple[str, ...] = (
    "Wavelength Scan",
    "Auto Alignment",
    "Thorlabs PM5020",
    "IPG EDFA",
    "SHG (Simulation)",
)

_TAB_KEY_ATTRS: dict[str, str] = {
    "first_tab": "_first_tab",
    "scan": "_control_panel",
    "control_panel": "_control_panel",
    "plot": "_plot_widget",
    "plot_widget": "_plot_widget",
    "alignment": "_alignment_tab",
    "pm5020": "_pm5020_panel",
    "edfa": "_edfa_panel",
    "shg": "_shg_tab",
}


@dataclass(frozen=True, slots=True)
class LazyTabBindings:
    """Core widgets and shared scan/MATLAB services bound to ``LazyTabRegistry``."""

    tab_widget: QTabWidget
    shared_scan_settings: ScanSettings
    get_matlab_engine_manager: Callable[[], MatlabEngineManager]
    placeholders: dict[int, QWidget]


@dataclass(frozen=True, slots=True)
class LazyTabHooks:
    """MainWindow callbacks invoked during per-tab initialization without importing ``ui.main_window``."""

    initialize_scan_tab: Callable[[Any, Any], None]
    on_alignment_tab_ready: Callable[[Any], None]
    connect_pm5020_signals: Callable[[Any], None]
    on_pm5020_tab_ready: Callable[[Any], None]
    connect_edfa_signals: Callable[[Any], None]
    on_edfa_tab_ready: Callable[[Any], None]


class LazyTabRegistry(QObject):
    """Manage deferred construction and placeholder replacement for inactive ``MainWindow`` tabs."""

    def __init__(
        self,
        host_window: QWidget,
        services: AppServices,
        bindings: LazyTabBindings,
        hooks: LazyTabHooks,
    ) -> None:
        super().__init__(host_window)
        self._host_window = host_window
        self._services = services
        self._tab_widget = bindings.tab_widget
        self._shared_scan_settings = bindings.shared_scan_settings
        self._get_matlab_engine_manager = bindings.get_matlab_engine_manager
        self._placeholders = bindings.placeholders
        self._hooks = hooks
        self._constructing = False

        self._first_tab: QWidget | None = None
        self._control_panel: CT400ControlPanel | None = None
        self._plot_widget: PlotWidget | None = None
        self._alignment_tab: AlignmentPanel | None = None
        self._pm5020_panel: PM5020Panel | None = None
        self._edfa_panel: EDFAReadOnlyPanel | None = None
        self._shg_tab: SimulatedSHGPanel | None = None

    @property
    def placeholders(self) -> dict[int, QWidget]:
        return self._placeholders

    @property
    def is_constructing(self) -> bool:
        return self._constructing

    @is_constructing.setter
    def is_constructing(self, value: bool) -> None:
        self._constructing = bool(value)

    @property
    def first_tab(self) -> QWidget | None:
        return self._first_tab

    @first_tab.setter
    def first_tab(self, value: QWidget | None) -> None:
        self._first_tab = value

    @property
    def control_panel(self) -> CT400ControlPanel | None:
        return self._control_panel

    @control_panel.setter
    def control_panel(self, value: CT400ControlPanel | None) -> None:
        self._control_panel = value

    @property
    def plot_widget(self) -> PlotWidget | None:
        return self._plot_widget

    @plot_widget.setter
    def plot_widget(self, value: PlotWidget | None) -> None:
        self._plot_widget = value

    @property
    def alignment_tab(self) -> AlignmentPanel | None:
        return self._alignment_tab

    @alignment_tab.setter
    def alignment_tab(self, value: AlignmentPanel | None) -> None:
        self._alignment_tab = value

    @property
    def pm5020_panel(self) -> PM5020Panel | None:
        return self._pm5020_panel

    @pm5020_panel.setter
    def pm5020_panel(self, value: PM5020Panel | None) -> None:
        self._pm5020_panel = value

    @property
    def edfa_panel(self) -> EDFAReadOnlyPanel | None:
        return self._edfa_panel

    @edfa_panel.setter
    def edfa_panel(self, value: EDFAReadOnlyPanel | None) -> None:
        self._edfa_panel = value

    @property
    def shg_tab(self) -> SimulatedSHGPanel | None:
        return self._shg_tab

    @shg_tab.setter
    def shg_tab(self, value: SimulatedSHGPanel | None) -> None:
        self._shg_tab = value

    def get_if_created(self, tab_key: str) -> Any | None:
        """Return an already-constructed tab/panel by key without triggering lazy creation."""
        attr = _TAB_KEY_ATTRS.get(tab_key)
        if attr is None:
            raise KeyError(f"Unknown lazy tab key: {tab_key!r}")
        return getattr(self, attr)

    def initialized_panel(self, tab_key: str) -> Any | None:
        """Alias of ``get_if_created`` for host facade readability."""
        return self.get_if_created(tab_key)

    def reset_for_test_reuse(self) -> None:
        """Reset transient registry flags between reused test cases."""
        self._constructing = False

    @Slot(int)
    def on_tab_selected(self, index: int) -> None:
        if index in self._placeholders and not self._services.shutdown_coordinator.shutdown_requested:
            self.ensure_tab(index)

    def ensure_tab(self, index: int) -> None:
        """Construct an inactive panel once on the GUI thread when requested.

        Replacing the placeholder never changes tab indices. Qt signals are
        blocked only during tab replacement, avoiding recursive initialization.
        Imports follow the same per-tab boundary so registering one panel never
        imports its inactive siblings.
        """
        if index not in self._placeholders or self._constructing:
            return
        if self._services.shutdown_coordinator.shutdown_requested:
            return
        # SHG's simulation owner uses the PM5020 worker. Initialize that dependency
        # on demand *before* entering the construction guard.
        if index == 5 and self._pm5020_panel is None:
            self.ensure_tab(3)
        self._constructing = True
        placeholder = self._placeholders[index]
        panel: QWidget | None = None
        try:
            panel = self._build_tab(index)
            if panel is None:
                return
            self._replace_placeholder(index, panel, placeholder)
            self._register_ready_tab(index, panel)
        except Exception:
            logger.exception("Could not construct deferred tab %d", index)
            self._rollback_failed_tab(index, panel, placeholder)
            raise
        finally:
            self._constructing = False

    def _build_tab(self, index: int) -> QWidget | None:
        builders: dict[int, Callable[[], QWidget]] = {
            1: self._build_scan_tab,
            2: self._build_alignment_tab,
            3: self._build_pm5020_tab,
            4: self._build_edfa_tab,
            5: self._build_shg_tab,
        }
        builder = builders.get(index)
        return builder() if builder is not None else None

    def _build_scan_tab(self) -> QWidget:
        from ui.ct400_scan_panel import CT400ControlPanel
        from ui.plots.scan_plot_widget import PlotWidget

        container = QWidget(self._tab_widget)
        try:
            layout = QHBoxLayout(container)
            scan_panel = CT400ControlPanel(
                self._shared_scan_settings,
                None,
                self._services.config,
                parent=container,
            )
            matlab_manager = self._get_matlab_engine_manager()
            scan_plot = PlotWidget(
                self._shared_scan_settings,
                container,
                self._services.settings,
                matlab_manager,
            )
            layout.addWidget(scan_panel, stretch=0)
            layout.addWidget(scan_plot, stretch=1)

            # Fully initialize the scan graph while it is still owned by this
            # temporary container and the placeholder remains intact.
            self._first_tab = container
            self._control_panel = scan_panel
            self._plot_widget = scan_plot
            self._hooks.initialize_scan_tab(scan_panel, scan_plot)
            if matlab_manager.state is MatlabEngineState.READY:
                scan_plot.notify_matlab_engine_ready()
            return container
        except Exception:
            container.deleteLater()
            raise

    def _build_alignment_tab(self) -> QWidget:
        from ui.alignment_panel import AlignmentPanel

        return AlignmentPanel(None, None, None, self._host_window, config=self._services.config)

    def _build_pm5020_tab(self) -> QWidget:
        from ui.pm5020_panel import PM5020Panel

        instruments = self._services.config.instruments
        panel = PM5020Panel(
            self._host_window,
            backend_mode=instruments.pm5020_backend,
            resource_name=instruments.pm5020_resource_name,
            wrapper_path=instruments.pm5020_wrapper_path,
            dll_path=instruments.pm5020_dll_path,
            wrapper_sha256=instruments.pm5020_wrapper_sha256,
            lease_registry=self._services.device_lease_registry,
            settings=self._services.settings,
        )
        self._hooks.connect_pm5020_signals(panel)
        return panel

    def _build_edfa_tab(self) -> QWidget:
        from ui.edfa_panel import EDFAReadOnlyPanel

        edfa_options = self._services.config.instruments
        panel = EDFAReadOnlyPanel(
            self._host_window,
            backend_mode=edfa_options.edfa_backend,
            resource_name=edfa_options.edfa_gpib_resource_name,
            timeout_ms=edfa_options.edfa_gpib_timeout_ms,
            write_termination=edfa_options.edfa_gpib_write_termination,
            read_termination=edfa_options.edfa_gpib_read_termination,
        )
        self._hooks.connect_edfa_signals(panel)
        return panel

    def _build_shg_tab(self) -> QWidget:
        from ui.shg_synchronized_panel import SimulatedSHGPanel

        return SimulatedSHGPanel(cast("MainWindowHostProtocol", self._host_window))

    def _replace_placeholder(self, index: int, panel: QWidget, placeholder: QWidget) -> None:
        current = self._tab_widget.currentIndex()
        label = self._tab_widget.tabText(index)
        with QSignalBlocker(self._tab_widget):
            # Qt can select the next page when removing the current tab, even if
            # currentChanged is blocked. Select the replacement *before* removing
            # the placeholder to avoid a transient showEvent on a neighboring tab.
            self._tab_widget.insertTab(index, panel, label)
            if current == index:
                self._tab_widget.setCurrentIndex(index)
            self._tab_widget.removeTab(index + 1)
            self._tab_widget.setCurrentIndex(current)
        self._placeholders.pop(index)
        placeholder.deleteLater()
        # Refresh the selected page's minimum so the camera splitter can shrink.
        self._tab_widget.updateGeometry()

    def _register_ready_tab(self, index: int, panel: QWidget) -> None:
        if index == 2:
            self._alignment_tab = cast("AlignmentPanel", panel)
            self._hooks.on_alignment_tab_ready(self._alignment_tab)
        elif index == 3:
            self._pm5020_panel = cast("PM5020Panel", panel)
            self._hooks.on_pm5020_tab_ready(self._pm5020_panel)
        elif index == 4:
            self._edfa_panel = cast("EDFAReadOnlyPanel", panel)
            self._hooks.on_edfa_tab_ready(self._edfa_panel)
        elif index == 5:
            self._shg_tab = cast("SimulatedSHGPanel", panel)

    def _rollback_failed_tab(self, index: int, panel: QWidget | None, placeholder: QWidget) -> None:
        if index == 1:
            self._first_tab = None
            self._control_panel = None
            self._plot_widget = None
        if panel is not None:
            panel.deleteLater()
        if index in self._placeholders:
            loading = placeholder.findChild(QLabel)
            if loading is not None:
                loading.setText("View initialization failed; switch away and back to retry")

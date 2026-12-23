"""Static MainWindow core layout, status bar, cinema banner, and menu builder (Layer 3B)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from logic.config_model import AppConfig
from ui.active_page_tabs import ActivePageTabWidget
from ui.assets import ui_icon
from ui.constants import CINEMA_MODE_BANNER_STYLE, GLOBAL_STATUS_BAR_STYLE, ID_CT400_STATUS_LABEL

logger = logging.getLogger("LabApp.main_window_layout")

__all__ = ["MainWindowMenuCallbacks", "MainWindowUiParts", "build_main_window_ui"]


@dataclass(frozen=True, slots=True)
class MainWindowMenuCallbacks:
    """Explicit menu/shortcut slot bindings keeping layout construction decoupled from ``ui.main_window``."""

    exit_cinema_mode: Callable[[], None]
    open_scan_file: Callable[[], None]
    add_scan_to_plot: Callable[[], None]
    close_window: Callable[[], Any]
    show_camera_discovery: Callable[[], None]
    show_third_party_notices: Callable[[], None]
    show_about: Callable[[], None]
    refresh_instruments: Callable[[], None]
    retry_ct400: Callable[[], None]
    ct400_connect: Callable[[bool], None]
    pm5020_connect: Callable[[], None]
    edfa_connect: Callable[[], None]
    piezo_connect_left: Callable[[], None]
    piezo_connect_right: Callable[[], None]
    show_piezo_config: Callable[[], None]
    show_ct400_calibration: Callable[[], None]
    show_ct400_campaign: Callable[[], None]
    show_appearance: Callable[[], None]
    toggle_log_console: Callable[[bool], None]
    set_cinema_mode: Callable[[bool], None]


@dataclass(frozen=True, slots=True)
class MainWindowUiParts:
    """Core widgets, shortcuts, and menu actions constructed before shell controllers."""

    cinema_mode_banner: QFrame
    cinema_mode_banner_label: QLabel
    exit_cinema_mode_btn: QPushButton
    cinema_mode_escape_shortcut: QShortcut
    main_splitter: QSplitter
    camera_container: QWidget
    camera_layout: QHBoxLayout
    control_container: QWidget
    tab_widget: ActivePageTabWidget
    second_tab: QWidget
    histogram_control: Any
    histogram_widget: Any
    histogram_plot_container: QWidget
    histogram_plot_layout: QVBoxLayout
    initial_tab_placeholders: dict[int, QWidget]
    edfa_observations_status_label: QLabel
    ct400_status_label: QLabel
    cameras_status_label: QLabel
    pm5020_status_label: QLabel
    matlab_status_label: QLabel
    activity_status_label: QLabel
    file_menu: QMenu
    view_menu: QMenu
    instrument_menu: QMenu
    cameras_menu: QMenu
    help_menu: QMenu
    open_scan_action: QAction
    add_scan_action: QAction
    third_party_notices_action: QAction
    about_action: QAction
    ct400_retry_action: QAction
    ct400_connect_action: QAction
    pm5020_connect_action: QAction
    edfa_connect_action: QAction
    piezo_connect_left_action: QAction
    piezo_connect_right_action: QAction
    piezo_config_action: QAction
    discover_cameras_action: QAction
    application_icon_action: QAction
    log_console_action: QAction
    cinema_mode_action: QAction


@dataclass(frozen=True, slots=True)
class _ActionSpec:
    text: str
    slot: Callable[..., Any]
    icon_name: str | None = None
    object_name: str | None = None
    status_tip: str | None = None
    checkable: bool = False


def _add_action(window: QMainWindow, menu: QMenu, spec: _ActionSpec) -> QAction:
    action = QAction(ui_icon(spec.icon_name), spec.text, window) if spec.icon_name else QAction(spec.text, window)
    if spec.object_name:
        action.setObjectName(spec.object_name)
    if spec.status_tip:
        action.setStatusTip(spec.status_tip)
    if spec.checkable:
        action.setCheckable(True)
    action.triggered.connect(spec.slot)
    menu.addAction(action)
    return action


def _build_status_bar(window: QMainWindow, config: AppConfig) -> tuple[QLabel, QLabel, QLabel, QLabel, QLabel, QLabel]:
    status_bar = QStatusBar()
    status_bar.setStyleSheet(GLOBAL_STATUS_BAR_STYLE)
    window.setStatusBar(status_bar)
    edfa_text = (
        "EDFA [SIM]: Disconnected" if config.instruments.edfa_backend == "simulation" else "EDFA [GPIB]: Disconnected"
    )
    edfa_label = QLabel(edfa_text)
    edfa_label.setObjectName("edfaObservationsStatusLabel")
    edfa_label.setToolTip(edfa_text)
    edfa_label.setMinimumWidth(150)
    edfa_label.setContentsMargins(6, 0, 4, 0)
    edfa_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    status_bar.addPermanentWidget(edfa_label, 1)
    ct400_label = QLabel("CT400: Initializing...")
    ct400_label.setObjectName(ID_CT400_STATUS_LABEL)
    status_bar.addPermanentWidget(ct400_label)
    cameras_label = QLabel("Cameras: Initializing")
    pm5020_label = QLabel("PM5020: Disconnected")
    matlab_label = QLabel("MATLAB: Idle")
    activity_label = QLabel("Activity: Idle")
    for label, name in (
        (cameras_label, "camerasStatusLabel"),
        (pm5020_label, "pm5020StatusLabel"),
        (matlab_label, "matlabStatusLabel"),
        (activity_label, "activityStatusLabel"),
    ):
        label.setObjectName(name)
        label.setMargin(4)
        status_bar.addPermanentWidget(label)
    status_bar.showMessage("Ready.", 3000)
    return (edfa_label, ct400_label, cameras_label, pm5020_label, matlab_label, activity_label)


def _build_instrument_menu(
    window: QMainWindow, menu: QMenu, cb: MainWindowMenuCallbacks
) -> tuple[QAction, QAction, QAction, QAction, QAction, QAction, QAction]:
    _add_action(
        window,
        menu,
        _ActionSpec(
            "Refresh Instruments",
            cb.refresh_instruments,
            icon_name="refresh.svg",
            status_tip="Scan for newly connected CT400 or Piezo devices",
        ),
    )
    ct400_retry = _add_action(
        window,
        menu,
        _ActionSpec(
            "Retry CT400 Initialization",
            cb.retry_ct400,
            object_name="retryCT400InitializationAction",
            status_tip="Retry physical CT400 initialization without scanning other instruments",
        ),
    )
    menu.addSeparator()
    ct400_connect = _add_action(
        window, menu, _ActionSpec("", cb.ct400_connect, status_tip="Connect/Disconnect CT400 device", checkable=True)
    )
    pm5020_connect = _add_action(
        window,
        menu,
        _ActionSpec(
            "Connect PM5020",
            cb.pm5020_connect,
            object_name="pm5020ConnectAction",
            status_tip="Connect or disconnect the configured PM5020 backend",
            checkable=True,
        ),
    )
    edfa_connect = _add_action(
        window,
        menu,
        _ActionSpec(
            "Connect EDFA",
            cb.edfa_connect,
            object_name="edfaConnectAction",
            status_tip="Connect or disconnect the read-only IPG EDFA backend",
            checkable=True,
        ),
    )
    piezo_left = _add_action(
        window,
        menu,
        _ActionSpec("Connect Left Piezo", cb.piezo_connect_left, object_name="connectLeftPiezoAction", checkable=True),
    )
    piezo_right = _add_action(
        window,
        menu,
        _ActionSpec(
            "Connect Right Piezo", cb.piezo_connect_right, object_name="connectRightPiezoAction", checkable=True
        ),
    )
    piezo_config = _add_action(
        window,
        menu,
        _ActionSpec(
            "Configure Piezo Controllers…",
            cb.show_piezo_config,
            object_name="configurePiezoControllersAction",
            status_tip="Inspect USB identities and prepare explicit Left/Right bindings",
        ),
    )
    menu.addSeparator()
    _add_action(
        window,
        menu,
        _ActionSpec(
            "CT400 ETA Calibration…",
            cb.show_ct400_calibration,
            object_name="ct400EtaCalibrationAction",
            status_tip="Preview and configure a supervised CT400 calibration campaign",
        ),
    )
    _add_action(
        window,
        menu,
        _ActionSpec(
            "CT400 ETA Campaign (Supervised)…",
            cb.show_ct400_campaign,
            object_name="ct400SupervisedCampaignAction",
            status_tip="Operator-supervised CT400 ETA campaign; no unattended execution",
        ),
    )
    return (ct400_retry, ct400_connect, pm5020_connect, edfa_connect, piezo_left, piezo_right, piezo_config)


def build_main_window_ui(
    window: QMainWindow,
    config: AppConfig,
    *,
    hist_control_cls: Callable[..., Any],
    hist_widget_cls: Callable[..., Any],
    deferred_tab_labels: tuple[str, ...],
    callbacks: MainWindowMenuCallbacks,
) -> MainWindowUiParts:
    """Build MainWindow geometry, central layout, Tab-0 monitor, placeholders, status bar, and menus."""
    window.setWindowTitle(config.app_name)
    window.setMinimumSize(1200, 800)
    try:
        screen = QApplication.primaryScreen().availableGeometry()
        window.resize(
            int(screen.width() * config.ui.initial_width_ratio), int(screen.height() * config.ui.initial_height_ratio)
        )
    except Exception as exc:  # noqa: BLE001 - best-effort screen geometry sizing.
        logger.warning("Could not set initial size based on screen: %s", exc)
        window.resize(1280, 850)

    central = QWidget()
    window.setCentralWidget(central)
    main_layout = QVBoxLayout(central)
    main_layout.setContentsMargins(5, 5, 5, 5)
    main_layout.setSpacing(5)

    banner = QFrame(central)
    banner.setObjectName("cinemaModeBanner")
    banner.setStyleSheet(CINEMA_MODE_BANNER_STYLE)
    banner_layout = QHBoxLayout(banner)
    banner_layout.setContentsMargins(8, 3, 8, 3)
    banner_layout.setSpacing(8)
    banner_label = QLabel("Cinema Mode active — press Esc, F11, or double-click a camera to restore controls.", banner)
    exit_cinema_btn = QPushButton("Exit Cinema Mode", banner)
    exit_cinema_btn.setObjectName("exitCinemaModeButton")
    exit_cinema_btn.clicked.connect(callbacks.exit_cinema_mode)
    banner_layout.addWidget(banner_label)
    banner_layout.addStretch(1)
    banner_layout.addWidget(exit_cinema_btn)
    banner.hide()
    main_layout.addWidget(banner)
    esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), window)
    esc_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
    esc_shortcut.setEnabled(False)
    esc_shortcut.activated.connect(callbacks.exit_cinema_mode)

    splitter = QSplitter(Qt.Orientation.Vertical)
    splitter.setHandleWidth(6)
    splitter.setChildrenCollapsible(False)
    camera_container = QWidget()
    camera_layout = QHBoxLayout(camera_container)
    camera_layout.setContentsMargins(0, 0, 0, 0)
    camera_layout.setSpacing(5)
    control_container = QWidget()
    control_layout = QVBoxLayout(control_container)
    control_layout.setContentsMargins(0, 0, 0, 0)
    control_layout.setSpacing(5)
    tab_widget = ActivePageTabWidget()
    tab_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    control_layout.addWidget(tab_widget)
    splitter.addWidget(camera_container)
    splitter.addWidget(control_container)
    cam_h = int(window.height() * 0.6)
    splitter.setSizes([cam_h, window.height() - cam_h])
    main_layout.addWidget(splitter)

    second_tab = QWidget()
    second_layout = QHBoxLayout(second_tab)
    hist_ctrl = hist_control_cls(None, config)
    hist_widget = hist_widget_cls(hist_ctrl, [cb.text() for cb in hist_ctrl.detector_cbs])
    hist_container = QWidget()
    hist_layout = QVBoxLayout(hist_container)
    hist_layout.setContentsMargins(0, 0, 0, 0)
    hist_layout.setSpacing(4)
    hist_layout.addWidget(hist_widget, stretch=1)
    second_layout.addWidget(hist_ctrl, stretch=0)
    second_layout.addWidget(hist_container, stretch=1)
    tab_widget.addTab(second_tab, "Power Monitor")

    placeholders: dict[int, QWidget] = {}
    for label in deferred_tab_labels:
        idx = tab_widget.count()
        placeholder = QWidget(tab_widget)
        placeholder.setObjectName(f"DeferredTab{idx}")
        loading = QLabel(f"Select {label} to initialize this view", placeholder)
        loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        QVBoxLayout(placeholder).addWidget(loading)
        placeholders[idx] = placeholder
        tab_widget.addTab(placeholder, label)
    tab_widget.setCurrentIndex(0)

    edfa_lbl, ct400_lbl, cams_lbl, pm_lbl, mat_lbl, act_lbl = _build_status_bar(window, config)
    menu_bar = window.menuBar()
    file_menu = menu_bar.addMenu("&File")
    open_act = _add_action(
        window,
        file_menu,
        _ActionSpec(
            "Open Scan...",
            callbacks.open_scan_file,
            object_name="openScanAction",
            status_tip="Open a saved IOPanel schema-v2 scan for offline plotting",
        ),
    )
    add_act = _add_action(
        window,
        file_menu,
        _ActionSpec(
            "Add Scan to Plot...",
            callbacks.add_scan_to_plot,
            object_name="addScanToPlotAction",
            status_tip="Add a saved IOPanel schema-v2 scan as a separate plot overlay",
        ),
    )
    file_menu.addSeparator()
    _add_action(
        window,
        file_menu,
        _ActionSpec("E&xit", callbacks.close_window, icon_name="exit.svg", status_tip="Exit the application"),
    )

    view_menu = menu_bar.addMenu("&View")
    inst_menu = menu_bar.addMenu("&Instruments")
    ct400_retry, ct400_conn, pm_conn, edfa_conn, pz_l, pz_r, pz_cfg = _build_instrument_menu(
        window, inst_menu, callbacks
    )
    cams_menu = menu_bar.addMenu("&Cameras")
    discover_cams_act = _add_action(
        window,
        cams_menu,
        _ActionSpec(
            "Discover Cameras...",
            callbacks.show_camera_discovery,
            status_tip="List all available Vimba cameras and their IDs",
        ),
    )
    help_menu = menu_bar.addMenu("&Help")
    notices_act = _add_action(
        window,
        help_menu,
        _ActionSpec(
            "&Third-Party Notices…",
            callbacks.show_third_party_notices,
            object_name="thirdPartyNoticesAction",
            status_tip="View third-party open-source licenses and font notices",
        ),
    )
    help_menu.addSeparator()
    about_act = _add_action(
        window, help_menu, _ActionSpec("&About", callbacks.show_about, status_tip="Show application information")
    )

    icon_act = _add_action(
        window,
        view_menu,
        _ActionSpec(
            "Application Icon…",
            callbacks.show_appearance,
            object_name="applicationIconAction",
            status_tip="Choose the icon shown by IOPanel while it is running",
        ),
    )
    log_act = _add_action(window, view_menu, _ActionSpec("Log Console", callbacks.toggle_log_console, checkable=True))
    log_act.setShortcut("F12")
    log_act.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
    cinema_act = _add_action(
        window,
        view_menu,
        _ActionSpec(
            "Cinema Mode",
            callbacks.set_cinema_mode,
            object_name="cinemaModeAction",
            status_tip="Hide lower control tabs and status bar for unobstructed camera view (Esc or F11 to exit)",
            checkable=True,
        ),
    )
    cinema_act.setShortcut(QKeySequence("F11"))
    cinema_act.setShortcutContext(Qt.ShortcutContext.WindowShortcut)

    return MainWindowUiParts(
        banner,
        banner_label,
        exit_cinema_btn,
        esc_shortcut,
        splitter,
        camera_container,
        camera_layout,
        control_container,
        tab_widget,
        second_tab,
        hist_ctrl,
        hist_widget,
        hist_container,
        hist_layout,
        placeholders,
        edfa_lbl,
        ct400_lbl,
        cams_lbl,
        pm_lbl,
        mat_lbl,
        act_lbl,
        file_menu,
        view_menu,
        inst_menu,
        cams_menu,
        help_menu,
        open_act,
        add_act,
        notices_act,
        about_act,
        ct400_retry,
        ct400_conn,
        pm_conn,
        edfa_conn,
        pz_l,
        pz_r,
        pz_cfg,
        discover_cams_act,
        icon_act,
        log_act,
        cinema_act,
    )

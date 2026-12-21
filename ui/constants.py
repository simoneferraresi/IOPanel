"""
Centralized constants for the UI to avoid magic strings and numbers.
This file defines a shared "language" between different UI components.
"""

# =============================================================================
# Object Names for QSS Styling and Widget Identification
# =============================================================================
ID_SCAN_BUTTON = "scanButton"
ID_MONITOR_BUTTON = "monitorButton"
ID_CT400_SCAN_PANEL = "ct400ScanPanel"
ID_CT400_MONITOR_PANEL = "ct400MonitorPanel"
ID_CT400_STATUS_LABEL = "ct400StatusLabel"


# =============================================================================
# Dynamic Property Names for Styling and Logic
# =============================================================================
PROP_SCANNING = "scanning"
PROP_MONITORING = "monitoring"
PROP_STATUS = "status"


# =============================================================================
# Operation Types for Worker Threads and Signals
# =============================================================================
OP_AUTO_EXPOSURE = "auto_exposure"
OP_AUTO_GAIN = "auto_gain"


# =============================================================================
# UI Timing and Behavior Constants
# =============================================================================
MONITOR_TIMER_INTERVAL_MS = 250
HISTOGRAM_UPDATE_INTERVAL_MS = 50
CAMERA_WATCHDOG_INTERVAL_MS = 3000
CAMERA_RESIZE_EVENT_THROTTLE_MS = 100  # Minimum time between resize event processing
CAMERA_RESIZE_UPDATE_DELAY_MS = 50  # Delay after a resize event before redrawing


# =============================================================================
# Shared UI Status Messages
# =============================================================================
MSG_CAMERA_CONNECTING = "Connecting to\n{}"
MSG_CAMERA_WAITING = "Waiting for frames..."
MSG_SCAN_READY = "Status: Ready"
MSG_SCAN_SCANNING = "Status: Scanning…"
MSG_SCAN_STOPPING = "Status: Stopping…"
MSG_SCAN_COMPLETED = "Status: Completed"
MSG_SCAN_COMPLETED_WITH_WARNING = "Status: Completed with warning"
MSG_SCAN_CANCELLED = "Status: Cancelled"
MSG_SCAN_FAILED = "Status: Failed"


# =============================================================================
# Shared MainWindow Shell Stylesheets
# =============================================================================
GLOBAL_STATUS_BAR_STYLE = """
QStatusBar QLabel[status] {
    border-radius: 3px;
    padding: 1px 6px;
}
QStatusBar QLabel[status="error"] {
    background-color: #fdecea;
    color: #8b1e1e;
    border: 1px solid #f5c2c7;
    font-weight: 600;
}
QStatusBar QLabel[status="warning"],
QStatusBar QLabel[status="mixed"] {
    background-color: #fff4e5;
    color: #7a4100;
    border: 1px solid #f5c27b;
    font-weight: 600;
}
QStatusBar QLabel[status="connected"],
QStatusBar QLabel[status="ready"] {
    background-color: #e8f5e9;
    color: #1b5e20;
    border: 1px solid #a5d6a7;
}
QStatusBar QLabel[status="busy"],
QStatusBar QLabel[status="initializing"] {
    background-color: #e3f2fd;
    color: #0d47a1;
    border: 1px solid #90caf9;
}
QStatusBar QLabel[status="simulated"] {
    background-color: #f3e8ff;
    color: #5b21b6;
    border: 1px solid #d8b4fe;
}
QStatusBar QLabel[status="disconnected"],
QStatusBar QLabel[status="unavailable"],
QStatusBar QLabel[status="disabled"],
QStatusBar QLabel[status="idle"] {
    background-color: transparent;
    color: #555555;
    border: 1px solid transparent;
}
"""

CINEMA_MODE_BANNER_STYLE = """
QFrame#cinemaModeBanner {
    background-color: #eef5ff;
    border: 1px solid #b6d4fe;
    border-radius: 4px;
}
QFrame#cinemaModeBanner QLabel {
    color: #0d47a1;
}
"""

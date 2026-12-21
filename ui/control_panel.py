"""Compatibility facade re-exporting CT400 control panels, workers, and test-patched globals."""

from __future__ import annotations

import logging
import time
from datetime import datetime

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QMessageBox

from logic.ct400_panel_presenter import ScanRequest
from logic.ct400_scan_worker import ScanSafetyIssue, ScanWorker
from logic.ct400_workers import (
    CT400ConnectionSignals,
    CT400ConnectionWorker,
    PowerFetchWorker,
)
from logic.power_monitor_recording import PowerMonitorRecording
from logic.scan_settings import ScanSettings
from ui.ct400_common_controls import CT400CommonLaserGroup
from ui.ct400_monitor_panel import HistogramControlPanel
from ui.ct400_scan_panel import CT400ControlPanel

logger = logging.getLogger("LabApp.control_panel")

__all__ = [
    "CT400CommonLaserGroup",
    "CT400ConnectionSignals",
    "CT400ConnectionWorker",
    "CT400ControlPanel",
    "HistogramControlPanel",
    "PowerFetchWorker",
    "PowerMonitorRecording",
    "QMessageBox",
    "QThread",
    "ScanRequest",
    "ScanSafetyIssue",
    "ScanSettings",
    "ScanWorker",
    "datetime",
    "logger",
    "time",
]

"""Regression tests for SimulatedSHGPanel lazy EDFA check (IOP-038 Pt D / ARCH-009)."""

from __future__ import annotations

from PySide6.QtCore import QSettings
from PySide6.QtTest import QSignalSpy

from app_settings import AppSettings
from config_model import AppConfig
from hardware.dummy_ct400 import DummyCT400
from hardware.edfa_types import EDFAState
from ui import main_window as main_window_module
from ui import plot_widgets


def _make_shg_window(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(main_window_module.MainWindow, "_begin_lazy_init", lambda _self: None)
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", False)
    config = AppConfig(
        instruments={
            "ct400_backend": "simulation",
            "pm5020_backend": "simulation",
            "edfa_backend": "simulation",
        },
        cameras={},
    )
    settings = AppSettings(QSettings(str(tmp_path / "shg-lazy-edfa.ini"), QSettings.Format.IniFormat))
    window = main_window_module.MainWindow(config, settings=settings)
    qtbot.addWidget(window)
    window._on_ct400_initialized(DummyCT400(scan_duration=0))
    return window


def test_shg_start_capture_never_eagerly_instantiates_lazy_edfa_panel(qtbot, monkeypatch, tmp_path) -> None:
    window = _make_shg_window(qtbot, monkeypatch, tmp_path)
    shg = window.shg_tab
    assert window._edfa_panel is None

    # 1. Calling start_capture without an archive directory passes the EDFA check without opening EDFA tab.
    shg.start_capture()
    assert not shg.active
    assert "archive directory" in shg.status_label.text().lower()
    assert window._edfa_panel is None

    # 2. Running a full simulated synchronized capture also keeps _edfa_panel strictly lazy (None).
    finished = QSignalSpy(shg.finished)
    destination = tmp_path / "shg_archive"
    shg.start_capture(destination_root=destination)
    assert shg.active
    assert window._edfa_panel is None
    qtbot.waitUntil(lambda: finished.count() == 1, timeout=7000)
    assert finished.at(0)[0] is True
    assert not shg.active
    assert window._edfa_panel is None

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_shg_start_capture_blocks_connected_edfa_and_allows_disconnected_edfa(qtbot, monkeypatch, tmp_path) -> None:
    window = _make_shg_window(qtbot, monkeypatch, tmp_path)
    shg = window.shg_tab
    edfa = window.edfa_panel
    edfa.request_connect()
    qtbot.waitUntil(lambda: edfa._backend_state is EDFAState.IDLE, timeout=3000)

    shg.start_capture(destination_root=tmp_path / "blocked_by_edfa")
    assert not shg.active
    assert "disconnect edfa" in shg.status_label.text().lower()

    edfa.request_disconnect()
    qtbot.waitUntil(lambda: edfa._backend_state is EDFAState.DISCONNECTED, timeout=3000)

    finished = QSignalSpy(shg.finished)
    shg.start_capture(destination_root=tmp_path / "allowed_after_edfa_disconnect")
    qtbot.waitUntil(lambda: finished.count() == 1, timeout=7000)
    assert finished.at(0)[0] is True

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)

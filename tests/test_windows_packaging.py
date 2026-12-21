"""Windows packaging, frozen/source config startup, smoke-mode safety, and OpenGL smoke routing."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest
from PySide6 import QtGui
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QLabel, QMessageBox

import app
from app_settings import AppSettings
from config_model import AppConfig
from tools.qt_stall_stress_supervisor import _terminate_process_tree

ROOT = Path(__file__).resolve().parents[1]


# --- 1. Config INI loading, fail-closed app.main() startup, and source/frozen path resolution ---


def test_ini_loader_valid_missing_malformed_and_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    valid = tmp_path / "config.ini"
    valid.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")
    assert app.load_raw_config_from_ini(valid) == {"Instruments": {"ct400_backend": "simulation"}}

    missing = tmp_path / "missing.ini"
    with pytest.raises(app.ConfigLoadError, match="File does not exist") as err_missing:
        app.load_raw_config_from_ini(missing)
    assert isinstance(err_missing.value.__cause__, FileNotFoundError) and str(missing) in str(err_missing.value)

    malformed = tmp_path / "malformed.ini"
    malformed.write_text("[Instruments\nct400_backend = simulation\n", encoding="utf-8")
    with pytest.raises(app.ConfigLoadError, match="INI parsing failed") as err_malformed:
        app.load_raw_config_from_ini(malformed)
    assert isinstance(err_malformed.value.__cause__, Exception)

    unreadable = tmp_path / "unreadable.ini"
    orig_read = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, *a, **kw: (
            (_ for _ in ()).throw(OSError("access denied")) if self == unreadable else orig_read(self, *a, **kw)
        ),
    )
    with pytest.raises(app.ConfigLoadError, match="Could not read file: access denied") as err_io:
        app.load_raw_config_from_ini(unreadable)
    assert isinstance(err_io.value.__cause__, OSError)


def test_main_stops_fail_closed_on_config_load_validation_and_semantic_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ExistingApplication:
        @staticmethod
        def instance():
            return object()

    def _run_main(config_path: Path, *, forbid_schema: bool = False) -> tuple[int, list, list]:
        messages: list = []
        windows: list = []
        monkeypatch.setattr(app, "QApplication", ExistingApplication)
        monkeypatch.setattr(
            app, "parse_args", lambda: argparse.Namespace(config=config_path, log_level=None, log_file=None)
        )
        monkeypatch.setattr(app.QMessageBox, "critical", lambda *args: messages.append(args))
        monkeypatch.setattr(app, "MainWindow", lambda **kw: windows.append(kw))
        if forbid_schema:
            monkeypatch.setattr(
                AppConfig, "from_ini_dict", classmethod(lambda *_a: pytest.fail("schema validation must not run"))
            )
        return app.main(), messages, windows

    for fname, content, expected_frag in (
        ("missing.ini", None, "File does not exist"),
        ("broken.ini", "[Instruments\nct400_backend = simulation\n", "INI parsing failed"),
    ):
        p = tmp_path / fname
        if content is not None:
            p.write_text(content, encoding="utf-8")
        rc, msgs, wins = _run_main(p, forbid_schema=True)
        assert rc == 1 and len(msgs) == 1 and wins == []
        assert str(p) in msgs[0][-1] and "could not be loaded" in msgs[0][-1] and expected_frag in msgs[0][-1]

    monkeypatch.undo()
    for fname, content, expected_msg in (
        ("invalid.ini", "[ScanDefaults]\nresolution_pm = 0\n", "is invalid"),
        ("typo.ini", "[Instrument]\nct400_backend = simulation\n", "Instrument"),
    ):
        p = tmp_path / fname
        p.write_text(content, encoding="utf-8")
        rc, msgs, wins = _run_main(p)
        assert rc == 1 and len(msgs) == 1 and wins == []
        assert "Configuration Error" in msgs[0][1] and str(p) in msgs[0][-1]
        assert expected_msg in msgs[0][-1] and "could not be loaded" not in msgs[0][-1]


def test_source_and_frozen_path_resolution_and_writable_output_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(app.sys, "frozen", raising=False)
    monkeypatch.chdir(tmp_path)
    assert app.resolve_config_path(None) == Path("config.ini")
    assert app.resolve_config_path(Path("custom.ini")) == Path("custom.ini")
    assert app.resolve_log_path(Path("lab_app.log")) == Path("lab_app.log")

    monkeypatch.setattr(app.sys, "frozen", True, raising=False)
    monkeypatch.setattr(app.sys, "executable", str(tmp_path / "dist" / "IOPanel.exe"))
    monkeypatch.setattr(app.sys, "platform", "win32")
    monkeypatch.setattr("app_settings.sys.frozen", True, raising=False)
    monkeypatch.setattr("app_settings.sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))

    assert app.resolve_config_path(None) == tmp_path / "dist" / "config.ini"
    assert app.resolve_config_path(Path("alternate.ini")) == tmp_path / "dist" / "alternate.ini"
    assert app.resolve_config_path(tmp_path / "approved.ini") == tmp_path / "approved.ini"
    assert app.resolve_log_path(Path("lab_app.log")) == tmp_path / "LocalAppData" / "IOPanel" / "lab_app.log"
    assert app.resolve_log_path(tmp_path / "custom.log") == tmp_path / "custom.log"

    settings = AppSettings(QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat))
    assert settings.scan_export_directory() == tmp_path / "LocalAppData" / "IOPanel" / "output"
    assert settings.scan_export_directory().is_dir()

    normal = app.create_application_settings(smoke_test=False, log_file=tmp_path / "normal.log")
    normal.set_application_icon("prism_spectrum")
    normal.sync()
    original = {key: normal._settings.value(key) for key in normal._settings.allKeys()}
    smoke = app.create_application_settings(smoke_test=True, log_file=tmp_path / "smoke.log")
    assert smoke.application_icon() == "optical_burst" and smoke._settings.format() == QSettings.Format.IniFormat
    assert Path(smoke._settings.fileName()) == tmp_path / "smoke-settings.ini"
    assert smoke._settings.fileName() != normal._settings.fileName()
    smoke.set_active_tab(2)
    smoke.sync()
    assert {key: normal._settings.value(key) for key in normal._settings.allKeys()} == original


# --- 2. Simulation smoke-mode guard, template integrity, and piezo whitespace alignment ---


def test_smoke_mode_guard_template_and_piezo_whitespace_lazy_init_alignment() -> None:
    from ui.main_window import MainWindow

    template = AppConfig.from_ini_dict(app.load_raw_config_from_ini(ROOT / "packaging" / "config.simulation.ini"))
    assert app.is_simulation_smoke_config(template) and template.instruments.ct400_dll_path == ""
    root_template = AppConfig.from_ini_dict(app.load_raw_config_from_ini(ROOT / "config.ini"))
    assert app.is_simulation_smoke_config(root_template)
    assert len(template.cameras) == 1
    cam = next(iter(template.cameras.values()))
    assert cam.enabled and cam.backend == "simulation" and not cam.identifier.startswith("DEV_")

    base = {"ct400_backend": "simulation"}
    for data, expected in (
        (
            {
                "Instruments": base,
                "Camera:Sim": {"identifier": "s1", "name": "Sim", "enabled": "true", "backend": "simulation"},
            },
            True,
        ),
        (
            {
                "Instruments": base,
                "Camera:Dis": {"identifier": "DEV_1", "name": "Dis", "enabled": "false", "backend": "vimba"},
            },
            True,
        ),
        ({"Instruments": {"ct400_backend": "physical"}}, False),
        (
            {
                "Instruments": base,
                "Camera:Real": {"identifier": "DEV_1", "name": "Real", "enabled": "true", "backend": "vimba"},
            },
            False,
        ),
        ({"Instruments": {**base, "pm5020_backend": "physical"}}, False),
        ({"Instruments": {**base, "edfa_backend": "physical"}}, False),
        ({"Instruments": {**base, "piezo_dll_path": "C:/vendor/MDT_COMMAND_LIB_x64.dll"}}, False),
        ({"Instruments": {**base, "piezo_left_serial": "COM3"}}, False),
        ({"Instruments": {**base, "piezo_right_serial": "COM4"}}, False),
        ({"Instruments": {**base, "piezo_left_usb_serial": "FTDI_LEFT"}}, False),
        ({"Instruments": {**base, "piezo_right_usb_serial": "FTDI_RIGHT"}}, False),
    ):
        assert app.is_simulation_smoke_config(AppConfig.from_ini_dict(data)) is expected, data

    ws_cfg = AppConfig.from_ini_dict(
        {
            "Instruments": {
                **base,
                "piezo_dll_path": "   ",
                "piezo_left_serial": "  ",
                "piezo_right_serial": "\t",
                "piezo_left_usb_serial": " ",
                "piezo_right_usb_serial": " ",
            }
        }
    )
    assert ws_cfg.instruments.piezo_dll_path == "" and ws_cfg.instruments.piezo_left_serial == ""
    assert app.is_simulation_smoke_config(ws_cfg) is True

    calls: list[str] = []

    class DummyWindow:
        _shutdown_requested = False
        _lazy_init_started = False
        config = ws_cfg
        _init_piezos_lazy = lambda _s: calls.append("_init_piezos_lazy")
        _init_ct400_lazy = lambda _s: calls.append("_init_ct400_lazy")
        _start_vimbasystem = lambda _s: calls.append("_start_vimbasystem")
        _init_cameras_lazy = lambda _s: calls.append("_init_cameras_lazy")

    MainWindow._begin_lazy_init(DummyWindow())  # type: ignore[arg-type]
    assert "_init_piezos_lazy" not in calls

    ws_cfg.instruments.piezo_left_serial = "   "
    assert app.is_simulation_smoke_config(ws_cfg) is False
    calls.clear()
    MainWindow._begin_lazy_init(DummyWindow())  # type: ignore[arg-type]
    assert "_init_piezos_lazy" not in calls


def test_smoke_image_save_failure_shuts_down_real_window(tmp_path: Path) -> None:
    """Fresh process: --smoke-test exits 5 on QImage.save failure with clean MainWindow and zero live QThreads."""
    script = """
import sys
from pathlib import Path
from unittest.mock import patch
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QThread, QTimer
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from hardware.simulated_camera import SimulatedCamera
import app

_orig_sim_init = SimulatedCamera.__init__
def _fast_sim_init(self, *args, frame_interval=0.005, **kwargs):
    _orig_sim_init(self, *args, frame_interval=frame_interval, **kwargs)
SimulatedCamera.__init__ = _fast_sim_init

_orig_single_shot = QTimer.singleShot
def _fast_single_shot(msec, *args):
    return _orig_single_shot(min(msec, 5) if isinstance(msec, int) else msec, *args)
QTimer.singleShot = staticmethod(_fast_single_shot)

windows = []
original_window = app.MainWindow
def construct(*args, **kwargs):
    window = original_window(*args, **kwargs)
    window._lazy_init_timer.setInterval(0)
    windows.append(window)
    return window
app.MainWindow = construct
sys.argv = ['app.py', '--smoke-test', '--config', 'packaging/config.simulation.ini',
            '--log-file', str(Path(sys.argv[1]) / 'smoke.log')]
with patch.object(QImage, 'save', return_value=False):
    result = app.main()
sys.excepthook = sys.__excepthook__
window = windows[0]
closed_at_return = window._shutdown_complete
running_at_return = any(t.isRunning() for t in window.findChildren(QThread) if shiboken6.isValid(t))
try:
    assert result == 5, result
    assert closed_at_return, 'smoke error returned with an unclosed MainWindow'
    assert not running_at_return, 'smoke error returned with live native window threads'
finally:
    window.close()
    window.deleteLater()
    QApplication.instance().processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
print('SMOKE_ERROR_SHUTDOWN_OK')
"""
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        try:
            stdout, stderr = child.communicate(timeout=40)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(child)
            stdout, stderr = child.communicate(timeout=10)
            pytest.fail("Smoke error child timed out:\n" + (stdout + stderr).decode(errors="replace"))
        assert child.returncode == 0, (stdout + stderr).decode(errors="replace")
        assert b"SMOKE_ERROR_SHUTDOWN_OK" in stdout


# --- 3. Frozen OpenGL smoke routing, unavailable surface, and AlignmentPanel modal suppression ---


def test_frozen_opengl_routing_and_unavailable_surface(
    qapp, qtbot, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    fake_module, received, application, log_file = (
        ModuleType("app_opengl_smoke"),
        [],
        object(),
        tmp_path / "opengl-smoke.log",
    )
    logger = logging.getLogger("LabApp.opengl_route_test")
    fake_module.run_frozen_opengl_smoke = lambda qt_app, dest, sel: (received.append((qt_app, dest, sel)), 6)[1]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "app_opengl_smoke", fake_module)
    assert app.run_frozen_opengl_smoke(application, log_file, logger) == 6  # type: ignore[arg-type]
    assert received == [(application, log_file, logger)]

    monkeypatch.undo()

    class InvalidSurface:
        destroyed = False

        def create(self):
            return None

        def isValid(self):
            return False

        def destroy(self):
            self.destroyed = True

    class ContextNeverUsed:
        def create(self):
            raise AssertionError("GL context creation was attempted after invalid surface")

    surface = InvalidSurface()
    monkeypatch.setattr(QtGui, "QOffscreenSurface", lambda: surface)
    monkeypatch.setattr(QtGui, "QOpenGLContext", ContextNeverUsed)
    from app_opengl_smoke import run_frozen_opengl_smoke

    with caplog.at_level(logging.INFO, logger="opengl_smoke_diagnostic_test"):
        result = run_frozen_opengl_smoke(qapp, tmp_path / "gl.log", logging.getLogger("opengl_smoke_diagnostic_test"))
    assert result == 0 and surface.destroyed
    assert (
        "SMOKE_OPENGL_UNAVAILABLE" in caplog.text and "Qt could not create an offscreen OpenGL surface" in caplog.text
    )

    from ui.alignment_panel import AlignmentPanel

    modal_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: modal_calls.append(args))
    panel = AlignmentPanel(None, None, None, suppress_modals=True)
    qtbot.addWidget(panel)
    assert panel.suppress_modals is True
    assert panel.plot_3d_widget is None
    assert isinstance(panel.plot_placeholder, QLabel)
    panel.on_mapping_finished(np.array([0.0, 1.0]), np.array([0.0, 1.0]), np.ones((2, 2)))
    assert modal_calls == []
    panel.close()


def test_verify_smoke_environment_scipy_io_roundtrip_and_exit_code_8(
    qapp, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """verify_smoke_environment logs SMOKE_SCIPY_IO_OK on pass and returns exit code 8 on SciPy I/O failure."""
    import scipy.io as sio

    import app_smoke
    from logic.io import mat_scan_reader
    from ui.typography import install_application_fonts

    sim_config = ROOT / "packaging" / "config.simulation.ini"
    logger = logging.getLogger("LabApp.smoke_scipy_test")
    orig_font = qapp.font()
    install_application_fonts(qapp)
    try:
        # 1. Passing run exercises MAT-v5, MAT-v4, and miUTF32 fallback through scipy.io.loadmat.
        loadmat_var_names: list[object] = []
        real_loadmat = sio.loadmat

        def _spy_loadmat(*args, **kwargs):
            loadmat_var_names.append(kwargs.get("variable_names"))
            return real_loadmat(*args, **kwargs)

        monkeypatch.setattr(sio, "loadmat", _spy_loadmat)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=logger.name):
            rc = app_smoke.verify_smoke_environment(sim_config, logger)
        assert rc is None
        assert "SMOKE_SCIPY_IO_OK formats=mat4,mat5,miUTF32" in caplog.text
        assert ["comment"] in loadmat_var_names

        # 2. Direct SciPy loadmat failure returns exit code 8 without emitting SMOKE_SCIPY_IO_OK.
        monkeypatch.setattr(
            sio,
            "loadmat",
            lambda *_a, **_kw: (_ for _ in ()).throw(ImportError("simulated missing _mio5_utils")),
        )
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=logger.name):
            rc_loadmat_fail = app_smoke.verify_smoke_environment(sim_config, logger)
        assert rc_loadmat_fail == 8
        assert "Smoke SciPy I/O verification failed." in caplog.text
        assert "SMOKE_SCIPY_IO_OK" not in caplog.text

        # 3. Production miUTF32 fallback failure returns exit code 8 without emitting SMOKE_SCIPY_IO_OK.
        monkeypatch.setattr(sio, "loadmat", real_loadmat)
        monkeypatch.setattr(
            mat_scan_reader,
            "load_mat_scan",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("simulated miUTF32 fallback failure")),
        )
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=logger.name):
            rc_fallback_fail = app_smoke.verify_smoke_environment(sim_config, logger)
        assert rc_fallback_fail == 8
        assert "Smoke SciPy I/O verification failed." in caplog.text
        assert "SMOKE_SCIPY_IO_OK" not in caplog.text
    finally:
        qapp.setFont(orig_font)

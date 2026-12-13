import logging
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest
from PySide6 import QtGui
from PySide6.QtCore import QSettings

import app
from app_settings import AppSettings
from config_model import AppConfig
from tools.qt_stall_stress_supervisor import _terminate_process_tree

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("frozen", "config_arg", "expected_config", "expected_log"),
    [
        (False, None, Path("config.ini"), Path("lab_app.log")),
        (False, Path("custom.ini"), Path("custom.ini"), Path("lab_app.log")),
        (True, None, Path("dist") / "config.ini", Path("LocalAppData") / "IOPanel" / "lab_app.log"),
        (True, Path("alternate.ini"), Path("dist") / "alternate.ini", Path("LocalAppData") / "IOPanel" / "lab_app.log"),
    ],
)
def test_source_and_frozen_path_resolution(tmp_path, monkeypatch, frozen, config_arg, expected_config, expected_log):
    if frozen:
        monkeypatch.setattr(app.sys, "frozen", True, raising=False)
        monkeypatch.setattr(app.sys, "executable", str(tmp_path / "dist" / "IOPanel.exe"))
        monkeypatch.setattr(app.sys, "platform", "win32")
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
        expected_config, expected_log = tmp_path / expected_config, tmp_path / expected_log
        assert app.resolve_config_path(tmp_path / "approved.ini") == tmp_path / "approved.ini"
        assert app.resolve_log_path(tmp_path / "custom.log") == tmp_path / "custom.log"
    else:
        monkeypatch.delattr(app.sys, "frozen", raising=False)
        monkeypatch.chdir(tmp_path)
    assert app.resolve_config_path(config_arg) == expected_config
    assert app.resolve_log_path(Path("lab_app.log")) == expected_log


def test_frozen_export_defaults_use_writable_per_user_output_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(app.sys, "frozen", True, raising=False)
    monkeypatch.setattr("app_settings.sys.frozen", True, raising=False)
    monkeypatch.setattr("app_settings.sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))

    settings = AppSettings(QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat))

    assert settings.scan_export_directory() == tmp_path / "LocalAppData" / "IOPanel" / "output"
    assert settings.scan_export_directory().is_dir()

    # The normal backend is redirected by the test fixture, so this checks the
    # smoke boundary without touching the operator's actual Windows registry.
    normal = app.create_application_settings(smoke_test=False, log_file=tmp_path / "normal.log")
    normal.set_application_icon("prism_spectrum")
    normal.sync()
    original = {key: normal._settings.value(key) for key in normal._settings.allKeys()}
    smoke = app.create_application_settings(smoke_test=True, log_file=tmp_path / "smoke.log")
    assert smoke.application_icon() == "optical_burst"
    assert smoke._settings.format() == QSettings.Format.IniFormat
    assert Path(smoke._settings.fileName()) == tmp_path / "smoke-settings.ini"
    assert smoke._settings.fileName() != normal._settings.fileName()
    smoke.set_active_tab(2)
    smoke.sync()
    assert {key: normal._settings.value(key) for key in normal._settings.allKeys()} == original


def test_smoke_mode_requires_simulation_for_ct400_and_enabled_cameras():
    cases = [
        (
            {
                "Instruments": {"ct400_backend": "simulation"},
                "Camera:Sim": {"identifier": "sim-1", "name": "Sim", "enabled": "true", "backend": "simulation"},
            },
            True,
        ),
        ({"Instruments": {"ct400_backend": "physical"}}, False),
        (
            {
                "Instruments": {"ct400_backend": "simulation"},
                "Camera:Real": {"identifier": "DEV_1", "name": "Real", "enabled": "true", "backend": "vimba"},
            },
            False,
        ),
        (
            {
                "Instruments": {"ct400_backend": "simulation"},
                "Camera:Disabled": {"identifier": "DEV_1", "name": "Disabled", "enabled": "false", "backend": "vimba"},
            },
            True,
        ),
    ]
    for data, expected in cases:
        assert app.is_simulation_smoke_config(AppConfig.from_ini_dict(data)) is expected


def test_distribution_template_is_explicitly_driver_free():
    config = AppConfig.from_ini_dict(app.load_raw_config_from_ini(Path("packaging/config.simulation.ini")))
    assert (
        app.is_simulation_smoke_config(config) and config.instruments.ct400_dll_path == "" and len(config.cameras) == 1
    )
    camera = next(iter(config.cameras.values()))
    assert camera.enabled and camera.backend == "simulation" and not camera.identifier.startswith("DEV_")


def test_smoke_image_save_failure_shuts_down_real_window(tmp_path):
    # This must be a fresh application process: replacing QApplication inside
    # pytest-qt's shared session cannot exercise real event-loop termination.
    script = """
import sys
from pathlib import Path
from unittest.mock import patch
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QThread
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication
from hardware.simulated_camera import SimulatedCamera
import app

_orig_sim_init = SimulatedCamera.__init__
def _fast_sim_init(self, *args, frame_interval=0.005, **kwargs):
    _orig_sim_init(self, *args, frame_interval=frame_interval, **kwargs)
SimulatedCamera.__init__ = _fast_sim_init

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
with patch.object(QPixmap, 'save', return_value=False):
    result = app.main()
sys.excepthook = sys.__excepthook__
window = windows[0]
closed_at_return = window._shutdown_complete
running_at_return = any(thread.isRunning() for thread in window.findChildren(QThread)
                        if shiboken6.isValid(thread))
try:
    assert result == 5, result
    assert closed_at_return, 'smoke error returned with an unclosed MainWindow'
    assert not running_at_return, 'smoke error returned with live native window threads'
finally:
    # Also clean up when testing the old implementation's failing invariant.
    window.close()
    window.deleteLater()
    QApplication.instance().processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
print('SMOKE_ERROR_SHUTDOWN_OK')
"""
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    with subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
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


def test_frozen_opengl_wrapper_delegates_arguments_and_exit_code(monkeypatch, tmp_path):
    """Keep app.py's call contract and defer implementation import until requested."""
    fake_module, received, application, log_file = (
        ModuleType("tools.frozen_opengl_viewer"),
        [],
        object(),
        tmp_path / "opengl-smoke.log",
    )
    logger = logging.getLogger("LabApp.opengl_route_test")
    fake_module.run_frozen_opengl_smoke = lambda qt_app, dest, sel: (received.append((qt_app, dest, sel)), 6)[1]
    monkeypatch.setitem(sys.modules, "tools.frozen_opengl_viewer", fake_module)
    assert app.run_frozen_opengl_smoke(application, log_file, logger) == 6
    assert received == [(application, log_file, logger)]


def test_extracted_smoke_reports_unavailable_surface_without_mainwindow(qapp, monkeypatch, caplog, tmp_path):
    """An unavailable GL platform remains a non-error capability result."""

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
    from tools.frozen_opengl_viewer import run_frozen_opengl_smoke

    with caplog.at_level(logging.INFO, logger="opengl_smoke_diagnostic_test"):
        result = run_frozen_opengl_smoke(
            qapp, Path(tmp_path) / "gl.log", logging.getLogger("opengl_smoke_diagnostic_test")
        )

    assert result == 0 and surface.destroyed
    assert (
        "SMOKE_OPENGL_UNAVAILABLE" in caplog.text and "Qt could not create an offscreen OpenGL surface" in caplog.text
    )


def test_lab_dependency_group_is_default_windows_amd64_and_out_of_core():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["uv"]["default-groups"] == ["lab"]
    core_deps = [dep.lower() for dep in project["project"]["dependencies"]]
    assert not any(dep.startswith(("vmbpy", "matlabengine")) for dep in core_deps)
    extras = project["project"]["optional-dependencies"]
    assert "camera" not in extras and "matlab" not in extras
    lab = project["dependency-groups"]["lab"]
    assert any(req.lower().startswith("vmbpy") for req in lab)
    assert any(req.lower().startswith("matlabengine") for req in lab)
    assert all("sys_platform == 'win32'" in req and "platform_machine == 'AMD64'" in req for req in lab)

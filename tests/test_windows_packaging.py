"""Windows packaging, frozen/source config startup, smoke-mode safety, OpenGL smoke, and frozen tool guards."""

from __future__ import annotations

import argparse
import ast
import json
import logging
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from PySide6 import QtGui
from PySide6.QtCore import QSettings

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
    """Fresh process: --smoke-test exits 5 on QPixmap.save failure with clean MainWindow and zero live QThreads."""
    script = """
import sys
from pathlib import Path
from unittest.mock import patch
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QThread, QTimer
from PySide6.QtGui import QPixmap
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
with patch.object(QPixmap, 'save', return_value=False):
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


# --- 3. Frozen OpenGL wrapper, lab dependency group, and frozen build/startup tooling guards ---


def test_frozen_opengl_routing_unavailable_surface_and_lab_dependency_group(
    qapp, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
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
    from tools.frozen_opengl_viewer import run_frozen_opengl_smoke

    with caplog.at_level(logging.INFO, logger="opengl_smoke_diagnostic_test"):
        result = run_frozen_opengl_smoke(qapp, tmp_path / "gl.log", logging.getLogger("opengl_smoke_diagnostic_test"))
    assert result == 0 and surface.destroyed
    assert (
        "SMOKE_OPENGL_UNAVAILABLE" in caplog.text and "Qt could not create an offscreen OpenGL surface" in caplog.text
    )

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["uv"]["default-groups"] == ["lab"]
    core_deps = [dep.lower() for dep in project["project"]["dependencies"]]
    assert "pyside6-essentials==6.12.0" in core_deps
    assert not any(
        dep.startswith(("vmbpy", "matlabengine", "pyside6==", "pyside6-addons", "pyside6-pdf", "pyside6-webengine"))
        for dep in core_deps
    )
    lock_packages = {
        pkg["name"].lower(): pkg["version"]
        for pkg in tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8")).get("package", [])
    }
    assert lock_packages.get("pyside6-essentials") == "6.12.0"
    assert lock_packages.get("shiboken6") == "6.12.0"
    assert not ({"pyside6", "pyside6-addons", "pyside6-pdf", "pyside6-webengine"} & set(lock_packages))
    extras = project["project"]["optional-dependencies"]
    assert "camera" not in extras and "matlab" not in extras
    lab = project["dependency-groups"]["lab"]
    assert any(req.lower().startswith("vmbpy") for req in lab)
    assert any(req.lower().startswith("matlabengine") for req in lab)
    assert all("sys_platform == 'win32'" in req and "platform_machine == 'AMD64'" in req for req in lab)


def test_inventory_frozen_and_measure_startup_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools import inventory_frozen, measure_frozen_startup

    for rel_path, expected in (
        ("_internal/encodings/utf_8.pyc", "Python standard library"),
        ("_internal/base_library.zip", "Python standard library"),
        ("_internal/PySide6/Qt6Core.dll", "Qt/PySide6"),
        ("_internal/PySide6/plugins/platforms/qwindows.dll", "Qt plugins"),
        ("_internal/PySide6/translations/qt_en.qm", "Qt translations"),
        ("_internal/shiboken6/shiboken6.pyd", "Qt/PySide6"),
        ("_internal/cv2/cv2.pyd", "OpenCV"),
        ("_internal/numpy/core.pyd", "NumPy"),
        ("_internal/scipy/io.pyd", "SciPy"),
        ("python312.dll", "Python runtime"),
        ("IOPanel.exe", "Other native binaries"),
        ("README.txt", "Other files"),
    ):
        assert inventory_frozen.classify(Path(rel_path)) == expected

    monkeypatch.setattr(inventory_frozen, "git_revision", lambda _root: None)
    dist = tmp_path / "dist" / "IOPanel"
    for rel, payload in (
        ("_internal/encodings/utf_8.pyc", b"0123456789"),
        ("_internal/PySide6/Qt6Core.dll", b"abcdefghij12345"),
    ):
        target = dist / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    report = inventory_frozen.build_inventory(dist)
    assert report["file_count"] == 2 and report["extracted_bytes"] == 25
    assert report["categories_bytes"] == {"Python standard library": 10, "Qt/PySide6": 15}

    fake_exe = tmp_path / "IOPanel.exe"
    fake_exe.write_bytes(b"")
    killed: list[bool] = []
    mode_log = {"mode": "fast"}

    class FakeProcess:
        def __init__(self, args, **_kwargs):
            if mode_log["mode"] == "hang":
                self.returncode = None
                return
            log_file = Path(args[args.index("--log-file") + 1])
            log_file.parent.mkdir(parents=True, exist_ok=True)
            content = (
                f"{measure_frozen_startup.READY_MARKER}\n{measure_frozen_startup.EXIT_MARKER}\n"
                if mode_log["mode"] == "fast"
                else f"{measure_frozen_startup.EXIT_MARKER}\n"
            )
            log_file.write_text(content, encoding="utf-8")
            self.returncode = 0

        def poll(self):
            return self.returncode

        def kill(self):
            if mode_log["mode"] != "hang":
                raise AssertionError("fast-exiting process should not be killed")
            killed.append(True)
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    now = [0.0]
    monkeypatch.setattr(measure_frozen_startup.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(measure_frozen_startup.time, "perf_counter", lambda: now[0])
    monkeypatch.setattr(measure_frozen_startup.time, "sleep", lambda dt: now.__setitem__(0, now[0] + dt))

    fast_report = measure_frozen_startup.measure(fake_exe, runs=2, root=tmp_path, timeout_seconds=5.0)
    assert len(fast_report["runs"]) == 2 and all(item["ready_seconds"] >= 0.0 for item in fast_report["runs"])

    mode_log["mode"] = "hang"
    with pytest.raises(TimeoutError, match="timed out"):
        measure_frozen_startup.measure(fake_exe, runs=1, root=tmp_path, timeout_seconds=0.02)
    assert killed == [True]

    mode_log["mode"] = "missing_ready"
    with pytest.raises(RuntimeError, match="missed startup or shutdown evidence"):
        measure_frozen_startup.measure(fake_exe, runs=1, root=tmp_path, timeout_seconds=5.0)

    for bad_timeout in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="timeout_seconds"):
            measure_frozen_startup.measure(fake_exe, runs=1, root=tmp_path, timeout_seconds=bad_timeout)


# --- 4. License compliance, PyInstaller spec contract, pruning & frozen smoke guards ---


def test_license_compliance_and_pyinstaller_spec_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text and "[2025]" not in license_text and "[Simone Ferraresi]" not in license_text

    notices_text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for token in (
        "PySide6",
        "LGPL-3.0",
        "OpenCV",
        "Apache",
        "SciPy",
        "OpenBLAS",
        "PyQtGraph",
        "PySerial",
        "PyOpenGL",
        "PyVISA",
        "Geist",
        "SIL Open Font License 1.1",
    ):
        assert token in notices_text, token

    ofl_text = (ROOT / "packaging" / "licenses" / "OFL.txt").read_text(encoding="utf-8")
    lgpl_text = (ROOT / "packaging" / "licenses" / "LGPL-3.0.txt").read_text(encoding="utf-8")
    gpl_text = (ROOT / "packaging" / "licenses" / "GPL-3.0.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE Version 1.1" in ofl_text
    assert "GNU LESSER GENERAL PUBLIC LICENSE" in lgpl_text and "Version 3, 29 June 2007" in lgpl_text
    assert "GNU GENERAL PUBLIC LICENSE" in gpl_text and "Version 3, 29 June 2007" in gpl_text
    assert (ROOT / "assets" / "icons" / "windows" / "optical_burst.ico").is_file()

    # Validate syntax and execute packaging/IOPanel.spec against lightweight PyInstaller doubles.
    spec_path = ROOT / "packaging" / "IOPanel.spec"
    spec_source = spec_path.read_text(encoding="utf-8")
    ast.parse(spec_source, filename=str(spec_path))

    manifest = json.loads(
        (ROOT / "docs" / "packaging" / "windows-package-candidate-397e4eb.json").read_text(encoding="utf-8")
    )
    manifest_entries = [
        (entry["path"].removeprefix("_internal/"), entry["path"], "BINARY")
        for entry in manifest["files"]
        if entry["path"].startswith("_internal/")
    ]

    recorded: dict[str, object] = {}
    copied_metadata: list[str] = []
    collected_submodules: list[tuple[str, list[str]]] = []

    class FakeTOC(list):
        pass

    class FakeAnalysis:
        def __init__(self, scripts, **kwargs):
            recorded["scripts"] = scripts
            recorded["analysis_kwargs"] = kwargs
            self.scripts = list(scripts)
            self.pure = []
            self.binaries = FakeTOC(manifest_entries)
            self.datas = FakeTOC([(p, p, "DATA") for p, _, _ in manifest_entries] + list(kwargs["datas"]))

    def fake_collect_submodules(pkg: str, filter=None):
        candidates = [
            "pyvisa",
            "pyvisa.ctwrapper",
            "pyvisa.ctwrapper.highlevel",
            "pyvisa.resources",
            "pyvisa.resources.gpib",
            "pyvisa.testsuite",
            "pyvisa.testsuite.test_highlevel",
        ]
        result = [name for name in candidates if filter is None or filter(name)]
        collected_submodules.append((pkg, result))
        return result

    def fake_copy_metadata(dist_name: str):
        copied_metadata.append(dist_name)
        return [(f"{dist_name}.dist-info", f"{dist_name}.dist-info")]

    fake_pyi = ModuleType("PyInstaller")
    fake_building = ModuleType("PyInstaller.building")
    fake_datastruct = ModuleType("PyInstaller.building.datastruct")
    fake_datastruct.TOC = FakeTOC  # type: ignore[attr-defined]
    fake_utils = ModuleType("PyInstaller.utils")
    fake_hooks = ModuleType("PyInstaller.utils.hooks")
    fake_hooks.collect_submodules = fake_collect_submodules  # type: ignore[attr-defined]
    fake_hooks.copy_metadata = fake_copy_metadata  # type: ignore[attr-defined]
    for mod_name, mod in (
        ("PyInstaller", fake_pyi),
        ("PyInstaller.building", fake_building),
        ("PyInstaller.building.datastruct", fake_datastruct),
        ("PyInstaller.utils", fake_utils),
        ("PyInstaller.utils.hooks", fake_hooks),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod)

    dist_base = tmp_path / "dist"
    namespace: dict[str, object] = {
        "SPECPATH": str(spec_path.parent),
        "DISTPATH": str(dist_base),
        "Analysis": FakeAnalysis,
        "PYZ": lambda pure: ("PYZ", pure),
        "EXE": lambda *args, **kwargs: (recorded.__setitem__("exe_kwargs", kwargs), ("EXE", args, kwargs))[1],
        "COLLECT": lambda *args, **kwargs: SimpleNamespace(name=str(dist_base / kwargs["name"])),
    }
    exec(compile(spec_source, str(spec_path), "exec"), namespace)  # noqa: S102

    # 1. PyVISA submodules collected without testsuite, and resources_rc is retired.
    analysis_kwargs = recorded["analysis_kwargs"]
    assert isinstance(analysis_kwargs, dict)
    assert "resources.resources_rc" not in analysis_kwargs["hiddenimports"]
    assert collected_submodules and collected_submodules[0][0] == "pyvisa"
    assert "pyvisa.ctwrapper" in collected_submodules[0][1]
    assert "pyvisa.resources.gpib" in collected_submodules[0][1]
    assert not any(name.startswith("pyvisa.testsuite") for name in collected_submodules[0][1])

    # 1b. All 21 SVGs, 14 app PNGs, and 2 Geist fonts are bundled under resources/{icons,fonts}
    #     with no retired or license files under resources/.
    packaged_resources: dict[str, Path] = {}
    for src, dest in analysis_kwargs["datas"]:
        if dest == "resources" or dest.startswith("resources/"):
            src_path = Path(src)
            assert src_path.is_file(), f"Missing packaged resource source: {src_path}"
            packaged_resources[f"{dest}/{src_path.name}"] = src_path

    expected_svgs = {
        f"resources/icons/{path.name}" for path in (ROOT / "resources" / "icons").glob("*.svg") if path.is_file()
    }
    expected_pngs = {
        f"resources/icons/app/{icon_id}/{size}.png"
        for icon_id in ("optical_burst", "prism_spectrum")
        for size in (16, 24, 32, 48, 64, 128, 256)
    }
    expected_fonts = {
        "resources/fonts/Geist-Variable.ttf",
        "resources/fonts/GeistMono-Variable.ttf",
    }
    assert len(expected_svgs) == 21
    assert set(packaged_resources) == expected_svgs | expected_pngs | expected_fonts
    for forbidden_rel in (
        "resources/fonts/OFL.txt",
        "resources/icons/chevron-down.svg",
        "resources/icons/radio-checked.svg",
    ):
        assert forbidden_rel not in packaged_resources, forbidden_rel

    # 2. All 9 core distributions from pyproject.toml had copy_metadata invoked.
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected_dists = {
        re.split(r"[=<>!~\s]", dep, maxsplit=1)[0].lower() for dep in pyproject["project"]["dependencies"]
    }
    assert expected_dists <= {name.lower() for name in copied_metadata}

    # 3. EXE icon set and --onedir dynamic linking preserved.
    exe_kwargs = recorded["exe_kwargs"]
    assert isinstance(exe_kwargs, dict)
    assert exe_kwargs["exclude_binaries"] is True
    assert Path(exe_kwargs["icon"]) == ROOT / "assets" / "icons" / "windows" / "optical_burst.ico"

    # 4. Compliance files copied to top-level dist/IOPanel/.
    dist_root = dist_base / "IOPanel"
    from tools import smoke_frozen

    smoke_frozen.verify_bundled_licenses(dist_root)

    # 5. Pruning removes >= 27 MiB of unused Qt DLLs/plugins, non-English .qm, and 32-bit OpenGL DLLs
    #    while preserving every required Qt6/OpenGL/SVG binary.
    keep_binary = namespace["_keep_binary"]
    keep_data = namespace["_keep_data"]
    assert callable(keep_binary) and callable(keep_data)
    pruned_bytes = 0
    kept_paths: set[str] = set()
    pruned_paths: set[str] = set()
    for entry in manifest["files"]:
        rel = entry["path"].removeprefix("_internal/")
        if keep_binary(rel) and keep_data(rel):
            kept_paths.add(rel)
        else:
            pruned_paths.add(rel)
            pruned_bytes += int(entry["bytes"])

    for required_keep in (
        "PySide6/Qt6Core.dll",
        "PySide6/Qt6Gui.dll",
        "PySide6/Qt6Widgets.dll",
        "PySide6/Qt6OpenGL.dll",
        "PySide6/Qt6OpenGLWidgets.dll",
        "PySide6/Qt6Svg.dll",
        "PySide6/opengl32sw.dll",
        "PySide6/plugins/iconengines/qsvgicon.dll",
        "PySide6/plugins/imageformats/qsvg.dll",
        "PySide6/plugins/platforms/qwindows.dll",
        "PySide6/plugins/platforms/qoffscreen.dll",
        "PySide6/translations/qtbase_en.qm",
        "OpenGL/DLLS/freeglut64.vc14.dll",
        "OpenGL/DLLS/gle64.vc14.dll",
    ):
        assert required_keep in kept_paths, f"Required runtime file was pruned: {required_keep}"

    for expected_pruned in (
        "PySide6/Qt6Quick.dll",
        "PySide6/Qt6Qml.dll",
        "PySide6/Qt6Pdf.dll",
        "PySide6/Qt6Test.dll",
        "PySide6/Qt6Network.dll",
        "PySide6/Qt6VirtualKeyboard.dll",
        "PySide6/plugins/imageformats/qpdf.dll",
        "PySide6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
        "PySide6/plugins/generic/qtuiotouchplugin.dll",
        "PySide6/translations/qtbase_de.qm",
        "OpenGL/DLLS/freeglut32.vc14.dll",
        "OpenGL/DLLS/gle32.vc14.dll",
    ):
        assert expected_pruned in pruned_paths, f"Expected bloat file was not pruned: {expected_pruned}"
    assert pruned_bytes >= 27 * 1024 * 1024, f"Expected >= 27 MiB pruned, got {pruned_bytes}"


def test_smoke_frozen_license_guard_and_opengl_require_rendered_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import smoke_frozen, smoke_frozen_opengl

    assert "SMOKE_PYVISA_OK modules=pyvisa.ctwrapper,pyvisa.resources.gpib" in smoke_frozen.REQUIRED_LOG_MARKERS
    assert "SMOKE_DIAGNOSTICS_OK" in smoke_frozen.REQUIRED_LOG_MARKERS
    assert "misconfigured=0" in smoke_frozen.REQUIRED_LOG_MARKERS

    broken_dist = tmp_path / "broken-dist"
    broken_dist.mkdir()
    with pytest.raises(RuntimeError, match="missing LICENSE"):
        smoke_frozen.verify_bundled_licenses(broken_dist)

    fake_exe = tmp_path / "dist" / "IOPanel.exe"
    fake_exe.parent.mkdir()
    fake_exe.write_bytes(b"")
    evidence_dir = tmp_path / "evidence"
    captured_envs: list[dict[str, str]] = []
    mode = {"outcome": "unavailable"}

    def fake_subprocess_run(command, *, cwd, env, capture_output, text, timeout, check):
        captured_envs.append(dict(env))
        if "--config" in command:
            return SimpleNamespace(returncode=2, stdout="", stderr="refusing hardware startup")
        log_path = Path(command[command.index("--log-file") + 1])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if mode["outcome"] == "unavailable":
            log_path.write_text("SMOKE_OPENGL_UNAVAILABLE {'reason': 'no gl'}\n", encoding="utf-8")
        else:
            for png in ("smoke-opengl.png", "smoke-opengl-framebuffer.png", "smoke-opengl-colorbar.png"):
                (log_path.parent / png).write_bytes(b"PNG")
            log_path.write_text(
                "SMOKE_OPENGL_VIEWER_OK screenshot=a framebuffer=b colorbar=c\n",
                encoding="utf-8",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(smoke_frozen_opengl.subprocess, "run", fake_subprocess_run)

    # 1. Unavailable without --require-rendered exits 0 and preserves explicit QT_OPENGL=desktop without mutating it.
    monkeypatch.setenv("QT_OPENGL", "desktop")
    assert smoke_frozen_opengl.main([str(fake_exe), "--platform", "windows", "--evidence-dir", str(evidence_dir)]) == 0
    report = json.loads((evidence_dir / "opengl-smoke.json").read_text(encoding="utf-8"))
    assert (
        report["result"] == "unavailable" and report["qt_opengl"] == "desktop" and report["require_rendered"] is False
    )
    assert captured_envs[-1]["QT_OPENGL"] == "desktop"

    # 2. Unavailable WITH --require-rendered exits 1 (strict CI gate) and still writes evidence.
    monkeypatch.delenv("QT_OPENGL", raising=False)
    assert (
        smoke_frozen_opengl.main(
            [str(fake_exe), "--platform", "windows", "--evidence-dir", str(evidence_dir), "--require-rendered"]
        )
        == 1
    )
    report = json.loads((evidence_dir / "opengl-smoke.json").read_text(encoding="utf-8"))
    assert report["result"] == "unavailable" and report["qt_opengl"] == "default" and report["require_rendered"] is True
    assert "QT_OPENGL" not in captured_envs[-1]

    # 3. Rendered WITH --require-rendered exits 0.
    mode["outcome"] = "rendered"
    assert (
        smoke_frozen_opengl.main(
            [str(fake_exe), "--platform", "windows", "--evidence-dir", str(evidence_dir), "--require-rendered"]
        )
        == 0
    )
    report = json.loads((evidence_dir / "opengl-smoke.json").read_text(encoding="utf-8"))
    assert report["result"] == "rendered" and report["require_rendered"] is True

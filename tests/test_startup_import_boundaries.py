"""Protect cold-start GUI import boundaries, lazy views, and untouched production delay defaults."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from collections import deque
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

PURE_ZERO_QT_MODULES = (
    "application_icon_registry",
    "cameras_info",
    "config_model",
    "find_piezos",
    "hardware.dummy_piezo",
    "logic.ct400_calibration",
    "logic.ct400_calibration_simulation",
    "logic.device_lease_registry",
    "logic.export_file_io",
    "logic.laser_power",
    "logic.matlab_deferred_start",
    "logic.pm5020_capture_audit",
    "logic.pm5020_trace_export",
    "logic.power_monitor_display",
    "logic.power_monitor_export",
    "logic.power_monitor_recording",
    "logic.scan_eta",
    "logic.scan_export",
    "logic.scan_import",
    "logic.scan_measurement",
    "logic.scan_settings",
    "logic.shutdown_coordinator",
    "logic.simulated_synchronized_acquisition",
    "logic.simulated_synchronized_archive",
    "logic.synchronized_owner_leases",
    "logic.trigger_sync_alignment",
)

DEFERRED_STARTUP_MODULES = (
    "ui.alignment_panel",
    "ui.pm5020_panel",
    "ui.edfa_panel",
    "ui.shg_synchronized_panel",
    "ui.appearance_dialog",
    "ui.ct400_calibration_dialog",
    "ui.ct400_calibration_campaign",
    "ui.discovery_dialog",
    "ui.plot_3d_widget",
    "hardware.alignment_worker",
    "logic.pm5020_monitor",
    "logic.edfa_monitor",
    "logic.simulated_synchronized_acquisition",
)


def _discover_production_modules(root: Path = REPOSITORY_ROOT) -> dict[str, Path]:
    files = [
        *root.glob("*.py"),
        *(root / "hardware").glob("*.py"),
        *(root / "logic").glob("*.py"),
        *(root / "ui").glob("*.py"),
    ]
    return {
        path.relative_to(root).with_suffix("").as_posix().replace("/", "."): path
        for path in sorted(files)
        if path.is_file() and path.name != "__init__.py"
    }


def _is_type_checking_guard(node: ast.expr) -> bool:
    return (
        (isinstance(node, ast.Name) and node.id == "TYPE_CHECKING")
        or (isinstance(node, ast.Attribute) and node.attr == "TYPE_CHECKING")
        or any(_is_type_checking_guard(child) for child in ast.iter_child_nodes(node) if isinstance(child, ast.expr))
    )


def _extract_import_time_targets(tree: ast.Module, known_modules: set[str]) -> set[str]:
    targets: set[str] = set()

    def walk_stmts(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(stmt, ast.Import):
                targets.update(alias.name for alias in stmt.names)
            elif isinstance(stmt, ast.ImportFrom) and stmt.module:
                targets.add(stmt.module)
                targets.update(
                    f"{stmt.module}.{a.name}" for a in stmt.names if f"{stmt.module}.{a.name}" in known_modules
                )
            elif isinstance(stmt, ast.If):
                if not _is_type_checking_guard(stmt.test):
                    walk_stmts(stmt.body)
                    walk_stmts(stmt.orelse)
            elif isinstance(stmt, (ast.ClassDef, ast.With, ast.AsyncWith)):
                walk_stmts(stmt.body)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                walk_stmts(stmt.body)
                for h in stmt.handlers:
                    walk_stmts(h.body)
                walk_stmts(stmt.orelse)
                walk_stmts(stmt.finalbody)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                walk_stmts(stmt.body)
                walk_stmts(stmt.orelse)

    walk_stmts(tree.body)
    return targets


def _build_import_graph(root: Path = REPOSITORY_ROOT) -> dict[str, set[str]]:
    modules = _discover_production_modules(root)
    known = set(modules)
    return {
        name: _extract_import_time_targets(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)), known)
        for name, path in modules.items()
    }


def _transitive_closure(start: str, graph: dict[str, set[str]]) -> set[str]:
    visited: set[str] = set()
    queue: deque[str] = deque([start])
    while queue:
        current = queue.popleft()
        for target in graph.get(current, ()):
            if target not in visited:
                visited.add(target)
                if target in graph:
                    queue.append(target)
            parts = target.split(".")
            for length in range(1, len(parts)):
                parent = ".".join(parts[:length])
                if parent in graph and parent not in visited:
                    visited.add(parent)
                    queue.append(parent)
    return visited


def test_static_production_import_closures_preserve_architectural_boundaries() -> None:
    """Prove import-time isolation algebraically across all non-empty production modules."""
    graph = _build_import_graph()
    assert "app" in graph and "ui.main_window" in graph

    for module_name in PURE_ZERO_QT_MODULES:
        closure = _transitive_closure(module_name, graph)
        roots = {item.split(".")[0] for item in closure}
        forbidden = roots & {"PySide6", "pyqtgraph", "shiboken6", "OpenGL", "ui", "app", "app_settings", "vmbpy"}
        assert not forbidden, f"{module_name} transitively imports forbidden packages: {sorted(forbidden)}"
        assert "matlab.engine" not in closure and "matlab" not in roots, f"{module_name} eagerly imports MATLAB"

    for module_name in sorted(name for name in graph if name.startswith("logic.")):
        closure = _transitive_closure(module_name, graph)
        roots = {item.split(".")[0] for item in closure}
        assert not (roots & {"pyqtgraph", "OpenGL", "ui", "app", "app_settings"}), f"{module_name} imports GUI layer"
        assert not any(item.startswith(("PySide6.QtWidgets", "PySide6.QtGui", "scipy.io")) for item in closure)
        assert "matlab.engine" not in closure and "matlab" not in roots

    alignment_closure = _transitive_closure("ui.alignment_panel", graph)
    assert not {"ui.plot_widgets", "ui.plot_3d_widget"}.intersection(alignment_closure)
    assert not any(item == p or item.startswith(f"{p}.") for p in ("pyqtgraph", "OpenGL") for item in alignment_closure)
    assert "matlab.engine" not in alignment_closure

    app_closure = _transitive_closure("app", graph)
    assert "cv2" not in _transitive_closure("ui.camera_widgets", graph)
    assert "cv2" not in app_closure
    assert not any(
        item == p or item.startswith(f"{p}.")
        for p in ("scipy.io", "pyqtgraph.opengl", "OpenGL")
        for item in app_closure
    )
    assert "TLPMX" not in app_closure and "matlab.engine" not in app_closure
    leaked = set(DEFERRED_STARTUP_MODULES).intersection(app_closure)
    assert not leaked, f"app import closure eagerly loads deferred modules: {sorted(leaked)}"

    lazy_tabs = ("ui.alignment_panel", "ui.pm5020_panel", "ui.edfa_panel", "ui.shg_synchronized_panel")
    for tab in lazy_tabs:
        cross = (set(lazy_tabs) - {tab}).intersection(_transitive_closure(tab, graph))
        assert not cross, f"Deferred tab {tab} eagerly cross-imports peer deferred tabs: {sorted(cross)}"


@pytest.mark.skipif(sys.platform != "win32", reason="Production cold-start Qt boundary validated on Windows")
def test_cold_process_staged_import_lazy_views_opengl_and_production_defaults(tmp_path: Path) -> None:
    """Single cold subprocess with one MainWindow verifying staged imports, lazy tabs, GL load, and delay defaults."""
    startup_json = tmp_path / "startup.json"
    probe_script = f"""
import builtins
import importlib
import sys
import time
from pathlib import Path
from unittest.mock import patch

# Stage 1: zero-Qt leaf contracts must never load Qt, resources, or hardware SDKs.
import application_icon_registry
import logic.scan_settings
assert not any(name == "PySide6" or name.startswith("PySide6.") for name in sys.modules)
for forbidden in ("resources.resources_rc", "ui.application_icons", "ui.control_panel", "ui.plot_widgets", "hardware.ct400", "vmbpy", "matlab.engine"):
    assert forbidden not in sys.modules, forbidden

# Stage 2: cold app import defers optional I/O, SDKs, OpenGL, and all inactive views/dialogs.
import app

deferred = {DEFERRED_STARTUP_MODULES!r}
assert not set(deferred).intersection(sys.modules), set(deferred).intersection(sys.modules)
for forbidden in ("cv2", "scipy.io", "TLPMX", "matlab.engine", "pyqtgraph.opengl", "OpenGL.GL"):
    assert forbidden not in sys.modules, f"{{forbidden}} imported eagerly during app import"
for loaded in ("pyqtgraph", "logic.scan_import", "logic.scan_export_worker", "logic.power_monitor_export_worker"):
    assert loaded in sys.modules, loaded

from ui.control_panel import ScanSettings as LegacyScanSettings, ScanWorker
from ui.plot_widgets import HistogramWidget, PlotWidget, ScanSettings as PlotScanSettings
assert logic.scan_settings.ScanSettings is LegacyScanSettings is PlotScanSettings
assert ScanWorker._LASER_COMMAND_DELAY_MS == 150, ScanWorker._LASER_COMMAND_DELAY_MS
assert PlotWidget and HistogramWidget
assert "matlab.engine" not in sys.modules and "pyqtgraph.opengl" not in sys.modules

# Stage 3 + 4 combined on ONE MainWindow via tools.benchmark_startup.characterize():
# verifies first-paint + deferred init keep deferred modules unloaded, then exercises each lazy tab before close.
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QApplication, QWidget
import ui.main_window as mw_mod
from tools.benchmark_startup import characterize

panels = {{"ui.alignment_panel", "ui.pm5020_panel", "ui.edfa_panel", "ui.shg_synchronized_panel"}}

class _StubHistWidget(QWidget):
    def __init__(self, *_a, **_kw): super().__init__()
    def schedule_update(self, _data): pass
    def reset_maxima(self): pass

class _NoThreadHistCtrl(mw_mod.HistogramControlPanel):
    def _setup_worker_and_timer(self):
        self.power_fetch_worker.setParent(self)
        self.power_fetch_thread.start = lambda *_a, **_kw: None
        self._worker_shutdown_complete = True
    def cleanup_worker_thread(self):
        if not self._worker_shutdown_requested:
            self._worker_shutdown_requested = self._worker_shutdown_complete = True
            self.timer.stop()
            self.shutdown_complete.emit()
            if self._close_pending:
                QTimer.singleShot(0, self, self.close)

lazy_tabs_checked = []
orig_init = app.MainWindow.__init__
orig_close = app.MainWindow.close

def _fast_init(self, *args, **kwargs):
    orig_init(self, *args, **kwargs)
    self._lazy_init_timer.setInterval(1)

def _close_with_lazy_tab_probe(self):
    if not lazy_tabs_checked:
        lazy_tabs_checked.append(True)
        assert not set(deferred).intersection(sys.modules), set(deferred).intersection(sys.modules)
        manager = self.matlab_engine_manager
        real_import = builtins.__import__

        def spy_import(target_set, fn):
            builtins.__import__ = lambda name, *a, **kw: (target_set.add(name), real_import(name, *a, **kw))[1]
            try:
                return fn()
            finally:
                builtins.__import__ = real_import

        attempted_import, attempted_tab = set(), set()
        spy_import(attempted_import, lambda: importlib.import_module("ui.alignment_panel"))
        assert "ui.plot_widgets" not in attempted_import and "pyqtgraph" not in attempted_import
        assert panels.intersection(sys.modules) == {{"ui.alignment_panel"}}
        align = spy_import(attempted_tab, lambda: self.alignment_tab)
        assert align is self.tab_widget.widget(2) and self.alignment_tab is align
        assert "ui.plot_widgets" not in attempted_tab and "pyqtgraph.opengl" not in sys.modules
        assert panels.intersection(sys.modules) == {{"ui.alignment_panel"}}
        assert self.edfa_panel is self.tab_widget.widget(4) and self.edfa_panel is self.edfa_panel
        assert panels.intersection(sys.modules) == {{"ui.alignment_panel", "ui.edfa_panel"}}
        assert self.shg_tab is self.tab_widget.widget(5) and self.shg_tab is self.shg_tab
        assert self.pm5020_panel is self.tab_widget.widget(3) and panels.intersection(sys.modules) == panels
        assert self.matlab_engine_manager is manager
        assert "matlab.engine" not in sys.modules and "pyqtgraph.opengl" not in sys.modules
    return orig_close(self)

with (
    patch.object(mw_mod, "HistogramWidget", _StubHistWidget),
    patch.object(mw_mod, "HistogramControlPanel", _NoThreadHistCtrl),
    patch.object(app.MainWindow, "__init__", _fast_init),
    patch.object(app.MainWindow, "close", _close_with_lazy_tab_probe),
):
    characterize(Path({str(startup_json)!r}), parent_started=time.perf_counter())
assert lazy_tabs_checked == [True], "Lazy-tab probe did not run"

# Stage 5: explicit 3D widget construction loads OpenGL on demand, and campaign delay default is intact.
from ui.plot_3d_widget import Plot3DWidget
qt_app = QApplication.instance()
assert qt_app is not None
widget = Plot3DWidget()
assert "pyqtgraph.opengl" in sys.modules and "OpenGL.GL" in sys.modules
widget.close()
widget.deleteLater()
qt_app.processEvents()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog
assert CT400SupervisedCampaignDialog._INTER_RUN_DELAY_MS == 2500
"""
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", probe_script],
        cwd=REPOSITORY_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout[-4000:]}\nstderr:\n{result.stderr[-4000:]}"
    assert startup_json.is_file()

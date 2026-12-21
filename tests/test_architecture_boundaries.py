"""Declarative zero-Qt AST architectural fitness suite and monotonic quality ratchets."""

from __future__ import annotations

import ast
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from tools.ci_pytest_partition import module_name_for_path, resolve_import_from

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

PRODUCTION_PACKAGES = ("hardware", "logic", "ui")
EMPTY_INIT_PACKAGES = ("hardware", "logic", "ui", "tools")

# Explicitly classified Layer 5 root CLI scripts (excluded from Layers 0-4 vendor-SDK bans).
LAYER_5_ROOT_CLI_MODULES = frozenset({"cameras_info", "find_piezos"})

# Exact backend & root modules allowed to import PySide6/shiboken6 (default-pure inversion).
EXPLICIT_QT_BACKEND_MODULES = frozenset(
    {
        # hardware (8)
        "hardware.alignment_worker",
        "hardware.camera",
        "hardware.camera_init_worker",
        "hardware.camera_recovery_worker",
        "hardware.ct400_init_worker",
        "hardware.piezo_init_worker",
        "hardware.simulated_camera",
        "hardware.vimba_system_init_worker",
        # logic (9)
        "logic.edfa_monitor",
        "logic.export_task_lifecycle",
        "logic.matlab_engine_manager",
        "logic.pm5020_monitor",
        "logic.power_monitor_export_worker",
        "logic.qt_worker_lifecycle",
        "logic.scan_export_worker",
        "logic.scan_import_worker",
        "logic.task_runner",
    }
)
EXPLICIT_QT_ROOT_MODULES = frozenset({"app", "app_settings"})

# Legacy boundary allowlists (monotonic: may only shrink; new violations fail immediately).
LEGACY_PURE_HARDWARE_TO_LOGIC_ALLOWLIST = frozenset(
    {
        ("hardware/dummy_ct400.py", "logic.ct400_calibration"),
    }
)
LEGACY_PROD_TO_TOOLS_ALLOWLIST = frozenset(
    {
        ("app.py", "tools.frozen_opengl_viewer"),
        ("app.py", "tools.check_environment"),
        ("ui/log_console.py", "tools.check_environment"),
    }
)
PROD_CV2_ALLOWLIST = frozenset(
    {
        "hardware/camera.py",
        "ui/camera_widgets.py",
    }
)
LEGACY_TYPE_CHECKING_SCC_ALLOWLIST: frozenset[tuple[str, ...]] = frozenset(
    {
        ("ui.ct400_calibration_campaign", "ui.main_window", "ui.shg_synchronized_panel"),
    }
)

# Standard Python / stdlib / namedtuple / ctypes / enum single-underscore APIs.
STDLIB_PUBLIC_UNDERSCORE_ATTRS = frozenset(
    {
        "_replace",
        "_asdict",
        "_fields",
        "_make",
        "_field_defaults",
        "_MEIPASS",
        "_exit",
        "_getframe",
        "_current_frames",
        "_fields_",
        "_pack_",
        "_anonymous_",
        "_type_",
        "_length_",
        "_b_base_",
        "_objects",
        "_member_names_",
        "_value2member_map_",
        "_is_protocol",
        "_abc_impl",
        "_handle",
    }
)
STDLIB_PRIVATE_RECEIVERS = frozenset(
    {
        "sys",
        "os",
        "ctypes",
        "typing",
        "dataclasses",
        "enum",
        "abc",
        "inspect",
        "importlib",
        "threading",
        "asyncio",
        "pytest",
        "shiboken6",
        "unittest",
        "faulthandler",
        "gc",
        "signal",
        "logging",
        "traceback",
        "pathlib",
    }
)

# Monotonic <= ratchet: 75 production cross-object private pokes across 12 files (0 for unlisted).
LEGACY_PROD_PRIVATE_POKE_ALLOWLIST: dict[str, int] = {
    "app.py": 4,
    "hardware/piezo.py": 1,
    "ui/alignment_panel.py": 5,
    "ui/camera_widgets.py": 2,
    "ui/control_panel.py": 3,
    "ui/discovery_dialog.py": 2,
    "ui/edfa_panel.py": 1,
    "ui/log_console.py": 3,
    "ui/main_window.py": 40,
    "ui/plot_widgets.py": 2,
    "ui/pm5020_panel.py": 8,
    "ui/unsaved_prompts.py": 4,
}

# Monotonic <= ratchet: 3 production cross-module private imports (0 for unlisted).
LEGACY_PROD_PRIVATE_IMPORT_ALLOWLIST: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("app.py", "ui.typography", "_FONT_FAMILIES"),
        ("hardware/camera.py", "hardware.camera_capabilities", "_safe_call"),
        ("logic/pm5020_capture_audit.py", "logic.trigger_sync_alignment", "_validate_tick_step_tolerance"),
    }
)

# Monotonic <= ratchet: unified test private pokes (direct obj._attr + getattr/setattr/hasattr/delattr
# + monkeypatch.setattr / patch.object). Strict 0 ceiling for any unlisted / newly added test file.
LEGACY_TEST_PRIVATE_POKE_ALLOWLIST: dict[str, int] = {
    "tests/conftest.py": 3,
    "tests/pure_helpers.py": 3,
    "tests/qt_helpers.py": 51,
    "tests/test_alignment_worker.py": 37,
    "tests/test_app_exception_handling.py": 30,
    "tests/test_app_settings.py": 14,
    "tests/test_camera_analysis.py": 12,
    "tests/test_camera_driver.py": 23,
    "tests/test_camera_panel_ui.py": 130,
    "tests/test_camera_qt_lifecycle.py": 101,
    "tests/test_check_environment.py": 42,
    "tests/test_ci_pytest_partition.py": 28,
    "tests/test_control_panel_scan.py": 42,
    "tests/test_ct400_connection_state.py": 228,
    "tests/test_ct400_driver.py": 9,
    "tests/test_ct400_safe_state_parity.py": 74,
    "tests/test_ct400_supervised_campaign.py": 123,
    "tests/test_edfa_panel.py": 32,
    "tests/test_edfa_readonly.py": 3,
    "tests/test_export_dialog_shared.py": 11,
    "tests/test_histogram_control_panel.py": 51,
    "tests/test_laser_power_safety.py": 27,
    "tests/test_lazy_alignment_viewer.py": 55,
    "tests/test_log_console.py": 34,
    "tests/test_mainwindow_camera_integration.py": 48,
    "tests/test_mainwindow_concurrent_simulated_acquisition.py": 22,
    "tests/test_mainwindow_ct400_shg_lifecycle.py": 126,
    "tests/test_mainwindow_init_lifecycle.py": 68,
    "tests/test_mainwindow_navigation.py": 103,
    "tests/test_mainwindow_persistence.py": 12,
    "tests/test_mainwindow_physical_camera_failures.py": 15,
    "tests/test_mainwindow_shutdown_lifecycle.py": 162,
    "tests/test_matlab_engine_manager.py": 85,
    "tests/test_piezo.py": 12,
    "tests/test_piezo_replacement_ownership.py": 107,
    "tests/test_plot_scan_output_power.py": 1,
    "tests/test_plot_widgets.py": 79,
    "tests/test_pm5020.py": 15,
    "tests/test_pm5020_monitor.py": 317,
    "tests/test_power_monitor_core.py": 5,
    "tests/test_power_monitor_trace_widget.py": 29,
    "tests/test_pr09_unsaved_and_leases.py": 70,
    "tests/test_scan_export.py": 1,
    "tests/test_scan_export_async.py": 56,
    "tests/test_scan_import.py": 1,
    "tests/test_scan_worker.py": 14,
    "tests/test_shg_owner_integration_qt.py": 54,
    "tests/test_simulated_synchronized_acquisition.py": 3,
    "tests/test_task_runner_threading.py": 2,
    "tests/test_ui_chrome.py": 7,
    "tests/test_windows_packaging.py": 10,
}

# Monotonic <= ratchet: default production file LOC <= 600; 19 legacy monoliths allowlisted.
DEFAULT_MAX_PROD_FILE_LOC = 600
LEGACY_LARGE_FILE_ALLOWLIST: dict[str, int] = {
    "app.py": 749,
    "hardware/alignment_worker.py": 1006,
    "hardware/camera.py": 1580,  # Baseline 1445; temporary R-04 lock-hardening headroom (tightened on R-04 integration)
    "hardware/ct400.py": 754,
    "hardware/pm5020.py": 610,
    "logic/pm5020_monitor.py": 719,
    "logic/scan_import.py": 1197,
    "logic/shutdown_coordinator.py": 667,
    "logic/simulated_synchronized_acquisition.py": 661,
    "ui/alignment_panel.py": 1299,
    "ui/camera_widgets.py": 2030,
    "ui/control_panel.py": 2790,
    "ui/ct400_calibration_campaign.py": 715,
    "ui/edfa_panel.py": 672,
    "ui/log_console.py": 644,
    "ui/main_window.py": 4607,
    "ui/plot_widgets.py": 3339,
    "ui/pm5020_panel.py": 1947,
    "ui/shg_synchronized_panel.py": 828,
}

# Monotonic <= ratchet: default prod function limits (McCabe CC, Sonar Cognitive, Block Nesting, Effective Params).
DEFAULT_COMPLEXITY_LIMITS: tuple[int, int, int, int] = (15, 25, 4, 6)
LEGACY_COMPLEX_FUNC_ALLOWLIST: dict[str, tuple[int, int, int, int]] = {
    "app.py::main": (31, 65, 3, 0),
    "config_model.py::AppConfig.from_ini_dict": (19, 35, 3, 1),
    "hardware/alignment_worker.py::AlignmentWorker._climb_hill": (15, 27, 3, 4),
    "hardware/alignment_worker.py::AlignmentWorker._find_coarse_peak_spiral": (18, 28, 2, 7),
    "hardware/alignment_worker.py::AlignmentWorker.run_mapping": (21, 24, 5, 1),
    "hardware/camera.py::VimbaCam._frame_handler": (17, 23, 5, 3),
    "hardware/camera.py::VimbaCam.apply_view_mode": (36, 65, 5, 3),
    "hardware/camera.py::VimbaCam.restore_view_mode_baseline": (22, 25, 4, 2),
    "hardware/camera.py::VimbaCam.set_frame_rate": (3, 47, 2, 1),
    "hardware/camera_analysis.py::analyze_frames": (30, 34, 3, 7),
    "hardware/camera_capabilities.py::inspect_feature": (28, 36, 3, 2),
    "hardware/camera_discovery.py::poll_camera_list": (10, 14, 3, 7),
    "hardware/camera_discovery.py::wait_for_cameras_by_id": (17, 20, 3, 9),
    "hardware/camera_init_worker.py::CameraInitWorker.run": (16, 25, 3, 0),
    "hardware/ct400.py::CT400.set_laser": (5, 4, 1, 7),
    "hardware/dummy_ct400.py::DummyCT400.set_laser": (1, 0, 0, 7),
    "hardware/dummy_edfa.py::DummyEDFA.__init__": (6, 5, 1, 7),
    "hardware/dummy_piezo.py::DummyPiezo.__init__": (17, 22, 2, 8),
    "hardware/dummy_pm5020.py::DummyPM5020.retrieve_burst": (20, 23, 4, 2),
    "hardware/edfa_types.py::EDFAConfiguration.__post_init__": (18, 24, 3, 0),
    "hardware/interfaces.py::AbstractCT400.set_laser": (1, 0, 0, 7),
    "hardware/pm5020.py::TLPMXPM5020.connect": (16, 23, 5, 1),
    "hardware/pm5020.py::TLPMXPM5020.retrieve_burst": (18, 18, 3, 2),
    "hardware/pm5020.py::_load_thorlabs_factory": (20, 22, 2, 4),
    "hardware/simulated_camera.py::SimulatedCamera.__init__": (9, 7, 1, 9),
    "logic/ct400_calibration.py::CalibrationCase.__post_init__": (20, 11, 1, 0),
    "logic/ct400_calibration.py::summarize_calibration": (26, 31, 4, 1),
    "logic/ct400_calibration_simulation.py::SimulatedCalibrationCoordinator.complete_run": (31, 25, 2, 6),
    "logic/laser_power.py::convert_display_power_text": (18, 30, 3, 6),
    "logic/matlab_engine_manager.py::_dispose_engine": (10, 20, 5, 1),
    "logic/pm5020_monitor.py::PM5020MonitorWorker.connect_instrument": (19, 25, 3, 3),
    "logic/pm5020_trace_export.py::_assemble_pm5020_trace_payload": (9, 7, 2, 12),
    "logic/pm5020_trace_export.py::build_pm5020_trace_export_from_columns": (14, 11, 1, 8),
    "logic/pm5020_trace_export.py::validate_pm5020_trace_metadata": (20, 18, 2, 9),
    "logic/power_monitor_display.py::PowerMonitorDisplayHistory.append": (18, 24, 3, 1),
    "logic/power_monitor_recording.py::PowerMonitorRecording.__post_init__": (25, 26, 2, 0),
    "logic/scan_export.py::build_scan_export_v2": (24, 25, 2, 4),
    "logic/scan_import.py::_check_mat_v4_stream_budget": (31, 60, 3, 5),
    "logic/scan_import.py::_check_mat_v5_stream_budget": (32, 68, 7, 2),
    "logic/scan_import.py::_fast_csv_data_lines": (23, 47, 4, 2),
    "logic/scan_import.py::_inspect_mat_v5_matrix_prefix": (28, 33, 2, 8),
    "logic/scan_import.py::_load_csv": (21, 35, 4, 1),
    "logic/scan_import.py::_load_mat": (18, 18, 2, 1),
    "logic/scan_import.py::_metadata": (28, 27, 2, 2),
    "logic/scan_import.py::_read_csv_numeric_data": (9, 134, 2, 2),
    "logic/shutdown_coordinator.py::ShutdownCoordinator.evaluate_active_work": (21, 22, 2, 1),
    "logic/simulated_synchronized_acquisition.py::SimulatedSyncSettings.__post_init__": (32, 32, 2, 0),
    "logic/simulated_synchronized_acquisition.py::_AbstractSynchronizedCoordinator.run": (39, 48, 4, 0),
    "logic/simulated_synchronized_acquisition.py::execute_ct400_synchronized_scan": (28, 44, 3, 7),
    "logic/simulated_synchronized_archive.py::archive_simulated_synchronized_capture": (20, 16, 2, 4),
    "logic/trigger_sync_alignment.py::align_ct400_burst": (24, 20, 2, 5),
    "ui/alignment_panel.py::AlignmentPanel._update_control_availability": (16, 7, 0, 0),
    "ui/alignment_panel.py::AlignmentPanel.on_alignment_finished": (17, 28, 3, 5),
    "ui/alignment_panel.py::AlignmentPanel.on_mapping_finished": (21, 26, 3, 3),
    "ui/camera_widgets.py::CameraPanel._init_ui": (25, 31, 2, 0),
    "ui/camera_widgets.py::CameraPanel._refresh_view_mode_from_camera": (18, 18, 1, 1),
    "ui/camera_widgets.py::CameraPanel.take_screenshot": (27, 29, 3, 0),
    "ui/camera_widgets.py::ImageConversionWorker.process_frame": (25, 41, 4, 1),
    "ui/camera_widgets.py::ParameterControl.__init__": (6, 4, 1, 7),
    "ui/control_panel.py::CT400ControlPanel._scan_thread_finished": (25, 25, 2, 0),
    "ui/control_panel.py::CT400ControlPanel._start_scan": (38, 36, 3, 0),
    "ui/control_panel.py::HistogramControlPanel._apply_monitoring_settings": (16, 14, 2, 0),
    "ui/control_panel.py::HistogramControlPanel._detector_selection_changed": (18, 17, 3, 0),
    "ui/control_panel.py::HistogramControlPanel._start_recording": (17, 11, 2, 0),
    "ui/control_panel.py::ScanWorker.__init__": (16, 11, 1, 12),
    "ui/ct400_calibration_campaign.py::CT400SupervisedCampaignDialog._dispatch_next": (17, 16, 2, 0),
    "ui/ct400_calibration_campaign.py::CT400SupervisedCampaignDialog._finalize_active_run": (19, 23, 2, 0),
    "ui/ct400_calibration_campaign.py::CT400SupervisedCampaignDialog._physical_ready": (20, 10, 1, 1),
    "ui/ct400_calibration_campaign.py::CT400SupervisedCampaignDialog._record": (16, 15, 1, 4),
    "ui/edfa_panel.py::EDFAReadOnlyPanel.__init__": (7, 6, 1, 7),
    "ui/edfa_panel.py::EDFAReadOnlyPanel._on_telemetry": (26, 24, 1, 1),
    "ui/main_window.py::MainWindow._defer_close_for_active_work": (45, 50, 3, 1),
    "ui/main_window.py::MainWindow._ensure_lazy_tab": (23, 30, 3, 1),
    "ui/main_window.py::MainWindow._handle_ct400_connect_action_triggered": (47, 62, 3, 1),
    "ui/main_window.py::MainWindow._is_alignment_operation_authorized": (16, 12, 1, 0),
    "ui/main_window.py::MainWindow._on_ct400_initialized": (24, 27, 3, 1),
    "ui/main_window.py::MainWindow._on_piezos_initialized": (16, 29, 5, 2),
    "ui/main_window.py::MainWindow._read_notice_text": (9, 19, 5, 3),
    "ui/main_window.py::MainWindow._refresh_global_status": (21, 26, 2, 0),
    "ui/main_window.py::MainWindow._set_ct400_operation_state": (24, 32, 2, 1),
    "ui/main_window.py::MainWindow._update_pm5020_action": (17, 23, 2, 0),
    "ui/plot_3d_widget.py::Plot3DWidget.update_plot": (21, 17, 1, 3),
    "ui/plot_widgets.py::MatlabSaveWorker._render_matlab_figure": (21, 23, 5, 9),
    "ui/plot_widgets.py::MatlabSaveWorker.save_matlab_fig": (26, 29, 3, 5),
    "ui/plot_widgets.py::PlotWidget._on_mouse_moved": (35, 85, 7, 1),
    "ui/plot_widgets.py::PlotWidget._refresh_output_power_display": (21, 30, 2, 4),
    "ui/plot_widgets.py::PlotWidget.add_imported_overlay": (23, 23, 3, 1),
    "ui/plot_widgets.py::PlotWidget.export_plot_image": (23, 35, 3, 0),
    "ui/plot_widgets.py::PlotWidget.freeze_current_trace": (13, 27, 4, 0),
    "ui/plot_widgets.py::PlotWidget.save_scan_data": (40, 36, 2, 0),
    "ui/plot_widgets.py::PlotWidget.set_measurement": (21, 34, 3, 1),
    "ui/plot_widgets.py::PlotWidget.update_plot": (17, 24, 3, 3),
    "ui/plot_widgets.py::PowerMonitorTraceWidget.save_recording": (21, 20, 2, 0),
    "ui/pm5020_panel.py::PM5020Panel.__init__": (14, 14, 1, 10),
    "ui/pm5020_panel.py::PM5020Panel._on_activity_state": (27, 29, 3, 1),
    "ui/pm5020_panel.py::PM5020Panel._on_instrument_state": (18, 18, 2, 1),
    "ui/pm5020_panel.py::PM5020Panel._save_traces": (38, 26, 2, 0),
    "ui/pm5020_panel.py::PM5020Panel._start": (16, 11, 2, 0),
    "ui/pm5020_panel.py::PM5020Panel._update_controls": (39, 33, 2, 1),
    "ui/shg_synchronized_panel.py::SimulatedSHGArchiveWorker.__init__": (1, 0, 0, 12),
    "ui/shg_synchronized_panel.py::SimulatedSHGPanel._finalize": (25, 27, 3, 0),
    "ui/shg_synchronized_panel.py::SimulatedSHGPanel.start_capture": (16, 15, 1, 2),
}


@dataclass(frozen=True)
class ParsedModule:
    rel_path: str
    module_name: str
    is_package_init: bool
    lines: tuple[str, ...]
    tree: ast.Module
    imports: tuple[ImportEdge, ...] = ()


@dataclass(frozen=True)
class ImportEdge:
    rel_path: str
    source_module: str
    line: int
    target: str
    in_type_checking: bool


@dataclass(frozen=True)
class LayerBoundaryRule:
    name: str
    source_matches: Callable[[str, str], bool]
    forbidden_prefixes: frozenset[str]
    allowlist: frozenset[tuple[str, str]] = frozenset()


def _matches_prefix(target: str, prefixes: frozenset[str]) -> bool:
    return any(target == prefix or target.startswith(f"{prefix}.") for prefix in prefixes)


def _is_private_identifier(name: str) -> bool:
    return name.startswith("_") and name != "_" and not (name.startswith("__") and name.endswith("__"))


def _is_type_checking_guard(node: ast.expr) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "TYPE_CHECKING"
    if isinstance(node, ast.Attribute):
        return node.attr == "TYPE_CHECKING" and isinstance(node.value, ast.Name)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return any(_is_type_checking_guard(value) for value in node.values)
    return False


def _discover_production_modules(root: Path = REPOSITORY_ROOT) -> tuple[ParsedModule, ...]:
    paths: list[Path] = [*root.glob("*.py")]
    for pkg in PRODUCTION_PACKAGES:
        pkg_dir = root / pkg
        if pkg_dir.is_dir():
            paths.extend(p for p in pkg_dir.rglob("*.py") if "__pycache__" not in p.parts)
    parsed: list[ParsedModule] = []
    for path in sorted(paths):
        if not path.is_file():
            continue
        rel_path = path.relative_to(root).as_posix()
        mod_name, is_pkg_init = module_name_for_path(path, root)
        if not mod_name:
            continue
        source = path.read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=rel_path)
        edges = tuple(
            _extract_all_imports_from_tree(tree, rel_path=rel_path, module_name=mod_name, is_package_init=is_pkg_init)
        )
        parsed.append(
            ParsedModule(
                rel_path=rel_path,
                module_name=mod_name,
                is_package_init=is_pkg_init,
                lines=tuple(source.splitlines()),
                tree=tree,
                imports=edges,
            )
        )
    return tuple(parsed)


@lru_cache(maxsize=1)
def _repo_production_modules() -> tuple[ParsedModule, ...]:
    return _discover_production_modules(REPOSITORY_ROOT)


def _extract_all_imports_from_tree(
    tree: ast.Module,
    *,
    rel_path: str,
    module_name: str,
    is_package_init: bool,
) -> list[ImportEdge]:
    edges: list[ImportEdge] = []

    def walk(node: ast.AST, *, in_tc: bool) -> None:
        if isinstance(node, ast.If):
            tc = in_tc or _is_type_checking_guard(node.test)
            for stmt in node.body:
                walk(stmt, in_tc=tc)
            for stmt in node.orelse:
                walk(stmt, in_tc=in_tc)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                edges.append(ImportEdge(rel_path, module_name, node.lineno, alias.name, in_tc))
            return
        if isinstance(node, ast.ImportFrom):
            resolved = sorted(resolve_import_from(module_name, is_package_init, node))
            for target in resolved:
                edges.append(ImportEdge(rel_path, module_name, node.lineno, target, in_tc))
            return
        for child in ast.iter_child_nodes(node):
            walk(child, in_tc=in_tc)

    walk(tree, in_tc=False)
    return edges


def _check_empty_init_files(root: Path) -> list[str]:
    violations: list[str] = []
    for pkg in EMPTY_INIT_PACKAGES:
        pkg_dir = root / pkg
        if not pkg_dir.is_dir():
            continue
        for init_path in sorted(pkg_dir.rglob("__init__.py")):
            if "__pycache__" in init_path.parts or not init_path.is_file():
                continue
            rel = init_path.relative_to(root).as_posix()
            tree = ast.parse(init_path.read_text(encoding="utf-8-sig"), filename=rel)
            for idx, stmt in enumerate(tree.body):
                is_docstring = (
                    idx == 0
                    and isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
                is_future = isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module == "__future__"
                if not is_docstring and not is_future:
                    violations.append(f"{rel}:{stmt.lineno} -> non-empty __init__.py statement ({type(stmt).__name__})")
    return violations


DECLARATIVE_LAYER_RULES: tuple[LayerBoundaryRule, ...] = (
    LayerBoundaryRule(
        name="hardware_no_gui_or_tools",
        source_matches=lambda mod, _rel: mod == "hardware" or mod.startswith("hardware."),
        forbidden_prefixes=frozenset(
            {"ui", "app", "app_settings", "pyqtgraph", "OpenGL", "PySide6.QtGui", "PySide6.QtWidgets", "tools", "tests"}
        ),
    ),
    LayerBoundaryRule(
        name="pure_hardware_l2a_no_logic",
        source_matches=lambda mod, _rel: (
            (mod == "hardware" or mod.startswith("hardware.")) and mod not in EXPLICIT_QT_BACKEND_MODULES
        ),
        forbidden_prefixes=frozenset({"logic"}),
        allowlist=LEGACY_PURE_HARDWARE_TO_LOGIC_ALLOWLIST,
    ),
    LayerBoundaryRule(
        name="logic_no_gui_cv2_or_tools",
        source_matches=lambda mod, _rel: mod == "logic" or mod.startswith("logic."),
        forbidden_prefixes=frozenset(
            {
                "ui",
                "app",
                "app_settings",
                "pyqtgraph",
                "OpenGL",
                "PySide6.QtGui",
                "PySide6.QtWidgets",
                "cv2",
                "tools",
                "tests",
            }
        ),
    ),
    LayerBoundaryRule(
        name="default_pure_no_qt_any_scope",
        source_matches=lambda mod, _rel: (
            (
                (mod in {"hardware", "logic"} or mod.startswith(("hardware.", "logic.")))
                and mod not in EXPLICIT_QT_BACKEND_MODULES
            )
            or ("." not in mod and mod not in {"hardware", "logic", "ui"} and mod not in EXPLICIT_QT_ROOT_MODULES)
        ),
        forbidden_prefixes=frozenset({"PySide6", "shiboken6", "pyqtgraph", "OpenGL"}),
    ),
    LayerBoundaryRule(
        name="ui_primitives_l3a_isolation",
        source_matches=lambda mod, _rel: mod == "ui.primitives" or mod.startswith("ui.primitives."),
        forbidden_prefixes=frozenset(
            {
                "hardware",
                "config_model",
                "app_settings",
                "pyqtgraph",
                "OpenGL",
                "scipy",
                "cv2",
                "tools",
                "tests",
                "app",
                "ui.main_window",
                "ui.shell",
            }
        ),
    ),
    LayerBoundaryRule(
        name="ui_shell_l4_no_mainwindow",
        source_matches=lambda mod, _rel: mod == "ui.shell" or mod.startswith("ui.shell."),
        forbidden_prefixes=frozenset({"ui.main_window"}),
    ),
    LayerBoundaryRule(
        name="ui_no_vendor_sdks",
        source_matches=lambda mod, _rel: (mod == "ui" or mod.startswith("ui.")) and mod not in LAYER_5_ROOT_CLI_MODULES,
        forbidden_prefixes=frozenset({"vmbpy", "pyvisa", "serial", "matlab", "ctypes", "tests"}),
    ),
    LayerBoundaryRule(
        name="prod_to_tools_allowlist",
        source_matches=lambda _mod, _rel: True,
        forbidden_prefixes=frozenset({"tools"}),
        allowlist=LEGACY_PROD_TO_TOOLS_ALLOWLIST,
    ),
    LayerBoundaryRule(
        name="prod_no_tests_or_unittest_mock",
        source_matches=lambda _mod, _rel: True,
        forbidden_prefixes=frozenset({"tests", "unittest.mock"}),
    ),
    LayerBoundaryRule(
        name="prod_cv2_allowlist",
        source_matches=lambda _mod, rel: rel not in PROD_CV2_ALLOWLIST,
        forbidden_prefixes=frozenset({"cv2"}),
    ),
)


def _is_environ_ref(expr: ast.expr) -> bool:
    return (isinstance(expr, ast.Name) and expr.id == "environ") or (
        isinstance(expr, ast.Attribute) and expr.attr == "environ"
    )


def _is_qt_opengl_subscript(target: ast.AST) -> bool:
    return (
        isinstance(target, ast.Subscript)
        and _is_environ_ref(target.value)
        and isinstance(target.slice, ast.Constant)
        and target.slice.value == "QT_OPENGL"
    )


def _is_app_stylesheet_receiver(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name) and expr.id in {"app", "qapp", "qt_app", "application"}:
        return True
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "instance":
        owner = expr.func.value
        if isinstance(owner, ast.Name) and owner.id in {"QApplication", "QGuiApplication", "QCoreApplication", "app"}:
            return True
        if isinstance(owner, ast.Attribute) and owner.attr in {"QApplication", "QGuiApplication", "QCoreApplication"}:
            return True
    return False


def _check_layer_boundaries_and_patterns(modules: tuple[ParsedModule, ...]) -> list[str]:
    violations: list[str] = []
    for mod in modules:
        for edge in mod.imports:
            for rule in DECLARATIVE_LAYER_RULES:
                if not rule.source_matches(mod.module_name, mod.rel_path):
                    continue
                if not _matches_prefix(edge.target, rule.forbidden_prefixes):
                    continue
                if any(
                    edge.rel_path == allow_rel and (edge.target == allow_tgt or edge.target.startswith(f"{allow_tgt}."))
                    for allow_rel, allow_tgt in rule.allowlist
                ):
                    continue
                violations.append(f"[{rule.name}] {edge.rel_path}:{edge.line} -> {edge.target}")

            # Layer 4 ui/shell/* sibling-controller isolation (only ui.shell.app_services allowed).
            if (
                mod.module_name.startswith("ui.shell.")
                and edge.target.startswith("ui.shell.")
                and edge.target != mod.module_name
                and not edge.target.startswith(f"{mod.module_name}.")
                and edge.target != "ui.shell.app_services"
                and not edge.target.startswith("ui.shell.app_services.")
            ):
                violations.append(f"[ui_shell_l4_no_sibling_controllers] {edge.rel_path}:{edge.line} -> {edge.target}")

        # Forbidden AST patterns across production code.
        for node in ast.walk(mod.tree):
            if isinstance(node, ast.Assign):
                if any(_is_qt_opengl_subscript(target) for target in node.targets):
                    violations.append(f"[no_qt_opengl_write] {mod.rel_path}:{node.lineno} -> os.environ['QT_OPENGL']")
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                if _is_qt_opengl_subscript(node.target):
                    violations.append(f"[no_qt_opengl_write] {mod.rel_path}:{node.lineno} -> os.environ['QT_OPENGL']")
            elif isinstance(node, ast.Delete):
                if any(_is_qt_opengl_subscript(target) for target in node.targets):
                    violations.append(
                        f"[no_qt_opengl_write] {mod.rel_path}:{node.lineno} -> del os.environ['QT_OPENGL']"
                    )
            elif isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Attribute) and fn.attr in {"setdefault", "pop"} and _is_environ_ref(fn.value):
                    if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "QT_OPENGL":
                        violations.append(
                            f"[no_qt_opengl_write] {mod.rel_path}:{node.lineno} -> os.environ.{fn.attr}('QT_OPENGL')"
                        )
                elif isinstance(fn, ast.Attribute) and fn.attr == "update" and _is_environ_ref(fn.value):
                    has_kw = any(kw.arg == "QT_OPENGL" for kw in node.keywords)
                    has_dict_key = any(
                        isinstance(arg, ast.Dict)
                        and any(isinstance(k, ast.Constant) and k.value == "QT_OPENGL" for k in arg.keys)
                        for arg in node.args
                    )
                    if has_kw or has_dict_key:
                        violations.append(
                            f"[no_qt_opengl_write] {mod.rel_path}:{node.lineno} -> os.environ.update(QT_OPENGL)"
                        )
                elif isinstance(fn, ast.Attribute) and fn.attr == "putenv":
                    if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "QT_OPENGL":
                        violations.append(
                            f"[no_qt_opengl_write] {mod.rel_path}:{node.lineno} -> os.putenv('QT_OPENGL')"
                        )
                elif (isinstance(fn, ast.Name) and fn.id == "QImage") or (
                    isinstance(fn, ast.Attribute) and fn.attr == "QImage"
                ):
                    has_cleanup_kw = any(kw.arg == "cleanupFunction" for kw in node.keywords)
                    if has_cleanup_kw or len(node.args) >= 6:
                        violations.append(
                            f"[no_qimage_cleanup_function] {mod.rel_path}:{node.lineno} -> QImage(..., cleanupFunction)"
                        )
                elif (
                    isinstance(fn, ast.Attribute)
                    and fn.attr == "setStyleSheet"
                    and _is_app_stylesheet_receiver(fn.value)
                ):
                    violations.append(
                        f"[no_app_stylesheet] {mod.rel_path}:{node.lineno} -> {ast.unparse(fn.value)}.setStyleSheet(...)"
                    )
    return violations


def _tarjan_scc(nodes: set[str], edges: dict[str, set[str]]) -> list[tuple[str, ...]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[tuple[str, ...]] = []

    def strongconnect(vertex: str) -> None:
        nonlocal index
        indices[vertex] = index
        lowlink[vertex] = index
        index += 1
        stack.append(vertex)
        on_stack.add(vertex)
        for neighbor in sorted(edges.get(vertex, set())):
            if neighbor not in nodes:
                continue
            if neighbor not in indices:
                strongconnect(neighbor)
                lowlink[vertex] = min(lowlink[vertex], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[vertex] = min(lowlink[vertex], indices[neighbor])
        if lowlink[vertex] == indices[vertex]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == vertex:
                    break
            if len(component) >= 2:
                sccs.append(tuple(sorted(component)))

    for node in sorted(nodes):
        if node not in indices:
            strongconnect(node)
    return sorted(sccs)


def _build_internal_graphs(
    modules: tuple[ParsedModule, ...],
) -> tuple[set[str], dict[str, set[str]], dict[str, set[str]]]:
    known = {mod.module_name for mod in modules}
    runtime_adj: dict[str, set[str]] = defaultdict(set)
    full_adj: dict[str, set[str]] = defaultdict(set)

    for mod in modules:
        # Implicit ancestor package edges (a.b.c -> a.b -> a) whenever ancestor package exists.
        parts = mod.module_name.split(".")
        for length in range(1, len(parts)):
            ancestor = ".".join(parts[:length])
            if ancestor in known and ancestor != mod.module_name:
                runtime_adj[mod.module_name].add(ancestor)
                full_adj[mod.module_name].add(ancestor)

        for edge in mod.imports:
            # Resolve longest matching internal module prefix for each edge target.
            cur = edge.target
            matched: str | None = None
            while cur:
                if cur in known:
                    matched = cur
                    break
                if "." not in cur:
                    break
                cur = cur.rsplit(".", 1)[0]
            if matched is None or matched == mod.module_name:
                continue
            full_adj[mod.module_name].add(matched)
            if not edge.in_type_checking:
                runtime_adj[mod.module_name].add(matched)
            # Ancestors of the imported target are also executed on import.
            t_parts = matched.split(".")
            for length in range(1, len(t_parts)):
                t_anc = ".".join(t_parts[:length])
                if t_anc in known and t_anc != mod.module_name:
                    full_adj[mod.module_name].add(t_anc)
                    if not edge.in_type_checking:
                        runtime_adj[mod.module_name].add(t_anc)

    return known, runtime_adj, full_adj


def _root_receiver_name(expr: ast.expr) -> str:
    cur: ast.AST = expr
    while True:
        if isinstance(cur, ast.Name):
            return cur.id
        if isinstance(cur, (ast.Attribute, ast.Subscript)):
            cur = cur.value
        elif isinstance(cur, ast.Call):
            cur = cur.func
        else:
            return ""


def _scan_private_pokes(
    tree: ast.Module,
    rel_path: str,
    *,
    include_patch_calls: bool,
) -> list[tuple[int, str, ast.AST | None, str]]:
    hits: list[tuple[int, str, ast.AST | None, str]] = []
    _reflect_names = {"getattr", "setattr", "hasattr", "delattr"}

    def walk(node: ast.AST, enclosing_classes: frozenset[str]) -> None:
        if isinstance(node, ast.ClassDef):
            nested_classes = enclosing_classes | {node.name}
            for child in ast.iter_child_nodes(node):
                walk(child, nested_classes)
            return

        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in _reflect_names:
                if (
                    len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                    and _is_private_identifier(node.args[1].value)
                ):
                    attr = node.args[1].value
                    recv = node.args[0]
                    is_self_cls = isinstance(recv, ast.Name) and recv.id in {"self", "cls"}
                    is_own_class = isinstance(recv, ast.Name) and recv.id in enclosing_classes
                    if not is_self_cls and not is_own_class:
                        root_recv = _root_receiver_name(recv)
                        if attr not in STDLIB_PUBLIC_UNDERSCORE_ATTRS and root_recv not in STDLIB_PRIVATE_RECEIVERS:
                            hits.append((node.lineno, fn.id, recv, attr))
            elif include_patch_calls and isinstance(fn, ast.Attribute):
                if fn.attr == "setattr" and isinstance(fn.value, ast.Name) and fn.value.id == "monkeypatch":
                    if (
                        len(node.args) >= 2
                        and isinstance(node.args[1], ast.Constant)
                        and isinstance(node.args[1].value, str)
                        and _is_private_identifier(node.args[1].value)
                    ):
                        hits.append((node.lineno, "monkeypatch.setattr", node.args[0], node.args[1].value))
                    elif (
                        len(node.args) >= 1
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                    ):
                        dotted = node.args[0].value
                        if _is_private_identifier(dotted.rsplit(".", 1)[-1]):
                            hits.append((node.lineno, "monkeypatch.setattr", None, dotted))
                elif (
                    fn.attr == "object"
                    and (
                        (isinstance(fn.value, ast.Name) and fn.value.id == "patch")
                        or (isinstance(fn.value, ast.Attribute) and fn.value.attr == "patch")
                    )
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                    and _is_private_identifier(node.args[1].value)
                ):
                    hits.append((node.lineno, "patch.object", node.args[0], node.args[1].value))
        elif isinstance(node, ast.Attribute) and _is_private_identifier(node.attr):
            recv = node.value
            is_self_cls = isinstance(recv, ast.Name) and recv.id in {"self", "cls"}
            is_super = isinstance(recv, ast.Call) and isinstance(recv.func, ast.Name) and recv.func.id == "super"
            is_own_class = isinstance(recv, ast.Name) and recv.id in enclosing_classes
            if not is_self_cls and not is_super and not is_own_class:
                root_recv = _root_receiver_name(recv)
                if node.attr not in STDLIB_PUBLIC_UNDERSCORE_ATTRS and root_recv not in STDLIB_PRIVATE_RECEIVERS:
                    hits.append((node.lineno, "attr", recv, node.attr))

        for child in ast.iter_child_nodes(node):
            walk(child, enclosing_classes)

    walk(tree, frozenset())
    return hits


def _format_poke_hit(rel_path: str, hit: tuple[int, str, ast.AST | None, str]) -> str:
    lineno, kind, recv, attr = hit
    if kind == "attr" and recv is not None:
        return f"{rel_path}:{lineno} -> {ast.unparse(recv)}.{attr}"
    if recv is None:
        return f"{rel_path}:{lineno} -> {kind}({attr!r})"
    return f"{rel_path}:{lineno} -> {kind}({ast.unparse(recv)}, {attr!r})"


def _resolve_import_from_parent_module(
    module_name: str,
    is_package_init: bool,
    node: ast.ImportFrom,
) -> tuple[bool, str | None]:
    """Return ``(valid, parent_module)`` for an ``ast.ImportFrom`` statement."""
    if node.level == 0:
        return (bool(node.module), node.module or None)
    parts = [part for part in module_name.split(".") if part]
    pkg_parts = parts if is_package_init else parts[:-1]
    up = node.level - 1
    if up > len(pkg_parts):
        return (False, None)
    base = pkg_parts[: len(pkg_parts) - up]
    parent_parts = [*base, node.module] if node.module else base
    return (True, ".".join(parent_parts) or None)


def _scan_cross_module_private_imports(
    modules: tuple[ParsedModule, ...],
) -> list[tuple[str, int, str, str]]:
    known = {mod.module_name for mod in modules}
    findings: list[tuple[str, int, str, str]] = []
    for mod in modules:
        for node in ast.walk(mod.tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            valid, parent_mod = _resolve_import_from_parent_module(mod.module_name, mod.is_package_init, node)
            if not valid:
                continue
            for alias in node.names:
                if alias.name == "*" or not _is_private_identifier(alias.name):
                    continue
                sub_mod = f"{parent_mod}.{alias.name}" if parent_mod else alias.name
                target_mod: str | None = None
                if sub_mod in known and sub_mod != mod.module_name:
                    target_mod = sub_mod
                elif parent_mod is not None and parent_mod in known and parent_mod != mod.module_name:
                    target_mod = parent_mod
                if target_mod is not None:
                    findings.append((mod.rel_path, node.lineno, target_mod, alias.name))
    return findings


# --- Self-contained AST Complexity Analyzer (matches codebase_forensics.py) ---


def _count_bool_op_runs(node: ast.BoolOp) -> int:
    ops: list[type[ast.boolop]] = []

    def emit(expr: ast.expr) -> None:
        if isinstance(expr, ast.BoolOp):
            for idx, val in enumerate(expr.values):
                if idx > 0:
                    ops.append(type(expr.op))
                emit(val)

    emit(node)
    if not ops:
        return 0
    return 1 + sum(1 for i in range(1, len(ops)) if ops[i] is not ops[i - 1])


def _is_elif(if_node: ast.If, source_lines: tuple[str, ...]) -> bool:
    idx = if_node.lineno - 1
    return 0 <= idx < len(source_lines) and source_lines[idx].lstrip().startswith("elif")


def _strip_docstring_stmts(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _has_staticmethod_decorator(decorator_list: list[ast.expr]) -> bool:
    return any(
        (isinstance(dec, ast.Name) and dec.id == "staticmethod")
        or (isinstance(dec, ast.Attribute) and dec.attr == "staticmethod")
        for dec in decorator_list
    )


def _count_effective_params(args: ast.arguments, *, is_method: bool, is_static: bool) -> int:
    pos = list(args.posonlyargs) + list(args.args)
    raw = len(pos) + len(args.kwonlyargs) + (1 if args.vararg else 0) + (1 if args.kwarg else 0)
    if is_method and not is_static and pos and pos[0].arg in {"self", "cls"}:
        return max(0, raw - 1)
    return raw


def compute_function_complexity(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    source_lines: tuple[str, ...],
    *,
    is_method: bool,
) -> tuple[int, int, int, int]:
    """Return ``(mccabe_cc, sonar_cognitive, max_block_nesting, effective_params)``."""
    cc_structural = 1
    cc_bool_ops = 0
    cognitive = 0
    max_nesting = 0
    func_name = node.name

    def note_nesting(depth: int, *, in_nested_fn: bool) -> None:
        nonlocal max_nesting
        if not in_nested_fn and depth > max_nesting:
            max_nesting = depth

    def walk_expr(expr: ast.AST, cog_nest: int, *, in_nested_fn: bool) -> None:
        nonlocal cc_structural, cc_bool_ops, cognitive
        if isinstance(expr, ast.BoolOp):
            if not in_nested_fn:
                cc_bool_ops += len(expr.values) - 1
            cognitive += _count_bool_op_runs(expr)

            def visit_non_bool(sub: ast.expr) -> None:
                if isinstance(sub, ast.BoolOp):
                    for val in sub.values:
                        visit_non_bool(val)
                else:
                    walk_expr(sub, cog_nest, in_nested_fn=in_nested_fn)

            for val in expr.values:
                visit_non_bool(val)
            return

        if isinstance(expr, ast.IfExp):
            if not in_nested_fn:
                cc_structural += 1
            cognitive += 1 + cog_nest
            walk_expr(expr.test, cog_nest, in_nested_fn=in_nested_fn)
            walk_expr(expr.body, cog_nest + 1, in_nested_fn=in_nested_fn)
            walk_expr(expr.orelse, cog_nest + 1, in_nested_fn=in_nested_fn)
            return

        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            for gen in expr.generators:
                if not in_nested_fn:
                    cc_structural += 1 + len(gen.ifs)
                walk_expr(gen.iter, cog_nest, in_nested_fn=in_nested_fn)
                for cond in gen.ifs:
                    walk_expr(cond, cog_nest, in_nested_fn=in_nested_fn)
            if isinstance(expr, ast.DictComp):
                walk_expr(expr.key, cog_nest, in_nested_fn=in_nested_fn)
                walk_expr(expr.value, cog_nest, in_nested_fn=in_nested_fn)
            else:
                walk_expr(expr.elt, cog_nest, in_nested_fn=in_nested_fn)
            return

        if isinstance(expr, ast.Lambda):
            walk_expr(expr.body, cog_nest + 1, in_nested_fn=in_nested_fn)
            return

        if isinstance(expr, ast.Call):
            is_recursive = (isinstance(expr.func, ast.Name) and expr.func.id == func_name and not is_method) or (
                is_method
                and isinstance(expr.func, ast.Attribute)
                and isinstance(expr.func.value, ast.Name)
                and expr.func.value.id in {"self", "cls"}
                and expr.func.attr == func_name
            )
            if is_recursive:
                cognitive += 1
            for child in ast.iter_child_nodes(expr):
                walk_expr(child, cog_nest, in_nested_fn=in_nested_fn)
            return

        for child in ast.iter_child_nodes(expr):
            walk_expr(child, cog_nest, in_nested_fn=in_nested_fn)

    def walk_stmts(stmts: list[ast.stmt], cog_nest: int, blk_nest: int, *, in_nested_fn: bool) -> None:
        nonlocal cc_structural, cognitive
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk_stmts(_strip_docstring_stmts(stmt.body), cog_nest + 1, blk_nest + 1, in_nested_fn=True)
                continue
            if isinstance(stmt, ast.ClassDef):
                continue
            if isinstance(stmt, ast.If):
                curr: ast.If | None = stmt
                is_first = True
                note_nesting(blk_nest + 1, in_nested_fn=in_nested_fn)
                while curr is not None:
                    if not in_nested_fn:
                        cc_structural += 1
                    cognitive += (1 + cog_nest) if is_first else 1
                    walk_expr(curr.test, cog_nest, in_nested_fn=in_nested_fn)
                    walk_stmts(curr.body, cog_nest + 1, blk_nest + 1, in_nested_fn=in_nested_fn)
                    if (
                        len(curr.orelse) == 1
                        and isinstance(curr.orelse[0], ast.If)
                        and _is_elif(curr.orelse[0], source_lines)
                    ):
                        curr = curr.orelse[0]
                        is_first = False
                    else:
                        if curr.orelse:
                            cognitive += 1
                            walk_stmts(curr.orelse, cog_nest + 1, blk_nest + 1, in_nested_fn=in_nested_fn)
                        curr = None
                continue
            if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                note_nesting(blk_nest + 1, in_nested_fn=in_nested_fn)
                if not in_nested_fn:
                    cc_structural += 1
                cognitive += 1 + cog_nest
                if isinstance(stmt, (ast.For, ast.AsyncFor)):
                    walk_expr(stmt.iter, cog_nest, in_nested_fn=in_nested_fn)
                else:
                    walk_expr(stmt.test, cog_nest, in_nested_fn=in_nested_fn)
                walk_stmts(stmt.body, cog_nest + 1, blk_nest + 1, in_nested_fn=in_nested_fn)
                if stmt.orelse:
                    cognitive += 1
                    walk_stmts(stmt.orelse, cog_nest + 1, blk_nest + 1, in_nested_fn=in_nested_fn)
                continue
            if isinstance(stmt, (ast.Try, ast.TryStar)):
                note_nesting(blk_nest + 1, in_nested_fn=in_nested_fn)
                walk_stmts(stmt.body, cog_nest, blk_nest + 1, in_nested_fn=in_nested_fn)
                for handler in stmt.handlers:
                    if not in_nested_fn:
                        cc_structural += 1
                    cognitive += 1 + cog_nest
                    walk_stmts(handler.body, cog_nest + 1, blk_nest + 1, in_nested_fn=in_nested_fn)
                if stmt.orelse:
                    walk_stmts(stmt.orelse, cog_nest, blk_nest + 1, in_nested_fn=in_nested_fn)
                if stmt.finalbody:
                    walk_stmts(stmt.finalbody, cog_nest, blk_nest + 1, in_nested_fn=in_nested_fn)
                continue
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                note_nesting(blk_nest + 1, in_nested_fn=in_nested_fn)
                for item in stmt.items:
                    walk_expr(item.context_expr, cog_nest, in_nested_fn=in_nested_fn)
                walk_stmts(stmt.body, cog_nest, blk_nest + 1, in_nested_fn=in_nested_fn)
                continue
            if isinstance(stmt, ast.Match):
                note_nesting(blk_nest + 1, in_nested_fn=in_nested_fn)
                cognitive += 1 + cog_nest
                walk_expr(stmt.subject, cog_nest, in_nested_fn=in_nested_fn)
                for case in stmt.cases:
                    is_wildcard = isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None
                    if not in_nested_fn and not is_wildcard:
                        cc_structural += 1
                    if case.guard is not None:
                        if not in_nested_fn:
                            cc_structural += 1
                        walk_expr(case.guard, cog_nest + 1, in_nested_fn=in_nested_fn)
                    walk_stmts(case.body, cog_nest + 1, blk_nest + 1, in_nested_fn=in_nested_fn)
                continue
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.expr):
                    walk_expr(child, cog_nest, in_nested_fn=in_nested_fn)

    walk_stmts(_strip_docstring_stmts(node.body), 0, 0, in_nested_fn=False)
    is_static = _has_staticmethod_decorator(node.decorator_list)
    eff_params = _count_effective_params(node.args, is_method=is_method, is_static=is_static)
    return (cc_structural + cc_bool_ops, cognitive, max_nesting, eff_params)


def _check_function_complexity(
    modules: tuple[ParsedModule, ...],
    allowlist: dict[str, tuple[int, int, int, int]],
) -> list[str]:
    violations: list[str] = []
    def_cc, def_cog, def_nest, def_params = DEFAULT_COMPLEXITY_LIMITS
    for mod in modules:
        for top in mod.tree.body:
            entries: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str, bool]] = []
            if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
                entries.append((top, top.name, False))
            elif isinstance(top, ast.ClassDef):
                for item in top.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        entries.append((item, f"{top.name}.{item.name}", True))
            for fn_node, qualname, is_method in entries:
                key = f"{mod.rel_path}::{qualname}"
                cc, cog, nest, params = compute_function_complexity(fn_node, mod.lines, is_method=is_method)
                base = allowlist.get(key, DEFAULT_COMPLEXITY_LIMITS)
                max_cc = max(def_cc, base[0])
                max_cog = max(def_cog, base[1])
                max_nest = max(def_nest, base[2])
                max_params = max(def_params, base[3])
                if cc > max_cc or cog > max_cog or nest > max_nest or params > max_params:
                    violations.append(
                        f"{key} (CC={cc}/{max_cc}, Cog={cog}/{max_cog}, Nest={nest}/{max_nest}, Params={params}/{max_params})"
                    )
    return violations


# --- Architectural Fitness Tests ---


def test_package_init_files_are_strictly_empty() -> None:
    """Enforce 0 runtime statements across EVERY __init__.py under hardware/, logic/, ui/, and tools/."""
    violations = _check_empty_init_files(REPOSITORY_ROOT)
    assert not violations, "Non-empty package __init__.py violation(s):\n  - " + "\n  - ".join(violations)


def test_production_layer_boundaries_and_forbidden_patterns() -> None:
    """Enforce declarative layer dependency rules, default-pure Qt isolation, and forbidden patterns."""
    modules = _repo_production_modules()
    known = {mod.module_name for mod in modules}

    stale_backend = sorted(EXPLICIT_QT_BACKEND_MODULES - known)
    assert not stale_backend, f"Stale EXPLICIT_QT_BACKEND_MODULES entries: {stale_backend}"
    stale_root = sorted(EXPLICIT_QT_ROOT_MODULES - known)
    assert not stale_root, f"Stale EXPLICIT_QT_ROOT_MODULES entries: {stale_root}"
    assert LAYER_5_ROOT_CLI_MODULES <= known

    violations = _check_layer_boundaries_and_patterns(modules)
    assert not violations, "Layer boundary / forbidden pattern violation(s):\n  - " + "\n  - ".join(violations)


def test_production_import_graph_has_zero_runtime_cycles_and_ratcheted_type_checking_sccs() -> None:
    """Enforce 0 runtime SCCs and monotonic subset on TYPE_CHECKING SCCs via Tarjan SCC."""
    modules = _repo_production_modules()
    known, runtime_adj, full_adj = _build_internal_graphs(modules)

    runtime_sccs = _tarjan_scc(known, runtime_adj)
    assert not runtime_sccs, f"Runtime import cycle(s) detected: {runtime_sccs}"

    full_sccs = set(_tarjan_scc(known, full_adj))
    unexpected = sorted(full_sccs - LEGACY_TYPE_CHECKING_SCC_ALLOWLIST)
    assert not unexpected, f"New TYPE_CHECKING import cycle(s) detected: {unexpected}"


def test_production_cross_object_private_pokes_and_private_imports_ratchet() -> None:
    """Monotonically ratchet cross-object private pokes (<=75 across 12 files) and private imports (<=3)."""
    modules = _repo_production_modules()

    poke_violations: list[str] = []
    for mod in modules:
        hits = _scan_private_pokes(mod.tree, mod.rel_path, include_patch_calls=False)
        ceiling = LEGACY_PROD_PRIVATE_POKE_ALLOWLIST.get(mod.rel_path, 0)
        if len(hits) > ceiling:
            sample = ", ".join(_format_poke_hit(mod.rel_path, h) for h in hits[:5])
            poke_violations.append(f"{mod.rel_path}: {len(hits)} private pokes > ceiling {ceiling} ({sample})")
    assert not poke_violations, "Production private-poke ratchet exceeded:\n  - " + "\n  - ".join(poke_violations)

    private_imports = _scan_cross_module_private_imports(modules)
    import_violations = [
        f"{rel}:{line} -> {target_mod}.{symbol}"
        for rel, line, target_mod, symbol in private_imports
        if (rel, target_mod, symbol) not in LEGACY_PROD_PRIVATE_IMPORT_ALLOWLIST
    ]
    assert not import_violations, "Production cross-module private import(s):\n  - " + "\n  - ".join(import_violations)


def test_test_suite_private_pokes_ratchet_and_zero_for_new_files() -> None:
    """Monotonically ratchet test private pokes per file, enforcing strict 0 on any new test file."""
    test_dir = REPOSITORY_ROOT / "tests"
    test_files = sorted(p for p in test_dir.rglob("*.py") if "__pycache__" not in p.parts and p.is_file())
    assert test_files

    violations: list[str] = []
    counts: Counter[str] = Counter()
    for path in test_files:
        rel = path.relative_to(REPOSITORY_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=rel)
        hits = _scan_private_pokes(tree, rel, include_patch_calls=True)
        counts[rel] = len(hits)
        ceiling = LEGACY_TEST_PRIVATE_POKE_ALLOWLIST.get(rel, 0)
        if len(hits) > ceiling:
            sample = ", ".join(_format_poke_hit(rel, h) for h in hits[:5])
            violations.append(f"{rel}: {len(hits)} private pokes > ceiling {ceiling} ({sample})")

    assert counts["tests/test_architecture_boundaries.py"] == 0
    assert not violations, "Test private-poke ratchet exceeded:\n  - " + "\n  - ".join(violations)


def test_production_file_size_and_function_complexity_ratchets() -> None:
    """Monotonically ratchet production file LOC (<=600 default) and function complexity (CC<=15, Cog<=25, Nest<=4, Params<=6)."""
    modules = _repo_production_modules()

    loc_violations: list[str] = []
    for mod in modules:
        loc = len(mod.lines)
        ceiling = LEGACY_LARGE_FILE_ALLOWLIST.get(mod.rel_path, DEFAULT_MAX_PROD_FILE_LOC)
        if loc > ceiling:
            loc_violations.append(f"{mod.rel_path}: {loc} LOC > ceiling {ceiling}")
    assert not loc_violations, "Production file LOC ratchet exceeded:\n  - " + "\n  - ".join(loc_violations)

    complexity_violations = _check_function_complexity(modules, LEGACY_COMPLEX_FUNC_ALLOWLIST)
    assert not complexity_violations, "Production function complexity ratchet exceeded:\n  - " + "\n  - ".join(
        complexity_violations
    )


def test_architecture_checkers_detect_synthetic_violations(tmp_path: Path) -> None:
    """Verify synthetic violations are caught by complexity, relative-import, layer, cycle, init, and poke analyzers."""
    # 1. Relative-import resolver: submodule aliases, wildcard parent package, and over-relative wraparound guard.
    node_rel_alias = ast.parse("from .io import schemas").body[0]
    assert isinstance(node_rel_alias, ast.ImportFrom)
    assert resolve_import_from("logic.export", False, node_rel_alias) == {"logic.io", "logic.io.schemas"}

    node_rel_star = ast.parse("from . import *").body[0]
    assert isinstance(node_rel_star, ast.ImportFrom)
    assert resolve_import_from("ui.plots.canvas", False, node_rel_star) == {"ui.plots"}

    node_over_rel = ast.parse("from ..... import nope").body[0]
    assert isinstance(node_over_rel, ast.ImportFrom)
    assert resolve_import_from("ui.plots.canvas", False, node_over_rel) == set()

    # 2. Complexity analyzer catches CC > 15, Cog > 25, Nest > 4, Params > 6.
    complex_src = (
        "def too_many_params(a, b, c, d, e, f, g):\n"
        "    return a + b + c + d + e + f + g\n\n"
        "def too_nested(x):\n"
        "    if x > 0:\n"
        "        for i in range(x):\n"
        "            while i > 0:\n"
        "                with open('x') as fh:\n"
        "                    try:\n"
        "                        return fh\n"
        "                    except OSError:\n"
        "                        break\n"
        "    return None\n\n"
        "def too_branchy(a, b, c, d):\n"
        "    if a and b or c and d:\n"
        "        if a:\n"
        "            if b:\n"
        "                if c:\n"
        "                    return 1\n"
        "                elif d:\n"
        "                    return 2\n"
        "            elif c or d:\n"
        "                return 3\n"
        "        elif b and c:\n"
        "            return 4\n"
        "    for i in range(3):\n"
        "        if i == 1:\n"
        "            if a or b:\n"
        "                return 5\n"
        "        elif i == 2:\n"
        "            if c or d:\n"
        "                return 6\n"
        "        else:\n"
        "            pass\n"
        "    return 0\n"
    )
    syn_mod = ParsedModule(
        rel_path="logic/synthetic.py",
        module_name="logic.synthetic",
        is_package_init=False,
        lines=tuple(complex_src.splitlines()),
        tree=ast.parse(complex_src, filename="logic/synthetic.py"),
    )
    cx_viols = _check_function_complexity((syn_mod,), {})
    assert any("logic/synthetic.py::too_many_params" in v and "Params=7/6" in v for v in cx_viols), cx_viols
    assert any("logic/synthetic.py::too_nested" in v and "Nest=5/4" in v for v in cx_viols), cx_viols
    assert any("logic/synthetic.py::too_branchy" in v and "CC=" in v and "Cog=" in v for v in cx_viols), cx_viols

    # 3. Synthetic repo catching empty __init__, Layer 3A/4 rules, cycles, pokes, QT_OPENGL, QImage, app.setStyleSheet.
    for subdir in ("hardware", "logic", "ui/primitives", "ui/shell", "tools"):
        (tmp_path / subdir).mkdir(parents=True, exist_ok=True)
    (tmp_path / "logic" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "ui" / "primitives" / "bad_prim.py").write_text(
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from hardware import interfaces\n",
        encoding="utf-8",
    )
    (tmp_path / "ui" / "shell" / "ctrl_a.py").write_text(
        "from . import ctrl_b\nfrom .. import main_window\n",
        encoding="utf-8",
    )
    (tmp_path / "ui" / "shell" / "ctrl_b.py").write_text(
        "from . import ctrl_a\n",
        encoding="utf-8",
    )
    (tmp_path / "ui" / "main_window.py").write_text(
        "import os\n"
        "from PySide6.QtGui import QImage\n"
        "def bad(app, other):\n"
        "    os.environ['QT_OPENGL'] = 'software'\n"
        "    QImage(b'', 1, 1, 1, 0, cleanupFunction=lambda: None)\n"
        "    app.setStyleSheet('QWidget {}')\n"
        "    return other._secret\n",
        encoding="utf-8",
    )

    init_viols = _check_empty_init_files(tmp_path)
    assert any("logic/__init__.py:1" in v for v in init_viols), init_viols

    syn_modules = _discover_production_modules(tmp_path)
    layer_viols = _check_layer_boundaries_and_patterns(syn_modules)
    for expected_tag in (
        "[ui_primitives_l3a_isolation]",
        "[ui_shell_l4_no_mainwindow]",
        "[ui_shell_l4_no_sibling_controllers]",
        "[no_qt_opengl_write]",
        "[no_qimage_cleanup_function]",
        "[no_app_stylesheet]",
    ):
        assert any(expected_tag in v for v in layer_viols), (expected_tag, layer_viols)

    known, runtime_adj, _full_adj = _build_internal_graphs(syn_modules)
    assert ("ui.shell.ctrl_a", "ui.shell.ctrl_b") in _tarjan_scc(known, runtime_adj)

    mw_mod = next(m for m in syn_modules if m.rel_path == "ui/main_window.py")
    pokes = [
        _format_poke_hit(mw_mod.rel_path, h)
        for h in _scan_private_pokes(mw_mod.tree, mw_mod.rel_path, include_patch_calls=False)
    ]
    assert any("other._secret" in hit for hit in pokes), pokes

    # 4. Positive-only TYPE_CHECKING guard & accurate parent attribution for mixed private imports.
    for positive in ("TYPE_CHECKING", "typing.TYPE_CHECKING", "TYPE_CHECKING and flag"):
        assert _is_type_checking_guard(ast.parse(positive, mode="eval").body), positive
    for non_guard in ("not TYPE_CHECKING", "not typing.TYPE_CHECKING", "TYPE_CHECKING or True"):
        assert not _is_type_checking_guard(ast.parse(non_guard, mode="eval").body), non_guard

    (tmp_path / "logic" / "submod.py").write_text("PUBLIC = 1\n", encoding="utf-8")
    (tmp_path / "logic" / "_priv_mod.py").write_text("SECRET = 1\n", encoding="utf-8")
    (tmp_path / "hardware" / "mixed_importer.py").write_text(
        "from logic import submod, _priv\nfrom logic import _priv_mod\n",
        encoding="utf-8",
    )
    mixed_modules = _discover_production_modules(tmp_path)
    priv_imports = _scan_cross_module_private_imports(mixed_modules)
    assert ("hardware/mixed_importer.py", 1, "logic", "_priv") in priv_imports, priv_imports
    assert ("hardware/mixed_importer.py", 2, "logic._priv_mod", "_priv_mod") in priv_imports, priv_imports

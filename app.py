"""The main entry point for the IOPanel App.

This script is responsible for:
1.  Parsing command-line arguments to override configuration settings.
2.  Loading and validating the application configuration from `config.ini`
    using Pydantic models for type safety.
3.  Setting up a robust, rotating file logger and a console logger.
4.  Installing a global exception hook to catch and log any unhandled
    exceptions, preventing the application from crashing silently.
5.  Initializing the QApplication, setting the application theme, and
    creating and showing the MainWindow.
6.  Connecting the application's `aboutToQuit` signal to record exit timing
    and invoke a best-effort idempotent emergency hardware safe-state fallback
    if `MainWindow.closeEvent()` did not already complete.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType

import shiboken6
from pydantic import ValidationError
from PySide6.QtCore import Q_ARG, QCoreApplication, QMetaObject, QObject, QSettings, Qt, QThread, Slot
from PySide6.QtWidgets import QApplication, QMessageBox

from app_settings import AppSettings
from config_model import AppConfig, ConfigSemanticError
from ui.log_console import install_log_handler
from ui.main_window import MainWindow
from ui.typography import install_application_fonts

# Application Metadata
APP_NAME = "IOPanel"
APP_VERSION = "0.3.0"
DEFAULT_LOG_FILE = Path("lab_app.log")
DEFAULT_CONFIG_FILE = Path("config.ini")


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def application_data_dir() -> Path:
    """Return a writable per-user directory for mutable application files."""
    root = (
        Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        if sys.platform == "win32"
        else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    )
    try:
        result = root / APP_NAME
        result.mkdir(parents=True, exist_ok=True)
        return result
    except OSError:
        result = Path(tempfile.gettempdir()) / APP_NAME
        result.mkdir(parents=True, exist_ok=True)
        return result


def resolve_config_path(path: Path | None) -> Path:
    """Resolve frozen relative configs beside the executable."""
    configured = path or DEFAULT_CONFIG_FILE
    if configured.is_absolute() or not is_frozen():
        return configured
    return Path(sys.executable).resolve().parent / configured


def resolve_log_path(path: Path) -> Path:
    """Resolve frozen relative logs into the writable user data directory."""
    if path.is_absolute() or not is_frozen():
        return path
    return application_data_dir() / path


def is_simulation_smoke_config(app_config: AppConfig) -> bool:
    """Reject smoke configurations that could attempt native hardware startup or bindings."""
    instruments = app_config.instruments
    piezo_bindings = (
        instruments.piezo_dll_path,
        instruments.piezo_left_serial,
        instruments.piezo_right_serial,
        instruments.piezo_left_usb_serial,
        instruments.piezo_right_usb_serial,
    )
    return (
        instruments.ct400_backend == "simulation"
        and instruments.pm5020_backend == "simulation"
        and instruments.edfa_backend == "simulation"
        and not any(piezo_bindings)
        and all(not camera.enabled or camera.backend == "simulation" for camera in app_config.cameras.values())
    )


def run_frozen_opengl_smoke(app: QApplication, log_file: Path, logger: logging.Logger) -> int:
    """Run the opt-in packaged alignment-viewer diagnostic.

    Keep this entry-point wrapper for existing callers and the PyInstaller
    module graph; normal application startup does not import the diagnostic.
    """
    from tools.frozen_opengl_viewer import run_frozen_opengl_smoke as run_diagnostic

    return run_diagnostic(app, log_file, logger)


class ConfigLoadError(Exception):
    """Raised when the requested configuration file cannot be loaded."""


def configure_qt_application(app: QApplication, app_name: str = APP_NAME) -> None:
    """Set application metadata and use Qt's native Fusion widget style.

    Keep ``applicationName`` stable (``APP_NAME``) so ``QSettings`` storage
    keys remain invariant when ``app_name`` is edited in ``config.ini``, while
    honoring ``app_name`` via ``applicationDisplayName`` when supported.
    """
    app.setOrganizationName("IOPLab")
    app.setApplicationName(APP_NAME)
    display_name = app_name.strip() or APP_NAME
    set_display_name = getattr(app, "setApplicationDisplayName", None)
    if callable(set_display_name):
        set_display_name(display_name)
    app.setApplicationVersion(APP_VERSION)
    app.setStyle("Fusion")
    if isinstance(app, QApplication):
        install_application_fonts(app)
        if QThread.currentThread() == app.thread():
            _get_exception_dialog_dispatcher(app)


def create_application_settings(*, smoke_test: bool, log_file: Path) -> AppSettings:
    if smoke_test:
        # LOCALAPPDATA redirects smoke logs, but Windows NativeFormat settings
        # still use the operator's registry. Keep diagnostic preferences beside
        # its log instead; never restore or overwrite the operator's UI state.
        backend = QSettings(str(log_file.with_name("smoke-settings.ini")), QSettings.Format.IniFormat)
        return AppSettings(backend)
    return AppSettings()


def setup_logger(
    log_level: int,
    log_file: Path,
    max_bytes: int,
    backup_count: int,
) -> logging.Logger:
    """Sets up a dedicated, application-wide logger.

    Configures a logger named "LabApp" with both a rotating file handler and a
    console handler. This ensures that logs are saved to a file for debugging
    and that important messages are visible on the console during execution.

    Args:
        log_level: The logging level (e.g., logging.INFO, logging.DEBUG).
        log_file: The path to the log file.
        max_bytes: The maximum size of the log file in bytes before rotation.
        backup_count: The number of old log files to keep.

    Returns:
        The fully configured logging.Logger instance.
    """
    logger_instance = logging.getLogger("LabApp")
    logger_instance.setLevel(log_level)

    # Avoid adding duplicate handlers if this function is ever called more than once.
    if logger_instance.handlers:
        return logger_instance

    # Configure file handler with rotation
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(log_level)
        file_formatter = logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - [%(module)s.%(funcName)s:%(lineno)d] - %(message)s"
        )
        file_handler.setFormatter(file_formatter)
        logger_instance.addHandler(file_handler)
    except OSError as e:
        # Fallback to console if file logging fails
        print(f"Error: Could not set up file logger at '{log_file}': {e}", file=sys.stderr)

    # Configure console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(max(log_level, logging.INFO))  # Console shows INFO or higher
    console_formatter = logging.Formatter("%(levelname)s: %(message)s")
    console_handler.setFormatter(console_formatter)
    logger_instance.addHandler(console_handler)

    # Prevent messages from being passed to the root logger, avoiding duplicate output.
    logger_instance.propagate = False
    return logger_instance


_exception_hook_lock = threading.Lock()
_active_exception_hook_threads: set[int] = set()
_exception_dialog_open = False
_emergency_safe_state_hooks: list[Callable[[], object]] = []
_exception_dialog_dispatcher: _ExceptionDialogDispatcher | None = None


class _ExceptionDialogDispatcher(QObject):
    """GUI-thread receiver that displays unhandled exception dialogs safely."""

    @Slot(str)
    def show_critical(self, message: str) -> None:
        qt_app = QApplication.instance()
        if not isinstance(qt_app, QApplication) or QCoreApplication.closingDown():
            return
        if shiboken6.isValid(self) and self.parent() is None:
            self.setParent(qt_app)
        _show_exception_dialog_on_gui_thread(message)


def register_emergency_safe_state_hook(callback: Callable[[], object]) -> None:
    """Register a thread-safe, widget-free best-effort hardware safe-state hook."""
    with _exception_hook_lock:
        if callback not in _emergency_safe_state_hooks:
            _emergency_safe_state_hooks.append(callback)


def unregister_emergency_safe_state_hook(callback: Callable[[], object] | None = None) -> None:
    """Unregister a previously registered emergency hardware safe-state hook."""
    with _exception_hook_lock:
        if callback is None:
            _emergency_safe_state_hooks.clear()
            return
        while callback in _emergency_safe_state_hooks:
            _emergency_safe_state_hooks.remove(callback)


def _safe_log(action: Callable[[], None]) -> None:
    """Run a logging call without letting a failing handler abort crash handling."""
    try:
        action()
    except Exception as log_exc:  # noqa: BLE001  # Logging itself failed; fall back to stderr.
        with contextlib.suppress(OSError):
            print(f"CRITICAL: Logging handler failed during exception handling: {log_exc}", file=sys.stderr)


def _invoke_emergency_safe_state_hooks() -> None:
    with _exception_hook_lock:
        hooks = tuple(_emergency_safe_state_hooks)
    for hook in hooks:
        try:
            hook()
        except Exception:  # noqa: BLE001  # Emergency safe-state hooks are strictly best-effort.
            _safe_log(lambda: logging.getLogger("LabApp").exception("Emergency hardware safe-state hook failed."))


def _get_exception_dialog_dispatcher(qt_app: QApplication) -> _ExceptionDialogDispatcher:
    global _exception_dialog_dispatcher
    with _exception_hook_lock:
        dispatcher = _exception_dialog_dispatcher
        if dispatcher is not None and shiboken6.isValid(dispatcher) and dispatcher.thread() == qt_app.thread():
            return dispatcher
        dispatcher = _ExceptionDialogDispatcher()
        if QThread.currentThread() == qt_app.thread():
            dispatcher.setParent(qt_app)
        else:
            dispatcher.moveToThread(qt_app.thread())
        _exception_dialog_dispatcher = dispatcher
        return dispatcher


def _format_unhandled_exception_message(
    value: BaseException | None,
    *,
    thread_name: str | None = None,
) -> str:
    context = f" in background thread '{thread_name}'" if thread_name else ""
    return (
        f"An unexpected error occurred{context}. Best-effort hardware safe-state actions "
        "were attempted, and the application has not been force-closed.\n\n"
        f"Error: {value}\n\n"
        "Verify instrument state, save any pending work if possible, close and restart the "
        "application, and check the log file for detailed diagnostics."
    )


def _show_exception_dialog_on_gui_thread(message: str) -> None:
    global _exception_dialog_open
    qt_app = QApplication.instance()
    if not isinstance(qt_app, QApplication) or QCoreApplication.closingDown():
        return
    if QThread.currentThread() != qt_app.thread():
        return
    with _exception_hook_lock:
        if _exception_dialog_open:
            return
        _exception_dialog_open = True
    try:
        display_name = qt_app.applicationDisplayName() or APP_NAME
        QMessageBox.critical(
            None,
            f"{display_name} - Unexpected Error",
            message,
        )
    finally:
        with _exception_hook_lock:
            _exception_dialog_open = False


def _schedule_exception_dialog(qt_app: QApplication, message: str) -> None:
    if QCoreApplication.closingDown():
        return
    if QThread.currentThread() == qt_app.thread():
        _show_exception_dialog_on_gui_thread(message)
        return
    dispatcher = _get_exception_dialog_dispatcher(qt_app)
    invoked = QMetaObject.invokeMethod(
        dispatcher,
        "show_critical",
        Qt.ConnectionType.QueuedConnection,
        Q_ARG(str, message),
    )
    if not invoked:
        _safe_log(
            lambda: logging.getLogger("LabApp").error(
                "Failed to marshal unexpected error dialog onto the Qt GUI thread."
            )
        )


def _invoke_window_safe_state(window: object) -> None:
    if isinstance(window, QObject) and not shiboken6.isValid(window):
        return
    emergency_fn = getattr(window, "emergency_hardware_safe_state", None)
    if callable(emergency_fn):
        try:
            emergency_fn()
        except Exception:  # aboutToQuit safe-state fallback is best-effort.
            logging.getLogger("LabApp").exception("aboutToQuit emergency hardware safe-state fallback failed.")


def global_exception_hook(
    exctype: type[BaseException] | None,
    value: BaseException | None,
    tb: TracebackType | None,
) -> None:
    """Thread-safe global exception hook for ``sys.excepthook``.

    Logs the full traceback unconditionally, runs registered best-effort
    emergency hardware safe-state hooks, and surfaces an operator alert on the
    Qt GUI thread (marshaled via ``QMetaObject.invokeMethod(..., QueuedConnection)``
    when called from a background ``QThread`` or ``QRunnable``).
    """
    if exctype is not None and issubclass(exctype, (KeyboardInterrupt, SystemExit)):
        if value is not None:
            sys.__excepthook__(exctype, value, tb)
        return

    tid = threading.get_ident()
    with _exception_hook_lock:
        if tid in _active_exception_hook_threads:
            reentered = True
        else:
            _active_exception_hook_threads.add(tid)
            reentered = False

    if reentered:
        if exctype is not None and value is not None:
            sys.__excepthook__(exctype, value, tb)
        return

    try:
        if exctype is not None:
            exc_value = value if value is not None else exctype()
            _safe_log(
                lambda: logging.getLogger("LabApp").critical(
                    "Unhandled exception occurred:", exc_info=(exctype, exc_value, tb)
                )
            )
        else:
            _safe_log(lambda: logging.getLogger("LabApp").critical("Unhandled exception occurred: %s", value))

        _invoke_emergency_safe_state_hooks()

        qt_app = QApplication.instance()
        if isinstance(qt_app, QApplication) and not QCoreApplication.closingDown():
            error_message = _format_unhandled_exception_message(value)
            try:
                _schedule_exception_dialog(qt_app, error_message)
            except Exception:  # noqa: BLE001  # Never let dialog marshaling mask the original traceback.
                _safe_log(lambda: logging.getLogger("LabApp").exception("Failed to display unexpected error dialog."))

        if exctype is not None and value is not None:
            sys.__excepthook__(exctype, value, tb)
    finally:
        with _exception_hook_lock:
            _active_exception_hook_threads.discard(tid)


def threading_exception_hook(args: threading.ExceptHookArgs) -> None:
    """Uniform exception hook for unhandled Python ``threading.Thread`` errors."""
    exc_type = args.exc_type
    if exc_type is None or issubclass(exc_type, SystemExit):
        return
    if issubclass(exc_type, KeyboardInterrupt):
        threading.__excepthook__(args)
        return

    tid = threading.get_ident()
    with _exception_hook_lock:
        if tid in _active_exception_hook_threads:
            reentered = True
        else:
            _active_exception_hook_threads.add(tid)
            reentered = False

    if reentered:
        threading.__excepthook__(args)
        return

    try:
        thread_name = args.thread.name if args.thread is not None else "<unknown>"
        exc_value = args.exc_value if args.exc_value is not None else exc_type()
        _safe_log(
            lambda: logging.getLogger("LabApp").critical(
                "Unhandled exception in thread '%s':",
                thread_name,
                exc_info=(exc_type, exc_value, args.exc_traceback),
            )
        )

        _invoke_emergency_safe_state_hooks()

        qt_app = QApplication.instance()
        if isinstance(qt_app, QApplication) and not QCoreApplication.closingDown():
            error_message = _format_unhandled_exception_message(args.exc_value, thread_name=thread_name)
            try:
                _schedule_exception_dialog(qt_app, error_message)
            except Exception:  # noqa: BLE001  # Never let dialog marshaling mask the original thread traceback.
                _safe_log(lambda: logging.getLogger("LabApp").exception("Failed to display thread error dialog."))

        threading.__excepthook__(args)
    finally:
        with _exception_hook_lock:
            _active_exception_hook_threads.discard(tid)


def load_raw_config_from_ini(config_file: Path) -> dict:
    """Loads an INI file into a raw dictionary without validation.

    This function uses Python's standard `configparser` to read an INI file
    and convert it into a dictionary of dictionaries, suitable for processing
    by the Pydantic model adapter.

    Args:
        config_file: The path to the .ini configuration file.

    Returns:
        A dictionary representing the INI file's contents.

    Raises:
        ConfigLoadError: If the file is missing, unreadable, or invalid INI.
    """
    import configparser

    config = configparser.ConfigParser()
    try:
        contents = config_file.read_text(encoding="utf-8")
    except FileNotFoundError as e:
        raise ConfigLoadError(f"File does not exist: {config_file}") from e
    except (OSError, UnicodeError) as e:
        raise ConfigLoadError(f"Could not read file: {e}") from e

    try:
        config.read_string(contents)
        return {s: dict(config.items(s)) for s in config.sections()}
    except configparser.Error as e:
        raise ConfigLoadError(f"INI parsing failed: {e}") from e


def parse_args() -> argparse.Namespace:
    """Parses command-line arguments for the application.

    Defines arguments for specifying a custom config file, log level, and log
    file path, which can override the settings in the INI file.

    Returns:
        An `argparse.Namespace` object containing the parsed arguments.
    """
    parser = argparse.ArgumentParser(description=f"{APP_NAME} GUI Application")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"Path to the configuration file (default: {DEFAULT_CONFIG_FILE})",
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level (overrides config file setting)",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        help="Path to the log file (overrides config file setting)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--smoke-opengl-test", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def main() -> int:
    """The main application entry point.

    Orchestrates the application startup sequence:
    1. Parses arguments.
    2. Loads and validates configuration.
    3. Sets up logging.
    4. Initializes and runs the Qt application.

    Returns:
        The exit code of the application. 0 for success, 1 for failure.
    """
    args = parse_args()
    config_path = resolve_config_path(args.config)

    # Temporarily configure basic logging to catch errors during config loading.
    # This will be replaced by the full-featured logger shortly.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    # Load the raw dictionary from the .ini file before schema validation.
    try:
        raw_config_dict = load_raw_config_from_ini(config_path)
    except ConfigLoadError as e:
        error_msg = f"Configuration file '{config_path}' could not be loaded.\n\n{e}"
        logging.critical(error_msg)  # noqa: LOG015 — bootstrap logging runs before the app logger is configured.
        _ = QApplication.instance() or QApplication(sys.argv)
        QMessageBox.critical(None, "Configuration Load Error", error_msg)
        return 1

    # Validate and parse the raw dictionary using the Pydantic model
    try:
        app_config = AppConfig.from_ini_dict(raw_config_dict)
    except ConfigSemanticError as e:
        error_msg = f"Configuration file '{config_path}' has an invalid structure.\n\n{e}"
        logging.critical(error_msg)  # noqa: LOG015 — bootstrap logging runs before the app logger is configured.
        _ = QApplication.instance() or QApplication(sys.argv)
        QMessageBox.critical(None, "Configuration Error", error_msg)
        return 1
    except ValidationError as e:
        # Pydantic gives beautiful, human-readable errors.
        error_msg = f"Configuration file '{config_path}' is invalid.\n\nErrors:\n{e}"
        logging.critical(error_msg)  # noqa: LOG015 — bootstrap logging runs before the app logger is configured.
        # Show a message box, creating a temporary QApplication if needed.
        _ = QApplication.instance() or QApplication(sys.argv)
        QMessageBox.critical(None, "Configuration Error", error_msg)
        return 1

    if (args.smoke_test or args.smoke_opengl_test) and not is_simulation_smoke_config(app_config):
        logging.getLogger("LabApp").critical(
            "Smoke mode requires simulated CT400, PM5020, EDFA, enabled cameras, and no piezo bindings; "
            "refusing hardware startup."
        )
        return 2

    # Determine final logging settings (CLI args > config file > model defaults)
    log_level_str = args.log_level or app_config.logging.level
    log_file_path = resolve_log_path(args.log_file or Path(app_config.logging.file))
    log_level_int = getattr(logging, log_level_str, logging.INFO)

    # Set up the main application logger with the final settings
    logger = setup_logger(
        log_level=log_level_int,
        log_file=log_file_path,
        max_bytes=app_config.logging.max_bytes,
        backup_count=app_config.logging.backup_count,
    )
    # Install before startup messages so the in-app console can replay them.
    install_log_handler(logger)

    # Set the global exception hooks AFTER the logger is fully configured
    sys.excepthook = global_exception_hook
    threading.excepthook = threading_exception_hook

    logger.info(f"--- Starting {app_config.app_name} v{APP_VERSION} ---")
    logger.info(f"Using configuration from: {config_path.resolve()}")
    logger.info(f"Log level set to: {log_level_str}")
    logger.info(f"Logging to file: {log_file_path.resolve()}")

    app: QApplication | None = None
    emergency_hook: Callable[[], object] | None = None
    on_shutdown: Callable[[], None] | None = None
    on_shutdown_connected = False

    try:
        app = QApplication(sys.argv)
        configure_qt_application(app, app_config.app_name)

        if args.smoke_test:
            import importlib

            from PySide6.QtCore import QTimer

            from tools.check_environment import Status, collect_diagnostics
            from ui.application_icons import application_icon
            from ui.typography import _FONT_FAMILIES

            icon = application_icon("optical_burst")
            if icon.isNull() or not _FONT_FAMILIES["sans"] or not _FONT_FAMILIES["mono"]:
                logger.error("Smoke resource verification failed: bundled icon or fonts unavailable.")
                return 3
            logger.info("SMOKE_RESOURCES_OK icon=optical_burst fonts=%s,%s", *_FONT_FAMILIES.values())

            try:
                importlib.import_module("pyvisa.ctwrapper")
                importlib.import_module("pyvisa.resources.gpib")
            except Exception:
                logger.exception("Smoke PyVISA import verification failed.")
                return 6
            logger.info("SMOKE_PYVISA_OK modules=pyvisa.ctwrapper,pyvisa.resources.gpib")

            diagnostics_report = collect_diagnostics(config_path)
            misconfigured = [
                check["id"]
                for check in diagnostics_report.get("checks", [])
                if check.get("status") == Status.MISCONFIGURED
            ]
            if misconfigured:
                logger.error("Smoke diagnostics reported MISCONFIGURED checks: %s", ", ".join(misconfigured))
                return 7
            logger.info(
                "SMOKE_DIAGNOSTICS_OK checks=%d misconfigured=0",
                len(diagnostics_report.get("checks", [])),
            )

        if args.smoke_opengl_test:
            return run_frozen_opengl_smoke(app, log_file_path, logger)

        window = MainWindow(
            config=app_config,
            settings=create_application_settings(smoke_test=args.smoke_test, log_file=log_file_path),
            suppress_unsaved_prompts=args.smoke_test,
        )
        candidate_emergency_hook = getattr(window, "emergency_hardware_safe_state", None)
        if callable(candidate_emergency_hook):
            emergency_hook = candidate_emergency_hook
            register_emergency_safe_state_hook(emergency_hook)
        window.log_console.log_file = log_file_path
        window.log_console.config_path = config_path
        window.show()
        if args.smoke_test:

            def close_smoke_with_code(code: int) -> None:
                # app.exit() must follow accepted asynchronous window close;
                # otherwise its event loop abandons worker retirement callbacks.
                app.setQuitOnLastWindowClosed(False)
                window.shutdown_complete.connect(lambda: QTimer.singleShot(0, lambda: app.exit(code)))
                window.close()

            def close_when_initialized():
                if not window._lazy_init_started or window._init_tasks:
                    QTimer.singleShot(100, close_when_initialized)
                    return
                else:
                    expected_cameras = sum(cam.enabled for cam in app_config.cameras.values())
                    actual_cameras = len(window.cameras)
                    logger.info("SMOKE_SIMULATION_READY cameras=%d/%d", actual_cameras, expected_cameras)
                    if actual_cameras != expected_cameras:
                        logger.error("Smoke camera initialization incomplete.")
                        close_smoke_with_code(4)
                        return
                    panels = list(window.camera_panels.values())
                    if expected_cameras:
                        displayed_pixmaps = [getattr(panel, "_latest_pixmap", None) for panel in panels]
                        if not panels or any(pixmap is None or pixmap.isNull() for pixmap in displayed_pixmaps):
                            QTimer.singleShot(100, close_when_initialized)
                            return
                        image_path = Path(log_file_path).parent / "smoke-camera.png"
                        first_pixmap = displayed_pixmaps[0]
                        if first_pixmap is not None and first_pixmap.save(str(image_path)):
                            logger.info("SMOKE_CAMERA_FRAME_OK screenshot=%s", image_path)
                        else:
                            logger.error("Smoke camera frame could not be saved.")
                            close_smoke_with_code(5)
                            return
                    window.close()

            QTimer.singleShot(100, close_when_initialized)
        else:
            window.matlab_engine_manager.schedule_prewarm()

        about_to_quit_at: float | None = None

        def _on_shutdown() -> None:
            """Record exit timing and run best-effort safe-state cleanup if closeEvent did not finish."""
            nonlocal about_to_quit_at
            about_to_quit_at = time.perf_counter()
            if not getattr(window, "_shutdown_complete", False):
                logger.warning(
                    "Qt aboutToQuit received before MainWindow shutdown completed; "
                    "running best-effort emergency hardware safe-state fallback."
                )
                _invoke_window_safe_state(window)
            else:
                logger.info("Qt aboutToQuit received; interpreter cleanup follows.")

        on_shutdown = _on_shutdown
        # Connect the exit fallback to the application's quit signal
        app.aboutToQuit.connect(on_shutdown)
        on_shutdown_connected = True

        logger.info("Application started successfully. Entering event loop.")

        exit_code = app.exec()
        if about_to_quit_at is not None:
            logger.info("Qt event loop returned %.2f s after aboutToQuit.", time.perf_counter() - about_to_quit_at)
        return exit_code
    except Exception:  # Log and surface unhandled startup/runtime errors before exiting 1.
        logger.exception("Unhandled exception during application startup or execution:")
        exc_type, exc_value, exc_tb = sys.exc_info()
        if exc_type is not None:
            try:
                global_exception_hook(exc_type, exc_value, exc_tb)
            except Exception:  # Never let a failing hook mask exit code 1.
                logger.critical("Global exception hook failed during startup/runtime error handling.", exc_info=True)
        return 1
    finally:
        if on_shutdown_connected and app is not None and on_shutdown is not None:
            try:
                app.aboutToQuit.disconnect(on_shutdown)
            except (RuntimeError, TypeError):
                pass
        if emergency_hook is not None:
            unregister_emergency_safe_state_hook(emergency_hook)


if __name__ == "__main__":
    sys.exit(main())

"""Main entry point for the IOPanel GUI application."""

from __future__ import annotations

import argparse
import contextlib
import logging
import sys
import threading
import time
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType

import shiboken6
from pydantic import ValidationError
from PySide6.QtCore import Q_ARG, QCoreApplication, QMetaObject, QObject, Qt, QThread, Slot
from PySide6.QtWidgets import QApplication, QMessageBox

from logic import app_paths
from logic.config_model import AppConfig, ConfigLoadError, ConfigSemanticError, load_raw_config_from_ini
from logic.log_buffer import install_log_handler
from ui.app_settings import AppSettings
from ui.assets import register_asset_search_paths
from ui.main_window import MainWindow
from ui.typography import install_application_fonts

APP_NAME = app_paths.APP_NAME
APP_VERSION = "1.0.0"
DEFAULT_CONFIG_FILE = app_paths.DEFAULT_CONFIG_FILE


is_frozen = app_paths.is_frozen_app
application_data_dir = app_paths.application_data_dir
resolve_config_path = app_paths.resolve_config_path
resolve_log_path = app_paths.resolve_log_path


def is_simulation_smoke_config(app_config: AppConfig) -> bool:
    """Reject smoke configurations that could attempt native hardware startup or bindings."""
    return app_config.is_simulation_only_profile()


def run_frozen_opengl_smoke(app: QApplication, log_file: Path, logger: logging.Logger) -> int:
    """Run the opt-in packaged alignment-viewer diagnostic without eager OpenGL import."""
    from ui.smoke.opengl_smoke import run_frozen_opengl_smoke as run_diagnostic

    return run_diagnostic(app, log_file, logger)


def configure_qt_application(app: QApplication, app_name: str = APP_NAME) -> None:
    """Configure Qt metadata, Fusion style, asset search paths, and fonts.

    Keep ``applicationName`` fixed to ``APP_NAME`` for stable ``QSettings`` keys.
    """
    app.setOrganizationName("IOPLab")
    app.setApplicationName(APP_NAME)
    display_name = app_name.strip() or APP_NAME
    set_display_name = getattr(app, "setApplicationDisplayName", None)
    if callable(set_display_name):
        set_display_name(display_name)
    app.setApplicationVersion(APP_VERSION)
    app.setStyle("Fusion")
    register_asset_search_paths()
    if isinstance(app, QApplication):
        install_application_fonts(app)
        if QThread.currentThread() == app.thread():
            _get_exception_dialog_dispatcher(app)


def create_application_settings(*, smoke_test: bool, log_file: Path) -> AppSettings:
    if smoke_test:
        from ui.smoke.app_smoke import create_smoke_settings

        return create_smoke_settings(log_file)
    return AppSettings()


def setup_logger(log_level: int, log_file: Path, max_bytes: int, backup_count: int) -> logging.Logger:
    """Configure the dedicated ``LabApp`` rotating file and console logger."""
    logger_instance = logging.getLogger("LabApp")
    logger_instance.setLevel(log_level)
    if logger_instance.handlers:
        return logger_instance

    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(log_file, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        file_handler.setLevel(log_level)
        file_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s - %(name)s - %(levelname)s - [%(module)s.%(funcName)s:%(lineno)d] - %(message)s"
            )
        )
        logger_instance.addHandler(file_handler)
    except OSError as exc:
        print(f"Error: Could not set up file logger at '{log_file}': {exc}", file=sys.stderr)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(max(log_level, logging.INFO))
    console_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger_instance.addHandler(console_handler)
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


def _format_unhandled_exception_message(value: BaseException | None, *, thread_name: str | None = None) -> str:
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
        QMessageBox.critical(None, f"{display_name} - Unexpected Error", message)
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
        dispatcher, "show_critical", Qt.ConnectionType.QueuedConnection, Q_ARG(str, message)
    )
    if not invoked:
        _safe_log(
            lambda: logging.getLogger("LabApp").error(
                "Failed to marshal unexpected error dialog onto the Qt GUI thread."
            )
        )


def _log_unhandled_exception(
    exctype: type[BaseException] | None,
    value: BaseException | None,
    tb: TracebackType | None,
    *,
    thread_name: str | None,
) -> None:
    lab_log = logging.getLogger("LabApp")
    if exctype is None:
        _safe_log(lambda: lab_log.critical("Unhandled exception occurred: %s", value))
        return
    exc_info = (exctype, value if value is not None else exctype(), tb)
    if thread_name is not None:
        _safe_log(lambda: lab_log.critical("Unhandled exception in thread '%s':", thread_name, exc_info=exc_info))
        return
    _safe_log(lambda: lab_log.critical("Unhandled exception occurred:", exc_info=exc_info))


def _dispatch_unhandled_exception(
    exctype: type[BaseException] | None,
    value: BaseException | None,
    tb: TracebackType | None,
    *,
    thread_name: str | None,
    forward_default: Callable[[], object],
) -> None:
    """Unified thread-safe crash pipeline for ``sys.excepthook`` and ``threading.excepthook``."""
    tid = threading.get_ident()
    with _exception_hook_lock:
        reentered = tid in _active_exception_hook_threads
        if not reentered:
            _active_exception_hook_threads.add(tid)
    if reentered:
        forward_default()
        return

    try:
        _log_unhandled_exception(exctype, value, tb, thread_name=thread_name)
        _invoke_emergency_safe_state_hooks()
        qt_app = QApplication.instance()
        if isinstance(qt_app, QApplication) and not QCoreApplication.closingDown():
            error_message = _format_unhandled_exception_message(value, thread_name=thread_name)
            try:
                _schedule_exception_dialog(qt_app, error_message)
            except Exception:  # noqa: BLE001  # Never let dialog marshaling mask the original traceback.
                label = "thread error dialog" if thread_name is not None else "unexpected error dialog"
                _safe_log(lambda: logging.getLogger("LabApp").exception("Failed to display %s.", label))
        forward_default()
    finally:
        with _exception_hook_lock:
            _active_exception_hook_threads.discard(tid)


def global_exception_hook(
    exctype: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None
) -> None:
    """Thread-safe global exception hook for ``sys.excepthook``."""
    if exctype is not None and issubclass(exctype, (KeyboardInterrupt, SystemExit)):
        if value is not None:
            sys.__excepthook__(exctype, value, tb)
        return

    def _forward_sys_default() -> None:
        if exctype is not None and value is not None:
            sys.__excepthook__(exctype, value, tb)

    _dispatch_unhandled_exception(exctype, value, tb, thread_name=None, forward_default=_forward_sys_default)


def threading_exception_hook(args: threading.ExceptHookArgs) -> None:
    """Uniform exception hook for unhandled Python ``threading.Thread`` errors."""
    exc_type = args.exc_type
    if exc_type is None or issubclass(exc_type, SystemExit):
        return
    if issubclass(exc_type, KeyboardInterrupt):
        threading.__excepthook__(args)
        return
    thread_name = args.thread.name if args.thread is not None else "<unknown>"
    _dispatch_unhandled_exception(
        exc_type,
        args.exc_value,
        args.exc_traceback,
        thread_name=thread_name,
        forward_default=lambda: threading.__excepthook__(args),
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


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments for the application."""
    parser = argparse.ArgumentParser(description=f"{APP_NAME} GUI Application")
    parser.add_argument(
        "--config", type=Path, default=None, help=f"Path to the configuration file (default: {DEFAULT_CONFIG_FILE})"
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level (overrides config file setting)",
    )
    parser.add_argument("--log-file", type=Path, help="Path to the log file (overrides config file setting)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--smoke-opengl-test", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def _show_startup_config_error(title: str, error_msg: str) -> None:
    logging.critical(error_msg)  # noqa: LOG015  # Bootstrap logging runs before the app logger is configured.
    _ = QApplication.instance() or QApplication(sys.argv)
    QMessageBox.critical(None, title, error_msg)


def _load_validated_config(config_path: Path) -> AppConfig | None:
    try:
        raw_config_dict = load_raw_config_from_ini(config_path)
    except ConfigLoadError as exc:
        msg = f"Configuration file '{config_path}' could not be loaded.\n\n{exc}"
        _show_startup_config_error("Configuration Load Error", msg)
        return None
    try:
        return AppConfig.from_ini_dict(raw_config_dict)
    except ConfigSemanticError as exc:
        msg = f"Configuration file '{config_path}' has an invalid structure.\n\n{exc}"
        _show_startup_config_error("Configuration Error", msg)
        return None
    except ValidationError as exc:
        msg = f"Configuration file '{config_path}' is invalid.\n\nErrors:\n{exc}"
        _show_startup_config_error("Configuration Error", msg)
        return None


def _configure_runtime_logging(
    args: argparse.Namespace, app_config: AppConfig, config_path: Path
) -> tuple[logging.Logger, Path]:
    log_level_str = args.log_level or app_config.logging.level
    log_file_path = resolve_log_path(args.log_file or Path(app_config.logging.file))
    cfg = app_config.logging
    logger = setup_logger(getattr(logging, log_level_str, logging.INFO), log_file_path, cfg.max_bytes, cfg.backup_count)
    install_log_handler(logger)
    sys.excepthook = global_exception_hook
    threading.excepthook = threading_exception_hook
    logger.info("--- Starting %s v%s ---", app_config.app_name, APP_VERSION)
    logger.info("Using configuration from: %s", config_path.resolve())
    logger.info("Log level set to: %s", log_level_str)
    logger.info("Logging to file: %s", log_file_path.resolve())
    return logger, log_file_path


def _make_about_to_quit_handler(window: object, logger: logging.Logger, quit_timing: list[float]) -> Callable[[], None]:
    def _on_shutdown() -> None:
        quit_timing.append(time.perf_counter())
        checker = getattr(window, "is_shutdown_complete", None)
        if not (callable(checker) and checker()):
            logger.warning(
                "Qt aboutToQuit received before MainWindow shutdown completed; "
                "running best-effort emergency hardware safe-state fallback."
            )
            _invoke_window_safe_state(window)
        else:
            logger.info("Qt aboutToQuit received; interpreter cleanup follows.")

    return _on_shutdown


def _run_qt_session(
    args: argparse.Namespace, app_config: AppConfig, config_path: Path, log_file_path: Path, logger: logging.Logger
) -> int:
    app: QApplication | None = None
    emergency_hook: Callable[[], object] | None = None
    on_shutdown: Callable[[], None] | None = None
    try:
        app = QApplication(sys.argv)
        configure_qt_application(app, app_config.app_name)
        if args.smoke_test:
            from ui.smoke.app_smoke import schedule_smoke_shutdown, verify_smoke_environment

            smoke_rc = verify_smoke_environment(config_path, logger)
            if smoke_rc is not None:
                return smoke_rc
        if args.smoke_opengl_test:
            return run_frozen_opengl_smoke(app, log_file_path, logger)

        window = MainWindow(
            config=app_config,
            settings=create_application_settings(smoke_test=args.smoke_test, log_file=log_file_path),
            suppress_unsaved_prompts=args.smoke_test,
        )
        candidate_hook = getattr(window, "emergency_hardware_safe_state", None)
        if callable(candidate_hook):
            emergency_hook = candidate_hook
            register_emergency_safe_state_hook(emergency_hook)
        window.configure_log_paths(log_file=log_file_path, config_path=config_path)
        window.show()
        if args.smoke_test:
            schedule_smoke_shutdown(app, window, app_config, log_file_path, logger)
        else:
            window.matlab_engine_manager.schedule_prewarm()

        quit_timing: list[float] = []
        handler = _make_about_to_quit_handler(window, logger, quit_timing)
        app.aboutToQuit.connect(handler)
        on_shutdown = handler
        logger.info("Application started successfully. Entering event loop.")
        exit_code = app.exec()
        if quit_timing:
            logger.info("Qt event loop returned %.2f s after aboutToQuit.", time.perf_counter() - quit_timing[-1])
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
        if app is not None and on_shutdown is not None:
            with contextlib.suppress(RuntimeError, TypeError):
                app.aboutToQuit.disconnect(on_shutdown)
        if emergency_hook is not None:
            unregister_emergency_safe_state_hook(emergency_hook)


def main() -> int:
    """Parse CLI arguments, validate configuration, initialize logging, and run Qt."""
    args = parse_args()
    config_path = resolve_config_path(args.config)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    app_config = _load_validated_config(config_path)
    if app_config is None:
        return 1

    if (args.smoke_test or args.smoke_opengl_test) and not is_simulation_smoke_config(app_config):
        logging.getLogger("LabApp").critical(
            "Smoke mode requires simulated CT400, PM5020, EDFA, enabled cameras, and no piezo bindings; "
            "refusing hardware startup."
        )
        return 2

    logger, log_file_path = _configure_runtime_logging(args, app_config, config_path)
    return _run_qt_session(args, app_config, config_path, log_file_path, logger)


if __name__ == "__main__":
    sys.exit(main())

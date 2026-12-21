"""Lazy single-QApplication test harness with HKCU-safe session QSettings and native lifecycle guards."""

from __future__ import annotations

import ast
import gc
import random
import sys
import threading
from pathlib import Path
from typing import Any, override

import pytest

_FATAL_QT_STDERR_TOKENS = (
    "QThread: Destroyed",
    "QMutex: destroying locked mutex",
)
_QT_FIXTURE_NAMES = frozenset(
    {
        "qapp",
        "qtbot",
        "qtlog",
        "qtmodeltester",
        "qapp_args",
        "qapp_cls",
        "preserved_application_font",
    }
)

_QT_MESSAGE_LOCK = threading.Lock()
_QT_LIFECYCLE_ERRORS: list[str] = []
_SESSION_QAPP: Any = None
_PREVIOUS_QT_MESSAGE_HANDLER: Any = None
_PREVIOUS_UNSAVED_PROMPTS_SUPPRESSED: bool | None = None
_ORIGINAL_APP_NEW: dict[type[Any], Any] = {}
_MODULE_TIER_CACHE: dict[Path, int] = {}


def _classify_module_tier(path: Path) -> int:
    """Order pure zero-Qt modules first, then Qt modules from lightest to heaviest import graph."""
    cached = _MODULE_TIER_CACHE.get(path)
    if cached is not None:
        return cached
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        _MODULE_TIER_CACHE[path] = 5
        return 5

    imported: set[str] = set()
    constructs_mainwindow = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            for alias in node.names:
                if alias.name != "*":
                    imported.add(f"{node.module}.{alias.name}")
                if alias.name == "MainWindow":
                    constructs_mainwindow = True
        elif isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Name) and node.func.id == "MainWindow")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "MainWindow")
        ):
            constructs_mainwindow = True

    roots = {name.split(".")[0] for name in imported}
    if not (roots & {"PySide6", "pyqtgraph", "shiboken6", "pytestqt", "OpenGL", "ui", "app", "app_settings"}):
        tier = 0
    elif (
        constructs_mainwindow
        or "ui.main_window" in imported
        or "ui.shell" in imported
        or any(name.startswith("ui.shell.") for name in imported)
    ):
        tier = 5
    elif any(name == "ui.camera_widgets" or name.startswith("ui.camera_") for name in imported):
        tier = 4
    elif (
        "pyqtgraph" in roots
        or "ui.plot_widgets" in imported
        or "ui.plot_3d_widget" in imported
        or "ui.alignment_3d_host" in imported
        or "ui.plots" in imported
        or any(name.startswith("ui.plots.") for name in imported)
    ):
        tier = 3
    elif "PySide6.QtWidgets" in imported or "ui" in roots:
        tier = 2
    else:
        tier = 1

    _MODULE_TIER_CACHE[path] = tier
    return tier


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("iopanel")
    group.addoption(
        "--reverse-order",
        action="store_true",
        default=False,
        help="Reverse test execution order within each tier to catch shared-fixture state leaks.",
    )
    group.addoption(
        "--shuffle-seed",
        action="store",
        type=int,
        default=None,
        help="Deterministically shuffle test execution order within each tier using the given integer seed.",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Run all zero-Qt pure-Python tests before initializing QApplication, preserving intra-file order."""
    if config.option.collectonly:
        return

    reverse_order = bool(config.getoption("--reverse-order", default=False))
    shuffle_seed = config.getoption("--shuffle-seed", default=None)
    if reverse_order and shuffle_seed is not None:
        raise pytest.UsageError("Specify at most one of --reverse-order or --shuffle-seed.")

    def sort_key(item: pytest.Item) -> int:
        path = Path(str(item.path))
        tier = _classify_module_tier(path)
        if tier == 0 and _QT_FIXTURE_NAMES.intersection(getattr(item, "fixturenames", ())):
            return 2
        return tier

    if not reverse_order and shuffle_seed is None:
        items.sort(key=sort_key)
        return

    buckets: dict[int, list[pytest.Item]] = {}
    for item in items:
        buckets.setdefault(sort_key(item), []).append(item)

    rng = random.Random(shuffle_seed) if shuffle_seed is not None else None
    reordered: list[pytest.Item] = []
    for tier in sorted(buckets):
        bucket = buckets[tier]
        if reverse_order:
            bucket.reverse()
        elif rng is not None:
            rng.shuffle(bucket)
        reordered.extend(bucket)
    items[:] = reordered


def _drain_qt(app: Any) -> None:
    from PySide6.QtCore import QCoreApplication, QEvent

    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _qt_message_handler(mode: Any, context: Any, message: str) -> None:
    # Never raise inside a C++ Qt message callback; record under lock and fail in Python teardown.
    if any(token in message for token in _FATAL_QT_STDERR_TOKENS):
        with _QT_MESSAGE_LOCK:
            _QT_LIFECYCLE_ERRORS.append(message)
    previous = _PREVIOUS_QT_MESSAGE_HANDLER
    if previous is not None:
        previous(mode, context, message)
    elif message and sys.__stderr__ is not None:
        try:
            sys.__stderr__.write(f"{message}\n")
        except (OSError, ValueError):
            pass


def _install_double_qapp_guard() -> None:
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    if _ORIGINAL_APP_NEW:
        return

    for cls in (QCoreApplication, QGuiApplication, QApplication):
        original_new = cls.__new__
        _ORIGINAL_APP_NEW[cls] = original_new

        def guarded_new(target_cls: type[Any], *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError(
                f"Never construct {target_cls.__name__} directly in the pytest process; "
                "use pytest-qt's qapp/qtbot fixtures or a bounded, driver-free subprocess."
            )

        cls.__new__ = staticmethod(guarded_new)  # type: ignore[method-assign]


def _uninstall_double_qapp_guard() -> None:
    for cls, original_new in list(_ORIGINAL_APP_NEW.items()):
        cls.__new__ = original_new  # type: ignore[method-assign]
    _ORIGINAL_APP_NEW.clear()


def _activate_qt_session(app: Any) -> None:
    global _SESSION_QAPP, _PREVIOUS_QT_MESSAGE_HANDLER, _PREVIOUS_UNSAVED_PROMPTS_SUPPRESSED
    if _SESSION_QAPP is not None:
        return
    from PySide6.QtCore import qInstallMessageHandler

    from ui.unsaved_prompts import set_unsaved_prompts_suppressed

    _SESSION_QAPP = app
    with _QT_MESSAGE_LOCK:
        _QT_LIFECYCLE_ERRORS.clear()
    _PREVIOUS_QT_MESSAGE_HANDLER = qInstallMessageHandler(_qt_message_handler)
    # Suppress unsaved-data modals for the entire Qt session (including module-scoped fixture teardowns)
    # while importing ui.unsaved_prompts strictly lazily only once QApplication is active.
    _PREVIOUS_UNSAVED_PROMPTS_SUPPRESSED = set_unsaved_prompts_suppressed(True)
    _install_double_qapp_guard()


def _find_leaked_qthreads(app: Any) -> list[str]:
    import shiboken6
    from PySide6.QtCore import QThread

    current = QThread.currentThread()
    discovered: dict[int, QThread] = {}
    for thread in app.findChildren(QThread):
        if shiboken6.isValid(thread):
            discovered[id(thread)] = thread
    for widget in app.topLevelWidgets():
        if shiboken6.isValid(widget):
            for thread in widget.findChildren(QThread):
                if shiboken6.isValid(thread):
                    discovered[id(thread)] = thread
    for obj in gc.get_objects():
        if isinstance(obj, QThread) and shiboken6.isValid(obj):
            discovered[id(obj)] = obj

    active: list[str] = []
    for thread in discovered.values():
        if thread is not current and shiboken6.isValid(thread) and thread.isRunning():
            active.append(thread.objectName() or repr(thread))
    return active


def _finalize_qt_session(app: Any) -> None:
    global _SESSION_QAPP, _PREVIOUS_QT_MESSAGE_HANDLER, _PREVIOUS_UNSAVED_PROMPTS_SUPPRESSED
    from PySide6.QtCore import QThreadPool, qInstallMessageHandler

    from tools.qt_test_lifecycle import native_window_roots
    from ui.unsaved_prompts import set_unsaved_prompts_suppressed

    try:
        pool_done = QThreadPool.globalInstance().waitForDone(5000)
        _drain_qt(app)
        gc.collect()
        _drain_qt(app)
        active_threads = _find_leaked_qthreads(app)
        surviving_windows = native_window_roots(app)
        with _QT_MESSAGE_LOCK:
            qt_errors = list(_QT_LIFECYCLE_ERRORS)
            _QT_LIFECYCLE_ERRORS.clear()
        assert pool_done, "Qt pool work survived the test session"
        assert not active_threads, f"Native QThreads survived the test session: {active_threads}"
        assert not surviving_windows, f"Python-owned native windows survived the test session: {surviving_windows}"
        assert not qt_errors, f"Unsafe Qt native lifecycle warnings during session: {qt_errors}"
    finally:
        _uninstall_double_qapp_guard()
        if _PREVIOUS_UNSAVED_PROMPTS_SUPPRESSED is not None:
            set_unsaved_prompts_suppressed(_PREVIOUS_UNSAVED_PROMPTS_SUPPRESSED)
            _PREVIOUS_UNSAVED_PROMPTS_SUPPRESSED = None
        qInstallMessageHandler(_PREVIOUS_QT_MESSAGE_HANDLER)
        _PREVIOUS_QT_MESSAGE_HANDLER = None
        _SESSION_QAPP = None


@pytest.fixture(scope="session", autouse=True)
def qt_settings_session_isolation(tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest):
    """Redirect default QSettings to a session INI directory before test #1 without booting QApplication."""
    if not request.config.pluginmanager.hasplugin("pytest-qt"):
        yield None
        if not request.config.option.collectonly:
            leaked = sorted(
                name for name in sys.modules if name.split(".", 1)[0] in {"PySide6", "shiboken6", "pyqtgraph", "OpenGL"}
            )
            assert not leaked, (
                "Zero-Qt (-p no:pytest-qt) session imported Qt/OpenGL modules: "
                f"{leaked[:10]}. Keep pure modules free of Qt/OpenGL imports."
            )
        return
    from PySide6.QtCore import QCoreApplication, QSettings

    settings_dir = tmp_path_factory.mktemp("qt-settings")
    original_format = QSettings.defaultFormat()
    original_org = QCoreApplication.organizationName()
    original_app = QCoreApplication.applicationName()
    QCoreApplication.setOrganizationName("IOPLab-Test")
    QCoreApplication.setApplicationName("IOPanel-Test")
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    for scope in (QSettings.Scope.UserScope, QSettings.Scope.SystemScope):
        QSettings.setPath(QSettings.Format.IniFormat, scope, str(settings_dir))
    try:
        yield settings_dir
    finally:
        QSettings.setDefaultFormat(original_format)
        QCoreApplication.setOrganizationName(original_org)
        QCoreApplication.setApplicationName(original_app)
        qt_core = sys.modules.get("PySide6.QtCore")
        rogue_app = qt_core.QCoreApplication.instance() if qt_core is not None else None
        if rogue_app is not None and _SESSION_QAPP is not None:
            _uninstall_double_qapp_guard()


@pytest.fixture(scope="session")
def qapp(qapp: Any):
    """Wrap pytest-qt's session QApplication with lifecycle, thread-leak, and message guards."""
    _activate_qt_session(qapp)
    yield qapp
    _finalize_qt_session(qapp)


@pytest.fixture
def qtbot(qapp: Any, request: pytest.FixtureRequest):
    from pytestqt.qtbot import QtBot

    class _OwnedQtBot(QtBot):
        @override
        def __init__(self, req: pytest.FixtureRequest):
            self.owned_widgets: list[Any] = []
            super().__init__(req)

        @override
        def addWidget(self, widget: Any, *, before_close_func: Any = None) -> None:
            super().addWidget(widget, before_close_func=before_close_func)
            # pytest-qt registers only a weakref. Retain a strong Python wrapper
            # through post-call paint events until accepted native teardown finishes.
            self.owned_widgets.append(widget)

    bot = _OwnedQtBot(request)
    yield bot
    bot.owned_widgets.clear()


def _clear_dirty_session_qsettings(settings_dir: Path | None) -> None:
    if settings_dir is None or next(settings_dir.iterdir(), None) is None:
        return
    from PySide6.QtCore import QSettings

    for store in (
        QSettings(),
        QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, "IOPLab", "IOPanel"),
        QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, "IOPLab-Test", "IOPanel-Test"),
    ):
        if store.allKeys():
            store.clear()
            store.sync()
    for ini_file in list(settings_dir.rglob("*.ini")):
        store = QSettings(str(ini_file), QSettings.Format.IniFormat)
        if store.allKeys():
            store.clear()
            store.sync()
        try:
            ini_file.unlink(missing_ok=True)
        except OSError:
            pass
    for child in sorted(settings_dir.rglob("*"), reverse=True):
        try:
            if child.is_file() or child.is_symlink():
                child.unlink(missing_ok=True)
            elif child.is_dir():
                child.rmdir()
        except OSError:
            pass


def _make_qtbot(request: pytest.FixtureRequest):
    from pytestqt.qtbot import QtBot

    return QtBot(request)


@pytest.fixture(autouse=True)
def qt_test_scope(
    qt_settings_session_isolation: Path | None,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
):
    """Zero-overhead pass-through for pure tests; full native window/settings cleanup once Qt is active."""
    # Lazily shorten fixed hardware/campaign sleeps ONLY when those UI modules are already loaded.
    control_panel_mod = sys.modules.get("ui.control_panel")
    if control_panel_mod is not None and hasattr(control_panel_mod, "ScanWorker"):
        monkeypatch.setattr(control_panel_mod.ScanWorker, "_LASER_COMMAND_DELAY_MS", 0)
    campaign_mod = sys.modules.get("ui.ct400_calibration_campaign")
    if campaign_mod is not None and hasattr(campaign_mod, "CT400SupervisedCampaignDialog"):
        monkeypatch.setattr(campaign_mod.CT400SupervisedCampaignDialog, "_INTER_RUN_DELAY_MS", 1)

    qt_widgets = sys.modules.get("PySide6.QtWidgets")
    app = qt_widgets.QApplication.instance() if qt_widgets is not None else None
    if app is None:
        qt_core = sys.modules.get("PySide6.QtCore")
        core_app = qt_core.QCoreApplication.instance() if qt_core is not None else None
        assert core_app is None, (
            "Test constructed a QCoreApplication before session qapp; use qapp/qtbot or a subprocess."
        )
        yield
        qt_core_after = sys.modules.get("PySide6.QtCore")
        rogue = qt_core_after.QCoreApplication.instance() if qt_core_after is not None else None
        assert rogue is None, (
            "Test constructed a QCoreApplication/QApplication without requesting qapp/qtbot; use fixtures or a subprocess."
        )
        _clear_dirty_session_qsettings(qt_settings_session_isolation)
        return

    assert _SESSION_QAPP is app, "A QApplication exists that was not created by pytest-qt's qapp fixture."
    from tools.qt_test_lifecycle import native_window_roots, release_native_windows
    from ui.unsaved_prompts import set_unsaved_prompts_suppressed

    previous_windows = native_window_roots(app)
    previous_unsaved_suppressed = set_unsaved_prompts_suppressed(True)
    try:
        yield
    finally:
        # Suppress unsaved-data confirmation modals during teardown even if a test
        # explicitly re-enabled interactive prompts and failed mid-run.
        set_unsaved_prompts_suppressed(True)
        release_native_windows(app, previous_windows, lambda: _make_qtbot(request))
        _clear_dirty_session_qsettings(qt_settings_session_isolation)
        set_unsaved_prompts_suppressed(previous_unsaved_suppressed)
    with _QT_MESSAGE_LOCK:
        qt_errors = list(_QT_LIFECYCLE_ERRORS)
        _QT_LIFECYCLE_ERRORS.clear()
    assert not qt_errors, f"Unsafe Qt native lifecycle warning(s) emitted during test: {qt_errors}"


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item):
    """Accept deferred closes and drain DeferredDelete before pytest-qt's unconditional pass."""
    qt_widgets = sys.modules.get("PySide6.QtWidgets")
    app = qt_widgets.QApplication.instance() if qt_widgets is not None else None
    if app is not None:
        registrations = getattr(item, "qt_widgets", ())
        if registrations:
            import shiboken6
            from pytestqt.qtbot import QtBot

            from tools.qt_test_lifecycle import close_native_widget

            bot = QtBot(item._request)  # type: ignore[attr-defined]
            item.qt_widgets = []  # type: ignore[attr-defined]
            for reference, before_close in registrations:
                widget = reference()
                if widget is None or not shiboken6.isValid(widget):
                    continue
                if before_close is not None:
                    before_close(widget)
                if shiboken6.isValid(widget):
                    close_native_widget(widget, bot)
                if shiboken6.isValid(widget):
                    widget.deleteLater()
            _drain_qt(app)
    yield

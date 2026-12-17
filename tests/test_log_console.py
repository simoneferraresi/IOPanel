import itertools
import logging
import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from tests.qt_helpers import close_and_delete_widget
from ui import log_console as log_console_module
from ui.log_console import (
    LEVEL_COLORS,
    MAX_LOG_RECORDS,
    BoundedLogHandler,
    LogConsole,
    LogEntry,
    _gui_diagnostics_report,
    install_log_handler,
)

_LOGGER_SEQ = itertools.count(1)
_LEVELS = (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL)


def _reset_log_console(console: LogConsole) -> None:
    console.hide()
    console._updates_stopped = False
    console._timer.setInterval(5)
    console._paused = False
    console.pause_button.setChecked(False)
    console.level_filter.setCurrentText("All")
    console.search.clear()
    console.clear_display()
    console._visible_entries.clear()
    console._dropped_records = 0
    console.overflow_notice.hide()
    console.diagnostics_text.clear()
    console.config_path = None
    console.log_file = Path("lab_app.log")
    console.tabs.setCurrentWidget(console.log_page)
    _, console._cursor = console.handler.snapshot()


@pytest.fixture(scope="module")
def module_log_console(qapp):
    logger = logging.Logger(f"LabApp.test.shared_console.{next(_LOGGER_SEQ)}")  # noqa: LOG001
    logger.setLevel(logging.DEBUG)
    console = LogConsole(logger)
    console._timer.setInterval(5)
    try:
        yield console
    finally:
        console.stop_updates()
        close_and_delete_widget(console, qapp)


@pytest.fixture
def shared_console(module_log_console: LogConsole):
    _reset_log_console(module_log_console)
    yield module_log_console
    _reset_log_console(module_log_console)


def _make_logger(name: str, *handlers: logging.Handler) -> logging.Logger:
    logger = logging.Logger(name)  # noqa: LOG001
    logger.setLevel(logging.DEBUG)
    for h in handlers:
        logger.addHandler(h)
    return logger


def test_bounded_handler_formats_levels_and_tracebacks():
    handler = BoundedLogHandler(capacity=3)
    logger = _make_logger("LabApp.test", handler)
    for level in _LEVELS[1:]:
        logger.log(level, "message %s", level)
    try:
        raise ValueError("trace detail")
    except ValueError:
        logger.exception("operation failed")
    entries, latest = handler.snapshot()
    last = entries[-1]
    assert latest == 5 and len(entries) == 3
    assert last.levelno == logging.ERROR and last.levelname == "ERROR" and last.logger_name == "LabApp.test"
    assert last.timestamp and "operation failed" in last.text and "Traceback" in last.text
    assert "ValueError: trace detail" in last.text
    assert LEVEL_COLORS["DEBUG"] == "#64748b" and LEVEL_COLORS["WARNING"] != LEVEL_COLORS["ERROR"]


def test_handler_installed_only_once():
    logger = _make_logger("LabApp.test.once")
    first = install_log_handler(logger)
    assert install_log_handler(logger) is first and logger.handlers.count(first) == 1


def test_console_handler_does_not_interfere_with_file_logging(tmp_path: Path):
    log_path = tmp_path / "application.log"
    fh, bridge = logging.FileHandler(log_path, encoding="utf-8"), BoundedLogHandler()
    _make_logger("LabApp.test.file", fh, bridge).error("file remains authoritative")
    fh.close()
    assert "file remains authoritative" in log_path.read_text(encoding="utf-8")
    assert "file remains authoritative" in bridge.snapshot()[0][-1].text


@pytest.mark.parametrize(
    ("name", "level", "msg", "expected_prefix"),
    [
        ("LabApp.internal.source", logging.WARNING, "a message\nwith a second line", "WARNING\ta message"),
        (
            "LabApp.test.message-columns",
            logging.ERROR,
            "first\tsecond | third\ncontinuation\tcolumn",
            "ERROR\tfirst\\tsecond | third\n\t\t\tcontinuation\\tcolumn",
        ),
    ],
)
def test_log_record_format_columns_and_hidden_source(name, level, msg, expected_prefix):
    handler = BoundedLogHandler()
    _make_logger(name, handler).log(level, msg)
    entry = handler.snapshot()[0][0]
    assert entry.logger_name == name and entry.formatted_text.startswith(f"{entry.timestamp}\t\t{expected_prefix}")
    assert "\t\t\t" in entry.formatted_text and name not in entry.formatted_text
    assert " | " in msg or " | " not in entry.formatted_text


def test_gui_report_removes_only_exact_cli_boundary_lines():
    report = (
        "\nIOPanel environment diagnostics\n\nHardware diagnostics\n---------------------\n"
        "[NOT_CHECKED] Hardware diagnostics were not performed.\n\n"
        "Overall assessment: REVIEW\nStatic diagnostics do not qualify physical hardware.\n"
    )
    assert _gui_diagnostics_report(report) == (
        "Hardware diagnostics\n---------------------\n[NOT_CHECKED] Hardware diagnostics were not performed.\n\n"
        "Overall assessment: REVIEW"
    )


def test_concurrent_burst_keeps_only_recent_bounded_records():
    handler = BoundedLogHandler(capacity=50)
    logger = _make_logger("LabApp.test.burst", handler)
    workers = [
        threading.Thread(target=lambda s=w * 50: [logger.log(_LEVELS[i % 5], "record %d", s + i) for i in range(50)])
        for w in range(4)
    ]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=5)
        assert not w.is_alive()
    entries, total = handler.snapshot()
    assert total == 200 and len(entries) == 50 and entries[0].sequence == 151 and entries[-1].sequence == 200
    assert {e.levelname for e in entries} == {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def test_concurrent_delivery_and_gui_filter_search_pause_clear(qtbot, shared_console):
    c = shared_console
    logger = c.logger
    c.show()
    worker = threading.Thread(target=lambda: [logger.info("worker record %d", i) for i in range(40)])
    worker.start()
    worker.join(timeout=3)
    assert not worker.is_alive()
    qtbot.waitUntil(lambda: "worker record 39" in c.text.toPlainText(), timeout=3000)
    assert len(c._visible_entries) <= log_console_module.MAX_LOG_RECORDS
    for level, name in zip(_LEVELS, ("debug", "info", "warning", "error", "critical"), strict=True):
        logger.log(level, "filter %s", name)
    qtbot.waitUntil(lambda: "filter critical" in c.text.toPlainText(), timeout=2000)
    for sel, exp, hid in (
        ("All", ("debug", "info", "warning", "error", "critical"), ()),
        ("INFO+", ("info", "warning", "error", "critical"), ("debug",)),
        ("WARNING+", ("warning", "error", "critical"), ("debug", "info")),
        ("ERROR+", ("error", "critical"), ("debug", "info", "warning")),
        ("CRITICAL", ("critical",), ("debug", "info", "warning", "error")),
    ):
        c.level_filter.setCurrentText(sel)
        shown = c.text.toPlainText().casefold()
        assert all(f"filter {w}" in shown for w in exp) and all(f"filter {w}" not in shown for w in hid)
    c.level_filter.setCurrentText("All")
    assert "filter debug" in c.text.toPlainText() and any(e.levelno == logging.DEBUG for e in c._visible_entries)

    c.search.setText("worker record 39")
    assert "worker record 39" in c.text.toPlainText() and "worker record 2 |" not in c.text.toPlainText()
    c.search.clear()
    c.clear_display()
    assert c.text.toPlainText() == ""
    logger.error("later error")
    qtbot.waitUntil(lambda: "later error" in c.text.toPlainText(), timeout=2000)
    c._toggle_pause()
    logger.error("paused error")
    c._drain()
    assert "paused error" not in c.text.toPlainText()
    c._toggle_pause()
    assert "paused error" in c.text.toPlainText()


class _MemoryClipboard:
    def __init__(self) -> None:
        self._text = ""

    def setText(self, text: str) -> None:
        self._text = text

    def text(self) -> str:
        return self._text


def test_copy_visible_uses_qt_clipboard(shared_console, monkeypatch):
    clipboard = _MemoryClipboard()
    monkeypatch.setattr(QApplication, "clipboard", staticmethod(lambda: clipboard))
    shared_console.text.setPlainText("first visible line\nsecond visible line")
    shared_console.copy_visible()
    assert clipboard.text() == "first visible line\nsecond visible line"
    cursor = shared_console.text.textCursor()
    cursor.movePosition(cursor.MoveOperation.Start)
    cursor.select(cursor.SelectionType.LineUnderCursor)
    shared_console.text.setTextCursor(cursor)
    assert shared_console.text.createMimeDataFromSelection().text() == "first visible line"


def test_diagnostics_action_uses_api_and_displays_report(qtbot, shared_console, monkeypatch, tmp_path):
    from tools import check_environment

    clipboard = _MemoryClipboard()
    monkeypatch.setattr(QApplication, "clipboard", staticmethod(lambda: clipboard))
    calls, received_configs, c = [], [], shared_console
    active_config = tmp_path / "active-session.ini"
    c.config_path = active_config
    rendered = (
        "IOPanel environment diagnostics\n\nPython environment\n------------------\n"
        "[OK] Python version\n  Action: Keep the supported runtime installed.\n\n"
        "Overall assessment: REVIEW\nStatic diagnostics do not qualify physical hardware.\n"
    )
    monkeypatch.setattr(
        check_environment,
        "collect_diagnostics",
        lambda config_path=None: (received_configs.append(config_path), calls.append("collect"), {"checks": []})[2],
    )
    monkeypatch.setattr(check_environment, "render_report", lambda _r: calls.append("render") or rendered)
    c.show()
    c.tabs.setCurrentWidget(c.diagnostics_page)
    c.run_diagnostics_button.click()
    assert calls == ["collect", "render"]
    assert received_configs == [active_config]
    disp = c.diagnostics_text.toPlainText()
    assert disp.startswith("Python environment") and not disp.startswith("IOPanel environment diagnostics")
    assert not disp.endswith("Static diagnostics do not qualify physical hardware.")
    assert "[OK] Python version" in disp and "Action: Keep the supported runtime installed." in disp
    assert "Overall assessment: REVIEW" in disp
    qtbot.waitUntil(lambda: "diagnostics completed" in c.text.toPlainText(), timeout=2000)
    assert "Python version" not in c.text.toPlainText()
    c.copy_diagnostics_button.click()
    assert clipboard.text() == disp


def test_diagnostics_failure_is_visible_and_logged(shared_console, monkeypatch):
    from tools import check_environment

    def boom(_config_path=None):
        raise RuntimeError("static inspection failed")

    monkeypatch.setattr(check_environment, "collect_diagnostics", boom)
    shared_console.run_diagnostics()
    assert "static inspection failed" in shared_console.diagnostics_text.toPlainText()
    assert "Environment diagnostics failed" in shared_console.handler.snapshot()[0][-1].formatted_text


def test_open_log_file_validates_suffix_and_resolved_target_before_open_url(shared_console, monkeypatch, tmp_path):
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QMessageBox

    opened_urls: list[str] = []
    warnings: list[tuple[str, str]] = []
    infos: list[tuple[str, str]] = []

    monkeypatch.setattr(
        QDesktopServices, "openUrl", staticmethod(lambda url: (opened_urls.append(url.toLocalFile()), True)[1])
    )
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda _p, title, text: warnings.append((title, text))))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda _p, title, text: infos.append((title, text))))

    # Valid .log and .txt files open cleanly.
    for name in ("session.log", "notes.TXT"):
        valid = tmp_path / name
        valid.write_text("log line\n", encoding="utf-8")
        shared_console.log_file = valid
        shared_console.open_log_file()
    assert [Path(p).name for p in opened_urls] == ["session.log", "notes.TXT"]
    assert not warnings and not infos

    # Missing .log file reports info without invoking openUrl.
    opened_urls.clear()
    shared_console.log_file = tmp_path / "missing.log"
    shared_console.open_log_file()
    assert not opened_urls and len(infos) == 1 and not warnings

    # Dangerous / non-text extensions and ADS names are rejected before QDesktopServices.openUrl.
    for bad_name in (
        "payload.bat",
        "script.cmd",
        "runner.exe",
        "evil.ps1",
        "macro.vbs",
        "shortcut.lnk",
        "plain",
        "a.log:evil.exe",
    ):
        candidate = tmp_path / bad_name
        if ":" not in bad_name:
            candidate.write_text("@echo off\n", encoding="utf-8")
        shared_console.log_file = candidate
        shared_console.open_log_file()
    assert not opened_urls
    assert len(warnings) == 8
    assert all(title == "Could Not Open Log File" for title, _ in warnings)

    # A .log path resolving to an executable suffix (e.g. symlink target) is also rejected.
    warnings.clear()
    deceptive = tmp_path / "looks_safe.log"
    deceptive.write_text("hi\n", encoding="utf-8")
    evil_target = tmp_path / "target.bat"
    evil_target.write_text("@echo off\n", encoding="utf-8")
    orig_resolve = Path.resolve
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, *a, **kw: evil_target if self == deceptive else orig_resolve(self, *a, **kw),
    )
    shared_console.log_file = deceptive
    shared_console.open_log_file()
    assert not opened_urls and len(warnings) == 1 and "resolved target" in warnings[0][1]


def test_hidden_console_pauses_timer_and_flushes_queued_entries_on_show(qtbot):
    logger = _make_logger("LabApp.test.hidden.flush")
    console = LogConsole(logger)
    console._timer.setInterval(5)
    qtbot.addWidget(console)

    assert not console._timer.isActive()
    logger.info("queued while hidden 1")
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents()
    assert not console._timer.isActive()
    assert console.text.toPlainText() == ""

    console.show()
    qtbot.waitUntil(lambda: console._timer.isActive() and "queued while hidden 1" in console.text.toPlainText())

    console.hide()
    assert not console._timer.isActive()
    logger.warning("queued while hidden 2")
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents()
    assert not console._timer.isActive()
    assert "queued while hidden 2" not in console.text.toPlainText()

    console.show()
    qtbot.waitUntil(lambda: console._timer.isActive() and "queued while hidden 2" in console.text.toPlainText())

    console.stop_updates()
    assert not console._timer.isActive()
    console.hide()
    console.show()
    assert not console._timer.isActive()
    console.close()
    assert not console._timer.isActive()


def test_empty_filter_fast_path_skips_casefold_and_preserves_filtering(shared_console):
    class _ForbiddenCasefoldStr(str):
        def casefold(self) -> str:
            raise AssertionError("Empty search query must not casefold log fields")

    console = shared_console
    entry = LogEntry(
        sequence=1,
        timestamp="12:00:00",
        levelno=logging.WARNING,
        levelname="WARNING",
        logger_name="LabApp.test.fastpath",
        message=_ForbiddenCasefoldStr("fast path probe"),
    )
    assert console._matches(entry) is True

    console.level_filter.setCurrentText("ERROR+")
    assert console._matches(entry) is False
    console.level_filter.setCurrentText("WARNING+")
    assert console._matches(entry) is True

    normal_entry = LogEntry(
        sequence=2,
        timestamp="12:00:01",
        levelno=logging.ERROR,
        levelname="ERROR",
        logger_name="LabApp.test.fastpath",
        message="detector saturation",
        exception_text="ValueError: overflow",
    )
    console.search.setText("VALUEERROR")
    assert console._matches(normal_entry) is True
    console.search.setText("nonexistent-token")
    assert console._matches(normal_entry) is False


def test_overflow_appends_incrementally_with_maximum_block_count_and_idle_short_circuit(
    qtbot, shared_console, monkeypatch
):
    assert shared_console.text.maximumBlockCount() == MAX_LOG_RECORDS
    cap = 50
    monkeypatch.setattr(log_console_module, "MAX_LOG_RECORDS", cap)
    logger = _make_logger("LabApp.test.overflow.incremental")
    console = LogConsole(logger)
    qtbot.addWidget(console)
    try:
        assert console.text.maximumBlockCount() == cap and console.overflow_notice.isHidden()

        # Fill to exact capacity first.
        for index in range(cap):
            logger.info("seed entry %d", index)
        console._drain()
        assert len(console._visible_entries) == cap and console.text.blockCount() == cap
        assert console.overflow_notice.isHidden()

        # Idle _drain() with no new logs must short-circuit via latest_sequence without snapshotting.
        def _fail_snapshot(*_args, **_kwargs):
            raise AssertionError("Idle drain must not snapshot ring buffer when sequence has not advanced")

        with monkeypatch.context() as mp:
            mp.setattr(console.handler, "snapshot", _fail_snapshot)
            mp.setattr(console.handler, "snapshot_since", _fail_snapshot)
            console._drain()

        # Post-overflow unfiltered drains must append incrementally via QTextCursor without setPlainText rebuilds.
        set_plain_calls, original_set_plain = 0, console.text.setPlainText

        def _counted_set_plain(text: str) -> None:
            nonlocal set_plain_calls
            set_plain_calls += 1
            original_set_plain(text)

        monkeypatch.setattr(console.text, "setPlainText", _counted_set_plain)

        for index in range(10):
            logger.info("overflow entry %d", index)
            console._drain()

        assert set_plain_calls == 0 and len(console._visible_entries) == cap and console.text.blockCount() == cap
        displayed = console.text.toPlainText()
        assert "seed entry 0\n" not in displayed and "overflow entry 9" in displayed
        assert not console.overflow_notice.isHidden()
        assert "older records were dropped (10)" in console.overflow_notice.text()
        assert "file logging is unaffected" in console.overflow_notice.text()

        # Filtered overflow skips rebuild when evicted entry did not match, and rebuilds when it did.
        console.level_filter.setCurrentText("ERROR+")
        assert set_plain_calls == 1 and console.text.toPlainText() == ""
        logger.info("non-matching info after filter")
        console._drain()
        assert set_plain_calls == 1
        logger.error("matching error after filter")
        console._drain()
        assert set_plain_calls == 1 and "matching error after filter" in console.text.toPlainText()

        # Restoring "All" rebuilds the full bounded history cleanly.
        console.level_filter.setCurrentText("All")
        assert set_plain_calls == 2 and console.text.blockCount() == cap
        assert "matching error after filter" in console.text.toPlainText()
    finally:
        console.stop_updates()

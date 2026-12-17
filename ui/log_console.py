"""Bounded logging bridge and polished dockable log console."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, override

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QFont,
    QFontMetricsF,
    QHideEvent,
    QIcon,
    QShowEvent,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ui.typography import make_font

MAX_LOG_RECORDS = 5000
_handler_lock = threading.Lock()
_handlers: dict[str, BoundedLogHandler] = {}

LEVEL_COLORS = {
    "DEBUG": "#64748b",
    "INFO": "#1d4ed8",
    "WARNING": "#a34f08",
    "ERROR": "#b42318",
    "CRITICAL": "#7f1d1d",
}
LEVEL_THRESHOLDS = {
    "INFO+": logging.INFO,
    "WARNING+": logging.WARNING,
    "ERROR+": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
_CLI_REPORT_TITLE = "IOPanel environment diagnostics"
_CLI_REPORT_DISCLAIMER = "Static diagnostics do not qualify physical hardware."
ALLOWED_LOG_OPEN_SUFFIXES: frozenset[str] = frozenset({".log", ".txt"})


def _validate_openable_log_path(raw_path: str | Path) -> Path:
    """Validate that a configured log path resolves to a safe plain-text log file."""
    if not isinstance(raw_path, (str, Path)):
        raise TypeError("Log file path must be a valid filesystem path.")
    raw_text = str(raw_path).strip()
    if not raw_text:
        raise ValueError("Log file path is empty.")
    if "\x00" in raw_text:
        raise ValueError("Log file path contains an invalid NUL character.")
    candidate = Path(raw_text)
    if ":" in candidate.name:
        raise ValueError("Refusing to open log file path with an alternate data stream suffix.")
    allowed_display = ", ".join(sorted(ALLOWED_LOG_OPEN_SUFFIXES))
    if candidate.suffix.casefold() not in ALLOWED_LOG_OPEN_SUFFIXES:
        raise ValueError(
            f"Refusing to open '{candidate.name}': only plain-text log files ({allowed_display}) may be opened."
        )
    resolved = candidate.expanduser().resolve()
    if ":" in resolved.name or resolved.suffix.casefold() not in ALLOWED_LOG_OPEN_SUFFIXES:
        raise ValueError(
            f"Refusing to open resolved target '{resolved.name}': "
            f"only plain-text log files ({allowed_display}) may be opened."
        )
    return resolved


def _gui_diagnostics_report(report: str) -> str:
    """Hide only the CLI report's exact framing lines in the in-app view."""
    lines = report.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and lines[0].strip() == _CLI_REPORT_TITLE:
        lines.pop(0)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip() == _CLI_REPORT_DISCLAIMER:
        lines.pop()
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip()


@dataclass(frozen=True)
class LogEntry:
    """Structured immutable copy of a logging record for the viewer ring."""

    sequence: int
    timestamp: str
    levelno: int
    levelname: str
    logger_name: str
    message: str
    exception_text: str = ""
    stack_text: str = ""

    @property
    def formatted_text(self) -> str:
        message_lines = self.message.splitlines() or [""]
        first_message_line = message_lines[0].replace("\t", "\\t")
        header = f"{self.timestamp}\t\t{self.levelname}\t{first_message_line}"
        continuation = [line.replace("\t", "\\t") for line in message_lines[1:]]
        extra = self.exception_text or self.stack_text
        if self.exception_text and self.stack_text:
            extra = f"{self.exception_text}\n{self.stack_text}"
        if extra:
            continuation.extend(f"    {line}" for line in extra.splitlines())
        continuation = [line.replace("\t", "\\t") for line in continuation]
        if continuation:
            header += "\n" + "\n".join(f"\t\t\t{line}" for line in continuation)
        return header

    @property
    def text(self) -> str:
        """Compatibility alias for callers that display the plain-text entry."""
        return self.formatted_text


class BoundedLogHandler(logging.Handler):
    """Store structured records in a bounded, thread-safe ring."""

    def __init__(self, capacity: int = MAX_LOG_RECORDS) -> None:
        super().__init__(logging.DEBUG)
        self.capacity = capacity
        self._entries: deque[LogEntry] = deque(maxlen=capacity)
        self._sequence = 0
        self._data_lock = threading.Lock()
        self._formatter = logging.Formatter()

    @override
    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            exception_text = self._formatter.formatException(record.exc_info) if record.exc_info else ""
            stack_text = self._formatter.formatStack(record.stack_info) if record.stack_info else ""
            timestamp = time.strftime("%H:%M:%S", time.localtime(record.created))
            with self._data_lock:
                self._sequence += 1
                self._entries.append(
                    LogEntry(
                        sequence=self._sequence,
                        timestamp=timestamp,
                        levelno=record.levelno,
                        levelname=record.levelname,
                        logger_name=record.name,
                        message=message,
                        exception_text=exception_text,
                        stack_text=stack_text,
                    )
                )
        except Exception:  # noqa: BLE001
            self.handleError(record)

    @property
    def latest_sequence(self) -> int:
        with self._data_lock:
            return self._sequence

    def snapshot(self) -> tuple[list[LogEntry], int]:
        with self._data_lock:
            return list(self._entries), self._sequence

    def snapshot_since(self, cursor: int) -> tuple[list[LogEntry], int, int]:
        """Return only entries newer than ``cursor`` without copying unchanged history."""
        with self._data_lock:
            latest = self._sequence
            if latest <= cursor:
                return [], 0, latest
            entries = self._entries
            if not entries:
                return [], 0, latest
            first_available = entries[0].sequence
            dropped = max(0, first_available - cursor - 1)
            if dropped > 0 or cursor < first_available:
                return list(entries), dropped, latest
            count_new = latest - cursor
            start_index = max(0, len(entries) - count_new)
            new_entries = [
                entries[index] for index in range(start_index, len(entries)) if entries[index].sequence > cursor
            ]
            return new_entries, 0, latest


def install_log_handler(logger: logging.Logger | None = None) -> BoundedLogHandler:
    """Install one retained bridge on LabApp without replacing its handlers."""
    target = logger or logging.getLogger("LabApp")
    with _handler_lock:
        existing = _handlers.get(target.name)
        if existing is not None:
            return existing
        for handler in target.handlers:
            if isinstance(handler, BoundedLogHandler):
                _handlers[target.name] = handler
                return handler
        handler = BoundedLogHandler()
        target.addHandler(handler)
        _handlers[target.name] = handler
        return handler


class LogHighlighter(QSyntaxHighlighter):
    """Apply restrained metadata and severity colors to plain log text."""

    def __init__(self, document) -> None:
        super().__init__(document)
        self.timestamp_format = self._format("#64748b")
        self.message_format = self._format("#1f2937")
        self.traceback_format = self._format("#64748b")
        self.severity_formats = {name: self._format(color, bold=True) for name, color in LEVEL_COLORS.items()}

    @staticmethod
    def _format(color: str, *, bold: bool = False) -> QTextCharFormat:
        text_format = QTextCharFormat()
        text_format.setForeground(QColor(color))
        if bold:
            text_format.setFontWeight(QFont.Weight.DemiBold)
        return text_format

    @override
    def highlightBlock(self, text: str) -> None:
        if text.startswith("\t\t\t"):
            self.setFormat(0, len(text), self.message_format)
            if "Traceback (most recent call last):" in text or text.lstrip("\t ").startswith(('File "', "^", "~")):
                self.setFormat(0, len(text), self.traceback_format)
            return
        first = text.find("\t")
        second = text.find("\t", first + 1) if first >= 0 else -1
        third = text.find("\t", second + 1) if second >= 0 else -1
        if first < 0 or second < 0 or third < 0:
            self.setFormat(0, len(text), self.message_format)
            return
        self.setFormat(0, first, self.timestamp_format)
        level = text[second + 1 : third].strip()
        self.setFormat(second + 1, third - second - 1, self.severity_formats.get(level, self.message_format))
        self.setFormat(third + 1, len(text) - third - 1, self.message_format)


class DiagnosticsHighlighter(QSyntaxHighlighter):
    """Color status tags in the static diagnostics report without altering it."""

    COLORS: ClassVar[dict[str, str]] = {
        "OK": "#166534",
        "MISSING_OPTIONAL": "#64748b",
        "MISCONFIGURED": "#b42318",
        "NOT_CHECKED": "#a34f08",
    }

    def __init__(self, document) -> None:
        super().__init__(document)
        self.formats = {status: LogHighlighter._format(color, bold=True) for status, color in self.COLORS.items()}
        self.heading_format = LogHighlighter._format("#334155", bold=True)
        self.rule_format = LogHighlighter._format("#cbd5e1")

    @override
    def highlightBlock(self, text: str) -> None:
        stripped = text.strip()
        if stripped and set(stripped) == {"-"}:
            self.setFormat(0, len(text), self.rule_format)
            return
        if text.startswith("["):
            end = text.find("]")
            status = text[1:end] if end > 0 else ""
            if status in self.formats:
                self.setFormat(0, end + 1, self.formats[status])
                return
        next_block = self.currentBlock().next()
        if text and next_block.isValid() and next_block.text().strip() and set(next_block.text().strip()) == {"-"}:
            self.setFormat(0, len(text), self.heading_format)


class LogConsole(QWidget):
    """Compact light log viewer with a separate environment diagnostics tab."""

    def __init__(self, logger: logging.Logger | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.logger = logger or logging.getLogger("LabApp")
        self.handler = install_log_handler(self.logger)
        self.log_file: Path = Path("lab_app.log")
        self.config_path: Path | None = None
        self._cursor = 0
        self._paused = False
        self._updates_stopped = False
        self._visible_entries: deque[LogEntry] = deque(maxlen=MAX_LOG_RECORDS)
        self._dropped_records = 0
        self._icon_pause = QIcon(":/icons/pause.svg")
        self._icon_play = QIcon(":/icons/play.svg")

        font = make_font("sans", 10)
        self.setFont(font)
        control_font = make_font("sans", 10, QFont.Weight.Medium)
        self.level_filter = QComboBox(self)
        self.level_filter.setFont(control_font)
        self.level_filter.addItems(["All", "INFO+", "WARNING+", "ERROR+", "CRITICAL"])
        self.level_filter.setMinimumWidth(96)
        self.level_filter.setToolTip("Show records at or above this severity")
        self.search = QLineEdit(self)
        self.search.setFont(control_font)
        self.search.setPlaceholderText("Search logs…")
        self.search.setClearButtonEnabled(True)
        self.pause_button = self._icon_button(self._icon_pause, "Pause logging display")
        self.clear_button = self._icon_button(":/icons/eraser.svg", "Clear displayed logs (file unaffected)")
        self.copy_button = self._icon_button(":/icons/copy.svg", "Copy visible logs")
        self.open_button = self._icon_button(":/icons/folder-open.svg", "Open application log file")

        self.tabs = QTabWidget(self)
        self.log_page = QWidget(self.tabs)
        log_layout = QVBoxLayout(self.log_page)
        log_layout.setContentsMargins(0, 6, 0, 0)
        log_layout.setSpacing(5)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(5)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.addWidget(QLabel("Level", self.log_page))
        toolbar.addWidget(self.level_filter)
        toolbar.addWidget(self.search, 1)
        for button in (self.pause_button, self.clear_button, self.copy_button, self.open_button):
            toolbar.addWidget(button)
        log_layout.addLayout(toolbar)
        self.overflow_notice = QLabel(self.log_page)
        self.overflow_notice.setStyleSheet("color: #8a4b08; padding: 0 3px;")
        self.overflow_notice.setAccessibleName("Log viewer buffer warning")
        self.overflow_notice.hide()
        log_layout.addWidget(self.overflow_notice)
        self.text = QPlainTextEdit(self.log_page)
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.text.setMaximumBlockCount(MAX_LOG_RECORDS)
        self.text.document().setDocumentMargin(10)
        self.text.setStyleSheet(
            "QPlainTextEdit { background: #ffffff; color: #1f2937; border: 1px solid #e2e8f0; "
            "selection-background-color: #dbeafe; selection-color: #0f172a; }"
        )
        self.text.setFont(font)
        self._set_log_tab_stops(font)
        self.highlighter = LogHighlighter(self.text.document())
        log_layout.addWidget(self.text, 1)
        self.tabs.addTab(self.log_page, "Logs")

        self.diagnostics_page = QWidget(self.tabs)
        diagnostics_layout = QVBoxLayout(self.diagnostics_page)
        diagnostics_layout.setContentsMargins(10, 4, 10, 8)
        diagnostics_toolbar = QHBoxLayout()
        diagnostics_toolbar.setContentsMargins(0, 0, 0, 0)
        self.run_diagnostics_button = QPushButton("Run Diagnostics", self.diagnostics_page)
        self.run_diagnostics_button.setFont(control_font)
        self.run_diagnostics_button.setObjectName("RunDiagnosticsButton")
        self.run_diagnostics_button.setToolTip("Run read-only environment diagnostics")
        self.run_diagnostics_button.setAccessibleName("Run environment diagnostics")
        diagnostics_toolbar.addWidget(self.run_diagnostics_button)
        diagnostics_toolbar.addStretch(1)
        self.copy_diagnostics_button = self._icon_button(":/icons/copy.svg", "Copy diagnostics report")
        self.copy_diagnostics_button.setParent(self.diagnostics_page)
        diagnostics_toolbar.addWidget(self.copy_diagnostics_button)
        diagnostics_layout.addLayout(diagnostics_toolbar)
        self.diagnostics_text = QPlainTextEdit(self.diagnostics_page)
        self.diagnostics_text.setReadOnly(True)
        self.diagnostics_text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.diagnostics_text.document().setDocumentMargin(10)
        self.diagnostics_text.setStyleSheet(
            "QPlainTextEdit { background: #ffffff; color: #1f2937; border: 1px solid #e2e8f0; "
            "selection-background-color: #dbeafe; selection-color: #0f172a; }"
        )
        self.diagnostics_text.setFont(font)
        self.diagnostics_highlighter = DiagnosticsHighlighter(self.diagnostics_text.document())
        diagnostics_layout.addWidget(self.diagnostics_text, 1)
        self.tabs.addTab(self.diagnostics_page, "Diagnostics")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 7)
        layout.setSpacing(6)
        layout.addWidget(self.tabs, 1)
        self.setStyleSheet(
            "QWidget { background: #f8fafc; } QComboBox, QLineEdit { background: #ffffff; "
            "border: 1px solid #cbd5e1; border-radius: 4px; padding: 4px 6px; color: #1f2937; } "
            "QPushButton#RunDiagnosticsButton { background: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe; "
            "border-radius: 4px; padding: 5px 10px; font-weight: 600; } "
            "QPushButton#RunDiagnosticsButton:hover { background: #dbeafe; } "
            "QPushButton#RunDiagnosticsButton:focus { border: 2px solid #60a5fa; }"
        )

        self.level_filter.currentTextChanged.connect(self._filter_changed)
        self.search.textChanged.connect(self._filter_changed)
        self.pause_button.clicked.connect(self._toggle_pause)
        self.clear_button.clicked.connect(self.clear_display)
        self.copy_button.clicked.connect(self.copy_visible)
        self.open_button.clicked.connect(self.open_log_file)
        self.copy_diagnostics_button.clicked.connect(self.copy_diagnostics)
        self.run_diagnostics_button.clicked.connect(self.run_diagnostics)

        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._drain)

    def _set_log_tab_stops(self, font: QFont) -> None:
        """Align timestamp, centered level, and message using logical pixels."""
        metrics = QFontMetricsF(font)
        severity_font = QFont(font)
        severity_font.setWeight(QFont.Weight.DemiBold)
        severity_metrics = QFontMetricsF(severity_font)
        timestamp_stop = metrics.horizontalAdvance("00:00:00") + metrics.horizontalAdvance("  ")
        severity_width = max(severity_metrics.horizontalAdvance(level) for level in LEVEL_COLORS)
        severity_center = timestamp_stop + severity_width / 2
        message_stop = timestamp_stop + severity_width + 14
        option = self.text.document().defaultTextOption()
        option.setTabs(
            [
                QTextOption.Tab(timestamp_stop, QTextOption.TabType.LeftTab),
                QTextOption.Tab(severity_center, QTextOption.TabType.CenterTab),
                QTextOption.Tab(message_stop, QTextOption.TabType.LeftTab),
            ]
        )
        self.text.document().setDefaultTextOption(option)

    @staticmethod
    def _icon_button(icon: str | QIcon, accessible_name: str) -> QToolButton:
        button = QToolButton()
        button.setObjectName(accessible_name.replace(" ", ""))
        button.setIcon(icon if isinstance(icon, QIcon) else QIcon(icon))
        button.setIconSize(QSize(18, 18))
        button.setFixedSize(32, 30)
        button.setAutoRaise(True)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setAccessibleName(accessible_name)
        button.setToolTip(accessible_name)
        return button

    def _matches(self, entry: LogEntry, *, level: str | None = None, query: str | None = None) -> bool:
        active_level = self.level_filter.currentText() if level is None else level
        if active_level == "CRITICAL":
            if entry.levelno != logging.CRITICAL:
                return False
        elif active_level in LEVEL_THRESHOLDS and entry.levelno < LEVEL_THRESHOLDS[active_level]:
            return False
        active_query = self.search.text().casefold() if query is None else query
        if not active_query:
            return True
        searchable = (
            f"{entry.timestamp} {entry.levelname} {entry.logger_name} {entry.message} "
            f"{entry.exception_text} {entry.stack_text}"
        ).casefold()
        return active_query in searchable

    def _append_lines(self, chunk: str) -> None:
        if not chunk:
            return
        document = self.text.document()
        cursor = QTextCursor(document)
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.beginEditBlock()
        if document.isEmpty():
            cursor.insertText(chunk)
        else:
            cursor.insertText("\n" + chunk)
        cursor.endEditBlock()

    def _update_display(
        self,
        new_entries: list[LogEntry],
        *,
        rebuild: bool,
        at_bottom: bool,
        level: str | None = None,
        query: str | None = None,
    ) -> None:
        active_level = self.level_filter.currentText() if level is None else level
        active_query = self.search.text().casefold() if query is None else query
        unfiltered = active_level == "All" and not active_query
        if rebuild:
            matches = (
                list(self._visible_entries)
                if unfiltered
                else [
                    entry
                    for entry in self._visible_entries
                    if self._matches(entry, level=active_level, query=active_query)
                ]
            )
            self.text.setPlainText("\n".join(entry.formatted_text for entry in matches))
        else:
            matches = (
                new_entries
                if unfiltered
                else [entry for entry in new_entries if self._matches(entry, level=active_level, query=active_query)]
            )
            if matches:
                self._append_lines("\n".join(entry.formatted_text for entry in matches))
        if at_bottom:
            self.text.moveCursor(QTextCursor.MoveOperation.End)

    def _drain(self) -> None:
        if self._paused:
            return
        if self.handler.latest_sequence <= self._cursor:
            return
        new_entries, dropped, latest = self.handler.snapshot_since(self._cursor)
        self._cursor = max(self._cursor, latest)
        if dropped:
            self._dropped_records += dropped
        if not new_entries:
            if dropped:
                self._show_overflow_notice()
            return
        at_bottom = self.text.verticalScrollBar().value() >= self.text.verticalScrollBar().maximum() - 1
        active_level = self.level_filter.currentText()
        active_query = self.search.text().casefold()
        filter_active = active_level != "All" or bool(active_query)
        overflowed = False
        evicted_visible_match = False
        had_prior_entries = bool(self._visible_entries)
        for entry in new_entries:
            if len(self._visible_entries) == MAX_LOG_RECORDS:
                overflowed = True
                self._dropped_records += 1
                if (
                    filter_active
                    and not evicted_visible_match
                    and self._matches(self._visible_entries[0], level=active_level, query=active_query)
                ):
                    evicted_visible_match = True
            self._visible_entries.append(entry)
        needs_rebuild = evicted_visible_match or (dropped > 0 and had_prior_entries)
        self._update_display(
            new_entries,
            rebuild=needs_rebuild,
            at_bottom=at_bottom,
            level=active_level,
            query=active_query,
        )
        if dropped or overflowed:
            self._show_overflow_notice()

    def _show_overflow_notice(self) -> None:
        self.overflow_notice.setText(
            f"Viewer buffer full: older records were dropped ({self._dropped_records:,}); file logging is unaffected."
        )
        self.overflow_notice.show()

    def _filter_changed(self, *_args) -> None:
        self._update_display([], rebuild=True, at_bottom=True)

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self.pause_button.setIcon(self._icon_play if self._paused else self._icon_pause)
        self.pause_button.setAccessibleName("Resume logging display" if self._paused else "Pause logging display")
        self.pause_button.setToolTip(self.pause_button.accessibleName())
        if self._paused:
            self._timer.stop()
        else:
            self._drain()
            if self.isVisible() and not self._updates_stopped and not self._timer.isActive():
                self._timer.start()

    def clear_display(self) -> None:
        self._visible_entries.clear()
        self._cursor = self.handler.latest_sequence
        self._dropped_records = 0
        self.overflow_notice.clear()
        self.overflow_notice.hide()
        self.text.clear()

    def copy_visible(self) -> None:
        QApplication.clipboard().setText(self.text.toPlainText())

    def copy_diagnostics(self) -> None:
        QApplication.clipboard().setText(self.diagnostics_text.toPlainText())

    def open_log_file(self) -> None:
        try:
            raw_path = getattr(self, "log_file", Path("lab_app.log"))
            path = _validate_openable_log_path(raw_path)
            if not path.is_file():
                QMessageBox.information(self, "Log File", f"Log file does not exist yet:\n{path}")
                return
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices

            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                raise OSError("The operating system declined to open the file.")
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            QMessageBox.warning(self, "Could Not Open Log File", str(error))

    def run_diagnostics(self) -> None:
        try:
            from tools.check_environment import collect_diagnostics, render_report

            report_data = collect_diagnostics(self.config_path)
            report = _gui_diagnostics_report(render_report(report_data))
        except Exception as error:
            report = f"Environment diagnostics failed: {type(error).__name__}: {error}"
            self.logger.exception("Environment diagnostics failed.")
        else:
            count = len(report_data.get("checks", []))
            self.logger.info("Environment diagnostics completed; %d checks. See Diagnostics tab.", count)
        self.diagnostics_text.setPlainText(report)
        self.tabs.setCurrentWidget(self.diagnostics_page)

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._updates_stopped and not self._paused:
            self._drain()
            if not self._timer.isActive():
                self._timer.start()

    @override
    def hideEvent(self, event: QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        self._timer.stop()
        super().closeEvent(event)

    def stop_updates(self) -> None:
        """Stop GUI polling when the owning main window finishes closing."""
        self._updates_stopped = True
        self._timer.stop()

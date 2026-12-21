"""Bounded logging bridge and polished dockable log console with viewport-only highlighting."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar, override

from PySide6 import QtGui, QtWidgets
from PySide6.QtCore import QSize, Qt, QTimer

from logic.log_buffer import (
    ALLOWED_LOG_OPEN_SUFFIXES,
    LEVEL_COLORS,
    LEVEL_THRESHOLDS,
    MAX_LOG_RECORDS,
    BoundedLogHandler,
    LogEntry,
    LogFilterBuffer,
    trim_cli_diagnostics_report,
    validate_openable_log_path,
)
from logic.log_buffer import install_log_handler as _install_log_handler
from ui.typography import make_font

__all__ = [
    "ALLOWED_LOG_OPEN_SUFFIXES",
    "LEVEL_COLORS",
    "LEVEL_THRESHOLDS",
    "MAX_LOG_RECORDS",
    "BoundedLogHandler",
    "DiagnosticsHighlighter",
    "LogConsole",
    "LogEntry",
    "LogFilterBuffer",
    "LogHighlighter",
    "install_log_handler",
    "trim_cli_diagnostics_report",
    "validate_openable_log_path",
]

_validate_openable_log_path = validate_openable_log_path
_gui_diagnostics_report = trim_cli_diagnostics_report
_LOG_EDITOR_STYLE = (
    "QPlainTextEdit { background: #ffffff; color: #1f2937; border: 1px solid #e2e8f0; "
    "selection-background-color: #dbeafe; selection-color: #0f172a; }"
)
_CONSOLE_STYLE = (
    "QWidget { background: #f8fafc; } QComboBox, QLineEdit { background: #ffffff; "
    "border: 1px solid #cbd5e1; border-radius: 4px; padding: 4px 6px; color: #1f2937; } "
    "QPushButton#RunDiagnosticsButton { background: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe; "
    "border-radius: 4px; padding: 5px 10px; font-weight: 600; } "
    "QPushButton#RunDiagnosticsButton:hover { background: #dbeafe; } "
    "QPushButton#RunDiagnosticsButton:focus { border: 2px solid #60a5fa; }"
)


def install_log_handler(logger: logging.Logger | None = None, *, max_records: int | None = None) -> BoundedLogHandler:
    """Install one retained bridge on LabApp sharing ``logic.log_buffer``'s registry."""
    return _install_log_handler(logger, max_records=MAX_LOG_RECORDS if max_records is None else max_records)


def _is_traceback_continuation(text: str) -> bool:
    return "Traceback (most recent call last):" in text or text.lstrip("\t ").startswith(('File "', "^", "~"))


def _format_entries_chunk(entries: Sequence[LogEntry]) -> str:
    return "\n".join(
        f"{e.timestamp}\t\t{e.levelname}\t{e.message}"
        if (not e.exception_text and not e.stack_text and e.message.isprintable())
        else e.formatted_text
        for e in entries
    )


def _configure_log_editor(editor: QtWidgets.QPlainTextEdit, font: QtGui.QFont, *, max_blocks: int = 0) -> None:
    editor.setReadOnly(True)
    editor.setUndoRedoEnabled(False)
    editor.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.WidgetWidth)
    if max_blocks > 0:
        editor.setMaximumBlockCount(max_blocks)
    editor.document().setDocumentMargin(10)
    editor.setStyleSheet(_LOG_EDITOR_STYLE)
    editor.setFont(font)


class LogHighlighter(QtGui.QSyntaxHighlighter):
    """Apply restrained metadata and severity colors to plain log text."""

    def __init__(self, document) -> None:
        super().__init__(document)
        self.timestamp_format = self.make_format("#64748b")
        self.message_format = self.make_format("#1f2937")
        self.traceback_format = self.make_format("#64748b")
        self.severity_formats = {name: self.make_format(color, bold=True) for name, color in LEVEL_COLORS.items()}

    @staticmethod
    def make_format(color: str, *, bold: bool = False) -> QtGui.QTextCharFormat:
        fmt = QtGui.QTextCharFormat()
        fmt.setForeground(QtGui.QColor(color))
        if bold:
            fmt.setFontWeight(QtGui.QFont.Weight.DemiBold)
        return fmt

    @override
    def highlightBlock(self, text: str) -> None:
        if text.startswith("\t\t\t"):
            fmt = self.traceback_format if _is_traceback_continuation(text) else self.message_format
            self.setFormat(0, len(text), fmt)
            return
        first = text.find("\t")
        second = text.find("\t", first + 1) if first >= 0 else -1
        third = text.find("\t", second + 1) if second >= 0 else -1
        if first < 0 or second < 0 or third < 0:
            self.setFormat(0, len(text), self.message_format)
            return
        self.setFormat(0, first, self.timestamp_format)
        sev_fmt = self.severity_formats.get(text[second + 1 : third].strip(), self.message_format)
        self.setFormat(second + 1, third - second - 1, sev_fmt)
        self.setFormat(third + 1, len(text) - third - 1, self.message_format)


class _ViewportLogPlainTextEdit(QtWidgets.QPlainTextEdit):
    """QPlainTextEdit applying log colors strictly to visible blocks via ExtraSelection."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._ts_fmt = LogHighlighter.make_format("#64748b")
        self._tb_fmt = LogHighlighter.make_format("#64748b")
        self._sev_fmts = {n: LogHighlighter.make_format(c, bold=True) for n, c in LEVEL_COLORS.items()}
        self._in_bulk_update = False
        self._last_highlight_key: tuple[int, int, int] | None = None

    def set_bulk_updating(self, active: bool) -> None:
        self._in_bulk_update = active

    @staticmethod
    def _make_sel(
        doc: QtGui.QTextDocument, start: int, end: int, fmt: QtGui.QTextCharFormat
    ) -> QtWidgets.QTextEdit.ExtraSelection:
        sel, cur = QtWidgets.QTextEdit.ExtraSelection(), QtGui.QTextCursor(doc)
        cur.setPosition(start)
        cur.setPosition(end, QtGui.QTextCursor.MoveMode.KeepAnchor)
        sel.cursor, sel.format = cur, fmt
        return sel

    def _append_block_selections(
        self, doc: QtGui.QTextDocument, block: QtGui.QTextBlock, out: list[QtWidgets.QTextEdit.ExtraSelection]
    ) -> None:
        text = block.text()
        if not text:
            return
        pos = block.position()
        if text.startswith("\t\t\t"):
            if _is_traceback_continuation(text):
                out.append(self._make_sel(doc, pos, pos + len(text), self._tb_fmt))
            return
        first = text.find("\t")
        second = text.find("\t", first + 1) if first >= 0 else -1
        third = text.find("\t", second + 1) if second >= 0 else -1
        if first < 0 or second < 0 or third < 0:
            return
        out.append(self._make_sel(doc, pos, pos + first, self._ts_fmt))
        if (sev_fmt := self._sev_fmts.get(text[second + 1 : third].strip())) is not None:
            out.append(self._make_sel(doc, pos + second + 1, pos + third, sev_fmt))

    def refresh_visible_highlighting(self, *, force: bool = False) -> None:
        if self._in_bulk_update:
            return
        first_block = self.firstVisibleBlock()
        if not first_block.isValid():
            if self._last_highlight_key is not None:
                self._last_highlight_key = None
                self.setExtraSelections([])
            return
        max_blocks = max(25, (self.viewport().height() // max(1, self.fontMetrics().lineSpacing())) + 8)
        doc = self.document()
        key = (first_block.blockNumber(), max_blocks, doc.revision())
        if not force and key == self._last_highlight_key:
            return
        self._last_highlight_key = key
        selections: list[QtWidgets.QTextEdit.ExtraSelection] = []
        block, rendered = first_block, 0
        while block.isValid() and rendered < max_blocks:
            if block.isVisible():
                self._append_block_selections(doc, block, selections)
                rendered += 1
            block = block.next()
        self.setExtraSelections(selections)

    @override
    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        if dy != 0 and not self._in_bulk_update:
            self.refresh_visible_highlighting()

    @override
    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        super().resizeEvent(event)
        if not self._in_bulk_update:
            self.refresh_visible_highlighting()


class DiagnosticsHighlighter(QtGui.QSyntaxHighlighter):
    """Color status tags in the static diagnostics report without altering it."""

    COLORS: ClassVar[dict[str, str]] = {
        "OK": "#166534",
        "MISSING_OPTIONAL": "#64748b",
        "MISCONFIGURED": "#b42318",
        "NOT_CHECKED": "#a34f08",
    }

    def __init__(self, document) -> None:
        super().__init__(document)
        self.formats = {status: LogHighlighter.make_format(color, bold=True) for status, color in self.COLORS.items()}
        self.heading_format = LogHighlighter.make_format("#334155", bold=True)
        self.rule_format = LogHighlighter.make_format("#cbd5e1")

    @override
    def highlightBlock(self, text: str) -> None:
        stripped = text.strip()
        if stripped and set(stripped) == {"-"}:
            self.setFormat(0, len(text), self.rule_format)
            return
        if text.startswith("[") and (end := text.find("]")) > 0 and (status := text[1:end]) in self.formats:
            self.setFormat(0, end + 1, self.formats[status])
            return
        nxt = self.currentBlock().next()
        if text and nxt.isValid() and nxt.text().strip() and set(nxt.text().strip()) == {"-"}:
            self.setFormat(0, len(text), self.heading_format)


class LogConsole(QtWidgets.QWidget):
    """Compact light log viewer with a separate environment diagnostics tab."""

    def __init__(self, logger: logging.Logger | None = None, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        capacity = MAX_LOG_RECORDS
        self.logger = logger or logging.getLogger("LabApp")
        self.handler = install_log_handler(self.logger, max_records=capacity)
        self.log_file: Path = Path("lab_app.log")
        self.config_path: Path | None = None
        self._cursor, self._paused, self._updates_stopped = 0, False, False
        self._filter_buffer = LogFilterBuffer(max_records=capacity)
        self._visible_entries: deque[LogEntry] = self._filter_buffer.entries
        self._icon_pause, self._icon_play = QtGui.QIcon("icons:pause.svg"), QtGui.QIcon("icons:play.svg")

        font, control_font = make_font("sans", 10), make_font("sans", 10, QtGui.QFont.Weight.Medium)
        self.setFont(font)
        self.tabs = QtWidgets.QTabWidget(self)
        self._build_log_tab(font, control_font, capacity)
        self._build_diagnostics_tab(font, control_font)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 7)
        layout.setSpacing(6)
        layout.addWidget(self.tabs, 1)
        self.setStyleSheet(_CONSOLE_STYLE)

        self.level_filter.currentTextChanged.connect(self._filter_changed)
        self.search.textChanged.connect(self._filter_changed)
        self.wrap_lines_checkbox.toggled.connect(self._on_wrap_lines_toggled)
        self.pause_button.clicked.connect(self._toggle_pause)
        self.clear_button.clicked.connect(self.clear_display)
        self.copy_button.clicked.connect(self.copy_visible)
        self.open_button.clicked.connect(self.open_log_file)
        self.copy_diagnostics_button.clicked.connect(self.copy_diagnostics)
        self.run_diagnostics_button.clicked.connect(self.run_diagnostics)

        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._drain)

    def _build_log_tab(self, font: QtGui.QFont, control_font: QtGui.QFont, capacity: int) -> None:
        self.level_filter = QtWidgets.QComboBox(self)
        self.level_filter.setFont(control_font)
        self.level_filter.addItems(["All", "INFO+", "WARNING+", "ERROR+", "CRITICAL"])
        self.level_filter.setMinimumWidth(96)
        self.level_filter.setToolTip("Show records at or above this severity")
        self.search = QtWidgets.QLineEdit(self)
        self.search.setFont(control_font)
        self.search.setPlaceholderText("Search logs…")
        self.search.setClearButtonEnabled(True)
        self.wrap_lines_checkbox = QtWidgets.QCheckBox("Wrap lines", self)
        self.wrap_lines_checkbox.setFont(control_font)
        self.wrap_lines_checkbox.setChecked(True)
        self.wrap_lines_checkbox.setToolTip("Wrap long log lines to fit the viewer width")
        self.pause_button = self._icon_button(self._icon_pause, "Pause logging display")
        self.clear_button = self._icon_button("icons:eraser.svg", "Clear displayed logs (file unaffected)")
        self.copy_button = self._icon_button("icons:copy.svg", "Copy visible logs")
        self.open_button = self._icon_button("icons:folder-open.svg", "Open application log file")

        self.log_page = QtWidgets.QWidget(self.tabs)
        log_layout = QtWidgets.QVBoxLayout(self.log_page)
        log_layout.setContentsMargins(0, 6, 0, 0)
        log_layout.setSpacing(5)
        toolbar = QtWidgets.QHBoxLayout()
        toolbar.setSpacing(5)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.addWidget(QtWidgets.QLabel("Level", self.log_page))
        toolbar.addWidget(self.level_filter)
        toolbar.addWidget(self.search, 1)
        for w in (self.wrap_lines_checkbox, self.pause_button, self.clear_button, self.copy_button, self.open_button):
            toolbar.addWidget(w)
        log_layout.addLayout(toolbar)

        self.overflow_notice = QtWidgets.QLabel(self.log_page)
        self.overflow_notice.setStyleSheet("color: #8a4b08; padding: 0 3px;")
        self.overflow_notice.setAccessibleName("Log viewer buffer warning")
        self.overflow_notice.hide()
        log_layout.addWidget(self.overflow_notice)

        self.text = _ViewportLogPlainTextEdit(self.log_page)
        _configure_log_editor(self.text, font, max_blocks=capacity)
        self._set_log_tab_stops(font)
        log_layout.addWidget(self.text, 1)
        self.tabs.addTab(self.log_page, "Logs")

    def _build_diagnostics_tab(self, font: QtGui.QFont, control_font: QtGui.QFont) -> None:
        self.diagnostics_page = QtWidgets.QWidget(self.tabs)
        diag_layout = QtWidgets.QVBoxLayout(self.diagnostics_page)
        diag_layout.setContentsMargins(10, 4, 10, 8)
        toolbar = QtWidgets.QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        self.run_diagnostics_button = QtWidgets.QPushButton("Run Diagnostics", self.diagnostics_page)
        self.run_diagnostics_button.setFont(control_font)
        self.run_diagnostics_button.setObjectName("RunDiagnosticsButton")
        self.run_diagnostics_button.setToolTip("Run read-only environment diagnostics")
        self.run_diagnostics_button.setAccessibleName("Run environment diagnostics")
        toolbar.addWidget(self.run_diagnostics_button)
        toolbar.addStretch(1)
        self.copy_diagnostics_button = self._icon_button("icons:copy.svg", "Copy diagnostics report")
        self.copy_diagnostics_button.setParent(self.diagnostics_page)
        toolbar.addWidget(self.copy_diagnostics_button)
        diag_layout.addLayout(toolbar)
        self.diagnostics_text = QtWidgets.QPlainTextEdit(self.diagnostics_page)
        _configure_log_editor(self.diagnostics_text, font)
        self.diagnostics_highlighter = DiagnosticsHighlighter(self.diagnostics_text.document())
        diag_layout.addWidget(self.diagnostics_text, 1)
        self.tabs.addTab(self.diagnostics_page, "Diagnostics")

    def _set_log_tab_stops(self, font: QtGui.QFont) -> None:
        metrics, sev_font = QtGui.QFontMetricsF(font), QtGui.QFont(font)
        sev_font.setWeight(QtGui.QFont.Weight.DemiBold)
        ts_stop = metrics.horizontalAdvance("00:00:00") + metrics.horizontalAdvance("  ")
        sev_w = max(QtGui.QFontMetricsF(sev_font).horizontalAdvance(level) for level in LEVEL_COLORS)
        opt = self.text.document().defaultTextOption()
        t, tt = QtGui.QTextOption.Tab, QtGui.QTextOption.TabType
        opt.setTabs([t(ts_stop, tt.LeftTab), t(ts_stop + sev_w / 2, tt.CenterTab), t(ts_stop + sev_w + 14, tt.LeftTab)])
        self.text.document().setDefaultTextOption(opt)

    @staticmethod
    def _icon_button(icon: str | QtGui.QIcon, accessible_name: str) -> QtWidgets.QToolButton:
        btn = QtWidgets.QToolButton()
        btn.setObjectName(accessible_name.replace(" ", ""))
        btn.setIcon(icon if isinstance(icon, QtGui.QIcon) else QtGui.QIcon(icon))
        btn.setIconSize(QSize(18, 18))
        btn.setFixedSize(32, 30)
        btn.setAutoRaise(True)
        btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        btn.setAccessibleName(accessible_name)
        btn.setToolTip(accessible_name)
        return btn

    def _on_wrap_lines_toggled(self, checked: bool) -> None:
        modes = QtWidgets.QPlainTextEdit.LineWrapMode
        self.text.setLineWrapMode(modes.WidgetWidth if checked else modes.NoWrap)
        self.text.refresh_visible_highlighting(force=True)

    @property
    def _dropped_records(self) -> int:
        return self._filter_buffer.dropped_records

    @_dropped_records.setter
    def _dropped_records(self, value: int) -> None:
        if value == 0 and not self._visible_entries:
            self._filter_buffer.clear()
            return
        raise ValueError("_dropped_records may only be reset to 0 after clearing displayed entries.")

    def _matches(self, entry: LogEntry, *, level: str | None = None, query: str | None = None) -> bool:
        lv = self.level_filter.currentText() if level is None else level
        return LogFilterBuffer.matches(entry, level=lv, query=self.search.text() if query is None else query)

    def _append_lines(self, chunk: str) -> None:
        if not chunk:
            return
        doc = self.text.document()
        cursor = QtGui.QTextCursor(doc)
        cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
        cursor.beginEditBlock()
        cursor.insertText(chunk if doc.isEmpty() else "\n" + chunk)
        cursor.endEditBlock()

    def _update_display(self, entries: Sequence[LogEntry], *, rebuild: bool, at_bottom: bool) -> None:
        self.text.setUpdatesEnabled(False)
        self.text.set_bulk_updating(True)
        try:
            if rebuild:
                self.text.setPlainText(_format_entries_chunk(entries))
            elif entries:
                self._append_lines(_format_entries_chunk(entries))
            if at_bottom:
                self.text.moveCursor(QtGui.QTextCursor.MoveOperation.End)
            self.text.set_bulk_updating(False)
            self.text.refresh_visible_highlighting()
        finally:
            self.text.set_bulk_updating(False)
            self.text.setUpdatesEnabled(True)

    def _drain(self) -> None:
        if self._paused or self.handler.latest_sequence <= self._cursor:
            return
        new_entries, dropped, latest = self.handler.snapshot_since(self._cursor)
        self._cursor = max(self._cursor, latest)
        lv, q = self.level_filter.currentText(), self.search.text()
        update = self._filter_buffer.ingest(new_entries, dropped=dropped, level=lv, query=q)
        if not new_entries:
            if update.overflowed:
                self._show_overflow_notice()
            return
        bar = self.text.verticalScrollBar()
        self._update_display(update.entries, rebuild=update.rebuild, at_bottom=bar.value() >= bar.maximum() - 1)
        if update.overflowed:
            self._show_overflow_notice()

    def _show_overflow_notice(self) -> None:
        self.overflow_notice.setText(self._filter_buffer.overflow_notice_text())
        self.overflow_notice.show()

    def _filter_changed(self, *_args: object) -> None:
        matches = self._filter_buffer.filter_entries(level=self.level_filter.currentText(), query=self.search.text())
        self._update_display(matches, rebuild=True, at_bottom=True)

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self.pause_button.setIcon(self._icon_play if self._paused else self._icon_pause)
        label = "Resume logging display" if self._paused else "Pause logging display"
        self.pause_button.setAccessibleName(label)
        self.pause_button.setToolTip(label)
        if self._paused:
            self._timer.stop()
        else:
            self._drain()
            if self.isVisible() and not self._updates_stopped and not self._timer.isActive():
                self._timer.start()

    def clear_display(self) -> None:
        self._filter_buffer.clear()
        self._cursor = self.handler.latest_sequence
        self.overflow_notice.clear()
        self.overflow_notice.hide()
        self.text.clear()
        self.text.refresh_visible_highlighting()

    def copy_visible(self) -> None:
        QtWidgets.QApplication.clipboard().setText(self.text.toPlainText())

    def copy_diagnostics(self) -> None:
        QtWidgets.QApplication.clipboard().setText(self.diagnostics_text.toPlainText())

    def open_log_file(self) -> None:
        try:
            path = _validate_openable_log_path(getattr(self, "log_file", Path("lab_app.log")))
            if not path.is_file():
                QtWidgets.QMessageBox.information(self, "Log File", f"Log file does not exist yet:\n{path}")
                return
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices

            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                raise OSError("The operating system declined to open the file.")
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            QtWidgets.QMessageBox.warning(self, "Could Not Open Log File", str(error))

    def run_diagnostics(self) -> None:
        try:
            from logic.environment_diagnostics import collect_diagnostics, render_report

            report_data = collect_diagnostics(self.config_path)
            report = _gui_diagnostics_report(render_report(report_data))
        except Exception as error:
            report = f"Environment diagnostics failed: {type(error).__name__}: {error}"
            self.logger.exception("Environment diagnostics failed.")
        else:
            n_checks = len(report_data.get("checks", []))
            self.logger.info("Environment diagnostics completed; %d checks. See Diagnostics tab.", n_checks)
        self.diagnostics_text.setPlainText(report)
        self.tabs.setCurrentWidget(self.diagnostics_page)

    @override
    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        if not self._updates_stopped and not self._paused:
            self._drain()
            if not self._timer.isActive():
                self._timer.start()

    @override
    def hideEvent(self, event: QtGui.QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)

    @override
    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        self._timer.stop()
        super().closeEvent(event)

    def stop_updates(self) -> None:
        self._updates_stopped = True
        self._timer.stop()

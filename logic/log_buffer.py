"""Pure-Python bounded log ring, filter buffer, and log-file path validation.

Zero Qt or UI dependencies. Uses a lock-protected 1-second ``strftime`` cache
in :meth:`BoundedLogHandler.emit` and preserves the zero-``casefold`` empty
search fast path in :class:`LogFilterBuffer`.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, override

MAX_LOG_RECORDS = 5000
_handler_lock = threading.Lock()
_handlers: dict[str, BoundedLogHandler] = {}

LEVEL_COLORS: dict[str, str] = {
    "DEBUG": "#64748b",
    "INFO": "#1d4ed8",
    "WARNING": "#a34f08",
    "ERROR": "#b42318",
    "CRITICAL": "#7f1d1d",
}
LEVEL_THRESHOLDS: dict[str, int] = {
    "INFO+": logging.INFO,
    "WARNING+": logging.WARNING,
    "ERROR+": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
ALLOWED_LOG_OPEN_SUFFIXES: frozenset[str] = frozenset({".log", ".txt"})

_CLI_REPORT_TITLE = "IOPanel environment diagnostics"
_CLI_REPORT_DISCLAIMER = "Static diagnostics do not qualify physical hardware."


def validate_openable_log_path(path: str | Path) -> Path:
    """Validate that a configured log path resolves to a safe plain-text log file."""
    if not isinstance(path, (str, Path)):
        raise TypeError("Log file path must be a valid filesystem path.")
    raw_text = str(path).strip()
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


def trim_cli_diagnostics_report(report: str) -> str:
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


class LogEntry(NamedTuple):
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
        self._append_entry = self._entries.append
        self._sequence = 0
        self._data_lock = threading.Lock()
        self._formatter = logging.Formatter()
        self._cached_second: int | None = None
        self._cached_timestamp: str = ""

    @override
    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.msg if (not record.args and type(record.msg) is str) else record.getMessage()
            exception_text = self._formatter.formatException(record.exc_info) if record.exc_info else ""
            stack_text = self._formatter.formatStack(record.stack_info) if record.stack_info else ""
            with self._data_lock:
                sec = int(record.created)
                if sec != self._cached_second:
                    self._cached_timestamp = time.strftime("%H:%M:%S", time.localtime(sec))
                    self._cached_second = sec
                seq = self._sequence + 1
                self._sequence = seq
                self._append_entry(
                    LogEntry(
                        seq,
                        self._cached_timestamp,
                        record.levelno,
                        record.levelname,
                        record.name,
                        message,
                        exception_text,
                        stack_text,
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


def install_log_handler(
    logger: logging.Logger | None = None,
    *,
    max_records: int | Callable[[], int] = MAX_LOG_RECORDS,
) -> BoundedLogHandler:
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
        capacity = int(max_records) if isinstance(max_records, int) else int(max_records())
        handler = BoundedLogHandler(capacity=capacity)
        target.addHandler(handler)
        _handlers[target.name] = handler
        return handler


@dataclass(frozen=True, slots=True)
class LogFilterUpdate:
    """Incremental or rebuild display update produced by :meth:`LogFilterBuffer.ingest`."""

    entries: tuple[LogEntry, ...]
    rebuild: bool
    overflowed: bool
    dropped_records: int


class LogFilterBuffer:
    """Bounded pure-Python viewer ring with zero-casefold empty-query filtering."""

    def __init__(self, max_records: int = MAX_LOG_RECORDS) -> None:
        if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records <= 0:
            raise ValueError("max_records must be a positive integer.")
        self._capacity = max_records
        self._entries: deque[LogEntry] = deque(maxlen=max_records)
        self._dropped_records = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def entries(self) -> deque[LogEntry]:
        return self._entries

    @property
    def dropped_records(self) -> int:
        return self._dropped_records

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        self._entries.clear()
        self._dropped_records = 0

    def overflow_notice_text(self) -> str:
        return (
            f"Viewer buffer full: older records were dropped ({self._dropped_records:,}); file logging is unaffected."
        )

    @staticmethod
    def matches(entry: LogEntry, *, level: str = "All", query: str = "") -> bool:
        """Return True if ``entry`` satisfies the severity threshold and search query.

        When ``query`` is empty, returns without calling ``casefold()`` on any
        field of ``entry``.
        """
        if level == "CRITICAL":
            if entry.levelno != logging.CRITICAL:
                return False
        elif level in LEVEL_THRESHOLDS and entry.levelno < LEVEL_THRESHOLDS[level]:
            return False
        if not query:
            return True
        folded_query = query.casefold()
        searchable = (
            f"{entry.timestamp} {entry.levelname} {entry.logger_name} {entry.message} "
            f"{entry.exception_text} {entry.stack_text}"
        ).casefold()
        return folded_query in searchable

    def filter_entries(
        self,
        entries: Iterable[LogEntry] | None = None,
        *,
        level: str = "All",
        query: str = "",
    ) -> list[LogEntry]:
        """Return matching entries from ``entries`` (defaulting to the buffered ring)."""
        source = self._entries if entries is None else entries
        if level == "All" and not query:
            return list(source)
        folded_query = query.casefold() if query else ""
        return [entry for entry in source if self.matches(entry, level=level, query=folded_query)]

    def ingest(
        self,
        new_entries: Sequence[LogEntry],
        *,
        dropped: int = 0,
        level: str = "All",
        query: str = "",
    ) -> LogFilterUpdate:
        """Append ``new_entries``, track evictions/drops, and determine incremental vs rebuild display."""
        if dropped > 0:
            self._dropped_records += dropped
        if not new_entries:
            return LogFilterUpdate((), False, dropped > 0, self._dropped_records)

        folded_query = query.casefold() if query else ""
        filter_active = level != "All" or bool(folded_query)
        overflowed = dropped > 0
        evicted_visible_match = False
        had_prior_entries = bool(self._entries)
        for entry in new_entries:
            if len(self._entries) == self._capacity:
                overflowed = True
                self._dropped_records += 1
                if (
                    filter_active
                    and not evicted_visible_match
                    and self.matches(self._entries[0], level=level, query=folded_query)
                ):
                    evicted_visible_match = True
            self._entries.append(entry)

        needs_rebuild = evicted_visible_match or (dropped > 0 and had_prior_entries)
        display_source: Iterable[LogEntry] = self._entries if needs_rebuild else new_entries
        matched = tuple(self.filter_entries(display_source, level=level, query=folded_query))
        return LogFilterUpdate(matched, needs_rebuild, overflowed, self._dropped_records)

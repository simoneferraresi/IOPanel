"""Pure zero-Qt tests for logic.log_buffer (ring handler, strftime cache, filter buffer, path validation)."""

from __future__ import annotations

import itertools
import logging
import threading
import time
from pathlib import Path

import pytest

from logic.log_buffer import (
    ALLOWED_LOG_OPEN_SUFFIXES,
    LEVEL_COLORS,
    LEVEL_THRESHOLDS,
    MAX_LOG_RECORDS,
    BoundedLogHandler,
    LogEntry,
    LogFilterBuffer,
    install_log_handler,
    trim_cli_diagnostics_report,
    validate_openable_log_path,
)

_LOGGER_SEQ = itertools.count(1)
_LEVELS = (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL)


def _make_logger(name: str, *handlers: logging.Handler) -> logging.Logger:
    logger = logging.Logger(name)  # noqa: LOG001
    logger.setLevel(logging.DEBUG)
    for handler in handlers:
        logger.addHandler(handler)
    return logger


def _make_record(name: str, level: int, msg: str, created: float) -> logging.LogRecord:
    record = logging.LogRecord(name, level, __file__, 1, msg, (), None)
    record.created = created
    return record


def test_bounded_handler_formats_levels_and_tracebacks() -> None:
    handler = BoundedLogHandler(capacity=3)
    logger = _make_logger("LabApp.test.pure", handler)
    for level in _LEVELS[1:]:
        logger.log(level, "message %s", level)
    try:
        raise ValueError("trace detail")
    except ValueError:
        logger.exception("operation failed")
    entries, latest = handler.snapshot()
    last = entries[-1]
    assert latest == 5 and len(entries) == 3
    assert last.levelno == logging.ERROR and last.levelname == "ERROR" and last.logger_name == "LabApp.test.pure"
    assert last.timestamp and "operation failed" in last.text and "Traceback" in last.text
    assert "ValueError: trace detail" in last.text
    assert LEVEL_COLORS["DEBUG"] == "#64748b" and LEVEL_COLORS["WARNING"] != LEVEL_COLORS["ERROR"]
    assert LEVEL_THRESHOLDS["ERROR+"] == logging.ERROR and MAX_LOG_RECORDS == 5000


def test_handler_installed_only_once_and_supports_dynamic_capacity() -> None:
    suffix = next(_LOGGER_SEQ)
    logger = _make_logger(f"LabApp.test.once.pure.{suffix}")
    first = install_log_handler(logger)
    assert install_log_handler(logger) is first and logger.handlers.count(first) == 1

    capped_logger = _make_logger(f"LabApp.test.capped.pure.{suffix}")
    capped = install_log_handler(capped_logger, max_records=lambda: 25)
    assert capped.capacity == 25 and install_log_handler(capped_logger, max_records=100) is capped


def test_console_handler_does_not_interfere_with_file_logging(tmp_path: Path) -> None:
    log_path = tmp_path / "application.log"
    fh, bridge = logging.FileHandler(log_path, encoding="utf-8"), BoundedLogHandler()
    _make_logger("LabApp.test.file.pure", fh, bridge).error("file remains authoritative")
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
def test_log_record_format_columns_and_hidden_source(name: str, level: int, msg: str, expected_prefix: str) -> None:
    handler = BoundedLogHandler()
    _make_logger(name, handler).log(level, msg)
    entry = handler.snapshot()[0][0]
    assert entry.logger_name == name and entry.formatted_text.startswith(f"{entry.timestamp}\t\t{expected_prefix}")
    assert "\t\t\t" in entry.formatted_text and name not in entry.formatted_text
    assert " | " in msg or " | " not in entry.formatted_text


def test_log_entry_is_immutable_namedtuple_without_instance_dict() -> None:
    entry = LogEntry(
        sequence=1,
        timestamp="12:34:56",
        levelno=logging.INFO,
        levelname="INFO",
        logger_name="LabApp.slots",
        message="hello",
    )
    assert isinstance(entry, tuple)
    assert not hasattr(entry, "__dict__")
    with pytest.raises(AttributeError):
        entry.message = "mutated"  # type: ignore[misc]


def test_bounded_handler_one_second_strftime_cache_and_snapshot_since(monkeypatch: pytest.MonkeyPatch) -> None:
    strftime_calls = 0
    original_strftime = time.strftime

    def counted_strftime(fmt: str, t=None) -> str:
        nonlocal strftime_calls
        strftime_calls += 1
        return original_strftime(fmt, t) if t is not None else original_strftime(fmt)

    monkeypatch.setattr(time, "strftime", counted_strftime)

    handler = BoundedLogHandler(capacity=4)
    base_sec = 1_700_000_000
    handler.emit(_make_record("LabApp.cache", logging.INFO, "m1", base_sec + 0.05))
    handler.emit(_make_record("LabApp.cache", logging.INFO, "m2", base_sec + 0.50))
    handler.emit(_make_record("LabApp.cache", logging.INFO, "m3", base_sec + 0.99))
    assert strftime_calls == 1

    handler.emit(_make_record("LabApp.cache", logging.INFO, "m4", base_sec + 1.01))
    assert strftime_calls == 2

    entries, latest = handler.snapshot()
    assert latest == 4 and len(entries) == 4
    expected_s0 = original_strftime("%H:%M:%S", time.localtime(base_sec))
    expected_s1 = original_strftime("%H:%M:%S", time.localtime(base_sec + 1))
    assert [e.timestamp for e in entries] == [expected_s0, expected_s0, expected_s0, expected_s1]

    # Incremental snapshot_since and overflow drop accounting.
    assert handler.snapshot_since(4) == ([], 0, 4)
    inc, dropped, seq = handler.snapshot_since(2)
    assert [e.sequence for e in inc] == [3, 4] and dropped == 0 and seq == 4

    handler.emit(_make_record("LabApp.cache", logging.INFO, "m5", base_sec + 1.50))
    handler.emit(_make_record("LabApp.cache", logging.INFO, "m6", base_sec + 1.90))
    assert strftime_calls == 2
    overflow_entries, dropped_count, latest_seq = handler.snapshot_since(1)
    assert [e.sequence for e in overflow_entries] == [3, 4, 5, 6]
    assert dropped_count == 1 and latest_seq == 6


def test_concurrent_burst_keeps_only_recent_bounded_records() -> None:
    handler = BoundedLogHandler(capacity=50)
    logger = _make_logger("LabApp.test.burst.pure", handler)
    workers = [
        threading.Thread(target=lambda s=w * 50: [logger.log(_LEVELS[i % 5], "record %d", s + i) for i in range(50)])
        for w in range(4)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=5)
        assert not worker.is_alive()
    entries, total = handler.snapshot()
    assert total == 200 and len(entries) == 50 and entries[0].sequence == 151 and entries[-1].sequence == 200
    assert {entry.levelname for entry in entries} == {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def test_log_filter_buffer_empty_query_skips_casefold_and_tracks_eviction() -> None:
    class _ForbiddenCasefoldStr(str):
        def casefold(self) -> str:
            raise AssertionError("Empty search query must not casefold log fields")

    entry_warn = LogEntry(
        sequence=1,
        timestamp="12:00:00",
        levelno=logging.WARNING,
        levelname="WARNING",
        logger_name="LabApp.fast",
        message=_ForbiddenCasefoldStr("fast path probe"),
    )
    assert LogFilterBuffer.matches(entry_warn, level="All", query="") is True
    assert LogFilterBuffer.matches(entry_warn, level="WARNING+", query="") is True
    assert LogFilterBuffer.matches(entry_warn, level="ERROR+", query="") is False
    assert LogFilterBuffer.matches(entry_warn, level="CRITICAL", query="") is False

    entry_err = LogEntry(
        sequence=2,
        timestamp="12:00:01",
        levelno=logging.ERROR,
        levelname="ERROR",
        logger_name="LabApp.fast",
        message="detector saturation",
        exception_text="ValueError: overflow",
    )
    assert LogFilterBuffer.matches(entry_err, level="ERROR+", query="VALUEERROR") is True
    assert LogFilterBuffer.matches(entry_err, level="ERROR+", query="nonexistent") is False
    assert LogFilterBuffer.matches(entry_err, level="CRITICAL", query="VALUEERROR") is False

    buf = LogFilterBuffer(max_records=3)
    assert buf.capacity == 3 and len(buf) == 0 and buf.dropped_records == 0
    with pytest.raises(ValueError):
        LogFilterBuffer(max_records=0)
    with pytest.raises(ValueError):
        LogFilterBuffer(max_records=True)  # type: ignore[arg-type]

    seed = [
        LogEntry(1, "12:00:00", logging.ERROR, "ERROR", "LabApp", "first error"),
        LogEntry(2, "12:00:01", logging.INFO, "INFO", "LabApp", "info 2"),
        LogEntry(3, "12:00:02", logging.INFO, "INFO", "LabApp", "info 3"),
    ]
    u1 = buf.ingest(seed, level="All", query="")
    assert len(u1.entries) == 3 and not u1.rebuild and not u1.overflowed and u1.dropped_records == 0

    # Under ERROR+ filter, evicting a matching ERROR entry must trigger rebuild.
    u2 = buf.ingest([LogEntry(4, "12:00:03", logging.ERROR, "ERROR", "LabApp", "second error")], level="ERROR+")
    assert u2.rebuild is True and u2.overflowed is True and u2.dropped_records == 1
    assert [e.sequence for e in u2.entries] == [4]
    assert "older records were dropped (1)" in buf.overflow_notice_text()

    # Evicting a non-matching INFO entry under ERROR+ skips rebuild and appends incrementally.
    u3 = buf.ingest([LogEntry(5, "12:00:04", logging.ERROR, "ERROR", "LabApp", "third error")], level="ERROR+")
    assert u3.rebuild is False and u3.overflowed is True and u3.dropped_records == 2
    assert [e.sequence for e in u3.entries] == [5]

    # Upstream drop when prior entries exist triggers rebuild.
    u4 = buf.ingest([LogEntry(10, "12:00:05", logging.INFO, "INFO", "LabApp", "after gap")], dropped=4)
    assert u4.rebuild is True and u4.overflowed is True and u4.dropped_records == 7
    assert [e.sequence for e in buf.entries] == [4, 5, 10]

    buf.clear()
    assert len(buf) == 0 and buf.dropped_records == 0


def test_validate_openable_log_path_rejects_unsafe_inputs_and_resolved_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ALLOWED_LOG_OPEN_SUFFIXES == frozenset({".log", ".txt"})
    for valid_name in ("session.log", "notes.TXT"):
        target = tmp_path / valid_name
        target.write_text("ok\n", encoding="utf-8")
        assert validate_openable_log_path(target) == target.resolve()

    with pytest.raises(TypeError):
        validate_openable_log_path(123)  # type: ignore[arg-type]
    for bad in ("", "   ", "bad\x00.log", "a.log:evil.exe", "run.bat", "script.ps1", "plain"):
        with pytest.raises(ValueError):
            validate_openable_log_path(bad)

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
    with pytest.raises(ValueError, match="resolved target"):
        validate_openable_log_path(deceptive)


def test_gui_report_removes_only_exact_cli_boundary_lines() -> None:
    report = (
        "\nIOPanel environment diagnostics\n\nHardware diagnostics\n---------------------\n"
        "[NOT_CHECKED] Hardware diagnostics were not performed.\n\n"
        "Overall assessment: REVIEW\nStatic diagnostics do not qualify physical hardware.\n"
    )
    assert trim_cli_diagnostics_report(report) == (
        "Hardware diagnostics\n---------------------\n[NOT_CHECKED] Hardware diagnostics were not performed.\n\n"
        "Overall assessment: REVIEW"
    )
    assert trim_cli_diagnostics_report("Custom heading\nBody line\n") == "Custom heading\nBody line"

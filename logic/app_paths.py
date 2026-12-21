"""Pure runtime path resolution for source and frozen (PyInstaller) layouts.

Zero Qt, UI, or hardware dependencies; suitable for Layer 0 startup, logging,
settings, and compliance notice resolution.
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

APP_NAME = "IOPanel"
DEFAULT_CONFIG_FILE = Path("config.ini")
DEFAULT_LOG_FILE = Path("lab_app.log")

_SOURCE_ROOT = Path(__file__).resolve().parents[1]


def is_frozen_app() -> bool:
    """Return True when running from a PyInstaller-frozen executable."""
    return bool(getattr(sys, "frozen", False))


def executable_dir() -> Path:
    """Return the resolved directory containing the active Python/app executable."""
    return Path(sys.executable).resolve().parent


def bundle_root(
    *,
    meipass: str | Path | None = None,
    frozen: bool | None = None,
    executable: str | Path | None = None,
) -> Path:
    """Return the active bundle/repository root directory.

    In frozen layouts, prefers PyInstaller's ``sys._MEIPASS`` directory when
    populated, falling back to :func:`executable_dir`. In source checkouts,
    returns the repository root independent of the current working directory.
    """
    active_meipass = getattr(sys, "_MEIPASS", None) if meipass is None else meipass
    if active_meipass:
        return Path(active_meipass).resolve()
    is_frozen = is_frozen_app() if frozen is None else frozen
    if is_frozen:
        return Path(executable).resolve().parent if executable is not None else executable_dir()
    return _SOURCE_ROOT


def application_data_dir(app_name: str = APP_NAME) -> Path:
    """Return a writable per-user directory for mutable application files."""
    root = (
        Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        if sys.platform == "win32"
        else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    )
    try:
        result = root / app_name
        result.mkdir(parents=True, exist_ok=True)
        return result
    except OSError:
        result = Path(tempfile.gettempdir()) / app_name
        result.mkdir(parents=True, exist_ok=True)
        return result


def frozen_output_dir(app_name: str = APP_NAME) -> Path:
    """Return a writable per-user default export directory for frozen builds."""
    try:
        target = application_data_dir(app_name) / "output"
        target.mkdir(parents=True, exist_ok=True)
        return target
    except OSError:
        fallback = Path(tempfile.gettempdir()) / app_name / "output"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def resolve_config_path(explicit: Path | str | None = None) -> Path:
    """Resolve configuration file path, placing frozen relative paths beside the executable."""
    if explicit is None or (isinstance(explicit, str) and not explicit.strip()):
        configured = DEFAULT_CONFIG_FILE
    else:
        configured = Path(explicit)
    if configured.is_absolute() or not is_frozen_app():
        return configured
    return executable_dir() / configured


def resolve_log_path(path: Path | str = DEFAULT_LOG_FILE) -> Path:
    """Resolve log file path, redirecting frozen relative paths into user data storage."""
    target = Path(path)
    if target.is_absolute() or not is_frozen_app():
        return target
    return application_data_dir() / target


def _notice_search_roots(
    *,
    meipass: str | Path | None = None,
    frozen: bool | None = None,
    executable: str | Path | None = None,
) -> tuple[Path, ...]:
    roots: list[Path] = []
    is_frozen = is_frozen_app() if frozen is None else frozen
    if is_frozen:
        roots.append(Path(executable).resolve().parent if executable is not None else executable_dir())
        active_meipass = getattr(sys, "_MEIPASS", None) if meipass is None else meipass
        if active_meipass:
            roots.append(Path(active_meipass).resolve())
    roots.append(_SOURCE_ROOT)
    deduped: list[Path] = []
    for root in roots:
        if root not in deduped:
            deduped.append(root)
    return tuple(deduped)


def resolve_notice_candidates(
    rel_path: str | Path | Sequence[str | Path],
    *,
    meipass: str | Path | None = None,
    frozen: bool | None = None,
    executable: str | Path | None = None,
) -> tuple[Path, ...]:
    """Return ordered, deduplicated candidate filesystem paths for bundled license/notice files."""
    rel_items: tuple[str | Path, ...] = (rel_path,) if isinstance(rel_path, (str, Path)) else tuple(rel_path)
    candidates: list[Path] = []
    for root in _notice_search_roots(meipass=meipass, frozen=frozen, executable=executable):
        for relative in rel_items:
            candidate = root / Path(relative)
            if candidate not in candidates:
                candidates.append(candidate)
    return tuple(candidates)

"""Third-party license notices dialog and About message presentation.

Deferred from cold startup; imported lazily only when the operator activates
Help -> Third-Party Notices or Help -> About.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QMessageBox,
    QPlainTextEdit,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from logic.app_paths import resolve_notice_candidates
from ui.typography import make_font

__all__ = [
    "ThirdPartyNoticesDialog",
    "ThirdPartyNoticesTabs",
    "read_notice_text",
    "show_about_dialog",
]


@dataclass(frozen=True, slots=True)
class _NoticeTabSpec:
    title: str
    object_name: str
    candidates: tuple[str, ...]
    fallback: str


_NOTICES_FALLBACK = (
    "IOPanel uses open-source third-party components including PySide6 / Qt 6 (LGPL-3.0), "
    "NumPy/SciPy/OpenBLAS/PySerial/PyOpenGL (BSD-3-Clause), "
    "PyQtGraph/Pydantic/PyVISA (MIT), and Geist fonts (SIL OFL 1.1).\n"
    "See THIRD_PARTY_NOTICES.md and licenses/LGPL-3.0.txt in the installation directory."
)
_OFL_FALLBACK = (
    "Geist Sans and Geist Mono fonts are licensed under the SIL Open Font License 1.1 "
    "(Copyright 2024 The Geist Project Authors, https://github.com/vercel/geist-font)."
)
_LGPL_FALLBACK = (
    "PySide6 / shiboken6 / Qt 6 are licensed under the GNU Lesser General Public License "
    "version 3.0 (LGPL-3.0), incorporating GNU GPL v3.0. Full text: "
    "https://www.gnu.org/licenses/lgpl-3.0.txt"
)
_MIT_FALLBACK = "IOPanel is distributed under the MIT License (Copyright (c) 2025-2026 Simone Ferraresi)."

_NOTICE_TAB_SPECS: tuple[_NoticeTabSpec, ...] = (
    _NoticeTabSpec(
        title="Notices",
        object_name="thirdPartyNoticesText",
        candidates=("THIRD_PARTY_NOTICES.md", "packaging/THIRD_PARTY_NOTICES.md"),
        fallback=_NOTICES_FALLBACK,
    ),
    _NoticeTabSpec(
        title="Geist Font (OFL 1.1)",
        object_name="geistOflLicenseText",
        candidates=("licenses/OFL.txt", "packaging/licenses/OFL.txt"),
        fallback=_OFL_FALLBACK,
    ),
    _NoticeTabSpec(
        title="Qt / PySide6 (LGPL-3.0)",
        object_name="lgplLicenseText",
        candidates=("licenses/LGPL-3.0.txt", "packaging/licenses/LGPL-3.0.txt"),
        fallback=_LGPL_FALLBACK,
    ),
    _NoticeTabSpec(
        title="IOPanel (MIT)",
        object_name="iopanelLicenseText",
        candidates=("LICENSE",),
        fallback=_MIT_FALLBACK,
    ),
)


def _try_read_notice_file(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return text or None


def read_notice_text(relative_candidates: Sequence[str | Path], *, fallback: str) -> str:
    """Return the first non-empty bundled license/notice text, or ``fallback``."""
    for candidate in resolve_notice_candidates(relative_candidates):
        text = _try_read_notice_file(candidate)
        if text:
            return text
    return fallback


class ThirdPartyNoticesTabs(QTabWidget):
    """Tabbed read-only viewer for bundled third-party and application licenses."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ThirdPartyNoticesTabs")
        mono_font = make_font("mono", 9)
        for spec in _NOTICE_TAB_SPECS:
            editor = QPlainTextEdit(self)
            editor.setObjectName(spec.object_name)
            editor.setReadOnly(True)
            editor.setFont(mono_font)
            editor.setPlainText(read_notice_text(spec.candidates, fallback=spec.fallback))
            self.addTab(editor, spec.title)


class ThirdPartyNoticesDialog(QDialog):
    """Modal dialog displaying bundled open-source and font license notices."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ThirdPartyNoticesDialog")
        self.setWindowTitle("Third-Party Notices")
        self.resize(760, 540)

        layout = QVBoxLayout(self)
        self.tabs = ThirdPartyNoticesTabs(self)
        layout.addWidget(self.tabs, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


def show_about_dialog(parent: QWidget | None, *, app_name: str, app_version: str) -> None:
    """Display the standard IOPanel 'About' message box."""
    QMessageBox.about(
        parent,
        f"About {app_name}",
        f"<b>{app_name}</b><br>"
        f"Version: {app_version}<br><br>"
        "IOPanel App.<br>"
        "(c) 2025-2026 Simone Ferraresi / IOP Lab @ UniFe<br><br>"
        "Uses Qt 6 / PySide6 (LGPL-3.0) and other open-source components.<br>"
        "See <b>Help \u2192 Third-Party Notices\u2026</b> for full license details.",
    )

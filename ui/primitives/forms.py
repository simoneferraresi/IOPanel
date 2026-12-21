"""Zero-hardware form, directory-browse, read-only table, and icon tool-button primitives."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from pathlib import Path

import shiboken6
from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QWidget,
)

from ui.assets import ui_icon
from ui.primitives.lifecycle import is_widget_shutting_down
from ui.typography import style_group_box_title


def make_group_box(title: str, *, object_name: str = "", parent: QWidget | None = None) -> QGroupBox:
    """Create a ``QGroupBox`` with standard bold title styling."""
    group = QGroupBox(title, parent)
    if object_name:
        group.setObjectName(object_name)
    style_group_box_title(group)
    return group


class DirectoryBrowseRow(QWidget):
    """Reusable ``QLineEdit`` + browse button row with shutdown-guarded ``QFileDialog``."""

    path_changed = Signal(str)

    def __init__(
        self,
        *,
        initial_path: Path | str = "",
        placeholder: str = "",
        browse_label: str = "Browse…",
        dialog_title: str = "Select Directory",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialog_title = dialog_title
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.line_edit = QLineEdit(str(initial_path) if initial_path else "", self)
        if placeholder:
            self.line_edit.setPlaceholderText(placeholder)
        self.browse_button = QPushButton(browse_label, self)
        layout.addWidget(self.line_edit, stretch=1)
        layout.addWidget(self.browse_button)

        self.browse_button.clicked.connect(self.browse)
        self.line_edit.textChanged.connect(self.path_changed)

    def text(self) -> str:
        return self.line_edit.text()

    def path(self) -> Path:
        return Path(self.line_edit.text().strip()).expanduser()

    def set_path(self, directory: Path | str) -> None:
        self.line_edit.setText(str(directory))

    def browse(self) -> str:
        """Open a directory chooser unless shutting down and update the edit box when accepted."""
        if is_widget_shutting_down(self):
            return ""
        selected = QFileDialog.getExistingDirectory(self, self._dialog_title, self.line_edit.text())
        if not shiboken6.isValid(self) or is_widget_shutting_down(self):
            return ""
        if selected:
            self.line_edit.setText(selected)
        return selected


def make_readonly_table(
    headers: Sequence[str],
    *,
    single_selection: bool = False,
    hide_vertical_header: bool = False,
    stretch_last: bool = True,
    parent: QWidget | None = None,
) -> QTableWidget:
    """Create a read-only row-selecting ``QTableWidget`` with configured headers."""
    table = QTableWidget(0, len(headers), parent)
    table.setHorizontalHeaderLabels(list(headers))
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    if single_selection:
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    if hide_vertical_header:
        table.verticalHeader().setVisible(False)
    table.horizontalHeader().setStretchLastSection(stretch_last)
    return table


def populate_readonly_rows(
    table: QTableWidget,
    rows: Sequence[Sequence[object]],
    *,
    resize_columns: bool = True,
    bold_columns: Collection[int] = (),
) -> None:
    """Populate ``table`` with non-editable items and optionally bold specified columns."""
    table.setRowCount(len(rows))
    bold_set = frozenset(bold_columns)
    for row_index, values in enumerate(rows):
        for column_index, value in enumerate(values):
            item = QTableWidgetItem(str(value))
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if column_index in bold_set:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            table.setItem(row_index, column_index, item)
    if resize_columns:
        table.resizeColumnsToContents()


def make_icon_tool_button(
    icon: QIcon | str,
    tooltip: str,
    *,
    accessible_name: str | None = None,
    size: int = 28,
    parent: QWidget | None = None,
) -> QToolButton:
    """Create an auto-raise square icon ``QToolButton`` resolving string names through ``ui.assets.ui_icon``."""
    button = QToolButton(parent)
    button.setIcon(icon if isinstance(icon, QIcon) else ui_icon(icon))
    button.setToolTip(tooltip)
    button.setAccessibleName(accessible_name if accessible_name is not None else tooltip)
    button.setAutoRaise(True)
    button.setFixedSize(size, size)
    icon_extent = max(12, size - 10)
    button.setIconSize(QSize(icon_extent, icon_extent))
    return button

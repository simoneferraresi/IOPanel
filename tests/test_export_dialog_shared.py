"""Shared export-dialog UI contracts for Scan and Power Monitor dialogs."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QDialog, QFileDialog

from ui.export_dialog_base import ExportDialogBase
from ui.power_monitor_export_dialog import PowerMonitorExportDialog
from ui.scan_export_dialog import ScanExportDialog

_SCAN_INVALID_NAMES = (
    # Forbidden Windows characters & control bytes.
    "scan<1>",
    "scan>1",
    "scan:1",
    'scan"1',
    "scan|1",
    "scan?1",
    "scan*1",
    "scan\x00name",
    "scan\x1fname",
    # Trailing dot/space and dot-segments.
    "scan.",
    "scan..",
    "scan ",
    ".",
    "..",
    # Windows reserved device names (case-insensitive, bare & with extensions).
    "CON",
    "con",
    "PRN",
    "AUX",
    "NUL",
    "COM1",
    "com9",
    "LPT1",
    "lpt9",
    "con.csv",
    "nul.mat",
    "aux.fig",
    "COM3.txt",
    # Post-strip & double-extension invalid names.
    ".csv",
    "..mat",
    "foo..csv",
    "foo .csv",
    "C:\\",
    "C:foo.csv",
    "..csv.csv",
    "foo..csv.csv",
    "CON.csv.csv",
    "nul.mat.csv",
    # FIG-specific post-strip & double-extension guards.
    ".fig",
    "..fig",
    "foo..fig",
    "foo .fig",
    "CON.fig",
    "..fig.csv",
    "foo..fig.mat",
)
_PM_INVALID_SMOKE_NAMES = ("scan<1>", "scan.", "CON", "con.csv", "..csv.csv", "foo .csv", "C:foo.csv")
_VALID_RESERVED_LOOKALIKES = ("COM10", "LPT10", "console", "null_scan", "scan_1550.5nm")


def _assert_shared_dialog_contracts(
    dialog: ExportDialogBase,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    invalid_names: tuple[str, ...],
) -> None:
    assert isinstance(dialog, ExportDialogBase) and dialog.isModal()
    assert dialog.directory_edit.text() == str(tmp_path) and dialog.base_name_edit.text() == "experiment"
    assert dialog.csv_checkbox.isChecked() and dialog.mat_checkbox.isChecked()
    assert dialog.comment_edit.toPlainText() == ""
    assert dialog.comment_edit.placeholderText() == "Optional experiment comment"
    assert dialog.save_button.isEnabled()

    # Format selection & basic path/empty validation.
    dialog.csv_checkbox.setChecked(False)
    dialog.mat_checkbox.setChecked(False)
    assert not dialog.save_button.isEnabled() and dialog.validation_label.text() == "Select at least one export format."
    dialog.mat_checkbox.setChecked(True)
    assert dialog.save_button.isEnabled()

    for bad_sep in ("folder/name", "folder\\name"):
        dialog.base_name_edit.setText(bad_sep)
        assert dialog.validation_label.text() == "Base filename cannot contain path separators."
    dialog.base_name_edit.setText("  ")
    assert dialog.validation_label.text() == "Enter a base filename."
    dialog.directory_edit.setText(str(tmp_path / "missing"))
    dialog.base_name_edit.setText("experiment")
    assert dialog.validation_label.text() == "Choose an existing output folder." and not dialog.save_button.isEnabled()
    dialog.directory_edit.setText(str(tmp_path))

    # Browse cancel and accept update only directory.
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: "")
    dialog.browse_button.click()
    assert dialog.directory_edit.text() == str(tmp_path) and dialog.base_name_edit.text() == "experiment"
    assert dialog.export_request is None

    chosen = tmp_path / "chosen"
    chosen.mkdir(exist_ok=True)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_args: str(chosen))
    dialog.browse_button.click()
    assert Path(dialog.directory_edit.text()) == chosen and dialog.base_name_edit.text() == "experiment"
    assert dialog.export_request is None
    dialog.directory_edit.setText(str(tmp_path))

    for invalid_name in invalid_names:
        dialog.base_name_edit.setText(invalid_name)
        assert not dialog.save_button.isEnabled() and dialog.validation_label.text() != "", invalid_name
        dialog.save_button.clicked.emit()
        assert dialog.result() == QDialog.DialogCode.Rejected and dialog.export_request is None, invalid_name

    for valid_name in _VALID_RESERVED_LOOKALIKES:
        dialog.base_name_edit.setText(valid_name)
        assert dialog.save_button.isEnabled() and dialog.validation_label.text() == "", valid_name

    dialog.base_name_edit.setText("cancel-me")
    dialog.reject()
    assert dialog.result() == QDialog.DialogCode.Rejected and dialog.export_request is None

    for raw_name, expected_base in (("recording.raw", "recording.raw"), ("scan.csv.mat", "scan")):
        dialog.base_name_edit.setText(raw_name)
        dialog.save_button.click()
        assert dialog.result() == QDialog.DialogCode.Accepted and dialog.export_request is not None
        assert dialog.export_request.base_name == expected_base

    dialog.base_name_edit.setText("experiment.CSV")
    dialog.comment_edit.setPlainText("line one µ\r\nline two")
    dialog.save_button.click()
    assert dialog.result() == QDialog.DialogCode.Accepted and dialog.export_request is not None
    assert (dialog.export_request.directory, dialog.export_request.base_name, dialog.export_request.comment) == (
        tmp_path,
        "experiment",
        "line one µ\nline two",
    )


def test_scan_and_power_monitor_export_dialog_contracts(qtbot, monkeypatch, tmp_path):
    """Batched ScanExportDialog & PowerMonitorExportDialog validation, MATLAB gating, and drive-root guard."""
    scan_dlg = ScanExportDialog(tmp_path, "experiment", (True, True, False), matlab_available=True)
    qtbot.addWidget(scan_dlg)
    _assert_shared_dialog_contracts(scan_dlg, monkeypatch, tmp_path, invalid_names=_SCAN_INVALID_NAMES)

    # FIG-only valid when MATLAB available; invalid + tooltip + preference preserved without MATLAB.
    fig_ok = ScanExportDialog(tmp_path, "figure.FIG", (False, False, True), matlab_available=True)
    qtbot.addWidget(fig_ok)
    assert fig_ok.fig_checkbox.isChecked() and fig_ok.fig_checkbox.isEnabled() and fig_ok.save_button.isEnabled()
    fig_ok.save_button.click()
    assert fig_ok.export_request is not None and fig_ok.export_request.base_name == "figure"
    assert (fig_ok.export_request.csv, fig_ok.export_request.mat, fig_ok.export_request.fig) == (False, False, True)
    assert fig_ok.export_request.fig_preference is True

    fig_no_ml = ScanExportDialog(tmp_path, "figure", (False, False, True), matlab_available=False)
    qtbot.addWidget(fig_no_ml)
    assert fig_no_ml.fig_checkbox.isChecked() and not fig_no_ml.fig_checkbox.isEnabled()
    assert "MATLAB Engine is not available" in fig_no_ml.fig_checkbox.toolTip()
    assert not fig_no_ml.save_button.isEnabled()
    fig_no_ml.save_button.clicked.emit()
    assert fig_no_ml.export_request is None
    fig_no_ml.csv_checkbox.setChecked(True)
    fig_no_ml.save_button.click()
    assert fig_no_ml.export_request is not None and fig_no_ml.export_request.csv
    assert not fig_no_ml.export_request.fig and fig_no_ml.export_request.fig_preference

    # W2-07: drive-root directory rejects '..csv' and stripping 'C:\\' never raises ValueError.
    assert ExportDialogBase.strip_recognized_suffix("C:\\", frozenset({".csv", ".mat", ".fig"})) == "C:\\"
    drive_root = Path("C:\\")
    if drive_root.is_dir():
        drive_dlg = ScanExportDialog(drive_root, "..csv", (True, False, False), matlab_available=False)
        qtbot.addWidget(drive_dlg)
        assert not drive_dlg.save_button.isEnabled() and drive_dlg.validation_label.text() != ""
        drive_dlg.save_button.clicked.emit()
        assert drive_dlg.export_request is None
        drive_dlg.base_name_edit.setText("C:\\")
        assert not drive_dlg.save_button.isEnabled() and "path separators" in drive_dlg.validation_label.text()
        drive_dlg.base_name_edit.setText("valid_scan")
        assert drive_dlg.save_button.isEnabled() and drive_dlg.validation_label.text() == ""

    pm_dlg = PowerMonitorExportDialog(tmp_path, "experiment", (True, True))
    qtbot.addWidget(pm_dlg)
    _assert_shared_dialog_contracts(pm_dlg, monkeypatch, tmp_path, invalid_names=_PM_INVALID_SMOKE_NAMES)
    pm_dlg.base_name_edit.setText("trace.fig")
    pm_dlg.save_button.click()
    assert pm_dlg.export_request is not None and pm_dlg.export_request.base_name == "trace.fig"

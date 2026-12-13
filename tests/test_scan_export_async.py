"""Offline CSV/MAT/FIG scan export worker, dialog orchestration, overwrite, and shutdown regressions."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
import scipy.io as sio
from PySide6.QtCore import QTimer

from hardware.ct400_types import Detector
from logic.scan_export import build_scan_export_v2
from logic.scan_export_worker import ScanExportWorker, _write_staged_format
from logic.scan_import import load_scan
from tests.pure_helpers import make_gate, make_scan_measurement, save_scan_fixture
from tests.qt_helpers import (
    build_test_mainwindow,
    cleanup_module_widget,
    make_in_memory_config,
    make_settings,
    reset_plot_widget,
    stub_dialog_exec,
)
from tools.benchmark_scan_io import _synthetic_scan
from tools.qt_test_lifecycle import native_window_roots
from ui import plot_widgets
from ui.control_panel import ScanSettings
from ui.plot_widgets import PlotWidget, derive_scan_export_targets
from ui.scan_export_dialog import ScanExportDialog, ScanExportRequest


def _payload():
    return build_scan_export_v2(_synthetic_scan(20, (Detector.DE_3, Detector.DE_1)), comment="row one\nrow two")


def _detector_measurement(wavelengths, detector_data, detectors, **kw):
    kw.setdefault("completed_at_utc", datetime.now(UTC))
    return make_scan_measurement(wavelengths, detector_data, detectors, backend="hardware.dummy_ct400.DummyCT400", **kw)


def _reset_export_widget(widget: PlotWidget) -> PlotWidget:
    reset_plot_widget(widget)
    widget.last_scan_save_dir = Path.cwd()
    widget.matlab_engine_manager._set_state(plot_widgets.MatlabEngineState.UNAVAILABLE)
    if widget.settings is not None:
        widget.settings._settings.clear()
        widget.settings._settings.sync()
    return widget


@pytest.fixture(scope="module")
def shared_export_plot_widget(qapp, tmp_path_factory):
    prev_roots = native_window_roots(qapp)
    ini = tmp_path_factory.mktemp("scan-export-mod") / "prefs.ini"
    widget = PlotWidget(ScanSettings(), settings=make_settings(ini))
    try:
        yield widget
    finally:
        _reset_export_widget(widget)
        cleanup_module_widget(widget, qapp, prev_roots)


def _prepare_export_widget(widget: PlotWidget) -> PlotWidget:
    _reset_export_widget(widget)
    widget.set_measurement(_detector_measurement([1510.0, 1520.0], [[-20.0, -21.0]], (Detector.DE_1,)))
    return widget


def _stub_save_dialog(
    monkeypatch, d, base="scan", *, formats=(True, True, False), accepted=True, comment="", silence=False
):
    if silence:
        for m in ("information", "warning"):
            monkeypatch.setattr(plot_widgets.QMessageBox, m, lambda *_a: None)
    stub_dialog_exec(
        monkeypatch,
        plot_widgets,
        "ScanExportDialog",
        accepted=accepted,
        request_factory=lambda *a: ScanExportRequest(
            Path(d), base, formats[0], formats[1], formats[2] and a[3], formats[2], comment
        ),
    )


def _wait_export_done(qtbot, widget: PlotWidget) -> None:
    qtbot.waitUntil(lambda: not widget.scan_export_busy, timeout=5000)


def _run_save(qtbot, widget: PlotWidget) -> None:
    widget.save_scan_data()
    _wait_export_done(qtbot, widget)


def _gate_staged_write(monkeypatch):
    import logic.scan_export_worker as export_worker

    started, release = make_gate()
    real_writer = export_worker._write_staged_format

    def blocked(*a, **kw):
        started.set()
        assert release.wait(4), "Test gate not released"
        return real_writer(*a, **kw)

    monkeypatch.setattr(export_worker, "_write_staged_format", blocked)
    return started, release


def test_derive_scan_export_targets_strips_export_suffixes_and_keeps_unrelated():
    got = derive_scan_export_targets("foo.MAT", include_csv=True, include_mat=False, include_fig=True)
    assert got == {"CSV": Path("foo.csv"), "FIG": Path("foo.fig")}
    got_txt = derive_scan_export_targets("foo.txt", include_csv=True, include_mat=False, include_fig=False)
    assert got_txt == {"CSV": Path("foo.txt.csv")}


def _run_worker(payload, dests, overwrite=frozenset()):
    worker, outcomes = ScanExportWorker(payload, dests, overwrite), []
    worker.outcome.connect(outcomes.append)
    worker.run()
    return outcomes[0]


def test_staged_worker_preserves_schema_and_partial_format_failures_are_independent(monkeypatch, tmp_path):
    payload = _payload()
    destinations = {"CSV": tmp_path / "scan.csv", "MAT": tmp_path / "scan.mat"}
    outcome = _run_worker(payload, destinations)
    assert outcome.errors == () and set(outcome.saved) == set(destinations.values())
    expected = _synthetic_scan(20, (Detector.DE_3, Detector.DE_1))
    for path in destinations.values():
        scan = load_scan(path)
        assert scan.detectors == (Detector.DE_3, Detector.DE_1) and scan.comment == "row one\nrow two"
        np.testing.assert_array_equal(scan.wavelengths_nm, expected.wavelengths_nm)
        np.testing.assert_array_equal(scan.detector_data, expected.detector_data)
    assert set(tmp_path.iterdir()) == set(destinations.values())

    with pytest.raises(ValueError, match="Unsupported scan export format"):
        _write_staged_format("PNG", tmp_path / "bad.png", payload, overwrite_confirmed=False)

    csv_path, mat_path = tmp_path / "overwrite.csv", tmp_path / "overwrite.mat"
    csv_path.write_bytes(b"before")
    monkeypatch.setattr(sio, "savemat", lambda *_a, **_k: (_ for _ in ()).throw(OSError("MAT writer failed")))
    partial = _run_worker(payload, {"CSV": csv_path, "MAT": mat_path}, frozenset({csv_path}))
    assert partial.saved == (csv_path,) and len(partial.errors) == 1 and "MAT writer failed" in partial.errors[0]
    assert csv_path.read_bytes() != b"before" and not mat_path.exists()


def test_export_is_nonblocking_and_direct_widget_close_defers(qtbot, monkeypatch, tmp_path):
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)
    widget.set_measurement(_synthetic_scan(20, (Detector.DE_3, Detector.DE_1)))
    _stub_save_dialog(monkeypatch, tmp_path, formats=(True, True, False), comment="row one\nrow two", silence=True)
    widget.show()
    started, release = _gate_staged_write(monkeypatch)
    try:
        widget.save_scan_data()
        qtbot.waitUntil(started.is_set, timeout=3000)
        assert widget.scan_export_busy and widget._scan_export_task.worker_thread.parent() is widget
        assert widget.pending_saves == 1 and not widget.save_btn.isEnabled()
        processed = []
        QTimer.singleShot(0, lambda: processed.append(True))
        qtbot.waitUntil(lambda: bool(processed), timeout=500)
        widget.save_scan_data()
        assert widget.pending_saves == 1
        widget.close()
        assert widget.isVisible()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not widget.scan_export_busy and not widget.isVisible(), timeout=5000)
    qtbot.waitUntil(lambda: not widget._owned_scan_export_tasks, timeout=5000)
    assert (tmp_path / "scan.csv").exists() and (tmp_path / "scan.mat").exists()
    assert not list(tmp_path.glob(".iopanel-scan-*"))


def test_mainwindow_close_waits_for_file_worker(qtbot, monkeypatch, tmp_path):
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(),
        settings_path=tmp_path / "prefs.ini",
        disable_lazy_init=True,
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
        stub_vimba=True,
        show=True,
    )
    window.plot_widget.set_measurement(_synthetic_scan(20, (Detector.DE_1,)))
    _stub_save_dialog(monkeypatch, tmp_path, formats=(True, False, False), silence=True)
    started, release = _gate_staged_write(monkeypatch)
    try:
        window.plot_widget.save_scan_data()
        qtbot.waitUntil(started.is_set, timeout=3000)
        window.close()
        assert window.isVisible() and window._pending_scan_export_close
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert not window.plot_widget.scan_export_busy and (tmp_path / "scan.csv").is_file()


def test_new_measurement_remains_unsaved_after_prior_export_finishes(
    qtbot, monkeypatch, tmp_path, shared_export_plot_widget
):
    widget = _reset_export_widget(shared_export_plot_widget)
    widget.set_measurement(_synthetic_scan(20, (Detector.DE_3, Detector.DE_1)))
    _stub_save_dialog(monkeypatch, tmp_path, formats=(True, True, False), silence=True)
    original = widget.current_measurement
    started, release = _gate_staged_write(monkeypatch)
    try:
        widget.save_scan_data()
        qtbot.waitUntil(started.is_set, timeout=3000)
        replacement = _synthetic_scan(20, (Detector.DE_2,))
        widget.set_measurement(replacement)
        assert widget.has_unsaved_acquisition()
    finally:
        release.set()
    _wait_export_done(qtbot, widget)
    assert widget.current_measurement is replacement and widget._saved_measurement_ref() is original
    assert widget.has_unsaved_acquisition()


@pytest.mark.parametrize(
    ("state_name", "binding_available", "saved_fig_preference"),
    [("UNAVAILABLE", False, True), ("STARTING", True, True), ("READY", True, False)],
)
def test_each_scan_save_dialog_checks_fig_by_engine_readiness_not_saved_preference(
    monkeypatch, shared_export_plot_widget, state_name, binding_available, saved_fig_preference
):
    engine_state = getattr(plot_widgets.MatlabEngineState, state_name)
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", binding_available)
    widget = _prepare_export_widget(shared_export_plot_widget)
    assert widget.settings is not None
    widget.settings.set_scan_export_formats(csv=True, mat=True, fig=saved_fig_preference)
    widget.matlab_engine_manager._set_state(engine_state)
    dialogs = []

    class CancelledDialog(ScanExportDialog):
        def exec(self):
            dialogs.append(self)
            return self.DialogCode.Rejected

    monkeypatch.setattr(plot_widgets, "ScanExportDialog", CancelledDialog)
    expected_checked = engine_state is plot_widgets.MatlabEngineState.READY
    for _ in range(2):
        widget.save_scan_data()
        dlg = dialogs[-1]
        assert dlg.fig_checkbox.isChecked() is expected_checked and dlg.fig_checkbox.isEnabled() is binding_available
        dlg.fig_checkbox.setChecked(not expected_checked)
    assert len(dialogs) == 2 and widget.settings.scan_export_formats() == (True, True, saved_fig_preference)
    for dlg in dialogs:
        dlg.close()


@pytest.mark.parametrize("spec", ["C", "M", "F", "CM", "CF", "MF", "CMF"])
def test_scan_export_only_builds_schema_payload_when_csv_or_mat_is_selected(
    qtbot, monkeypatch, tmp_path, shared_export_plot_widget, spec
):
    formats = ("C" in spec, "M" in spec, "F" in spec)
    expected_files = {f"scan.{ext}" for flag, ext in (("C", "csv"), ("M", "mat")) if flag in spec}
    widget = _prepare_export_widget(shared_export_plot_widget)
    m = widget.current_measurement
    assert widget.has_unsaved_acquisition()
    _stub_save_dialog(monkeypatch, tmp_path, formats=formats, comment="phase-b", silence=True)
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", True)
    orig, build_calls, queued_figs = plot_widgets.build_scan_export_v2, [], []
    monkeypatch.setattr(
        plot_widgets,
        "build_scan_export_v2",
        lambda s, *, comment="": (build_calls.append((s, comment)), orig(s, comment=comment))[1],
    )
    monkeypatch.setattr(widget, "_queue_matlab_fig", queued_figs.append)
    _run_save(qtbot, widget)

    assert len(build_calls) == int(formats[0] or formats[1])
    if build_calls:
        assert build_calls == [(m, "phase-b")] and not widget.has_unsaved_acquisition()
    assert {p.name for p in tmp_path.iterdir()} == expected_files and len(queued_figs) == int(formats[2])
    if queued_figs:
        assert isinstance(queued_figs[0][0], plot_widgets.PreparedMatlabFigPayload)
        assert queued_figs[0][0].wavelengths_nm is m.wavelengths_nm and queued_figs[0][1] == str(tmp_path / "scan.fig")
    assert widget.pending_saves == 0


@pytest.mark.parametrize(
    ("spec", "fig_success", "fail_csv", "fail_mat", "expected_saved"),
    [
        ("F", True, False, False, False),
        ("F", False, False, False, False),
        ("CMF", True, True, True, False),
        ("CF", False, False, False, True),
        ("MF", False, False, False, True),
    ],
)
def test_fig_completion_never_marks_schema_v2_data_saved(
    qtbot, monkeypatch, tmp_path, shared_export_plot_widget, spec, fig_success, fail_csv, fail_mat, expected_saved
):
    formats = ("C" in spec, "M" in spec, "F" in spec)
    widget = _prepare_export_widget(shared_export_plot_widget)
    _stub_save_dialog(monkeypatch, tmp_path, formats=formats)
    reports = []
    for m in ("information", "warning"):
        monkeypatch.setattr(plot_widgets.QMessageBox, m, lambda *a: reports.append((a[1], a[2])))
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", True)
    if fail_csv:
        monkeypatch.setattr(plot_widgets.np, "savetxt", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("CSV failed")))
    if fail_mat:
        monkeypatch.setattr(sio, "savemat", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("MAT failed")))
    monkeypatch.setattr(
        widget, "_queue_matlab_fig", lambda _r: setattr(widget, "pending_saves", widget.pending_saves + 1)
    )

    _run_save(qtbot, widget)
    assert widget.pending_saves == 1
    widget._handle_matlab_save_finished("fig", fig_success, str(tmp_path / "scan.fig"))

    assert widget.pending_saves == 0 and widget.has_unsaved_acquisition() is (not expected_saved)
    ok_msg = (
        any("scan.fig" in b for _t, b in reports)
        if fig_success
        else not any(t == "Save Successful" for t, _b in reports)
    )
    assert ok_msg


def test_late_fig_completion_preserves_replacement_or_imported_state(
    qtbot, monkeypatch, tmp_path, shared_export_plot_widget
):
    widget = _prepare_export_widget(shared_export_plot_widget)
    original = widget.current_measurement
    widget.freeze_current_trace()
    frozen = widget.reference_measurement
    _stub_save_dialog(monkeypatch, tmp_path, formats=(False, False, True), silence=True)
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", True)
    monkeypatch.setattr(widget, "_queue_matlab_fig", lambda _r: setattr(widget, "pending_saves", 1))

    _run_save(qtbot, widget)
    assert widget._export_measurement is original
    replacement = _detector_measurement([1510.0, 1520.0], [[-22.0, -23.0]], (Detector.DE_1,))
    widget.set_measurement(replacement)
    widget._handle_matlab_save_finished("fig", True, str(tmp_path / "scan.fig"))
    assert widget.current_measurement is replacement and widget.has_unsaved_acquisition()

    imported = load_scan(save_scan_fixture(tmp_path, "saved", original, kind="csv"))
    _run_save(qtbot, widget)
    widget.set_imported_scan(imported)
    widget._handle_matlab_save_finished("fig", True, str(tmp_path / "pending.fig"))
    assert widget.current_imported_scan is imported and widget.reference_measurement is frozen
    assert not widget.save_btn.isEnabled() and not widget.has_unsaved_acquisition()


def test_fig_only_startup_waits_without_failure(qtbot, monkeypatch, tmp_path, shared_export_plot_widget):
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", True)
    monkeypatch.setattr(
        plot_widgets, "build_scan_export_v2", lambda *_a, **_kw: pytest.fail("FIG must not build CSV/MAT")
    )
    widget = _prepare_export_widget(shared_export_plot_widget)
    _stub_save_dialog(monkeypatch, tmp_path, formats=(False, False, True))
    monkeypatch.setattr(widget.matlab_engine_manager, "_available", True)
    monkeypatch.setattr(widget.matlab_engine_manager, "request_engine", lambda: plot_widgets.MatlabEngineState.STARTING)
    warnings = []
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    _run_save(qtbot, widget)
    assert widget.pending_saves == 1 and widget._pending_matlab_fig is not None
    assert widget.matlab_status_label.text() == "Waiting for MATLAB…" and not list(tmp_path.iterdir())
    assert warnings == [] and not widget.save_btn.isEnabled()


def test_overwrite_decline_cancel_and_payload_validation_error_write_nothing(
    qtbot, monkeypatch, tmp_path, shared_export_plot_widget
):
    widget = _prepare_export_widget(shared_export_plot_widget)
    assert widget.settings is not None

    def _aborted(formats=(True, True, False), accepted=True):
        _stub_save_dialog(monkeypatch, tmp_path, formats=formats, accepted=accepted)
        _run_save(qtbot, widget)
        assert widget.save_btn.isEnabled() and widget.has_unsaved_acquisition()

    monkeypatch.setattr(plot_widgets, "build_scan_export_v2", lambda *_a, **_k: pytest.fail("must not build"))
    _aborted(accepted=False)
    assert not list(tmp_path.glob("*.csv")) and widget.settings._settings.value("Paths/scan_export") is None

    conflict, questions, warnings = tmp_path / "scan.mat", [], []
    conflict.write_bytes(b"original")
    monkeypatch.setattr(
        plot_widgets.QMessageBox,
        "question",
        lambda *a: questions.append(a[2]) or plot_widgets.QMessageBox.StandardButton.No,
    )
    _aborted()
    assert conflict.read_bytes() == b"original" and not (tmp_path / "scan.csv").exists()
    assert str(conflict) in questions[0] and "scan.fig" not in questions[0]

    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    monkeypatch.setattr(
        plot_widgets, "build_scan_export_v2", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("bad payload"))
    )
    _aborted(formats=(True, False, False))
    assert warnings and "bad payload" in warnings[0]


def test_comment_settings_multidetector_schema_v2_and_unavailable_matlab(
    qtbot, monkeypatch, tmp_path, shared_export_plot_widget
):
    widget = _prepare_export_widget(shared_export_plot_widget)
    settings, output = widget.settings, tmp_path / "out"
    assert settings is not None
    settings.set_scan_export_formats(csv=True, mat=True, fig=True)
    output.mkdir()
    m = _detector_measurement(
        [1510.0, 1515.0, 1520.0],
        [[30.0, 31.0, 32.0], [10.0, 11.0, 12.0]],
        (Detector.DE_3, Detector.DE_1),
        final_pout=-20.0,
        completed_at_utc=datetime(2026, 9, 29, 12, 34, 56, tzinfo=UTC),
    )
    widget.set_measurement(m)
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", False)
    _stub_save_dialog(
        monkeypatch, output, "multi.detector.v2", formats=(True, True, True), comment="first\r\nsecond", silence=True
    )
    _run_save(qtbot, widget)

    assert settings.scan_export_directory() == output.resolve() and settings.scan_export_formats() == (True, True, True)
    csv_text = (output / "multi.detector.v2.csv").read_text(encoding="utf-8")
    assert all(t in csv_text for t in ("# SchemaVersion: 2", "# ActiveDetectors: DE_3,DE_1"))
    assert "# OpticalDetectorMask(DE1-DE4): 1,0,1,0" in csv_text and r'# Comment: "first\nsecond"' in csv_text
    data = sio.loadmat(output / "multi.detector.v2.mat")
    assert int(data["schema_version"].item()) == 2 and data["completed_at_utc"].item() == "2026-09-29T12:34:56Z"
    assert data["pout_dBm"].item() == -20.0
    np.testing.assert_array_equal(data["active_detector_ids"].ravel(), [3, 1])
    np.testing.assert_array_equal(data["active_detector_mask"].ravel(), [1, 0, 1, 0])
    np.testing.assert_array_equal(data["transfer_function_det_1_dB"].ravel(), [10, 11, 12])
    np.testing.assert_array_equal(data["transfer_function_det_3_dB"].ravel(), [30, 31, 32])
    assert "".join(np.asarray(data["comment"]).astype(str).ravel().tolist()) == "first\nsecond"


def test_worker_executes_payload_builder_and_reports_builder_failure(tmp_path):
    destinations = {"MAT": tmp_path / "built.mat"}
    called = []

    def builder():
        called.append(True)
        return build_scan_export_v2(
            _synthetic_scan(20, (Detector.DE_1,)),
            include_csv=False,
            include_mat=True,
        )

    worker = ScanExportWorker(None, destinations, frozenset(), payload_builder=builder)
    outcomes = []
    worker.outcome.connect(outcomes.append)
    worker.run()

    assert called == [True]
    assert len(outcomes) == 1
    assert outcomes[0].errors == ()
    assert outcomes[0].saved == (tmp_path / "built.mat",)
    assert (tmp_path / "built.mat").is_file()

    def failing_builder():
        raise ValueError("corrupted scan metadata")

    failing_worker = ScanExportWorker(
        None, {"CSV": tmp_path / "fail.csv"}, frozenset(), payload_builder=failing_builder
    )
    fail_outcomes = []
    failing_worker.outcome.connect(fail_outcomes.append)
    failing_worker.run()

    assert len(fail_outcomes) == 1
    assert fail_outcomes[0].saved == ()
    assert fail_outcomes[0].errors == ("corrupted scan metadata",)
    assert not (tmp_path / "fail.csv").exists()

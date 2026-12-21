"""Offline async CSV/MAT/FIG scan export & scan import GUI lifecycle regressions."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtCore import QTimer

from hardware.ct400_types import Detector
from logic import export_file_io, scan_export_worker
from logic.scan_export import build_scan_export_v2
from logic.scan_export_worker import ScanExportWorker, _write_staged_format
from logic.scan_import import ScanImportError, load_scan
from tests.pure_helpers import make_gate, make_in_memory_config, make_scan_measurement, save_scan_fixture
from tests.qt_helpers import build_test_mainwindow, cleanup_module_widget, reset_plot_widget, stub_dialog_exec
from tools.qt_test_lifecycle import native_window_roots
from ui import main_window as main_window_module
from ui import plot_widgets
from ui.control_panel import ScanSettings
from ui.plot_widgets import PlotWidget
from ui.scan_export_dialog import ScanExportDialog, ScanExportRequest
from ui.unsaved_prompts import suppress_unsaved_prompts

_MW_KW = {
    "disable_lazy_init": True,
    "stub_histogram": True,
    "stub_log_console": True,
    "stub_monitor_thread": True,
    "stub_vimba": True,
    "show": True,
}


def _scan(n: int = 8, detectors=(Detector.DE_3, Detector.DE_1)):
    wl = np.linspace(1510.0, 1520.0, n)
    rows = np.vstack([np.linspace(-20.0 - i, -18.0 - i, n) for i in range(len(detectors))])
    return make_scan_measurement(
        wl,
        rows,
        detectors,
        backend="hardware.dummy_ct400.DummyCT400",
        completed_at_utc=datetime(2026, 10, 1, tzinfo=UTC),
    )


def _make_mw(owner, settings_path, monkeypatch=None, *, register_qtbot=True):
    return build_test_mainwindow(
        owner,
        monkeypatch,
        config=make_in_memory_config(),
        settings_path=settings_path,
        register_qtbot=register_qtbot,
        **_MW_KW,
    )


def _reset_window(window: main_window_module.MainWindow) -> main_window_module.MainWindow:
    if window._ct400_operation_state is not main_window_module.CT400OperationState.IDLE:
        window._handle_ct400_scan_finished()
    window._scan_import_generation, window._scan_import_thread_stopped = 0, False
    window._scan_import_context = window._scan_import_outcome = None
    pw = window.plot_widget
    reset_plot_widget(pw)
    pw.last_scan_save_dir = Path.cwd()
    pw.matlab_engine_manager._set_state(plot_widgets.MatlabEngineState.UNAVAILABLE)
    window._update_scan_import_actions()
    window.statusBar().clearMessage()
    window.tab_widget.setCurrentIndex(0)
    window.settings._settings.clear()
    window.settings._settings.sync()
    return window


@pytest.fixture(scope="module")
def shared_scan_io_window(qapp, tmp_path_factory):
    prev_roots = native_window_roots(qapp)
    window = _make_mw(qapp, tmp_path_factory.mktemp("scan-io-mod") / "settings.ini", register_qtbot=False)
    try:
        yield window
    finally:
        _reset_window(window)
        cleanup_module_widget(window, qapp, prev_roots)


def _prepare_export_widget(window: main_window_module.MainWindow) -> PlotWidget:
    pw = _reset_window(window).plot_widget
    pw.set_measurement(_scan(2, (Detector.DE_1,)))
    return pw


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


def _run_save(qtbot, widget: PlotWidget) -> None:
    widget.save_scan_data()
    qtbot.waitUntil(lambda: not widget.scan_export_busy, timeout=5000)


def _gate_staged_write(monkeypatch):
    started, release = make_gate()
    real_writer = scan_export_worker._write_staged_format
    monkeypatch.setattr(
        scan_export_worker,
        "_write_staged_format",
        lambda *a, **kw: (started.set(), release.wait(4), real_writer(*a, **kw))[2],
    )
    return started, release


def _run_worker(payload, dests, overwrite=frozenset(), *, payload_builder=None):
    worker, outcomes = ScanExportWorker(payload, dests, overwrite, payload_builder=payload_builder), []
    worker.outcome.connect(outcomes.append)
    worker.run()
    return outcomes[0]


# --- Async scan export worker & PlotWidget/MainWindow orchestration ---


def test_staged_worker_schema_partial_failure_and_payload_builder(monkeypatch, tmp_path):
    import scipy.io as sio

    expected = _scan()
    payload = build_scan_export_v2(expected, comment="row one\nrow two")
    dests = {"CSV": tmp_path / "scan.csv", "MAT": tmp_path / "scan.mat"}
    outcome = _run_worker(payload, dests)
    assert (
        outcome.errors == ()
        and set(outcome.saved) == set(dests.values())
        and set(tmp_path.iterdir()) == set(dests.values())
    )
    for p in dests.values():
        loaded = load_scan(p)
        assert loaded.detectors == (Detector.DE_3, Detector.DE_1) and loaded.comment == "row one\nrow two"
        np.testing.assert_array_equal(loaded.wavelengths_nm, expected.wavelengths_nm)
        np.testing.assert_array_equal(loaded.detector_data, expected.detector_data)

    with pytest.raises(ValueError, match="Unsupported scan export format"):
        _write_staged_format("PNG", tmp_path / "bad.png", payload, overwrite_confirmed=False)

    built_calls, built_mat = [], tmp_path / "built.mat"
    built = _run_worker(
        None,
        {"MAT": built_mat},
        payload_builder=lambda: (
            built_calls.append(True),
            build_scan_export_v2(_scan(4, (Detector.DE_1,)), include_csv=False, include_mat=True),
        )[1],
    )
    assert built_calls == [True] and built.errors == () and built.saved == (built_mat,) and built_mat.is_file()

    failed = _run_worker(
        None,
        {"CSV": tmp_path / "fail.csv"},
        payload_builder=lambda: (_ for _ in ()).throw(ValueError("corrupted scan metadata")),
    )
    assert failed.saved == () and failed.errors == ("corrupted scan metadata",) and not (tmp_path / "fail.csv").exists()

    csv_p, mat_p = tmp_path / "overwrite.csv", tmp_path / "overwrite.mat"
    csv_p.write_bytes(b"before")
    monkeypatch.setattr(sio, "savemat", lambda *_a, **_k: (_ for _ in ()).throw(OSError("MAT writer failed")))
    partial = _run_worker(payload, {"CSV": csv_p, "MAT": mat_p}, frozenset({csv_p}))
    assert partial.saved == (csv_p,) and len(partial.errors) == 1 and "MAT writer failed" in partial.errors[0]
    assert csv_p.read_bytes() != b"before" and not mat_p.exists()


def test_export_is_nonblocking_and_direct_widget_close_defers(qtbot, monkeypatch, tmp_path):
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)
    widget.set_measurement(_scan())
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
    qtbot.waitUntil(
        lambda: not widget.scan_export_busy and not widget.isVisible() and not widget._owned_scan_export_tasks,
        timeout=5000,
    )
    assert (
        (tmp_path / "scan.csv").exists()
        and (tmp_path / "scan.mat").exists()
        and not list(tmp_path.glob(".iopanel-scan-*"))
    )


def test_mainwindow_close_waits_for_file_worker(qtbot, monkeypatch, tmp_path):
    window = _make_mw(qtbot, tmp_path / "prefs.ini", monkeypatch)
    window.plot_widget.set_measurement(_scan(6, (Detector.DE_1,)))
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
    qtbot, monkeypatch, tmp_path, shared_scan_io_window
):
    widget = _reset_window(shared_scan_io_window).plot_widget
    widget.set_measurement(_scan())
    _stub_save_dialog(monkeypatch, tmp_path, formats=(True, True, False), silence=True)
    original = widget.current_measurement
    started, release = _gate_staged_write(monkeypatch)
    try:
        widget.save_scan_data()
        qtbot.waitUntil(started.is_set, timeout=3000)
        replacement = _scan(6, (Detector.DE_2,))
        widget.set_measurement(replacement)
        assert widget.has_unsaved_acquisition()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not widget.scan_export_busy, timeout=5000)
    assert (
        widget.current_measurement is replacement
        and widget._saved_measurement_ref() is original
        and widget.has_unsaved_acquisition()
    )


def test_scan_save_dialog_checks_fig_by_engine_readiness_not_saved_preference(monkeypatch, shared_scan_io_window):
    widget = _prepare_export_widget(shared_scan_io_window)
    assert widget.settings is not None
    dialogs: list[ScanExportDialog] = []

    class CancelledDialog(ScanExportDialog):
        def exec(self):
            dialogs.append(self)
            return self.DialogCode.Rejected

    monkeypatch.setattr(plot_widgets, "ScanExportDialog", CancelledDialog)
    for state_name, avail, saved_fig in (
        ("UNAVAILABLE", False, True),
        ("STARTING", True, True),
        ("READY", True, False),
    ):
        dialogs.clear()
        st = getattr(plot_widgets.MatlabEngineState, state_name)
        monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", avail)
        widget.settings.set_scan_export_formats(csv=True, mat=True, fig=saved_fig)
        widget.matlab_engine_manager._set_state(st)
        expected = st is plot_widgets.MatlabEngineState.READY
        for _ in range(2):
            widget.save_scan_data()
            dlg = dialogs[-1]
            assert dlg.fig_checkbox.isChecked() is expected and dlg.fig_checkbox.isEnabled() is avail
            dlg.fig_checkbox.setChecked(not expected)
        assert len(dialogs) == 2 and widget.settings.scan_export_formats() == (True, True, saved_fig)
        for dlg in dialogs:
            dlg.close()


@pytest.mark.parametrize("spec", ["C", "M", "F", "CMF"])
def test_scan_export_only_builds_schema_payload_when_csv_or_mat_is_selected(
    qtbot, monkeypatch, tmp_path, shared_scan_io_window, spec
):
    formats = ("C" in spec, "M" in spec, "F" in spec)
    expected_files = {f"scan.{ext}" for flag, ext in (("C", "csv"), ("M", "mat")) if flag in spec}
    widget = _prepare_export_widget(shared_scan_io_window)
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

    assert len(build_calls) == int(formats[0] or formats[1]) and len(queued_figs) == int(formats[2])
    assert {p.name for p in tmp_path.iterdir()} == expected_files and widget.pending_saves == 0
    if build_calls:
        assert build_calls == [(m, "phase-b")] and not widget.has_unsaved_acquisition()
    if queued_figs:
        assert isinstance(queued_figs[0][0], plot_widgets.PreparedMatlabFigPayload)
        assert queued_figs[0][0].wavelengths_nm is m.wavelengths_nm and queued_figs[0][1] == str(tmp_path / "scan.fig")


@pytest.mark.parametrize(
    ("spec", "fig_ok", "fail_csv", "fail_mat", "expected_saved"),
    [("F", True, False, False, False), ("CMF", True, True, True, False), ("CF", False, False, False, True)],
)
def test_fig_completion_never_marks_schema_v2_data_saved(
    qtbot, monkeypatch, tmp_path, shared_scan_io_window, spec, fig_ok, fail_csv, fail_mat, expected_saved
):
    import scipy.io as sio

    widget = _prepare_export_widget(shared_scan_io_window)
    _stub_save_dialog(monkeypatch, tmp_path, formats=("C" in spec, "M" in spec, "F" in spec))
    reports = []
    for m in ("information", "warning"):
        monkeypatch.setattr(plot_widgets.QMessageBox, m, lambda *a: reports.append((a[1], a[2])))
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", True)
    if fail_csv:
        monkeypatch.setattr(
            export_file_io, "write_csv_chunks", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("CSV failed"))
        )
    if fail_mat:
        monkeypatch.setattr(sio, "savemat", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("MAT failed")))
    monkeypatch.setattr(
        widget, "_queue_matlab_fig", lambda _r: setattr(widget, "pending_saves", widget.pending_saves + 1)
    )

    _run_save(qtbot, widget)
    assert widget.pending_saves == 1
    widget._handle_matlab_save_finished("fig", fig_ok, str(tmp_path / "scan.fig"))
    assert widget.pending_saves == 0 and widget.has_unsaved_acquisition() is (not expected_saved)
    assert any("scan.fig" in b for _t, b in reports) if fig_ok else not any(t == "Save Successful" for t, _b in reports)


def test_late_fig_completion_fig_startup_wait_overwrite_abort_and_settings(
    qtbot, monkeypatch, tmp_path, shared_scan_io_window
):
    widget = _prepare_export_widget(shared_scan_io_window)
    original = widget.current_measurement
    widget.freeze_current_trace()
    frozen = widget.reference_measurement
    _stub_save_dialog(monkeypatch, tmp_path, formats=(False, False, True), silence=True)
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", True)
    monkeypatch.setattr(widget, "_queue_matlab_fig", lambda _r: setattr(widget, "pending_saves", 1))
    _run_save(qtbot, widget)
    assert widget._export_measurement is original
    replacement = _scan(2, (Detector.DE_1,))
    widget.set_measurement(replacement)
    widget._handle_matlab_save_finished("fig", True, str(tmp_path / "scan.fig"))
    assert widget.current_measurement is replacement and widget.has_unsaved_acquisition()

    imported = load_scan(save_scan_fixture(tmp_path, "saved", original, kind="csv"))
    _run_save(qtbot, widget)
    widget.set_imported_scan(imported)
    widget._handle_matlab_save_finished("fig", True, str(tmp_path / "pending.fig"))
    assert widget.current_imported_scan is imported and widget.reference_measurement is frozen
    assert not widget.save_btn.isEnabled() and not widget.has_unsaved_acquisition()

    monkeypatch.undo()
    widget = _prepare_export_widget(shared_scan_io_window)
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", True)
    monkeypatch.setattr(
        plot_widgets, "build_scan_export_v2", lambda *_a, **_kw: pytest.fail("FIG must not build CSV/MAT")
    )
    _stub_save_dialog(monkeypatch, tmp_path, formats=(False, False, True))
    monkeypatch.setattr(widget.matlab_engine_manager, "_available", True)
    monkeypatch.setattr(widget.matlab_engine_manager, "request_engine", lambda: plot_widgets.MatlabEngineState.STARTING)
    warnings = []
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    _run_save(qtbot, widget)
    assert widget.pending_saves == 1 and widget._pending_matlab_fig is not None
    assert (
        widget.matlab_status_label.text() == "Waiting for MATLAB…"
        and warnings == []
        and not widget.save_btn.isEnabled()
    )

    monkeypatch.undo()
    widget = _prepare_export_widget(shared_scan_io_window)
    abort_dir = tmp_path / "abort"
    abort_dir.mkdir()

    def _aborted(formats=(True, True, False), accepted=True):
        _stub_save_dialog(monkeypatch, abort_dir, formats=formats, accepted=accepted)
        _run_save(qtbot, widget)
        assert widget.save_btn.isEnabled() and widget.has_unsaved_acquisition()

    monkeypatch.setattr(plot_widgets, "build_scan_export_v2", lambda *_a, **_k: pytest.fail("must not build"))
    _aborted(accepted=False)
    assert not list(abort_dir.glob("*.csv")) and widget.settings._settings.value("Paths/scan_export") is None

    conflict, questions, warn_list = abort_dir / "scan.mat", [], []
    conflict.write_bytes(b"original")
    monkeypatch.setattr(
        plot_widgets.QMessageBox,
        "question",
        lambda *a: questions.append(a[2]) or plot_widgets.QMessageBox.StandardButton.No,
    )
    _aborted()
    assert conflict.read_bytes() == b"original" and not (abort_dir / "scan.csv").exists()
    assert str(conflict) in questions[0] and "scan.fig" not in questions[0]

    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *a: warn_list.append(a[-1]))
    monkeypatch.setattr(
        plot_widgets, "build_scan_export_v2", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("bad payload"))
    )
    _aborted(formats=(True, False, False))
    assert warn_list and "bad payload" in warn_list[0]

    monkeypatch.undo()
    widget = _prepare_export_widget(shared_scan_io_window)
    output = tmp_path / "out"
    output.mkdir()
    widget.settings.set_scan_export_formats(csv=True, mat=True, fig=True)
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", False)
    _stub_save_dialog(
        monkeypatch, output, "multi.v2", formats=(True, True, True), comment="first\r\nsecond", silence=True
    )
    _run_save(qtbot, widget)
    assert widget.settings.scan_export_directory() == output.resolve() and widget.settings.scan_export_formats() == (
        True,
        True,
        True,
    )
    assert r'# Comment: "first\nsecond"' in (output / "multi.v2.csv").read_text(encoding="utf-8")
    assert (output / "multi.v2.mat").is_file() and not (output / "multi.v2.fig").exists()


# --- Async scan import GUI lifecycle (MainWindow) ---


def _gate_load_scan(monkeypatch, calls=None):
    started, release = make_gate()
    real_loader = main_window_module.load_scan
    monkeypatch.setattr(
        main_window_module,
        "load_scan",
        lambda t: (calls.append(str(t)) if calls is not None else None, started.set(), release.wait(4), real_loader(t))[
            3
        ],
    )
    return started, release


def _scan_file(tmp_path: Path, kind: str = "csv"):
    m = make_scan_measurement(
        [1510.0, 1510.01, 1510.02],
        [[1.0, 2.0, 3.0], [-1.0, -2.0, -3.0]],
        (Detector.DE_2, Detector.DE_1),
        end_wavelength_nm=1510.02,
        resolution_pm=10,
        backend="synthetic",
        completed_at_utc=datetime(2026, 10, 1, tzinfo=UTC),
    )
    return save_scan_fixture(tmp_path, "saved", m, kind=kind, comment="async import test"), m


def _select_open(monkeypatch, path: Path) -> None:
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName", lambda *_a, **_kw: (str(path), "IOPanel"))


def _wait_import_done(qtbot, window, *, owned: bool = False) -> None:
    qtbot.waitUntil(
        lambda: window._scan_import_task is None and (not owned or not window._owned_scan_import_tasks), timeout=5000
    )


@pytest.mark.parametrize(("kind", "overlay"), [("csv", False), ("mat", True)], ids=["csv-open", "mat-overlay"])
def test_async_import_real_schema_roundtrip_offline(qtbot, monkeypatch, tmp_path, shared_scan_io_window, kind, overlay):
    window = _reset_window(shared_scan_io_window)
    path, original = _scan_file(tmp_path, kind)
    _select_open(monkeypatch, path)
    (window._add_scan_to_plot if overlay else window._open_scan_file)()
    assert (
        window._scan_import_task is not None
        and not window.open_scan_action.isEnabled()
        and not window.add_scan_action.isEnabled()
    )
    _wait_import_done(qtbot, window)
    assert window.open_scan_action.isEnabled()
    imported = window.plot_widget.scan_overlays[0].scan if overlay else window.plot_widget.current_imported_scan
    assert imported is not None and (
        len(window.plot_widget.scan_overlays) == 1 if overlay else not window.plot_widget.save_btn.isEnabled()
    )
    assert imported.detectors == original.detectors and imported.comment == "async import test"
    assert not imported.wavelengths_nm.flags.writeable and not imported.detector_data.flags.writeable
    np.testing.assert_array_equal(imported.detector_data, original.detector_data)


def test_async_import_nonblocking_duplicate_rejection_and_repeated_teardown(
    qtbot, monkeypatch, tmp_path, shared_scan_io_window
):
    window = _reset_window(shared_scan_io_window)
    csv_path, _ = _scan_file(tmp_path, "csv")
    mat_path, _ = _scan_file(tmp_path, "mat")
    _select_open(monkeypatch, csv_path)
    calls: list[str] = []
    started, release = _gate_load_scan(monkeypatch, calls)
    try:
        window._open_scan_file()
        qtbot.waitUntil(started.is_set, timeout=3000)
        assert window._scan_import_task is not None and window._scan_import_task.worker_thread.parent() is window
        events = []
        main_window_module.QTimer.singleShot(0, lambda: events.append("responsive"))
        qtbot.waitUntil(lambda: bool(events), timeout=500)
        window._add_scan_to_plot()
        assert len(calls) == 1 and window.plot_widget.current_imported_scan is None
    finally:
        release.set()
    _wait_import_done(qtbot, window, owned=True)
    assert window.plot_widget.current_imported_scan is not None
    assert window.plot_widget.current_imported_scan.source_path == csv_path.resolve()

    monkeypatch.undo()
    _select_open(monkeypatch, mat_path)
    window._open_scan_file()
    assert window._scan_import_task is not None and window._scan_import_task.worker_thread.parent() is window
    _wait_import_done(qtbot, window, owned=True)
    assert (
        window.plot_widget.current_imported_scan.source_path == mat_path.resolve()
        and not window._owned_scan_import_tasks
    )


def test_scan_started_during_parsing_discarded_and_import_error_preserves_plot(
    qtbot, monkeypatch, tmp_path, shared_scan_io_window
):
    window = _reset_window(shared_scan_io_window)
    path, _ = _scan_file(tmp_path)
    _select_open(monkeypatch, path)
    started, release = _gate_load_scan(monkeypatch)
    try:
        window._open_scan_file()
        qtbot.waitUntil(started.is_set, timeout=3000)
        window._handle_ct400_scan_started()
        assert (
            not window.open_scan_action.isEnabled()
            and not window.add_scan_action.isEnabled()
            and not window.plot_widget.load_btn.isEnabled()
        )
        window._handle_ct400_scan_finished()
    finally:
        release.set()
    _wait_import_done(qtbot, window)
    assert window.plot_widget.current_imported_scan is None and window.open_scan_action.isEnabled()
    assert window.add_scan_action.isEnabled() and window.plot_widget.load_btn.isEnabled()

    monkeypatch.setattr(
        main_window_module.QFileDialog,
        "getOpenFileName",
        lambda *_a, **_kw: (window._handle_ct400_scan_started(), (str(path), "CSV"))[1],
    )
    monkeypatch.setattr(main_window_module, "load_scan", lambda _p: (_ for _ in ()).throw(AssertionError("must stop")))
    window._open_scan_file()
    assert window.plot_widget.current_imported_scan is None
    window._handle_ct400_scan_finished()

    _select_open(monkeypatch, path)
    warnings = []
    monkeypatch.setattr(main_window_module.QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    monkeypatch.setattr(main_window_module, "load_scan", lambda _p: (_ for _ in ()).throw(ScanImportError("bad data")))
    window._open_scan_file()
    _wait_import_done(qtbot, window)
    assert len(warnings) == 1 and "bad data" in warnings[0]
    assert window.plot_widget.current_imported_scan is None and window.open_scan_action.isEnabled()


def test_scan_import_close_waits_without_blocking_and_ignores_late_result(qtbot, monkeypatch, tmp_path):
    window = _make_mw(qtbot, tmp_path / "settings.ini", monkeypatch)
    path, _ = _scan_file(tmp_path)
    _select_open(monkeypatch, path)
    started, release = _gate_load_scan(monkeypatch)
    try:
        window._open_scan_file()
        qtbot.waitUntil(started.is_set, timeout=3000)
        window.close()
        assert (
            window._pending_scan_import_close
            and window.isVisible()
            and window.plot_widget.current_imported_scan is None
        )
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert window._scan_import_task is None and window.plot_widget.current_imported_scan is None


def test_import_confirms_unsaved_acquisition_and_preserves_reference(
    qtbot, monkeypatch, tmp_path, shared_scan_io_window
):
    window = _reset_window(shared_scan_io_window)
    settings, scan_dir = window.settings, tmp_path / "scans"
    scan_dir.mkdir()
    scan_path, acquired = _scan_file(scan_dir, "csv")
    corrupt_path = scan_dir / "corrupt.csv"
    corrupt_path.write_text("not an IOPanel scan", encoding="utf-8")

    selected, answers, prompts, warnings = (
        [str(scan_path)],
        [main_window_module.QMessageBox.StandardButton.No, main_window_module.QMessageBox.StandardButton.Yes],
        [],
        [],
    )
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName", lambda *_a, **_kw: (selected[0], "CSV"))
    monkeypatch.setattr(main_window_module.QMessageBox, "question", lambda *a: prompts.append(a[2]) or answers.pop(0))
    monkeypatch.setattr(main_window_module.QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    monkeypatch.setattr(main_window_module.QMessageBox, "information", lambda *_a: None)

    pw = window.plot_widget
    pw.set_measurement(acquired)
    pw.freeze_current_trace()
    frozen = pw.reference_measurement
    pw.saved_files_list, pw.error_list, pw._export_measurement, pw.pending_saves = [], [], acquired, 1
    pw._handle_matlab_save_finished("fig", True, str(tmp_path / "acquired.fig"))
    assert pw.has_unsaved_acquisition()

    def _run_action(fn):
        fn()
        _wait_import_done(qtbot, window)

    with suppress_unsaved_prompts(False):
        _run_action(window._add_scan_to_plot)
        assert pw.current_measurement is acquired and pw.reference_measurement is frozen and len(pw.scan_overlays) == 1
        assert prompts == [] and settings.directory("Paths/scan_import") == scan_dir.resolve()

        _run_action(window._open_scan_file)
        assert pw.current_measurement is acquired and pw.reference_measurement is frozen

        _run_action(window._open_scan_file)
        imported = pw.current_imported_scan
        assert (
            imported is not None and imported.source_path == scan_path.resolve() and pw.reference_measurement is frozen
        )
        assert not pw.has_unsaved_acquisition() and not pw.save_btn.isEnabled() and len(prompts) == 2

        _run_action(pw.load_btn.click)
        assert len(prompts) == 2
        imported, selected[0] = pw.current_imported_scan, str(corrupt_path)
        _run_action(window._open_scan_file)
        assert pw.current_imported_scan is imported and pw.reference_measurement is frozen and warnings

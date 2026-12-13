"""PowerMonitorTraceWidget presentation, visibility, downsampling, and asynchronous export lifetime tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QMessageBox, QToolButton
from scipy.io import loadmat

import logic.power_monitor_export_worker as export_worker_module
from hardware.ct400_types import Detector
from logic.power_monitor_export import build_power_monitor_export_v1
from logic.power_monitor_export_worker import PowerMonitorExportWorker
from logic.power_monitor_recording import PowerMonitorRecordingSample
from tests.pure_helpers import gated_patch, make_pm_acquisition_settings, make_pm_recording
from tests.qt_helpers import cleanup_module_widget, fake_left_click, make_settings, stub_dialog_exec
from tools.qt_test_lifecycle import native_window_roots
from ui import plot_widgets
from ui.main_window import MainWindow
from ui.plot_widgets import PowerMonitorTraceWidget
from ui.power_monitor_export_dialog import PowerMonitorExportRequest
from ui.typography import install_application_fonts

_EQ = np.testing.assert_array_equal


def _settings(detectors=(Detector.DE_1, Detector.DE_3)):
    return make_pm_acquisition_settings(detectors)


def _sample(elapsed: float, vals=(1.0, 3.0), dets=(Detector.DE_1, Detector.DE_3), pout: float = 8.0):
    return PowerMonitorRecordingSample(elapsed, pout, dets, vals)


def _recording(settings, elapsed, detector_data):
    el = np.asarray(elapsed, dtype=float)
    det = np.asarray(detector_data, dtype=float).reshape((len(settings.detectors), len(el)))
    return make_pm_recording(
        settings=settings,
        elapsed_s=el,
        pout_data=np.arange(len(el), dtype=float),
        detector_data=det,
        duration_s=max(2.0, float(el[-1]) if len(el) else 0.0),
    )


def _reset_trace_widget(w: PowerMonitorTraceWidget, settings=None) -> None:
    w.discard_recording()
    w._user_hidden = w._closing_for_power_monitor_export = w._pending_power_monitor_export_close = False
    w.app_settings = settings
    w.resize(640, 480)
    w.plot_widget.getViewBox().enableAutoRange()


@pytest.fixture(scope="module")
def module_trace_widget(qapp, tmp_path_factory):
    previous_roots = native_window_roots(qapp)
    ini = tmp_path_factory.mktemp("pm-trace-mod") / "settings.ini"
    widget = PowerMonitorTraceWidget(make_settings(ini))
    try:
        yield widget, ini
    finally:
        cleanup_module_widget(widget, qapp, previous_roots)


@pytest.fixture
def shared_trace(module_trace_widget):
    w, ini = module_trace_widget
    _reset_trace_widget(w, make_settings(ini))
    try:
        yield w
    finally:
        _reset_trace_widget(w, make_settings(ini))


# =============================================================================
# 1. Trace Widget Axes, Legend, Visibility & Bounded Curve Data
# =============================================================================


def test_trace_uses_shared_power_axis_labels_and_typography(qapp, shared_trace):
    install_application_fonts(qapp)
    b, l_ax = shared_trace.plot_widget.getAxis("bottom"), shared_trace.plot_widget.getAxis("left")
    assert b.labelText == "Elapsed time (s)" and l_ax.labelText == "Power (dBm)"
    assert [b.labelStyle[k] for k in ("font-size", "font-family", "font-weight", "color")] == [
        "12pt",
        "Geist",
        "normal",
        "black",
    ]
    assert l_ax.labelStyle == b.labelStyle


def test_trace_plots_only_selected_detectors_with_actual_times_and_nan_gaps(shared_trace):
    t = shared_trace
    t.start_recording(_settings())
    assert set(t.curve_items) == {Detector.DE_1, Detector.DE_3}
    assert t.plot_widget.getAxis("left").labelText == "Power (dBm)"
    assert t.plot_widget.getAxis("bottom").labelText == "Elapsed time (s)"
    assert [c.opts["name"] for c in t.curve_items.values()] == ["Det 1", "Det 3"]
    assert [c.opts["pen"].color().name() for c in t.curve_items.values()] == ["#1b9e77", "#7570b3"]

    for elapsed, de1, de3 in ((0.25, 1.0, 3.0), (0.63, 2.0, np.nan), (1.42, 4.0, 6.0)):
        t.append_sample(_sample(elapsed, (de1, de3), pout=99.0))
    _EQ(t.elapsed_values, [0.25, 0.63, 1.42])
    _EQ(t.curve_items[Detector.DE_1].getData()[0], [0.25, 0.63, 1.42])
    assert np.isnan(t.curve_items[Detector.DE_3].getData()[1][1])
    _EQ(t.detector_values[Detector.DE_1], [1.0, 2.0, 4.0])


def test_trace_uses_exact_detector_palette_for_all_optical_channels(shared_trace):
    shared_trace.start_recording(_settings((Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)))
    colors = [c.opts["pen"].color().name() for c in shared_trace.curve_items.values()]
    assert colors == ["#1b9e77", "#d95f02", "#7570b3", "#e7298a"]


def test_trace_legend_hides_presentation_only_and_new_recording_resets_visibility(shared_trace):
    t, settings = shared_trace, _settings((Detector.DE_1, Detector.DE_3))
    t.start_recording(settings)
    sample, label = t.legend.items[0]
    click = fake_left_click()
    sample.mouseClickEvent(click)
    assert not t.curve_items[Detector.DE_1].isVisible() and label.opacity() == pytest.approx(0.45)
    t.append_sample(_sample(0.25, (2.0, 3.0), settings.detectors, 1.0))
    t.append_sample(_sample(0.75, (4.0, 5.0), settings.detectors, 1.1))
    _EQ(t.detector_values[Detector.DE_1], [2.0, 4.0])
    _EQ(t.curve_items[Detector.DE_1].getData()[0], [0.25, 0.75])
    _EQ(t.curve_items[Detector.DE_1].getData()[1], [2.0, 4.0])
    sample.mouseClickEvent(click)
    assert t.curve_items[Detector.DE_1].isVisible() and label.opacity() == pytest.approx(1.0)
    sample, _ = t.legend.items[0]
    sample.mouseClickEvent(click)
    t.start_recording(settings)
    assert all(c.isVisible() for c in t.curve_items.values())
    assert all(lbl.opacity() == pytest.approx(1.0) for _s, lbl in t.legend.items)


def test_trace_actions_are_compact_overlays_and_status_collapses(qtbot, shared_trace):
    t = shared_trace
    t.resize(640, 360)
    t.show()
    qtbot.waitExposed(t)
    assert t.overlay_controls.parentWidget() is t.plot_container
    for btn, tip in (
        (t.save_recording_button, "Save Power Monitor recording"),
        (t.close_trace_button, "Close Power Monitor trace"),
    ):
        assert isinstance(btn, QToolButton) and btn.parentWidget() is t.overlay_controls
        assert btn.autoRaise() and btn.toolTip() == tip and btn.accessibleName() == tip
    assert not t.save_recording_button.icon().isNull()
    center = t.close_trace_button.mapTo(t.plot_container, t.close_trace_button.rect().center())
    assert center.x() > t.plot_container.width() * 0.8 and center.y() < 40
    assert t.plot_widget.geometry().height() == t.plot_container.height() and not t.status_label.isVisible()
    t._set_status("Waiting for recorded samples")
    assert t.status_label.isVisible() and t.status_label.text() == "Waiting for recorded samples"
    t._set_status("")
    assert not t.status_label.isVisible()


def test_manual_hide_preserves_live_samples_completion_save_state_and_next_start_reopens(shared_trace):
    t = shared_trace
    t.show()
    t.start_recording(_settings())
    t.append_sample(_sample(0.25))
    btn = t.close_trace_button
    assert isinstance(btn, QToolButton) and btn.text() == chr(215)
    assert btn.toolTip() == "Close Power Monitor trace" and btn.width() <= 32 and btn.height() <= 32
    btn.click()
    assert t.isHidden() and t._user_hidden and t.recording_active and t.settings == _settings()
    assert t.elapsed_values == [0.25] and t.detector_values == {Detector.DE_1: [1.0], Detector.DE_3: [3.0]}
    assert t.current_recording is None and not t.save_recording_button.isEnabled()
    _EQ(t.curve_items[Detector.DE_1].getData()[0], [0.25])
    t.append_sample(_sample(0.75, (2.0, 4.0), pout=7.0))
    assert t.isHidden() and t.elapsed_values == [0.25, 0.75] and t.detector_values[Detector.DE_1] == [1.0, 2.0]
    _EQ(t.curve_items[Detector.DE_1].getData()[0], [0.25])
    t.show()
    _EQ(t.curve_items[Detector.DE_1].getData()[0], [0.25, 0.75])
    btn.click()
    rec = _recording(_settings(), [0.25, 0.7], [[5.0, np.nan], [6.0, 7.0]])
    t.set_completed_recording(rec)
    assert t.isHidden() and t._user_hidden and t.current_recording is rec
    assert not t.recording_active and t.save_recording_button.isEnabled()
    _EQ(t.elapsed_values, rec.elapsed_s)
    assert np.isnan(t.detector_values[Detector.DE_1][1]) and t.detector_values[Detector.DE_3] == [6.0, 7.0]
    t.start_recording(_settings((Detector.DE_2,)))
    assert not t._user_hidden and not t.isHidden() and t.current_recording is None
    assert not t.save_recording_button.isEnabled() and t.elapsed_values == []
    assert t.detector_values == {Detector.DE_2: []} and set(t.curve_items) == {Detector.DE_2}
    completed_b = _recording(_settings((Detector.DE_2,)), [0.25], [[1.0]])
    t.set_completed_recording(completed_b)
    assert t.save_recording_button.isEnabled()
    btn.click()
    assert t.isHidden() and t._user_hidden and t.current_recording is completed_b
    assert t.save_recording_button.isEnabled()


@pytest.mark.parametrize("manually_hidden", [False, True])
def test_mainwindow_completion_respects_manual_trace_visibility(shared_trace, manually_hidden):
    shared_trace.show()
    if manually_hidden:
        shared_trace.close_trace_button.click()
    MainWindow._handle_power_monitor_recording_completed(
        SimpleNamespace(power_monitor_trace_widget=shared_trace), _recording(_settings(), [0.25], [[1.0], [3.0]])
    )
    assert shared_trace.isHidden() is manually_hidden and shared_trace.current_recording is not None


def test_completed_zero_sample_and_zero_detector_recordings_canonicalize_and_discard(shared_trace):
    t, settings = shared_trace, _settings()
    assert not t.save_recording_button.isEnabled()
    t.start_recording(settings)
    assert not t.save_recording_button.isEnabled()
    t.append_sample(PowerMonitorRecordingSample(0.25, 1.0, settings.detectors, (8.0, 9.0)))

    rec = _recording(settings, [0.25, 0.63], [[2.0, np.nan], [5.0, 6.0]])
    t.set_completed_recording(rec)
    assert t.save_recording_button.isEnabled()
    np.testing.assert_array_equal(t.elapsed_values, rec.elapsed_s)
    np.testing.assert_array_equal(t.detector_values[Detector.DE_1], rec.detector_data[0])
    assert not np.isnan(t.detector_values[Detector.DE_3][0]) and np.isnan(t.detector_values[Detector.DE_1][1])

    empty = _recording(settings, [], [[], []])
    t.set_completed_recording(empty)
    assert t.current_recording is empty and not t.save_recording_button.isEnabled()
    assert t.elapsed_values == [] and t.detector_values == {Detector.DE_1: [], Detector.DE_3: []}
    assert t.status_label.text() == "No samples captured"

    t.set_completed_recording(_recording(_settings(()), [], []))
    assert t.curve_items == {} and t.status_label.text() == "No detector channels selected"

    t.start_recording(settings)
    t.append_sample(PowerMonitorRecordingSample(0.25, 1.0, settings.detectors, (8.0, 9.0)))
    t.discard_recording()
    assert t.current_recording is None and not t.save_recording_button.isEnabled()


def test_completed_long_trace_keeps_raw_recording_and_bounds_curve_data(shared_trace):
    t, count = shared_trace, 4_500
    elapsed = np.arange(count, dtype=float) * 0.25
    data = np.vstack((np.sin(elapsed), np.cos(elapsed)))
    data[0, 1321], data[0, 1322], data[0, 2321] = 80.0, np.nan, -80.0
    rec = _recording(_settings(), elapsed, data)
    t.set_completed_recording(rec)
    t.show()
    assert t.current_recording is rec and len(t.elapsed_values) == count
    assert len(t.detector_values[Detector.DE_1]) == count
    px, py = t.curve_items[Detector.DE_1].getData()
    assert len(px) <= 4000
    _EQ(t.elapsed_values, rec.elapsed_s)
    assert py[np.flatnonzero(px == elapsed[1321])[0]] == 80.0 and np.isnan(py).any()
    assert py[np.flatnonzero(px == elapsed[2321])[0]] == -80.0 and px[-1] == elapsed[-1]
    t.plot_widget.setXRange(100.0, 200.0, padding=0)
    assert t.plot_widget.viewRange()[0] == pytest.approx([100.0, 200.0])
    t.discard_recording()
    assert t.current_recording is None and t.elapsed_values == [] and t.detector_values == {}
    assert t.isHidden() and t.curve_items == {}


# 2. Save Recording Dialog Preflight, Staged Export Worker & Deferred Close


def _setup_export(t, tmp_path, monkeypatch, rec=None, *, csv=True, mat=True):
    settings = make_settings(tmp_path / "settings.ini")
    t.app_settings = settings
    t.set_completed_recording(rec or _recording(_settings(), [0.25], [[1.0], [3.0]]))
    req = PowerMonitorExportRequest(tmp_path, "saved", csv, mat, "note")
    stub_dialog_exec(monkeypatch, plot_widgets, "PowerMonitorExportDialog", request_factory=lambda *_a: req)
    return settings


def test_zero_sample_save_reports_no_samples_without_opening_dialog(shared_trace, monkeypatch):
    shared_trace.set_completed_recording(_recording(_settings(), [], [[], []]))
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[1:]))
    monkeypatch.setattr(plot_widgets, "PowerMonitorExportDialog", lambda *_a: pytest.fail("dialog must not open"))
    shared_trace.save_recording()
    assert warnings == [("No Samples", "This recording contains no captured samples and cannot be exported.")]
    assert not shared_trace.save_recording_button.isEnabled()


def test_save_cancel_leaves_preferences_and_files_unchanged(shared_trace, tmp_path, monkeypatch):
    seen, settings = [], make_settings(tmp_path / "settings.ini")
    shared_trace.app_settings = settings
    shared_trace.set_completed_recording(rec := _recording(_settings(), [0.25], [[1.0], [3.0]]))
    orig_fmt, orig_dir = settings.power_monitor_export_formats(), settings.power_monitor_export_directory()

    class _Cancel:
        DialogCode = QDialog.DialogCode

        def __init__(self, _d, base_name, *_a):
            seen.append(base_name)

        exec = lambda self: self.DialogCode.Rejected

    monkeypatch.setattr(plot_widgets, "PowerMonitorExportDialog", _Cancel)
    shared_trace.save_recording()
    assert settings.power_monitor_export_formats() == orig_fmt and settings.power_monitor_export_directory() == orig_dir
    assert list(tmp_path.glob("saved.*")) == []
    assert seen == [rec.started_at_utc.astimezone(UTC).strftime("power_monitor_%Y%m%dT%H%M%SZ")]


@pytest.mark.parametrize(
    ("csv", "mat", "expected"),
    [(True, False, ["saved.csv"]), (False, True, ["saved.mat"]), (True, True, ["saved.csv", "saved.mat"])],
)
def test_save_writes_only_selected_csv_and_or_mat(qtbot, shared_trace, tmp_path, monkeypatch, csv, mat, expected):
    rec = _recording(_settings(), [0.25, 0.66], [[1.0, 2.0], [3.0, 4.0]])
    settings = _setup_export(shared_trace, tmp_path, monkeypatch, rec, csv=csv, mat=mat)
    monkeypatch.setattr(QMessageBox, "information", lambda *_args: None)
    shared_trace.save_recording()
    qtbot.waitUntil(lambda: not shared_trace.power_monitor_export_busy, timeout=5000)
    assert sorted(p.name for p in tmp_path.glob("saved.*")) == sorted(expected)
    assert settings.power_monitor_export_directory() == tmp_path.resolve()
    assert settings.power_monitor_export_formats() == (csv, mat)
    if csv:
        csv_text = (tmp_path / "saved.csv").read_text(encoding="utf-8")
        assert "# DetectorUnit: dBm" in csv_text and "# RequestedPollInterval_ms:" in csv_text
        assert "Elapsed_time_[s], Pout_[dBm]" in csv_text
    if mat:
        mat_data = loadmat(tmp_path / "saved.mat", simplify_cells=True)
        assert mat_data["comment"] == "note" and mat_data["pout_unit"] == "dBm"


def test_overwrite_decline_preflights_only_selected_conflicts_and_keeps_preferences(
    shared_trace, tmp_path, monkeypatch
):
    (tmp_path / "saved.csv").write_text("old", encoding="utf-8")
    settings = _setup_export(shared_trace, tmp_path, monkeypatch)
    questions = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: questions.append(a[2]) or QMessageBox.StandardButton.No)
    monkeypatch.setattr(plot_widgets, "build_power_monitor_export_v1", lambda *_a, **_kw: pytest.fail("must preflight"))
    shared_trace.save_recording()
    assert len(questions) == 1 and "saved.csv" in questions[0] and "saved.mat" not in questions[0]
    assert (tmp_path / "saved.csv").read_text(encoding="utf-8") == "old" and not (tmp_path / "saved.mat").exists()
    assert settings.power_monitor_export_formats() == (True, True)


def test_partial_mat_failure_keeps_csv_and_reports_save_issues(qtbot, shared_trace, tmp_path, monkeypatch):
    import scipy.io as sio

    _setup_export(shared_trace, tmp_path, monkeypatch)
    monkeypatch.setattr(sio, "savemat", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("mat failed")))
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[1]))
    monkeypatch.setattr(QMessageBox, "information", lambda *_a: pytest.fail("unexpected successful-save dialog"))
    shared_trace.save_recording()
    qtbot.waitUntil(lambda: not shared_trace.power_monitor_export_busy, timeout=5000)
    assert (tmp_path / "saved.csv").exists() and not (tmp_path / "saved.mat").exists() and warnings == ["Save Issues"]


def _async_recording():
    now = datetime(2026, 10, 1, tzinfo=UTC)
    return make_pm_recording(
        detectors=(Detector.DE_3, Detector.DE_1),
        elapsed_s=[0.1, 0.23, 0.44],
        pout_data=[-5.0, -4.5, -4.0],
        detector_data=[[3.0, np.nan, 5.0], [1.0, 2.0, 4.0]],
        started_at_utc=now,
        completed_at_utc=now + timedelta(seconds=1),
        duration_s=1.0,
        backend="synthetic",
    )


def _prepare_async_widget(widget, monkeypatch, directory: Path, *, mat: bool = True):
    widget.app_settings = make_settings(directory / "settings.ini")
    widget.set_completed_recording(_async_recording())
    stub_dialog_exec(
        monkeypatch,
        plot_widgets,
        "PowerMonitorExportDialog",
        request_factory=lambda *_a: PowerMonitorExportRequest(directory, "saved", True, mat, "line one\nline two"),
    )
    monkeypatch.setattr(plot_widgets.QMessageBox, "information", lambda *_a: None)
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *_a: None)


def test_power_monitor_staged_export_preserves_format_and_cleans_files(tmp_path):
    payload = build_power_monitor_export_v1(_async_recording(), comment="line one\nline two")
    worker = PowerMonitorExportWorker(
        payload, {"CSV": tmp_path / "saved.csv", "MAT": tmp_path / "saved.mat"}, frozenset()
    )
    outcomes = []
    worker.outcome.connect(outcomes.append)
    worker.run()
    assert len(outcomes) == 1 and outcomes[0].errors == ()
    assert {p.name for p in outcomes[0].saved} == {"saved.csv", "saved.mat"}
    csv_path = tmp_path / "saved.csv"
    csv_text = csv_path.read_text(encoding="utf-8")
    assert "# SampleCount: 3" in csv_text and "# ActiveDetectors: DE_3,DE_1" in csv_text
    assert '# Comment: "line one\\nline two"' in csv_text
    samples = np.loadtxt(csv_path, delimiter=",", comments="#")
    assert samples.shape == (3, 6)
    _EQ(samples[:, 0], [0.1, 0.23, 0.44])
    _EQ(samples[:, 2], [1.0, 2.0, 4.0])
    assert np.isnan(samples[1, 4])
    mat_data = loadmat(tmp_path / "saved.mat", simplify_cells=True)
    assert mat_data["comment"] == "line one\nline two" and mat_data["active_detector_count"] == 2
    _EQ(mat_data["active_detector_ids"], [3, 1])
    assert {p.name for p in tmp_path.iterdir()} == {"saved.csv", "saved.mat"}


def test_power_monitor_export_is_nonblocking_and_widget_close_defers(qtbot, monkeypatch, tmp_path):
    w = PowerMonitorTraceWidget(make_settings(tmp_path / "settings.ini"))
    qtbot.addWidget(w)
    _prepare_async_widget(w, monkeypatch, tmp_path)
    w.show()
    started, release = gated_patch(monkeypatch, export_worker_module, "_write_staged_power_monitor_format", timeout=4.0)
    try:
        w.save_recording()
        qtbot.waitUntil(started.is_set, timeout=3000)
        assert w.power_monitor_export_busy and w._power_monitor_export_task.worker_thread.parent() is w
        assert not w.save_recording_button.isEnabled()
        processed = []
        QTimer.singleShot(0, lambda: processed.append(True))
        qtbot.waitUntil(lambda: bool(processed), timeout=500)
        w.save_recording()
        assert len(w._owned_power_monitor_export_tasks) == 1
        w.close()
        assert w.isVisible()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not w.power_monitor_export_busy and not w.isVisible(), timeout=5000)
    assert (tmp_path / "saved.csv").is_file() and (tmp_path / "saved.mat").is_file()
    assert not list(tmp_path.glob(".iopanel-monitor-*"))


def test_power_monitor_mainwindow_close_defers_until_native_thread_destroyed(qtbot, monkeypatch, tmp_path):
    from tests.qt_helpers import build_test_mainwindow

    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        settings_path=tmp_path / "main.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
        show=True,
    )
    rec = _async_recording()
    window._handle_power_monitor_recording_started(rec.settings)
    window._handle_power_monitor_recording_completed(rec)
    w = window.power_monitor_trace_widget
    assert w is not None
    _prepare_async_widget(w, monkeypatch, tmp_path, mat=False)
    started, release = gated_patch(monkeypatch, export_worker_module, "_write_staged_power_monitor_format", timeout=4.0)
    try:
        w.save_recording()
        qtbot.waitUntil(started.is_set, timeout=3000)
        window.close()
        assert window.isVisible() and window._pending_power_monitor_export_close
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert not w.power_monitor_export_busy and (tmp_path / "saved.csv").is_file()


def test_replaced_recording_remains_selected_after_earlier_export(qtbot, shared_trace, monkeypatch, tmp_path):
    _prepare_async_widget(shared_trace, monkeypatch, tmp_path)
    original = shared_trace.current_recording
    started, release = gated_patch(monkeypatch, export_worker_module, "_write_staged_power_monitor_format", timeout=4.0)
    try:
        shared_trace.save_recording()
        qtbot.waitUntil(started.is_set, timeout=3000)
        shared_trace.start_recording(original.settings)
        assert shared_trace.current_recording is None and not shared_trace.save_recording_button.isEnabled()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not shared_trace.power_monitor_export_busy, timeout=5000)
    assert shared_trace.current_recording is None and not shared_trace.save_recording_button.isEnabled()


def test_trace_legend_signal_connected_once_across_repeated_recordings_and_discards(shared_trace, monkeypatch):
    widget = shared_trace
    settings = _settings((Detector.DE_1, Detector.DE_3))

    for cycle in range(5):
        widget.start_recording(settings)
        widget.append_sample(PowerMonitorRecordingSample(0.25 + cycle, 1.0, settings.detectors, (-10.0, -20.0)))
        widget.set_completed_recording(_recording(settings, [0.25, 0.5], [[-10.0, -11.0], [-20.0, -21.0]]))
        widget.discard_recording()

    widget.start_recording(settings)
    widget.append_sample(PowerMonitorRecordingSample(0.25, 1.0, settings.detectors, (-10.0, -20.0)))

    calls: list[object] = []
    original_toggle = plot_widgets._update_plot_legend_hidden_state

    def counted_toggle(legend, item):
        calls.append(item)
        return original_toggle(legend, item)

    monkeypatch.setattr(plot_widgets, "_update_plot_legend_hidden_state", counted_toggle)
    assert widget.legend is not None
    sample, _label = widget.legend.items[0]
    sample.mouseClickEvent(fake_left_click())

    # Exactly one slot invocation (no duplicate sigSampleClicked accumulation across resets).
    assert len(calls) == 1
    assert not widget.curve_items[Detector.DE_1].isVisible()


def test_completed_recording_binds_numpy_arrays_without_tolist_duplication(shared_trace):
    widget = shared_trace
    settings = _settings((Detector.DE_1, Detector.DE_3))
    recording = _recording(settings, [0.1, 0.2, 0.3], [[-10.0, -11.0, -12.0], [-20.0, np.nan, -22.0]])

    widget.set_completed_recording(recording)

    assert isinstance(widget._elapsed_source, np.ndarray)
    assert np.shares_memory(widget._elapsed_source, recording.elapsed_s)
    assert isinstance(widget._detector_sources[Detector.DE_1], np.ndarray)
    assert np.shares_memory(widget._detector_sources[Detector.DE_1], recording.detector_data)
    assert np.shares_memory(widget._detector_sources[Detector.DE_3], recording.detector_data)
    # Public list properties still work lazily when requested.
    assert widget.elapsed_values == [0.1, 0.2, 0.3]
    assert widget.detector_values[Detector.DE_1] == [-10.0, -11.0, -12.0]
    assert np.isnan(widget.detector_values[Detector.DE_3][1])


def test_trace_axes_disable_auto_si_prefix_across_ranges(qtbot, tmp_path):
    widget = PowerMonitorTraceWidget(make_settings(tmp_path / "settings.ini"))
    qtbot.addWidget(widget)

    for axis in (widget.plot_widget.getAxis("bottom"), widget.plot_widget.getAxis("left")):
        assert axis.autoSIPrefix is False
        axis.setRange(0.0, 1e-4)
        axis.updateAutoSIPrefix()
        assert axis.autoSIPrefixScale == pytest.approx(1.0)
        assert axis.labelUnitPrefix == ""
        axis.setRange(0.0, 1e5)
        axis.updateAutoSIPrefix()
        assert axis.autoSIPrefixScale == pytest.approx(1.0)
        assert axis.labelUnitPrefix == ""
    widget.close()


def test_append_sample_after_completed_recording_rebinds_display_history_raw_values(shared_trace):
    """W2-10: converting ndarray sources to lists on append_sample() must rebind display_history raw sources."""
    widget = shared_trace
    widget.show()
    settings = _settings((Detector.DE_1, Detector.DE_3))
    recording = _recording(settings, [0.1, 0.2, 0.3], [[-10.0, -11.0, -12.0], [-20.0, -21.0, -22.0]])

    widget.set_completed_recording(recording)
    assert isinstance(widget._detector_sources[Detector.DE_1], np.ndarray)
    assert widget.display_history is not None

    # Appending a sample converts ndarray -> list and rebinds display_history without raising ValueError.
    widget.append_sample(PowerMonitorRecordingSample(0.4, 0.0, (Detector.DE_1, Detector.DE_3), (-13.0, -23.0)))
    assert isinstance(widget._elapsed_source, list)
    assert isinstance(widget._detector_sources[Detector.DE_1], list)
    assert isinstance(widget._detector_sources[Detector.DE_3], list)
    assert widget.display_history._values[0] is widget._detector_sources[Detector.DE_1]
    assert widget.display_history._values[1] is widget._detector_sources[Detector.DE_3]
    assert widget.elapsed_values == [0.1, 0.2, 0.3, 0.4]
    assert widget.detector_values[Detector.DE_1] == [-10.0, -11.0, -12.0, -13.0]
    x_data, y_data = widget.curve_items[Detector.DE_1].getData()
    np.testing.assert_allclose(x_data, [0.1, 0.2, 0.3, 0.4])
    np.testing.assert_allclose(y_data, [-10.0, -11.0, -12.0, -13.0])

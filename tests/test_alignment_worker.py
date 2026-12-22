"""Qt adapter, signal/slot wiring, and AlignmentPanel UI/lifecycle tests for AlignmentWorker."""

from __future__ import annotations

import builtins
import logging
import threading
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QThread, QTimer, Signal
from PySide6.QtWidgets import QWidget

from hardware import alignment_worker as aw_mod
from hardware.alignment_worker import (
    DEFAULT_BUTT_Z_MAX_DELTA_UM,
    MAX_MAPPING_POINTS,
    MAX_SPIRAL_POINTS,
    AlignmentCancelledError,
    AlignmentSettings,
    AlignmentWorker,
    MappingResult,
    MappingSettings,
    SpiralSearchSettings,
    estimate_mapping_point_count,
    estimate_spiral_point_count,
)
from hardware.ct400_types import Detector, Enable, PowerData
from hardware.dummy_ct400 import DummyCT400
from logic import alignment_models as am_mod
from tests.pure_helpers import FakeAlignmentPiezo, VirtualClock, make_in_memory_config
from tests.qt_helpers import module_widget_scope, stub_message_boxes
from ui.alignment_panel import AlignmentPanel


def _TrackingPiezo(
    port: str = "FAKE",
    *,
    x: float = 37.5,
    y: float = 37.5,
    z: float = 10.0,
    min_v: float = 0.0,
    max_v: float = 75.0,
    volts_per_nm: float = 0.0037,
) -> FakeAlignmentPiezo:
    return FakeAlignmentPiezo(
        port,
        min_voltage=min_v,
        max_voltage=max_v,
        x=x,
        y=y,
        z=z,
        volts_per_nm=volts_per_nm,
        validate_finite=True,
    )


class _ScriptedCT400(DummyCT400):
    def __init__(self, power_fn) -> None:
        super().__init__(scan_duration=0.0)
        self._power_fn = power_fn
        self.laser_ops: list[Enable] = []
        self.read_calls = 0

    def cmd_laser(self, laser_input, enable, wavelength, power):
        self.laser_ops.append(enable)
        return super().cmd_laser(laser_input, enable, wavelength, power)

    def get_all_powers(self) -> PowerData:
        self.read_calls += 1
        p = float(self._power_fn())
        return PowerData(
            pout=-20.0, detectors={Detector.DE_1: p, Detector.DE_2: -99.0, Detector.DE_3: -99.0, Detector.DE_4: -99.0}
        )


def _instant_sleep(clock: VirtualClock | None = None):
    msleep = clock.sleep_ms if clock is not None else (lambda _ms: None)
    return patch.object(aw_mod, "QThread", SimpleNamespace(msleep=msleep))


def _align_settings(**overrides) -> AlignmentSettings:
    params = {
        "laser_wavelength_nm": 1550.0,
        "laser_power": 1.0,
        "power_unit": "mW",
        "input_port": 1,
        "iterations": 1,
        "step_nm": 100.0,
        "samples_per_point": 1,
        "coupling_type": "butt",
        "settling_time_ms": 0,
    }
    params.update(overrides)
    return AlignmentSettings(**params)


def _mapping_settings(**overrides) -> MappingSettings:
    params = {
        "laser_wavelength_nm": 1550.0,
        "laser_power": 1.0,
        "power_unit": "mW",
        "input_port": 1,
        "x_min_nm": 0,
        "x_max_nm": 1,
        "x_step_nm": 1,
        "y_min_nm": 0,
        "y_max_nm": 1,
        "y_step_nm": 1,
        "samples_per_point": 1,
        "stage_to_map": "left",
        "settling_time_ms": 0,
    }
    params.update(overrides)
    return MappingSettings(**params)


# =============================================================================
# 1. AlignmentWorker Qt Adapter, Re-Exports, Dynamic QThread.msleep & Signals
# =============================================================================


def test_alignment_worker_qt_adapter_reexports_running_state_and_dynamic_msleep() -> None:
    assert not hasattr(aw_mod, "InterruptedError") and issubclass(AlignmentCancelledError, Exception)
    assert AlignmentCancelledError is not builtins.InterruptedError
    assert AlignmentSettings is am_mod.AlignmentSettings
    assert MappingSettings is am_mod.MappingSettings
    assert SpiralSearchSettings is am_mod.SpiralSearchSettings
    assert MappingResult is am_mod.MappingResult
    assert DEFAULT_BUTT_Z_MAX_DELTA_UM == am_mod.DEFAULT_BUTT_Z_MAX_DELTA_UM
    assert estimate_mapping_point_count is am_mod.estimate_mapping_point_count
    assert estimate_spiral_point_count is am_mod.estimate_spiral_point_count

    clock = VirtualClock()
    left, right = _TrackingPiezo("L", x=20.0, y=20.0, z=20.0), _TrackingPiezo("R", x=20.0, y=20.0, z=20.0)
    ct = _ScriptedCT400(lambda: -20.0)
    worker = AlignmentWorker(ct, left, right)  # type: ignore[arg-type]
    assert not worker.is_running
    worker.begin_operation()
    assert worker.is_running
    worker.stop()
    assert not worker.is_running

    # Verify Qt signal bridging and dynamic QThread.msleep patch across mapping and fine alignment.
    map_legacy, map_ready, map_progress, op_done = [], [], [], []
    worker.mapping_finished.connect(lambda *a: map_legacy.append(a))
    worker.mapping_result_ready.connect(map_ready.append)
    worker.mapping_progress.connect(lambda pct, tot: map_progress.append((pct, tot)))
    worker.operation_finished.connect(lambda: op_done.append(True))

    worker.begin_operation()
    with _instant_sleep(clock):
        worker.run_mapping(_mapping_settings(settling_time_ms=17))

    assert len(map_ready) == 1 and len(map_legacy) == 1 and worker.last_mapping_result is map_ready[0]
    assert map_progress[-1] == (100, 4) and op_done == [True] and not worker.is_running
    assert [round(s * 1000) for s in clock.sleeps] == [200, 17, 17, 17, 17]
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE]

    # Mutating hardware/config attributes post-__init__ stays synced with the underlying engine.
    ct2 = _ScriptedCT400(lambda: -15.0)
    left2, right2 = _TrackingPiezo("L2", x=10.0, y=10.0, z=10.0), _TrackingPiezo("R2", x=15.0, y=15.0, z=15.0)
    cfg2 = make_in_memory_config()
    worker.ct400 = ct2  # type: ignore[assignment]
    worker.piezo_left = left2  # type: ignore[assignment]
    worker.piezo_right = right2  # type: ignore[assignment]
    worker.config = cfg2
    assert (worker.ct400, worker.piezo_left, worker.piezo_right, worker.config) == (ct2, left2, right2, cfg2)
    prior_left_writes, prior_right_writes = len(left.writes), len(right.writes)
    worker.begin_operation()
    with _instant_sleep():
        worker.run_mapping(_mapping_settings(stage_to_map="left", settling_time_ms=0))
    worker.begin_operation()
    with _instant_sleep():
        worker.run_mapping(_mapping_settings(stage_to_map="right", settling_time_ms=0))
    assert ct2.laser_ops == [Enable.ENABLE, Enable.DISABLE, Enable.ENABLE, Enable.DISABLE]
    assert len(left2.writes) > 0 and len(right2.writes) > 0
    assert len(left.writes) == prior_left_writes and len(right.writes) == prior_right_writes


# =============================================================================
# 2. AlignmentPanel UI Guards, Validation, Throttling & Async Retirement
# =============================================================================


def _reset_shared_alignment_panel(panel: AlignmentPanel) -> None:
    panel.hide()
    panel.clear_safety_quarantine()
    panel.set_hardware_ready(False)
    panel._ct400_operation_state = "IDLE"
    panel._active_mode = None
    panel._stop_requested = False
    panel.reset_shutdown_state()
    panel._last_mapping_progress_percent = -1
    panel._last_progress_log_time = 0.0
    panel._last_progress_log_message = ""
    panel._last_mapping_result = panel._pending_mapping = None
    panel.butt_coupling_cb.setChecked(True)
    for spin, val in (
        (panel.x_min_spin, -1000),
        (panel.x_max_spin, 1000),
        (panel.y_min_spin, -1000),
        (panel.y_max_spin, 1000),
        (panel.x_step_spin, 100),
        (panel.y_step_spin, 100),
    ):
        spin.setValue(val)
    panel.spiral_radius_spin.setValue(2.0)
    panel.spiral_step_spin.setValue(0.5)
    panel.map_button.setChecked(False)
    panel.align_button.setChecked(False)
    panel.power_label.setText("-- dBm")
    panel.power_bar.setValue(panel.power_bar.minimum())
    panel.map_progress.setValue(0)
    panel.status_label.setText("Status: Idle")


@pytest.fixture(scope="module")
def _module_alignment_panel(qapp):
    with module_widget_scope(qapp, lambda: AlignmentPanel(None, None, None)) as panel:
        yield panel


@pytest.fixture
def shared_alignment_panel(_module_alignment_panel: AlignmentPanel):
    _reset_shared_alignment_panel(_module_alignment_panel)
    try:
        yield _module_alignment_panel
    finally:
        _reset_shared_alignment_panel(_module_alignment_panel)


def test_spiral_alignment_summary_true_positions_and_ui_guards(shared_alignment_panel, monkeypatch, caplog):
    """IOP-016 / NEW-007 / IOP-043 / IOP-052: spiral summary, NaN/Inf power bar, log/progress throttle, grid validation."""
    left, right = _TrackingPiezo("L", x=20.0, y=20.0, z=20.0), _TrackingPiezo("R", x=25.0, y=25.0, z=25.0)
    w = AlignmentWorker(
        _ScriptedCT400(
            lambda: (
                -10.0
                - 2.0 * (left.v["x"] - 22.0) ** 2
                - 2.0 * (left.v["z"] - 21.5) ** 2
                - 2.0 * (right.v["x"] - 26.0) ** 2
                - 2.0 * (right.v["y"] - 26.0) ** 2
            )
        ),
        left,
        right,
    )  # type: ignore[arg-type]
    emitted: list[tuple] = []
    w.alignment_finished.connect(lambda *a: emitted.append(a))
    w.begin_operation()
    with _instant_sleep():
        w.run_spiral_alignment(_align_settings(step_nm=200.0), SpiralSearchSettings(radius_um=1.0, step_um=0.5))
    status, init_p, final_p, init_pos, final_pos = emitted[0]
    assert status == "Alignment successful" and init_pos is not final_pos and final_p > init_p
    assert init_pos["left_x"] == pytest.approx(20.0) and init_pos["left_z"] == pytest.approx(20.0)
    assert final_pos["left_x"] != pytest.approx(20.0) and final_pos["left_z"] != pytest.approx(20.0)

    boxes = stub_message_boxes(monkeypatch)

    panel = shared_alignment_panel
    panel.butt_coupling_cb.setChecked(True)
    panel.on_alignment_finished(status, init_p, final_p, init_pos, final_pos)
    assert len(boxes.informations) == 1 and boxes.informations[0][1] == "Alignment Summary"
    assert (
        f"Z={final_pos['left_z']:.2f}" in boxes.informations[0][2]
        and f"Δ{final_pos['left_z'] - init_pos['left_z']:+.2f}" in boxes.informations[0][2]
    )

    # Power bar NaN/Inf/clamp & log/progress throttling.
    panel.on_progress_update("Valid reading", -25.4, False)
    assert panel.power_label.text() == "-25.40 dBm" and panel.power_bar.value() == -25
    for non_finite in (float("nan"), float("inf"), float("-inf")):
        panel.on_progress_update("Non-finite", non_finite, False)
    assert panel.power_label.text() == "-25.40 dBm" and panel.power_bar.value() == -25
    panel.on_progress_update("Low", -120.0, False)
    assert panel.power_bar.value() == panel.power_bar.minimum()
    panel.on_progress_update("High", 15.0, False)
    assert panel.power_bar.value() == panel.power_bar.maximum()

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="LabApp.AlignmentPanel"):
        for idx in range(200):
            panel.on_progress_update("Spiraling on COM3 (x/z)...", -30.0 + (idx % 3) * 0.1, False)
        panel.on_progress_update("Finished z-axis climb.", -20.0, True)
    info_recs = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(info_recs) <= 5 and any("Finished z-axis climb." in r.getMessage() for r in info_recs)

    set_vals: list[int] = []
    orig_sv = panel.map_progress.setValue
    monkeypatch.setattr(panel.map_progress, "setValue", lambda v: (set_vals.append(v), orig_sv(v)))
    panel._last_mapping_progress_percent = -1
    for _ in range(15):
        panel.on_mapping_progress(42, 5000)
    panel.on_mapping_progress(100, 5000)
    assert set_vals == [42, 100]

    # Inverted and oversized grids & spirals rejected before starting worker.
    panel.set_hardware_ready(True)
    monkeypatch.setattr(panel, "_can_start_operation", lambda: True)
    map_emits, spiral_emits = [], []
    panel.start_mapping_requested.connect(map_emits.append)
    panel.start_spiral_alignment_requested.connect(spiral_emits.append)
    boxes.calls.clear()
    try:
        for x0, x1, y0, y1, xs, ys in (
            (2000, -2000, -1000, 1000, 100, 100),
            (-1000, 1000, 1000, -1000, 100, 100),
            (-5000, 5000, -5000, 5000, 10, 10),
        ):
            panel.x_min_spin.setValue(x0)
            panel.x_max_spin.setValue(x1)
            panel.y_min_spin.setValue(y0)
            panel.y_max_spin.setValue(y1)
            panel.x_step_spin.setValue(xs)
            panel.y_step_spin.setValue(ys)
            panel.map_button.setChecked(True)
            panel.toggle_mapping(True)
            assert panel.map_button.isChecked() is False
        assert f"max {MAX_MAPPING_POINTS:,}" in panel.map_points_label.text()
        panel.spiral_radius_spin.setValue(20.0)
        panel.spiral_step_spin.setValue(0.1)
        panel.toggle_spiral_alignment()
        assert (
            map_emits == []
            and spiral_emits == []
            and len(boxes.calls) == 4
            and f"{MAX_SPIRAL_POINTS:,}" in boxes.calls[-1][3]
        )
        panel.on_mapping_finished(np.array([]), np.array([0.0, 0.5]), np.zeros((0, 2)))
        assert "no data" in panel.status_label.text().lower()
    finally:
        panel.start_mapping_requested.disconnect(map_emits.append)
        panel.start_spiral_alignment_requested.disconnect(spiral_emits.append)


def test_alignment_panel_close_and_delete_later_retire_idle_and_active_workers_without_gui_wait(
    qapp, qtbot, monkeypatch
):
    """IOP-036 / QT-008: AlignmentPanel.close() + deleteLater() (idle & active) retires cleanly without GUI wait()."""

    class _ViewerStub(QWidget):
        colormap_updated = Signal(object, object)

        def cleanup(self) -> None:
            pass

    baseline_threads = set(qapp.findChildren(QThread))

    # Scenario A: idle standalone panel with running worker_thread -> close() + deleteLater() without manual cleanup().
    p_idle = AlignmentPanel(None, None, None)
    monkeypatch.setattr(p_idle, "_create_plot3d_widget", lambda: _ViewerStub(p_idle._plot_host))
    p_idle.set_hardware(DummyCT400(scan_duration=0.0), _TrackingPiezo("L1"), _TrackingPiezo("R1"))
    t_idle = p_idle.worker_thread
    assert t_idle is not None and t_idle.isRunning()
    p_idle.show()
    p_idle.close()
    p_idle.deleteLater()
    qtbot.waitUntil(lambda: not shiboken6.isValid(t_idle) or not t_idle.isRunning(), timeout=5000)

    # Scenario B: mid-alignment panel -> close() refuses synchronously without QThread.wait(),
    # disables laser, performs zero post-cancel piezo moves, and retires cleanly on deleteLater().
    entered, release = threading.Event(), threading.Event()
    laser_ops: list[Enable] = []

    class _BlockingCT400(DummyCT400):
        def cmd_laser(self, laser_input, enable, wavelength, power):
            laser_ops.append(enable)
            return super().cmd_laser(laser_input, enable, wavelength, power)

        def get_all_powers(self):
            entered.set()
            release.wait(timeout=3.0)
            return super().get_all_powers()

    left2, right2 = _TrackingPiezo("L2", x=20.0, y=20.0, z=20.0), _TrackingPiezo("R2", x=20.0, y=20.0, z=20.0)
    panel = AlignmentPanel(None, None, None)
    monkeypatch.setattr(panel, "_create_plot3d_widget", lambda: _ViewerStub(panel._plot_host))
    panel.set_hardware(_BlockingCT400(scan_duration=0.0), left2, right2)
    panel.operation_started.connect(lambda: panel.set_ct400_operation_state("ALIGNMENT"))
    panel.operation_finished.connect(lambda: panel.set_ct400_operation_state("IDLE"))

    worker_thread = panel.worker_thread
    assert worker_thread is not None
    wait_calls_in_close: list[bool] = []
    in_close = [False]
    orig_wait = worker_thread.wait
    monkeypatch.setattr(
        worker_thread,
        "wait",
        lambda *a, **k: (wait_calls_in_close.append(True) if in_close[0] else None, orig_wait(*a, **k))[1],
    )
    orig_settings = panel._alignment_settings
    monkeypatch.setattr(
        panel,
        "_alignment_settings",
        lambda: _align_settings(
            laser_wavelength_nm=orig_settings().laser_wavelength_nm,
            laser_power=orig_settings().laser_power,
            power_unit=orig_settings().power_unit,
            input_port=orig_settings().input_port,
        ),
    )

    panel.show()
    panel.align_button.setChecked(True)
    panel.toggle_alignment(True)
    assert entered.wait(timeout=3.0)
    writes_before_close = len(left2.writes) + len(right2.writes)

    in_close[0] = True
    try:
        assert panel.close() is False
    finally:
        in_close[0] = False

    assert wait_calls_in_close == [] and panel._close_pending is True and panel.cleanup() is False
    panel.deleteLater()
    QTimer.singleShot(0, release.set)
    qtbot.waitUntil(lambda: not shiboken6.isValid(worker_thread) or not worker_thread.isRunning(), timeout=5000)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()

    leaked = [t for t in qapp.findChildren(QThread) if t not in baseline_threads and t.isRunning()]
    assert leaked == [] and Enable.DISABLE in laser_ops
    assert (len(left2.writes) + len(right2.writes)) == writes_before_close

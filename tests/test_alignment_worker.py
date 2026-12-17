"""Zero-sleep alignment worker safety, mode invariants, and AlignmentPanel UI/lifecycle tests."""

from __future__ import annotations

import builtins
import logging
import math
import threading
from ctypes import POINTER, c_double, cast
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QThread, QTimer, Signal
from PySide6.QtWidgets import QMessageBox, QWidget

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
from hardware.piezo import PiezoController
from tests.pure_helpers import FakeAlignmentPiezo, VirtualClock
from tests.qt_helpers import cleanup_module_widget
from tools.qt_test_lifecycle import native_window_roots
from ui import alignment_panel as alignment_panel_module
from ui.alignment_panel import AlignmentPanel


class _TrackingPiezo(FakeAlignmentPiezo):
    """In-memory piezo double recording every voltage write with configurable scale."""

    VOLTS_PER_NM = 0.0037

    def __init__(
        self,
        port: str = "FAKE",
        *,
        x: float = 37.5,
        y: float = 37.5,
        z: float = 10.0,
        min_v: float = 0.0,
        max_v: float = 75.0,
        volts_per_nm: float = 0.0037,
    ) -> None:
        super().__init__(port, min_voltage=min_v, max_voltage=max_v, initial_voltage=x)
        self._voltages = {"x": x, "y": y, "z": z}
        self.v = self._voltages
        self.volts_per_nm = self.VOLTS_PER_NM = volts_per_nm
        self.writes: list[tuple[str, float]] = []

    def set_voltage(self, axis: str, value: float) -> None:
        if not math.isfinite(value):
            raise ValueError(f"Non-finite voltage {value!r}")
        super().set_voltage(axis, value)
        self.writes.append((axis, self._voltages[axis]))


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
        "y_max_nm": 2,
        "y_step_nm": 1,
        "samples_per_point": 1,
        "stage_to_map": "left",
        "settling_time_ms": 0,
    }
    params.update(overrides)
    return MappingSettings(**params)


def _make_dll_worker() -> tuple[AlignmentWorker, SimpleNamespace, _ScriptedCT400]:
    """Build AlignmentWorker backed by a real PiezoController + minimal ctypes fake DLL."""
    voltage = {"x": 5.0, "y": 5.0, "z": 5.0}
    writes: list[tuple[str, float]] = []

    class _MiniDLL:
        def __getattr__(self, method: str):
            for axis in ("x", "y", "z"):
                up = axis.upper()
                ops = {
                    f"Get{up}AxisMinVoltage": "min",
                    f"Get{up}AxisMaxVoltage": "max",
                    f"Get{up}AxisVoltage": "read",
                    f"Set{up}AxisVoltage": "write",
                }
                if method in ops:
                    op = ops[method]

                    def _fn(_h, arg, ax=axis, o=op):
                        if o == "write":
                            v = float(arg.value)
                            voltage[ax] = v
                            writes.append((ax, v))
                        else:
                            cast(arg, POINTER(c_double))[0] = 0.0 if o == "min" else 10.0 if o == "max" else voltage[ax]
                        return 0

                    return _fn
            raise AttributeError(method)

    piezo = object.__new__(PiezoController)
    piezo._dll, piezo.hdl, piezo.port = _MiniDLL(), 1, "SIMULATED-DLL"
    state: dict[str, object] = {"fail_after": None, "override": None}

    def _pwr() -> float:
        if state["fail_after"] is not None and ct.read_calls >= int(state["fail_after"]):  # type: ignore[arg-type]
            raise RuntimeError("injected synthetic power read failure")
        if state["override"] is not None:
            return float(state["override"])  # type: ignore[arg-type]
        return -30.0 + 2 * (voltage["x"] - 5.0) + 3 * (voltage["y"] - 5.0)

    ct = _ScriptedCT400(_pwr)
    return AlignmentWorker(ct, piezo, piezo), SimpleNamespace(voltage=voltage, writes=writes, state=state), ct


# =============================================================================
# 1. Hygiene, Grid Orientation, Error Recovery & Fine/Spiral Bounds
# =============================================================================


def test_alignment_cancelled_error_hygiene_and_threading_event():
    assert not hasattr(aw_mod, "InterruptedError") and issubclass(AlignmentCancelledError, Exception)
    assert AlignmentCancelledError is not builtins.InterruptedError

    worker = AlignmentWorker(DummyCT400(scan_duration=0.0), _TrackingPiezo("L"), _TrackingPiezo("R"))  # type: ignore[arg-type]
    assert (
        isinstance(worker._running_event, threading.Event)
        and not worker._running_event.is_set()
        and not worker._is_running
    )
    worker.begin_operation()
    assert worker._running_event.is_set() and worker._is_running
    worker.stop()
    assert not worker._running_event.is_set() and not worker._is_running


def test_mapping_orientation_restore_and_read_error_recovery():
    clock = VirtualClock()
    worker, dll, ct = _make_dll_worker()
    results, progress, errors = [], [], []
    worker.mapping_finished.connect(lambda *v: results.append(v))
    worker.mapping_progress.connect(lambda *v: progress.append(v))
    worker.error_occurred.connect(errors.append)
    worker.begin_operation()
    with _instant_sleep(clock):
        worker.run_mapping(_mapping_settings(x_max_nm=1, y_max_nm=2, samples_per_point=2, settling_time_ms=3))
    x, y, measured = results[0]
    expected_dbm = -30.0 + (
        2 * x[:, None] * PiezoController.VOLTS_PER_NM * 1000 + 3 * y[None, :] * PiezoController.VOLTS_PER_NM * 1000
    )
    assert errors == [] and measured.shape == (2, 3) and len(progress) == 6 and ct.read_calls == 12
    np.testing.assert_allclose(measured, 10 ** (expected_dbm / 10))
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE] and not worker._is_running
    assert np.isclose(dll.voltage["x"], 5.0) and np.isclose(dll.voltage["y"], 5.0)

    # Read error restores stage position & disables laser.
    worker2, dll2, ct2 = _make_dll_worker()
    dll2.state["fail_after"] = 2
    errs2, fin2 = [], []
    worker2.error_occurred.connect(errs2.append)
    worker2.operation_finished.connect(lambda: fin2.append(True))
    worker2.begin_operation()
    with _instant_sleep():
        worker2.run_mapping(_mapping_settings(x_max_nm=1, y_max_nm=2, settling_time_ms=3))
    assert errs2 and "injected synthetic power read failure" in errs2[0] and fin2 == [True]
    assert ct2.laser_ops == [Enable.ENABLE, Enable.DISABLE] and not worker2._is_running
    assert np.isclose(dll2.voltage["x"], 5.0) and np.isclose(dll2.voltage["y"], 5.0)


@pytest.mark.parametrize("mode", ["fine", "spiral"])
def test_fine_and_spiral_alignment_disable_laser_and_respect_bounds(mode):
    worker, dll, ct = _make_dll_worker()
    dll.state["override"] = -30.0
    settings = _align_settings(step_nm=5.0, settling_time_ms=3)
    completed, errors = [], []
    worker.alignment_finished.connect(lambda *v: completed.append(v))
    worker.error_occurred.connect(errors.append)
    worker.begin_operation()
    with _instant_sleep():
        if mode == "fine":
            worker.run_alignment(settings)
        else:
            worker.run_spiral_alignment(settings, SpiralSearchSettings(radius_um=0.1, step_um=0.1))
    assert errors == [] and len(completed) == 1 and "successful" in completed[0][0]
    assert ct.read_calls > 0 and ct.laser_ops == [Enable.ENABLE, Enable.DISABLE] and not worker._is_running
    assert all(0.0 <= v <= 10.0 for _ax, v in dll.writes)


# =============================================================================
# 2. Butt-Coupling Z Cap, Left-Stage Axis Restriction & Zero Post-Cancel Motion
# =============================================================================


def test_butt_coupling_z_cap_and_left_stage_axis_restriction():
    """IOP-004 / BLIND-006: butt Z climb caps travel delta; left stage sweeps ('x','z') and never axial 'y'."""
    left, right = _TrackingPiezo("L", z=10.0), _TrackingPiezo("R", z=10.0)
    ct = _ScriptedCT400(lambda: -40.0 + 0.3 * left.v["z"])
    worker = AlignmentWorker(ct, left, right)  # type: ignore[arg-type]
    expected_max_v = 10.0 + DEFAULT_BUTT_Z_MAX_DELTA_UM * 1000.0 * left.volts_per_nm
    worker.begin_operation()
    with _instant_sleep():
        worker.run_alignment(_align_settings(iterations=3))
    assert max(v for ax, v in left.writes if ax == "z") <= expected_max_v + 1e-6 and left.v["z"] < 75.0
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE]

    # Explicit butt_z_max_delta_v override + spiral butt mode (left only x/z, right includes y).
    left2, right2 = _TrackingPiezo("L2", x=30.0, y=30.0, z=10.0), _TrackingPiezo("R2", x=30.0, y=30.0, z=10.0)
    w2 = AlignmentWorker(
        _ScriptedCT400(lambda: -20.0 - (left2.v["x"] - 31.0) ** 2 - (left2.v["z"] - 11.0) ** 2), left2, right2
    )  # type: ignore[arg-type]
    w2.begin_operation()
    with _instant_sleep():
        w2.run_spiral_alignment(
            _align_settings(butt_z_max_delta_v=2.0), SpiralSearchSettings(radius_um=2.0, step_um=0.5)
        )
    assert {ax for ax, _ in left2.writes} == {"x", "z"} and "y" in {ax for ax, _ in right2.writes}
    assert max(abs(v - 10.0) for ax, v in left2.writes if ax == "z") <= 2.0 + 1e-6

    # Mapping in butt mode on left stage sweeps ('x', 'z'), never 'y'.
    lm, rm = _TrackingPiezo("LM", x=20.0, y=25.0, z=15.0), _TrackingPiezo("RM", x=20.0, y=25.0, z=15.0)
    wm = AlignmentWorker(_ScriptedCT400(lambda: -15.0), lm, rm)  # type: ignore[arg-type]
    map_res: list[MappingResult] = []
    wm.mapping_result_ready.connect(map_res.append)
    wm.begin_operation()
    with _instant_sleep():
        wm.run_mapping(
            _mapping_settings(
                x_min_nm=-500,
                x_max_nm=500,
                x_step_nm=500,
                y_min_nm=-500,
                y_max_nm=500,
                y_step_nm=500,
                coupling_type="butt",
            )
        )
    assert {ax for ax, _ in lm.writes} == {"x", "z"} and lm.v["y"] == 25.0 and map_res[0].axes == ("x", "z")


@pytest.mark.parametrize(("mode", "stop_on_read"), [("fine", 3), ("spiral", 4), ("mapping", 2)])
def test_zero_post_cancel_piezo_moves_across_all_modes(mode, stop_on_read):
    """IOP-004 / BLIND-006 / IOP-052: cancelling emits zero post-cancel piezo moves and still disables laser."""
    left, right = _TrackingPiezo("L", x=20.0, y=20.0, z=20.0), _TrackingPiezo("R", x=20.0, y=20.0, z=20.0)
    writes_at_cancel: list[int] = []
    holder: list[AlignmentWorker] = []

    def _pwr() -> float:
        if ct.read_calls == stop_on_read:
            holder[0].stop()
            writes_at_cancel.append(len(left.writes) + len(right.writes))
        return -40.0 + 0.3 * left.v["z"] + 0.1 * ct.read_calls

    ct = _ScriptedCT400(_pwr)
    worker = AlignmentWorker(ct, left, right)  # type: ignore[arg-type]
    holder.append(worker)
    finished, maps = [], []
    worker.alignment_finished.connect(lambda *a: finished.append(a))
    worker.mapping_finished.connect(lambda *a: maps.append(a))
    worker.begin_operation()
    with _instant_sleep():
        if mode == "fine":
            worker.run_alignment(_align_settings(step_nm=500.0))
        elif mode == "spiral":
            worker.run_spiral_alignment(_align_settings(), SpiralSearchSettings(radius_um=2.0, step_um=0.5))
        else:
            worker.run_mapping(
                _mapping_settings(
                    x_min_nm=-1000, x_max_nm=1000, x_step_nm=1000, y_min_nm=-1000, y_max_nm=1000, y_step_nm=1000
                )
            )

    assert len(writes_at_cancel) == 1 and (len(left.writes) + len(right.writes)) == writes_at_cancel[0]
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE] and not worker._is_running
    if mode == "mapping":
        assert maps == []
    else:
        assert len(finished) == 1 and finished[0][0] == "Alignment cancelled"
        if mode == "fine":
            assert math.isnan(finished[0][1]) and math.isnan(finished[0][2])


# =============================================================================
# 3. Linear-mW Averaging, Zero -999 Sentinel & Parameter/Overflow Validation
# =============================================================================


def test_read_power_linear_mw_averaging_zero_minus_999_and_cancel():
    """IOP-043 / L-01: linear-mW averaging, -inf = 0 mW, NaN/+Inf clean, cancel raises without -999 sentinel."""
    left, right = _TrackingPiezo("L"), _TrackingPiezo("R")
    for samples, expected in (
        ([-10.0, -20.0], 10.0 * math.log10((0.1 + 0.01) / 2.0)),
        ([-20.0, -20.0, -100.0], 10.0 * math.log10((0.01 + 0.01 + 1e-10) / 3.0)),
        ([-10.0, float("-inf")], 10.0 * math.log10(0.05)),
    ):
        it = iter(samples)
        w = AlignmentWorker(_ScriptedCT400(lambda i=it: next(i)), left, right)  # type: ignore[arg-type]
        w.begin_operation()
        with _instant_sleep():
            assert w._read_power(len(samples)) == pytest.approx(expected, rel=1e-6)

    it_nan = iter([float("nan"), float("inf")])
    w_nan = AlignmentWorker(_ScriptedCT400(lambda: next(it_nan)), left, right)  # type: ignore[arg-type]
    w_nan.begin_operation()
    with _instant_sleep():
        assert math.isnan(w_nan._read_power(2))

    it_neg = iter([float("-inf"), float("-inf")])
    w_neg = AlignmentWorker(_ScriptedCT400(lambda: next(it_neg)), left, right)  # type: ignore[arg-type]
    w_neg.begin_operation()
    with _instant_sleep():
        assert w_neg._read_power(2) == float("-inf")

    holder: list[AlignmentWorker] = []
    ct_c = _ScriptedCT400(lambda: (holder[0].stop() if ct_c.read_calls == 2 else None, -15.0)[1])
    w_c = AlignmentWorker(ct_c, left, right)  # type: ignore[arg-type]
    holder.append(w_c)
    w_c.begin_operation()
    with _instant_sleep(), pytest.raises(AlignmentCancelledError):
        w_c._read_power(4)

    # Progress & alignment_finished never emit -999 sentinel; unknown power unit rejected.
    w_sig = AlignmentWorker(_ScriptedCT400(lambda: -22.5), left, right)  # type: ignore[arg-type]
    prog_p: list[float] = []
    fin_p: list[tuple[float, float]] = []
    w_sig.progress_updated.connect(lambda _m, p, _f: prog_p.append(p))
    w_sig.alignment_finished.connect(lambda _s, p0, p1, _i, _f: fin_p.append((p0, p1)))
    w_sig.begin_operation()
    with _instant_sleep():
        w_sig.run_alignment(_align_settings())
    assert all(not (math.isfinite(p) and abs(p + 999.0) < 1e-6) for p in prog_p)
    assert all(not (math.isfinite(p) and abs(p + 999.0) < 1e-6) for pair in fin_p for p in pair)
    for bad_unit in ("W", "uW", "", "watts"):
        with pytest.raises(ValueError):
            w_sig._get_laser_power_mw(1.0, bad_unit)


def test_spiral_mapping_overflow_coupling_and_clamped_coordinates():
    """IOP-071 / IOP-052 / L-02 / F-04 / R2-04 / IOP-016: settings validation, overflow, clamping & throttling."""
    for radius_um, step_um in (
        (5.0, 0.0),
        (5.0, -0.5),
        (0.0, 0.5),
        (-1.0, 0.5),
        (float("nan"), 0.5),
        (5.0, float("inf")),
        (True, 0.5),
        (20.0, 0.1),
    ):
        with pytest.raises(ValueError):
            SpiralSearchSettings(radius_um=radius_um, step_um=step_um)
    for radius_um, step_um in ((1e200, 1e-200), (1e200, 1.0)):
        with pytest.raises(ValueError, match="overflowed"):
            estimate_spiral_point_count(radius_um, step_um)
        with pytest.raises(ValueError, match="overflowed"):
            SpiralSearchSettings(radius_um=radius_um, step_um=step_um)
    for bad_coupling in ("Butt", "TOP", "grating", "", None):
        with pytest.raises(ValueError, match="coupling_type"):
            _align_settings(coupling_type=bad_coupling)
        with pytest.raises(ValueError, match="coupling_type"):
            _mapping_settings(coupling_type=bad_coupling)
    for bounds in (
        (-1e308, 1e308, 1.0, 0.0, 0.0, 1.0),
        (0.0, 1e300, 1e-20, 0.0, 0.0, 1.0),
        (0.0, 0.0, 1.0, -1e308, 1e308, 1.0),
        (0.0, 0.0, 1.0, 0.0, 1e300, 1e-20),
    ):
        with pytest.raises(ValueError, match="overflowed"):
            estimate_mapping_point_count(*bounds)
        with pytest.raises(ValueError, match="overflowed"):
            _mapping_settings(
                x_min_nm=bounds[0],
                x_max_nm=bounds[1],
                x_step_nm=bounds[2],
                y_min_nm=bounds[3],
                y_max_nm=bounds[4],
                y_step_nm=bounds[5],
            )

    # Fractional/non-divisible bounds never overshoot or exceed 100%.
    for x_min, x_max, x_step, max_pts in ((0.0, 0.0, 0.05, 5), (0.0, 9.5, 10.0, 2)):
        p = _TrackingPiezo("L", x=20.0, y=20.0, z=20.0, volts_per_nm=0.001)
        w = AlignmentWorker(_ScriptedCT400(lambda: -15.0), p, p)  # type: ignore[arg-type]
        prog: list[tuple[int, int]] = []
        res: list[MappingResult] = []
        w.mapping_progress.connect(lambda pct, tot, pr=prog: pr.append((pct, tot)))
        w.mapping_result_ready.connect(res.append)
        w.begin_operation()
        with _instant_sleep():
            w.run_mapping(
                _mapping_settings(
                    x_min_nm=x_min,
                    x_max_nm=x_max,
                    x_step_nm=x_step,
                    y_min_nm=x_min,
                    y_max_nm=x_max,
                    y_step_nm=x_step,
                    max_points=max_pts,
                )
            )
        assert res[0].power_grid_mw.shape == (1, 1) and float(
            np.max(res[0].nominal_x_coords_um * 1000.0)
        ) == pytest.approx(0.0)
        assert prog[-1] == (100, 1) and max(pct for pct, _ in prog) <= 100

    # Clamped voltages mask & actual peak coordinate.
    p_clamp = _TrackingPiezo("L", x=9.0, y=5.0, z=5.0, min_v=0.0, max_v=10.0, volts_per_nm=0.001)
    w_clamp = AlignmentWorker(
        _ScriptedCT400(lambda: 10.0 * math.log10(math.exp(-((p_clamp.v["x"] - 11.0) ** 2) / 2.0) + 1e-4)),
        p_clamp,
        p_clamp,
    )  # type: ignore[arg-type]
    leg, struct = [], []
    w_clamp.mapping_finished.connect(lambda *a: leg.append(a))
    w_clamp.mapping_result_ready.connect(struct.append)
    w_clamp.begin_operation()
    with _instant_sleep():
        w_clamp.run_mapping(
            _mapping_settings(
                x_min_nm=-1000, x_max_nm=3000, x_step_nm=500, y_min_nm=0, y_max_nm=0, y_step_nm=500, coupling_type="top"
            )
        )
    x_um, _, z_mw = leg[0]
    r_c = struct[0]
    assert (
        w_clamp.last_mapping_result is r_c
        and np.all(x_um <= 1.0 + 1e-9)
        and np.all(r_c.actual_axis1_voltages <= 10.0 + 1e-9)
    )
    assert not np.any(r_c.clamped_mask[:5, 0]) and np.all(r_c.clamped_mask[5:, 0])
    assert x_um[int(np.argmax(z_mw[:, 0]))] == pytest.approx(1.0) and r_c.nominal_x_coords_um[-1] == pytest.approx(3.0)

    # Progress throttled to <= 101 signals on >100-point raster (20x10 = 200 pts).
    p_thr = _TrackingPiezo("L", x=30.0, y=30.0, z=30.0, volts_per_nm=0.0001)
    w_thr = AlignmentWorker(_ScriptedCT400(lambda: -20.0), p_thr, p_thr)  # type: ignore[arg-type]
    emitted: list[tuple[int, int]] = []
    w_thr.mapping_progress.connect(lambda pct, tot: emitted.append((pct, tot)))
    w_thr.begin_operation()
    with _instant_sleep():
        w_thr.run_mapping(_mapping_settings(x_min_nm=0, x_max_nm=19, x_step_nm=1, y_min_nm=0, y_max_nm=9, y_step_nm=1))
    assert len(emitted) <= 101 and emitted[-1] == (100, 200)


# =============================================================================
# 4. AlignmentPanel UI Guards, Validation, Throttling & Async Retirement
# =============================================================================


def _reset_shared_alignment_panel(panel: AlignmentPanel) -> None:
    panel.hide()
    panel.clear_safety_quarantine()
    panel.set_hardware_ready(False)
    panel._ct400_operation_state = "IDLE"
    panel._active_mode = None
    panel._stop_requested = panel._shutdown_requested = panel._close_pending = panel._shutdown_complete_emitted = False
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
    prev_roots = native_window_roots(qapp)
    panel = AlignmentPanel(None, None, None)
    try:
        yield panel
    finally:
        cleanup_module_widget(panel, qapp, prev_roots)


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

    dialogs: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        alignment_panel_module.QMessageBox,
        "information",
        lambda _p, t, txt: dialogs.append(("info", t, txt)) or QMessageBox.StandardButton.Ok,
    )
    monkeypatch.setattr(
        alignment_panel_module.QMessageBox,
        "warning",
        lambda _p, t, txt: dialogs.append(("warn", t, txt)) or QMessageBox.StandardButton.Ok,
    )
    monkeypatch.setattr(
        alignment_panel_module.QMessageBox,
        "critical",
        lambda _p, t, txt: dialogs.append(("crit", t, txt)) or QMessageBox.StandardButton.Ok,
    )

    panel = shared_alignment_panel
    panel.butt_coupling_cb.setChecked(True)
    panel.on_alignment_finished(status, init_p, final_p, init_pos, final_pos)
    assert dialogs == [("info", "Alignment Summary", dialogs[0][2])]
    assert (
        f"Z={final_pos['left_z']:.2f}" in dialogs[0][2]
        and f"Δ{final_pos['left_z'] - init_pos['left_z']:+.2f}" in dialogs[0][2]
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
    dialogs.clear()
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
            map_emits == [] and spiral_emits == [] and len(dialogs) == 4 and f"{MAX_SPIRAL_POINTS:,}" in dialogs[-1][2]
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

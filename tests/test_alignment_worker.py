"""Zero-sleep alignment worker safety and mode invariants."""

from __future__ import annotations

import builtins
import logging
import math
import os
import subprocess
import sys
import threading
from ctypes import POINTER, c_double, cast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from PySide6.QtWidgets import QMessageBox

from hardware import alignment_worker
from hardware import alignment_worker as alignment_worker_module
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
from tests.pure_helpers import VirtualClock
from ui import alignment_panel as alignment_panel_module
from ui.alignment_panel import AlignmentPanel

_REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakePiezoDLL:
    def __init__(self) -> None:
        self.voltage = {"x": 5.0, "y": 5.0, "z": 5.0}
        self.writes: list[tuple[str, float]] = []

    def __getattr__(self, method: str):
        for axis in ("x", "y", "z"):
            label = axis.upper()
            operations = {
                f"Get{label}AxisMinVoltage": "min",
                f"Get{label}AxisMaxVoltage": "max",
                f"Get{label}AxisVoltage": "read",
                f"Set{label}AxisVoltage": "write",
            }
            if method not in operations:
                continue
            operation = operations[method]

            def invoke(_handle, argument, *, axis=axis, operation=operation):
                if operation == "write":
                    value = float(argument.value)
                    self.voltage[axis] = value
                    self.writes.append((axis, value))
                else:
                    value = {"min": 0.0, "max": 10.0, "read": self.voltage[axis]}[operation]
                    cast(argument, POINTER(c_double))[0] = value
                return 0

            return invoke
        raise AttributeError(method)


class _FakePowerMeter:
    def __init__(self, dll: _FakePiezoDLL) -> None:
        self.dll = dll
        self.read_calls = 0
        self.laser_states: list[int] = []
        self.fail_after: int | None = None
        self.on_read = None
        self.override_dbm: float | None = None

    def cmd_laser(self, *, laser_input, enable, wavelength, power) -> None:
        del laser_input, wavelength, power
        self.laser_states.append(int(enable))

    def get_all_powers(self) -> PowerData:
        self.read_calls += 1
        if self.fail_after is not None and self.read_calls >= self.fail_after:
            raise RuntimeError("injected synthetic power read failure")
        if self.on_read is not None:
            self.on_read()
        dbm = -30.0 + 2 * (self.dll.voltage["x"] - 5.0) + 3 * (self.dll.voltage["y"] - 5.0)
        result_dbm = self.override_dbm if self.override_dbm is not None else dbm
        return PowerData(pout=0.0, detectors={Detector.DE_1: result_dbm})


def _make_worker() -> tuple[AlignmentWorker, _FakePiezoDLL, _FakePowerMeter]:
    dll = _FakePiezoDLL()
    piezo = object.__new__(PiezoController)
    piezo._dll = dll
    piezo.hdl = 1
    piezo.port = "SIMULATED-DLL"
    meter = _FakePowerMeter(dll)
    return AlignmentWorker(meter, piezo, piezo), dll, meter


def _mapping_settings(width: int, height: int, samples: int = 1) -> MappingSettings:
    return MappingSettings(
        laser_wavelength_nm=1550.0,
        laser_power=1.0,
        power_unit="mW",
        input_port=1,
        x_min_nm=0,
        x_max_nm=width - 1,
        x_step_nm=1,
        y_min_nm=0,
        y_max_nm=height - 1,
        y_step_nm=1,
        samples_per_point=samples,
        stage_to_map="left",
        settling_time_ms=3,
    )


def test_mapping_preserves_grid_orientation_restores_stage_and_disables_laser():
    clock = VirtualClock()
    worker, dll, meter = _make_worker()
    results, progress, errors = [], [], []
    worker.mapping_finished.connect(lambda *values: results.append(values))
    worker.mapping_progress.connect(lambda *values: progress.append(values))
    worker.error_occurred.connect(errors.append)
    worker.begin_operation()

    with patch.object(alignment_worker, "QThread", SimpleNamespace(msleep=clock.sleep_ms)):
        worker.run_mapping(_mapping_settings(2, 3, samples=2))

    assert errors == []
    assert len(results) == 1
    x, y, measured = results[0]
    expected_dbm = -30.0 + (
        2 * x[:, None] * PiezoController.VOLTS_PER_NM * 1000 + 3 * y[None, :] * PiezoController.VOLTS_PER_NM * 1000
    )
    assert measured.shape == (2, 3)
    np.testing.assert_allclose(measured, 10 ** (expected_dbm / 10))
    assert len(progress) == 6
    assert meter.read_calls == 12
    assert meter.laser_states == [1, 0]
    assert not worker._is_running
    assert np.isclose(dll.voltage["x"], 5.0)
    assert np.isclose(dll.voltage["y"], 5.0)


def test_map_restores_position_and_disables_laser_after_read_error():
    clock = VirtualClock()
    worker, dll, meter = _make_worker()
    meter.fail_after = 2
    errors, finished = [], []
    worker.error_occurred.connect(errors.append)
    worker.operation_finished.connect(lambda: finished.append(True))
    worker.begin_operation()

    with patch.object(alignment_worker, "QThread", SimpleNamespace(msleep=clock.sleep_ms)):
        worker.run_mapping(_mapping_settings(2, 3, 1))

    assert errors and "injected synthetic power read failure" in errors[0]
    assert finished == [True]
    assert meter.laser_states == [1, 0]
    assert not worker._is_running
    assert np.isclose(dll.voltage["x"], 5.0)
    assert np.isclose(dll.voltage["y"], 5.0)


def test_mapping_stop_cancels_following_points_without_post_cancel_motion():
    clock = VirtualClock()
    worker, dll, meter = _make_worker()
    writes_at_stop: list[int] = []

    def stop_on_second_read():
        if meter.read_calls == 2:
            worker.stop()
            writes_at_stop.append(len(dll.writes))

    meter.on_read = stop_on_second_read
    results = []
    worker.mapping_finished.connect(lambda *values: results.append(values))
    worker.begin_operation()

    with patch.object(alignment_worker, "QThread", SimpleNamespace(msleep=clock.sleep_ms)):
        worker.run_mapping(_mapping_settings(3, 4, 1))

    assert not results
    assert meter.read_calls == 2
    assert meter.laser_states == [1, 0]
    assert not worker._is_running
    assert writes_at_stop == [4]
    assert len(dll.writes) == 4
    assert np.isclose(dll.voltage["x"], 5.0)
    assert np.isclose(dll.voltage["y"], 5.0 + PiezoController.VOLTS_PER_NM)


@pytest.mark.parametrize("mode", ["fine", "spiral"])
def test_fine_and_spiral_alignment_disable_laser_and_respect_bounds(mode):
    clock = VirtualClock()
    worker, dll, meter = _make_worker()
    meter.override_dbm = -30.0
    settings = AlignmentSettings(
        laser_wavelength_nm=1550.0,
        laser_power=1.0,
        power_unit="mW",
        input_port=1,
        iterations=1,
        step_nm=5.0,
        samples_per_point=1,
        coupling_type="butt",
        settling_time_ms=3,
    )
    completed, errors = [], []
    worker.alignment_finished.connect(lambda *values: completed.append(values))
    worker.error_occurred.connect(errors.append)
    worker.begin_operation()

    with patch.object(alignment_worker, "QThread", SimpleNamespace(msleep=clock.sleep_ms)):
        if mode == "fine":
            worker.run_alignment(settings)
        else:
            worker.run_spiral_alignment(settings, SpiralSearchSettings(radius_um=0.1, step_um=0.1))

    assert errors == []
    assert len(completed) == 1 and "successful" in completed[0][0]
    assert meter.read_calls > 0
    assert meter.laser_states == [1, 0]
    assert not worker._is_running
    assert all(0.0 <= value <= 10.0 for _axis, value in dll.writes)


class TrackingPiezo:
    """In-memory piezo test double recording every voltage write and supporting configurable scale."""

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
        self.port = port
        self.v = {"x": x, "y": y, "z": z}
        self.min_v = min_v
        self.max_v = max_v
        self.volts_per_nm = volts_per_nm
        self.VOLTS_PER_NM = volts_per_nm
        self.writes: list[tuple[str, float]] = []

    def is_connected(self) -> bool:
        return True

    def disconnect(self) -> None:
        return None

    def get_min_voltage(self, _axis: str) -> float:
        return self.min_v

    def get_max_voltage(self, _axis: str) -> float:
        return self.max_v

    def get_voltage(self, axis: str) -> float:
        return self.v[axis]

    def set_voltage(self, axis: str, voltage: float) -> None:
        if not math.isfinite(voltage):
            raise ValueError(f"Non-finite voltage {voltage!r}")
        clamped = max(self.min_v, min(self.max_v, float(voltage)))
        self.v[axis] = clamped
        self.writes.append((axis, clamped))

    def move_nm(self, axis: str, distance_nm: float) -> None:
        self.set_voltage(axis, self.v[axis] + distance_nm * self.volts_per_nm)


class ScriptedCT400(DummyCT400):
    """CT400 simulator double with pluggable power function and laser-command tracking."""

    def __init__(self, power_fn) -> None:
        super().__init__(scan_duration=0.0)
        self._power_fn = power_fn
        self.laser_ops: list[Enable] = []

    def cmd_laser(self, laser_input, enable, wavelength, power):
        self.laser_ops.append(enable)
        return super().cmd_laser(laser_input, enable, wavelength, power)

    def get_all_powers(self) -> PowerData:
        p = float(self._power_fn())
        return PowerData(
            pout=-20.0, detectors={Detector.DE_1: p, Detector.DE_2: -99.0, Detector.DE_3: -99.0, Detector.DE_4: -99.0}
        )


def _instant_sleep():
    return patch.object(alignment_worker_module, "QThread", SimpleNamespace(msleep=lambda _ms: None))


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


# ---------------------------------------------------------------------------
# 1. Builtin InterruptedError hygiene & threading.Event cancellation
# ---------------------------------------------------------------------------


def test_alignment_cancelled_error_does_not_shadow_builtin_interrupted_error():
    """IOP-080: alignment_worker defines AlignmentCancelledError and never shadows builtin InterruptedError."""
    assert not hasattr(alignment_worker_module, "InterruptedError")
    assert issubclass(AlignmentCancelledError, Exception)
    assert AlignmentCancelledError is not builtins.InterruptedError


def test_worker_running_state_uses_threading_event():
    """IOP-036: AlignmentWorker tracks running state with a thread-safe threading.Event."""
    left, right = TrackingPiezo("L"), TrackingPiezo("R")
    worker = AlignmentWorker(DummyCT400(scan_duration=0.0), left, right)  # type: ignore[arg-type]

    assert isinstance(worker._running_event, threading.Event)
    assert not worker._running_event.is_set()
    assert worker._is_running is False

    worker.begin_operation()
    assert worker._running_event.is_set()
    assert worker._is_running is True

    worker.stop()
    assert not worker._running_event.is_set()
    assert worker._is_running is False


# ---------------------------------------------------------------------------
# 2. Butt-coupling Z travel safety cap & left-stage axis restriction
# ---------------------------------------------------------------------------


def test_butt_coupling_z_climb_stops_at_max_delta_cap_across_iterations():
    """IOP-004: monotonically rising Z power stops safely at butt Z travel limit, never slamming 75V rail."""
    left = TrackingPiezo("L", z=10.0, max_v=75.0)
    right = TrackingPiezo("R", z=10.0, max_v=75.0)
    ct = ScriptedCT400(lambda: -40.0 + 0.3 * left.v["z"])
    worker = AlignmentWorker(ct, left, right)  # type: ignore[arg-type]

    settings = _align_settings(iterations=3, step_nm=100.0, coupling_type="butt")
    expected_max_v = 10.0 + DEFAULT_BUTT_Z_MAX_DELTA_UM * 1000.0 * left.volts_per_nm  # 28.5 V

    worker.begin_operation()
    with _instant_sleep():
        worker.run_alignment(settings)

    max_z_written = max(v for ax, v in left.writes if ax == "z")
    assert max_z_written <= expected_max_v + 1e-6
    assert left.v["z"] <= expected_max_v + 1e-6
    assert left.v["z"] < 75.0
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE]

    # Explicit butt_z_max_delta_v override is also honored strictly.
    left2 = TrackingPiezo("L2", z=10.0, max_v=75.0)
    right2 = TrackingPiezo("R2", z=10.0, max_v=75.0)
    ct2 = ScriptedCT400(lambda: -40.0 + 0.3 * left2.v["z"])
    worker2 = AlignmentWorker(ct2, left2, right2)  # type: ignore[arg-type]
    worker2.begin_operation()
    with _instant_sleep():
        worker2.run_alignment(_align_settings(iterations=2, step_nm=100.0, butt_z_max_delta_v=3.0))
    assert max(v for ax, v in left2.writes if ax == "z") <= 13.0 + 1e-6


def test_butt_coupling_left_stage_blocks_axial_y_in_spiral_and_mapping():
    """BLIND-006: butt-coupled left stage sweeps ('x', 'z') — never axial 'y' — in both spiral and mapping."""
    # Spiral alignment in butt mode: left stage touches only x/z (never y); right stage touches x/y.
    left = TrackingPiezo("L", x=30.0, y=30.0, z=10.0)
    right = TrackingPiezo("R", x=30.0, y=30.0, z=10.0)
    ct = ScriptedCT400(lambda: -20.0 - (left.v["x"] - 31.0) ** 2 - (left.v["z"] - 11.0) ** 2)
    worker = AlignmentWorker(ct, left, right)  # type: ignore[arg-type]

    worker.begin_operation()
    with _instant_sleep():
        worker.run_spiral_alignment(
            _align_settings(iterations=1, step_nm=100.0, coupling_type="butt", butt_z_max_delta_v=2.0),
            SpiralSearchSettings(radius_um=2.0, step_um=0.5),
        )

    left_axes = {ax for ax, _ in left.writes}
    right_axes = {ax for ax, _ in right.writes}
    assert "y" not in left_axes
    assert left_axes == {"x", "z"}
    assert "y" in right_axes
    # Spiral Z excursions on butt-coupled left stage also obey butt_z_max_delta_v.
    assert max(abs(v - 10.0) for ax, v in left.writes if ax == "z") <= 2.0 + 1e-6

    # Mapping in butt mode on left stage: sweeps ('x', 'z'), never 'y'.
    left_map = TrackingPiezo("LM", x=20.0, y=25.0, z=15.0)
    right_map = TrackingPiezo("RM", x=20.0, y=25.0, z=15.0)
    ct_map = ScriptedCT400(lambda: -15.0)
    worker_map = AlignmentWorker(ct_map, left_map, right_map)  # type: ignore[arg-type]
    map_results: list[MappingResult] = []
    worker_map.mapping_result_ready.connect(map_results.append)

    worker_map.begin_operation()
    with _instant_sleep():
        worker_map.run_mapping(
            MappingSettings(
                laser_wavelength_nm=1550.0,
                laser_power=1.0,
                power_unit="mW",
                input_port=1,
                x_min_nm=-500,
                x_max_nm=500,
                x_step_nm=500,
                y_min_nm=-500,
                y_max_nm=500,
                y_step_nm=500,
                samples_per_point=1,
                stage_to_map="left",
                settling_time_ms=0,
                coupling_type="butt",
            )
        )

    assert {ax for ax, _ in left_map.writes} == {"x", "z"}
    assert left_map.v["y"] == 25.0
    assert len(map_results) == 1
    assert map_results[0].axes == ("x", "z")


# ---------------------------------------------------------------------------
# 3. Zero post-cancel piezo motion across _climb_hill, spiral, and mapping
# ---------------------------------------------------------------------------


def test_zero_post_cancel_piezo_moves_in_climb_hill():
    """IOP-004: cancelling mid-_climb_hill halts immediately with zero post-cancel set_voltage/move_nm calls."""
    left = TrackingPiezo("L", z=10.0)
    right = TrackingPiezo("R", z=10.0)
    reads = [0]
    writes_at_cancel: list[int] = []
    worker_holder: list[AlignmentWorker] = []

    def power_fn() -> float:
        reads[0] += 1
        if reads[0] == 3:
            worker_holder[0].stop()
            writes_at_cancel.append(len(left.writes) + len(right.writes))
        return -40.0 + 0.3 * left.v["z"]

    ct = ScriptedCT400(power_fn)
    worker = AlignmentWorker(ct, left, right)  # type: ignore[arg-type]
    worker_holder.append(worker)

    finished: list[tuple] = []
    worker.alignment_finished.connect(lambda *args: finished.append(args))
    worker.begin_operation()
    with _instant_sleep():
        worker.run_alignment(_align_settings(step_nm=500.0))

    assert len(writes_at_cancel) == 1
    assert (len(left.writes) + len(right.writes)) == writes_at_cancel[0]
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE]
    assert len(finished) == 1 and finished[0][0] == "Alignment cancelled"
    assert math.isnan(finished[0][1]) and math.isnan(finished[0][2])


def test_zero_post_cancel_piezo_moves_in_spiral_alignment():
    """BLIND-006: cancelling mid-spiral emits zero post-cancel set_voltage calls and still disables laser."""
    left = TrackingPiezo("L", x=20.0, y=20.0, z=20.0)
    right = TrackingPiezo("R", x=20.0, y=20.0, z=20.0)
    reads = [0]
    writes_at_cancel: list[int] = []
    worker_holder: list[AlignmentWorker] = []

    def power_fn() -> float:
        reads[0] += 1
        if reads[0] == 4:
            worker_holder[0].stop()
            writes_at_cancel.append(len(left.writes) + len(right.writes))
        return -25.0 + 0.1 * reads[0]

    ct = ScriptedCT400(power_fn)
    worker = AlignmentWorker(ct, left, right)  # type: ignore[arg-type]
    worker_holder.append(worker)
    finished: list[tuple] = []
    worker.alignment_finished.connect(lambda *args: finished.append(args))

    worker.begin_operation()
    with _instant_sleep():
        worker.run_spiral_alignment(_align_settings(), SpiralSearchSettings(radius_um=2.0, step_um=0.5))

    assert len(writes_at_cancel) == 1
    assert (len(left.writes) + len(right.writes)) == writes_at_cancel[0]
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE]
    assert len(finished) == 1 and finished[0][0] == "Alignment cancelled"


def test_zero_post_cancel_piezo_moves_in_mapping():
    """IOP-004 / IOP-052: cancelling mid-mapping emits zero post-cancel piezo moves and still disables laser."""
    left = TrackingPiezo("L", x=30.0, y=30.0, z=30.0)
    right = TrackingPiezo("R", x=30.0, y=30.0, z=30.0)
    reads = [0]
    writes_at_cancel: list[int] = []
    worker_holder: list[AlignmentWorker] = []

    def power_fn() -> float:
        reads[0] += 1
        if reads[0] == 2:
            worker_holder[0].stop()
            writes_at_cancel.append(len(left.writes) + len(right.writes))
        return -15.0

    ct = ScriptedCT400(power_fn)
    worker = AlignmentWorker(ct, left, right)  # type: ignore[arg-type]
    worker_holder.append(worker)
    maps: list[tuple] = []
    worker.mapping_finished.connect(lambda *args: maps.append(args))

    worker.begin_operation()
    with _instant_sleep():
        worker.run_mapping(
            MappingSettings(
                laser_wavelength_nm=1550.0,
                laser_power=1.0,
                power_unit="mW",
                input_port=1,
                x_min_nm=-1000,
                x_max_nm=1000,
                x_step_nm=1000,
                y_min_nm=-1000,
                y_max_nm=1000,
                y_step_nm=1000,
                samples_per_point=1,
                stage_to_map="left",
                settling_time_ms=0,
            )
        )

    assert len(writes_at_cancel) == 1
    assert (len(left.writes) + len(right.writes)) == writes_at_cancel[0]
    assert maps == []
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE]


# ---------------------------------------------------------------------------
# 4. Linear-mW optical power averaging & zero -999 sentinel
# ---------------------------------------------------------------------------


def test_read_power_averages_in_linear_mw_and_raises_on_cancel_without_sentinel():
    """IOP-043: _read_power averages in linear mW (not dBm) and raises AlignmentCancelledError on stop."""
    left, right = TrackingPiezo("L"), TrackingPiezo("R")

    # [-10 dBm, -20 dBm] -> mean([0.1, 0.01]) = 0.055 mW -> -12.59637 dBm (not -15.0 dBm).
    seq1 = iter([-10.0, -20.0])
    worker = AlignmentWorker(ScriptedCT400(lambda: next(seq1)), left, right)  # type: ignore[arg-type]
    worker.begin_operation()
    with _instant_sleep():
        avg_dbm = worker._read_power(2)
    expected = 10.0 * math.log10((10.0 ** (-1.0) + 10.0 ** (-2.0)) / 2.0)
    assert avg_dbm == pytest.approx(expected, rel=1e-6)
    assert avg_dbm > -13.0

    # Dropout sample [-20, -20, -100] -> linear mean ~ -21.76 dBm (not -46.67 dBm).
    seq2 = iter([-20.0, -20.0, -100.0])
    worker2 = AlignmentWorker(ScriptedCT400(lambda: next(seq2)), left, right)  # type: ignore[arg-type]
    worker2.begin_operation()
    with _instant_sleep():
        avg2 = worker2._read_power(3)
    expected2 = 10.0 * math.log10((0.01 + 0.01 + 1e-10) / 3.0)
    assert avg2 == pytest.approx(expected2, rel=1e-6)

    # All non-finite NaN/+Inf readings return NaN cleanly (never raising domain error).
    seq3 = iter([float("nan"), float("inf")])
    worker3 = AlignmentWorker(ScriptedCT400(lambda: next(seq3)), left, right)  # type: ignore[arg-type]
    worker3.begin_operation()
    with _instant_sleep():
        assert math.isnan(worker3._read_power(2))

    # L-01: -inf dBm represents exact 0.0 mW and must not be dropped during linear-mW averaging.
    seq_neg_inf = iter([float("-inf"), float("-inf")])
    worker_neg_inf = AlignmentWorker(ScriptedCT400(lambda: next(seq_neg_inf)), left, right)  # type: ignore[arg-type]
    worker_neg_inf.begin_operation()
    with _instant_sleep():
        assert worker_neg_inf._read_power(2) == float("-inf")

    seq_mixed_neg_inf = iter([-10.0, float("-inf")])
    worker_mixed = AlignmentWorker(ScriptedCT400(lambda: next(seq_mixed_neg_inf)), left, right)  # type: ignore[arg-type]
    worker_mixed.begin_operation()
    with _instant_sleep():
        assert worker_mixed._read_power(2) == pytest.approx(10.0 * math.log10(0.05), rel=1e-6)

    # Mid-loop stop raises AlignmentCancelledError (never returning -999 sentinel).
    reads = [0]
    worker4_holder: list[AlignmentWorker] = []

    def stop_second():
        reads[0] += 1
        if reads[0] == 2:
            worker4_holder[0].stop()
        return -15.0

    worker4 = AlignmentWorker(ScriptedCT400(stop_second), left, right)  # type: ignore[arg-type]
    worker4_holder.append(worker4)
    worker4.begin_operation()
    with _instant_sleep(), pytest.raises(AlignmentCancelledError):
        worker4._read_power(4)


def test_worker_signals_never_emit_minus_999_sentinel():
    """IOP-043: progress_updated and alignment_finished never leak -999 sentinel values."""
    left = TrackingPiezo("L", x=20.0, y=20.0, z=20.0)
    right = TrackingPiezo("R", x=20.0, y=20.0, z=20.0)
    worker = AlignmentWorker(ScriptedCT400(lambda: -22.5), left, right)  # type: ignore[arg-type]

    progress_powers: list[float] = []
    finished_powers: list[tuple[float, float]] = []
    worker.progress_updated.connect(lambda _msg, p, _fin: progress_powers.append(p))
    worker.alignment_finished.connect(lambda _st, p0, p1, _i, _f: finished_powers.append((p0, p1)))

    worker.begin_operation()
    with _instant_sleep():
        worker.run_alignment(_align_settings())

    assert all(not (math.isfinite(p) and abs(p - (-999.0)) < 1e-6) for p in progress_powers)
    assert all(not (math.isfinite(p) and abs(p - (-999.0)) < 1e-6) for pair in finished_powers for p in pair)


# ---------------------------------------------------------------------------
# 5. Spiral settings validation, initial/final positions, and clamped mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("radius_um", "step_um"),
    [
        (5.0, 0.0),
        (5.0, -0.5),
        (0.0, 0.5),
        (-1.0, 0.5),
        (float("nan"), 0.5),
        (5.0, float("inf")),
        (True, 0.5),
        (20.0, 0.1),  # ~125,664 pts > MAX_SPIRAL_POINTS
    ],
)
def test_spiral_search_settings_rejects_invalid_and_oversized_parameters(radius_um, step_um):
    """IOP-071 / IOP-052: SpiralSearchSettings rejects step_um<=0, non-finite, bool, and oversized spirals."""
    with pytest.raises(ValueError):
        SpiralSearchSettings(radius_um=radius_um, step_um=step_um)


def test_estimate_spiral_point_count_overflow_and_coupling_type_validation():
    """L-02: extreme spiral inputs raise ValueError (not OverflowError); invalid coupling_type raises ValueError."""
    for radius_um, step_um in ((1e200, 1e-200), (1e200, 1.0)):
        with pytest.raises(ValueError, match="overflowed"):
            estimate_spiral_point_count(radius_um, step_um)
        with pytest.raises(ValueError, match="overflowed"):
            SpiralSearchSettings(radius_um=radius_um, step_um=step_um)

    for bad_coupling in ("Butt", "TOP", "grating", "", None):
        with pytest.raises(ValueError, match="coupling_type"):
            _align_settings(coupling_type=bad_coupling)
        with pytest.raises(ValueError, match="coupling_type"):
            MappingSettings(
                laser_wavelength_nm=1550.0,
                laser_power=1.0,
                power_unit="mW",
                input_port=1,
                x_min_nm=-100,
                x_max_nm=100,
                x_step_nm=100,
                y_min_nm=-100,
                y_max_nm=100,
                y_step_nm=100,
                samples_per_point=1,
                stage_to_map="left",
                coupling_type=bad_coupling,  # type: ignore[arg-type]
            )


def test_mapping_fractional_and_non_divisible_bounds_never_overshoot_or_exceed_100_percent():
    """F-04: run_mapping builds exact nx/ny arrays matching estimate_mapping_point_count with no +1 overshoot."""
    for x_min, x_max, x_step, max_pts in (
        (0.0, 0.0, 0.05, 5),
        (0.0, 9.5, 10.0, 2),
    ):
        piezo = TrackingPiezo("L", x=20.0, y=20.0, z=20.0, volts_per_nm=0.001)
        worker = AlignmentWorker(ScriptedCT400(lambda: -15.0), piezo, piezo)  # type: ignore[arg-type]
        progress: list[tuple[int, int]] = []
        results: list[MappingResult] = []
        worker.mapping_progress.connect(lambda pct, total, p=progress: p.append((pct, total)))
        worker.mapping_result_ready.connect(results.append)

        worker.begin_operation()
        with _instant_sleep():
            worker.run_mapping(
                MappingSettings(
                    laser_wavelength_nm=1550.0,
                    laser_power=1.0,
                    power_unit="mW",
                    input_port=1,
                    x_min_nm=x_min,
                    x_max_nm=x_max,
                    x_step_nm=x_step,
                    y_min_nm=x_min,
                    y_max_nm=x_max,
                    y_step_nm=x_step,
                    samples_per_point=1,
                    stage_to_map="left",
                    settling_time_ms=0,
                    max_points=max_pts,
                )
            )

        assert len(results) == 1
        res = results[0]
        assert res.power_grid_mw.shape == (1, 1)
        assert float(np.max(res.nominal_x_coords_um * 1000.0)) == pytest.approx(0.0)
        assert float(np.max(res.nominal_x_coords_um * 1000.0)) <= x_max
        assert progress and max(pct for pct, _ in progress) <= 100
        assert progress[-1] == (100, 1)


@pytest.mark.parametrize(
    ("x_min", "x_max", "x_step", "y_min", "y_max", "y_step"),
    [
        (-1e308, 1e308, 1.0, 0.0, 0.0, 1.0),
        (0.0, 1e300, 1e-20, 0.0, 0.0, 1.0),
        (0.0, 0.0, 1.0, -1e308, 1e308, 1.0),
        (0.0, 0.0, 1.0, 0.0, 1e300, 1e-20),
    ],
)
def test_estimate_mapping_point_count_overflow_raises_value_error(x_min, x_max, x_step, y_min, y_max, y_step):
    """R2-04: extreme mapping spans/ratios raise ValueError instead of OverflowError."""
    with pytest.raises(ValueError, match="overflowed"):
        estimate_mapping_point_count(x_min, x_max, x_step, y_min, y_max, y_step)
    with pytest.raises(ValueError, match="overflowed"):
        MappingSettings(
            laser_wavelength_nm=1550.0,
            laser_power=1.0,
            power_unit="mW",
            input_port=1,
            x_min_nm=x_min,
            x_max_nm=x_max,
            x_step_nm=x_step,
            y_min_nm=y_min,
            y_max_nm=y_max,
            y_step_nm=y_step,
            samples_per_point=1,
            stage_to_map="left",
        )


def test_unknown_power_unit_rejected_cleanly():
    """IOP-071: unknown power units raise ValueError in AlignmentWorker._get_laser_power_mw."""
    left, right = TrackingPiezo("L"), TrackingPiezo("R")
    worker = AlignmentWorker(DummyCT400(scan_duration=0.0), left, right)  # type: ignore[arg-type]
    for bad_unit in ("W", "uW", "", "watts"):
        with pytest.raises(ValueError):
            worker._get_laser_power_mw(1.0, bad_unit)


def test_spiral_alignment_emits_success_status_and_true_initial_vs_final_positions(qtbot, monkeypatch):
    """IOP-016 / NEW-007: spiral alignment snapshots true pre-move positions, emits 'Alignment successful',
    and AlignmentPanel displays Alignment Summary (including left_z in butt mode) instead of warning.
    """
    left = TrackingPiezo("L", x=20.0, y=20.0, z=20.0, min_v=0.0, max_v=75.0)
    right = TrackingPiezo("R", x=25.0, y=25.0, z=25.0, min_v=0.0, max_v=75.0)

    def peak_power() -> float:
        return (
            -10.0
            - 2.0 * (left.v["x"] - 22.0) ** 2
            - 2.0 * (left.v["z"] - 21.5) ** 2
            - 2.0 * (right.v["x"] - 26.0) ** 2
            - 2.0 * (right.v["y"] - 26.0) ** 2
        )

    worker = AlignmentWorker(ScriptedCT400(peak_power), left, right)  # type: ignore[arg-type]
    emitted: list[tuple] = []
    worker.alignment_finished.connect(lambda *args: emitted.append(args))

    worker.begin_operation()
    with _instant_sleep():
        worker.run_spiral_alignment(
            _align_settings(iterations=1, step_nm=200.0, coupling_type="butt"),
            SpiralSearchSettings(radius_um=1.0, step_um=0.5),
        )

    assert len(emitted) == 1
    status, init_p, final_p, init_pos, final_pos = emitted[0]
    assert status == "Alignment successful"
    assert init_pos is not final_pos
    assert init_pos["left_x"] == pytest.approx(20.0)
    assert init_pos["left_z"] == pytest.approx(20.0)
    assert final_pos["left_x"] != pytest.approx(init_pos["left_x"])
    assert final_pos["left_z"] != pytest.approx(init_pos["left_z"])
    assert final_p > init_p

    # Feed into real AlignmentPanel and verify info summary + left_z display.
    dialogs: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        alignment_panel_module.QMessageBox,
        "information",
        lambda _p, title, text: dialogs.append(("info", title, text)) or QMessageBox.StandardButton.Ok,
    )
    monkeypatch.setattr(
        alignment_panel_module.QMessageBox,
        "warning",
        lambda _p, title, text: dialogs.append(("warn", title, text)) or QMessageBox.StandardButton.Ok,
    )
    panel = AlignmentPanel(None, None, None)
    qtbot.addWidget(panel)
    panel.butt_coupling_cb.setChecked(True)
    panel.on_alignment_finished(status, init_p, final_p, init_pos, final_pos)

    assert len(dialogs) == 1
    kind, title, text = dialogs[0]
    assert kind == "info"
    assert title == "Alignment Summary"
    assert f"Z={final_pos['left_z']:.2f}" in text
    assert f"Δ{final_pos['left_z'] - init_pos['left_z']:+.2f}" in text


def test_mapping_records_clamped_voltages_mask_and_actual_peak_coordinate():
    """IOP-016: run_mapping records actual clamped voltages, clamp mask, and real physical coordinates."""
    piezo = TrackingPiezo("L", x=9.0, y=5.0, z=5.0, min_v=0.0, max_v=10.0, volts_per_nm=0.001)

    def gaussian_power() -> float:
        p_mw = math.exp(-((piezo.v["x"] - 11.0) ** 2) / 2.0) + 1e-4
        return 10.0 * math.log10(p_mw)

    worker = AlignmentWorker(ScriptedCT400(gaussian_power), piezo, piezo)  # type: ignore[arg-type]
    legacy_out: list[tuple] = []
    structured_out: list[MappingResult] = []
    worker.mapping_finished.connect(lambda *args: legacy_out.append(args))
    worker.mapping_result_ready.connect(structured_out.append)

    worker.begin_operation()
    with _instant_sleep():
        worker.run_mapping(
            MappingSettings(
                laser_wavelength_nm=1550.0,
                laser_power=1.0,
                power_unit="mW",
                input_port=1,
                x_min_nm=-1000,
                x_max_nm=3000,
                x_step_nm=500,
                y_min_nm=0,
                y_max_nm=0,
                y_step_nm=500,
                samples_per_point=1,
                stage_to_map="left",
                settling_time_ms=0,
                coupling_type="top",
            )
        )

    assert len(legacy_out) == 1 and len(structured_out) == 1
    x_um, _y_um, z_mw = legacy_out[0]
    result = structured_out[0]
    assert worker.last_mapping_result is result

    # Requested +1.5..+3.0 um exceeded the 10 V rail (9.0 + 1.0 = 10.0 V -> +1.0 um max physical offset).
    assert np.all(x_um <= 1.0 + 1e-9)
    assert np.all(result.actual_axis1_voltages <= 10.0 + 1e-9)
    assert result.clamped_mask.dtype == bool
    assert result.clamped_mask.shape == z_mw.shape
    # Indices 0..4 (-1.0..+1.0 um) unclamped; indices 5..8 (+1.5..+3.0 um) clamped.
    assert not np.any(result.clamped_mask[:5, 0])
    assert np.all(result.clamped_mask[5:, 0])
    peak_idx = int(np.argmax(z_mw[:, 0]))
    assert x_um[peak_idx] == pytest.approx(1.0)
    assert result.nominal_x_coords_um[-1] == pytest.approx(3.0)


def test_mapping_progress_is_throttled_to_at_most_101_signals():
    """IOP-052: mapping_progress emits <= 101 updates even for multi-thousand point rasters."""
    piezo = TrackingPiezo("L", x=30.0, y=30.0, z=30.0, volts_per_nm=0.0001)
    worker = AlignmentWorker(ScriptedCT400(lambda: -20.0), piezo, piezo)  # type: ignore[arg-type]
    emitted: list[tuple[int, int]] = []
    worker.mapping_progress.connect(lambda pct, total: emitted.append((pct, total)))

    worker.begin_operation()
    with _instant_sleep():
        worker.run_mapping(
            MappingSettings(
                laser_wavelength_nm=1550.0,
                laser_power=1.0,
                power_unit="mW",
                input_port=1,
                x_min_nm=0,
                x_max_nm=49,
                x_step_nm=1,
                y_min_nm=0,
                y_max_nm=49,
                y_step_nm=1,
                samples_per_point=1,
                stage_to_map="left",
                settling_time_ms=0,
            )
        )

    assert len(emitted) <= 101
    assert emitted[-1] == (100, 2500)


# ---------------------------------------------------------------------------
# 6. AlignmentPanel UI guards, validation, throttling, and lifecycle
# ---------------------------------------------------------------------------


def test_alignment_panel_guards_nan_inf_power_bar_and_throttles_logs(qtbot, caplog):
    """NEW-007 / IOP-043 / IOP-052: NaN/Inf power never crashes power_bar; progress logs & map progress are throttled."""
    panel = AlignmentPanel(None, None, None)
    qtbot.addWidget(panel)

    panel.on_progress_update("Valid reading", -25.4, False)
    assert panel.power_label.text() == "-25.40 dBm"
    assert panel.power_bar.value() == -25

    # NaN / +Inf / -Inf must not crash int(power) or corrupt the bar.
    for non_finite in (float("nan"), float("inf"), float("-inf")):
        panel.on_progress_update("Non-finite reading", non_finite, False)
    assert panel.power_label.text() == "-25.40 dBm"
    assert panel.power_bar.value() == -25

    # Out-of-bar finite power clamps cleanly inside [-80, 0].
    panel.on_progress_update("Very low", -120.0, False)
    assert panel.power_bar.value() == panel.power_bar.minimum()
    panel.on_progress_update("Very high", 15.0, False)
    assert panel.power_bar.value() == panel.power_bar.maximum()

    # High-rate repeating 'Spiraling ...' updates throttle logger.info instead of flooding.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="LabApp.AlignmentPanel"):
        for idx in range(500):
            panel.on_progress_update("Spiraling on COM3 (x/z)...", -30.0 + (idx % 3) * 0.1, False)
        panel.on_progress_update("Finished z-axis climb.", -20.0, True)

    info_records = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(info_records) <= 5
    assert any("Finished z-axis climb." in r.getMessage() for r in info_records)

    # Duplicate mapping progress percentages are coalesced cleanly.
    set_value_calls: list[int] = []
    orig_set_value = panel.map_progress.setValue
    panel.map_progress.setValue = lambda v: (set_value_calls.append(v), orig_set_value(v))  # type: ignore[method-assign]
    panel._last_mapping_progress_percent = -1
    for _ in range(25):
        panel.on_mapping_progress(42, 5000)
    panel.on_mapping_progress(100, 5000)
    assert set_value_calls == [42, 100]


def test_alignment_panel_rejects_inverted_and_oversized_grids_and_spirals(qtbot, monkeypatch):
    """IOP-016 / IOP-052: inverted bounds and oversized raster/spiral grids are rejected before starting worker."""
    panel = AlignmentPanel(None, None, None)
    qtbot.addWidget(panel)
    panel.set_hardware_ready(True)
    panel._can_start_operation = lambda: True  # type: ignore[method-assign]

    map_emits: list[object] = []
    spiral_emits: list[object] = []
    panel.start_mapping_requested.connect(map_emits.append)
    panel.start_spiral_alignment_requested.connect(spiral_emits.append)

    criticals: list[tuple[str, str]] = []
    monkeypatch.setattr(
        alignment_panel_module.QMessageBox,
        "critical",
        lambda _p, title, text: criticals.append((title, text)) or QMessageBox.StandardButton.Ok,
    )

    # Inverted X bounds.
    panel.x_min_spin.setValue(2000)
    panel.x_max_spin.setValue(-2000)
    panel.map_button.setChecked(True)
    panel.toggle_mapping(True)
    assert panel.map_button.isChecked() is False

    # Inverted Y bounds.
    panel.x_min_spin.setValue(-1000)
    panel.x_max_spin.setValue(1000)
    panel.y_min_spin.setValue(1000)
    panel.y_max_spin.setValue(-1000)
    panel.map_button.setChecked(True)
    panel.toggle_mapping(True)
    assert panel.map_button.isChecked() is False

    # Oversized 1M-point raster (-5000..5000 @ 10 nm -> 1,002,001 > MAX_MAPPING_POINTS).
    panel.x_min_spin.setValue(-5000)
    panel.x_max_spin.setValue(5000)
    panel.y_min_spin.setValue(-5000)
    panel.y_max_spin.setValue(5000)
    panel.x_step_spin.setValue(10)
    panel.y_step_spin.setValue(10)
    assert f"max {MAX_MAPPING_POINTS:,}" in panel.map_points_label.text()
    panel.map_button.setChecked(True)
    panel.toggle_mapping(True)
    assert panel.map_button.isChecked() is False

    # Oversized spiral (20 um radius / 0.1 um step -> ~125,664 > MAX_SPIRAL_POINTS).
    panel.spiral_radius_spin.setValue(20.0)
    panel.spiral_step_spin.setValue(0.1)
    panel.toggle_spiral_alignment()

    assert map_emits == []
    assert spiral_emits == []
    assert len(criticals) == 4
    assert f"{MAX_SPIRAL_POINTS:,}" in criticals[-1][1]

    # Empty grid passed directly to on_mapping_finished must not crash on .max().
    panel.on_mapping_finished(np.array([]), np.array([0.0, 0.5]), np.zeros((0, 2)))
    assert "no data" in panel.status_label.text().lower()


def test_alignment_panel_close_defers_and_retires_worker_without_gui_wait(qtbot, monkeypatch):
    """IOP-036 / QT-008: AlignmentPanel.closeEvent() retires active worker asynchronously without GUI QThread.wait()."""
    from PySide6.QtCore import Signal
    from PySide6.QtWidgets import QWidget

    class _ViewerStub(QWidget):
        colormap_updated = Signal(object, object)

        def cleanup(self) -> None:
            pass

    entered = threading.Event()
    release = threading.Event()

    class BlockingCT400(DummyCT400):
        def get_all_powers(self):
            entered.set()
            release.wait(timeout=3.0)
            return super().get_all_powers()

    panel = AlignmentPanel(None, None, None)
    # Use AlignmentPanel's lifecycle-test seam so headless Windows CI runners without desktop OpenGL do not fail paintGL.
    monkeypatch.setattr(panel, "_create_plot3d_widget", lambda: _ViewerStub(panel._plot_host))
    qtbot.addWidget(panel)
    panel.set_hardware(BlockingCT400(scan_duration=0.0), TrackingPiezo("L"), TrackingPiezo("R"))
    panel.operation_started.connect(lambda: panel.set_ct400_operation_state("ALIGNMENT"))
    panel.operation_finished.connect(lambda: panel.set_ct400_operation_state("IDLE"))

    # Spy on QThread.wait during closeEvent / cleanup: GUI closeEvent must never call wait() synchronously.
    wait_calls_in_close: list[bool] = []
    worker_thread = panel.worker_thread
    assert worker_thread is not None
    orig_wait = worker_thread.wait

    in_close = [False]

    def spy_wait(*args, **kwargs):
        if in_close[0]:
            wait_calls_in_close.append(True)
        return orig_wait(*args, **kwargs)

    monkeypatch.setattr(worker_thread, "wait", spy_wait)

    orig_settings = panel._alignment_settings
    monkeypatch.setattr(
        panel,
        "_alignment_settings",
        lambda: AlignmentSettings(
            laser_wavelength_nm=orig_settings().laser_wavelength_nm,
            laser_power=orig_settings().laser_power,
            power_unit=orig_settings().power_unit,
            input_port=orig_settings().input_port,
            iterations=1,
            step_nm=100.0,
            samples_per_point=1,
            coupling_type="butt",
            settling_time_ms=0,
        ),
    )

    panel.show()
    panel.align_button.setChecked(True)
    panel.toggle_alignment(True)
    assert entered.wait(timeout=3.0)

    in_close[0] = True
    try:
        assert panel.close() is False
    finally:
        in_close[0] = False

    assert wait_calls_in_close == []
    assert panel._close_pending is True
    assert panel.cleanup() is False  # idempotent while active

    release.set()
    qtbot.waitUntil(lambda: panel.shutdown_finished and not panel.isVisible(), timeout=5000)
    assert panel.cleanup() is True
    assert panel.cleanup() is True  # idempotent after shutdown


def test_standalone_alignment_panel_close_and_delete_later_exits_zero_in_subprocess():
    """IOP-036 / QT-008 / AGENTS.md:23: standalone AlignmentPanel.close() + deleteLater() both idle and
    mid-alignment retires cleanly with process exit code 0 (never 0xC0000409).
    """
    script = r"""
import sys
import threading
import time
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QThread, QTimer
from PySide6.QtWidgets import QApplication
from hardware.ct400_types import Enable
from hardware.dummy_ct400 import DummyCT400
from ui.alignment_panel import AlignmentPanel

app = QApplication([])

class FakePiezo:
    VOLTS_PER_NM = 0.0037
    def __init__(self, port):
        self.port = port
        self.v = {"x": 20.0, "y": 20.0, "z": 20.0}
        self.writes = []
    def is_connected(self): return True
    def disconnect(self): return None
    def get_min_voltage(self, _a): return 0.0
    def get_max_voltage(self, _a): return 75.0
    def get_voltage(self, a): return self.v[a]
    def set_voltage(self, a, val):
        self.v[a] = float(val)
        self.writes.append((a, float(val)))
    def move_nm(self, a, d):
        self.set_voltage(a, self.v[a] + d * self.VOLTS_PER_NM)

# Scenario A: idle panel with running worker_thread -> close() + deleteLater() without manual cleanup().
p1 = AlignmentPanel(None, None, None)
p1.set_hardware(DummyCT400(scan_duration=0.0), FakePiezo("L1"), FakePiezo("R1"))
p1.show()
p1.close()
p1.deleteLater()

# Scenario B: mid-alignment panel -> close() + deleteLater() immediately while worker is active.
entered = threading.Event()
release = threading.Event()
laser_ops = []

class MidAlignCT400(DummyCT400):
    def cmd_laser(self, laser_input, enable, wavelength, power):
        laser_ops.append(enable)
        return super().cmd_laser(laser_input, enable, wavelength, power)
    def get_all_powers(self):
        entered.set()
        release.wait(timeout=3.0)
        return super().get_all_powers()

left2, right2 = FakePiezo("L2"), FakePiezo("R2")
p2 = AlignmentPanel(None, None, None)
p2.set_hardware(MidAlignCT400(scan_duration=0.0), left2, right2)
p2.operation_started.connect(lambda: p2.set_ct400_operation_state("ALIGNMENT"))
p2.operation_finished.connect(lambda: p2.set_ct400_operation_state("IDLE"))
p2.show()
p2.align_button.setChecked(True)
p2.toggle_alignment(True)
assert entered.wait(timeout=3.0), "AlignmentWorker did not enter get_all_powers"

writes_before_close = len(left2.writes) + len(right2.writes)
p2.close()
p2.deleteLater()
QTimer.singleShot(30, release.set)

deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    running = [t for t in app.findChildren(QThread) if t.isRunning()]
    if not running and Enable.DISABLE in laser_ops:
        break
    time.sleep(0.01)

app.processEvents()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
running = [t.objectName() for t in app.findChildren(QThread) if t.isRunning()]
assert not running, f"Running QThreads leaked: {running}"
assert Enable.DISABLE in laser_ops, f"Laser was not disabled: {laser_ops}"
assert (len(left2.writes) + len(right2.writes)) == writes_before_close, "Post-cancel piezo move occurred!"
print("STANDALONE_ALIGNMENT_CLOSE_OK")
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, (
        f"Subprocess failed with rc={result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    assert "STANDALONE_ALIGNMENT_CLOSE_OK" in result.stdout
    assert "Destroyed while thread" not in result.stderr

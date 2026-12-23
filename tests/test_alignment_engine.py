"""Zero-Qt, zero-private-poke pure unit tests for logic.alignment_engine and logic.alignment_models."""

from __future__ import annotations

import builtins
import math
import threading
from dataclasses import dataclass, field

import numpy as np
import pytest

from hardware.ct400_types import Detector, Enable, LaserInput, PowerData
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_piezo import DummyPiezo
from hardware.interfaces import CT400SafetyIssue
from hardware.piezo import PiezoController
from logic.alignment_engine import (
    AlignmentEngine,
    AlignmentExecutionHooks,
    SpiralStagePlan,
)
from logic.alignment_models import (
    DEFAULT_BUTT_Z_MAX_DELTA_UM,
    MAX_MAPPING_POINTS,
    MAX_SPIRAL_POINTS,
    AlignmentCancelledError,
    AlignmentSettings,
    MappingResult,
    MappingSettings,
    SpiralSearchSettings,
    estimate_mapping_point_count,
    estimate_spiral_point_count,
)
from logic.config_model import AppConfig
from logic.laser_power import laser_power_to_mw
from tests.pure_helpers import FakeAlignmentPiezo, NonSubclassProtocolCT400, VirtualClock


def _tracking_piezo(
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
    def __init__(self, power_fn, *, fail_disable: bool = False) -> None:
        super().__init__(scan_duration=0.0)
        self.power_fn = power_fn
        self.fail_disable = fail_disable
        self.laser_ops: list[Enable] = []
        self.read_calls = 0

    def cmd_laser(self, laser_input, enable, wavelength, power):
        self.laser_ops.append(enable)
        if enable is Enable.DISABLE and self.fail_disable:
            raise RuntimeError("simulated dummy disable failure")
        return super().cmd_laser(laser_input, enable, wavelength, power)

    def get_all_powers(self) -> PowerData:
        self.read_calls += 1
        p = float(self.power_fn())
        return PowerData(
            pout=-20.0,
            detectors={Detector.DE_1: p, Detector.DE_2: -99.0, Detector.DE_3: -99.0, Detector.DE_4: -99.0},
        )


@dataclass
class _RecordingSink:
    events: list[str] = field(default_factory=list)
    progress: list[tuple[str, float, bool]] = field(default_factory=list)
    finished: list[tuple[str, float, float, dict[str, float] | None, dict[str, float] | None]] = field(
        default_factory=list
    )
    errors: list[str] = field(default_factory=list)
    mapping_progress: list[tuple[int, int]] = field(default_factory=list)
    mapping_results: list[MappingResult] = field(default_factory=list)
    safety_issues: list[CT400SafetyIssue] = field(default_factory=list)
    operation_finished_count: int = 0

    def on_progress(self, message: str, power: float, is_final_for_axis: bool) -> None:
        self.events.append("progress")
        self.progress.append((message, power, is_final_for_axis))

    def on_alignment_finished(
        self,
        status: str,
        initial_power: float,
        final_power: float,
        initial_positions: dict[str, float] | None,
        final_positions: dict[str, float] | None,
    ) -> None:
        self.events.append("alignment_finished")
        self.finished.append((status, initial_power, final_power, initial_positions, final_positions))

    def on_error(self, message: str) -> None:
        self.events.append("error")
        self.errors.append(message)

    def on_mapping_progress(self, percent: int, total_points: int) -> None:
        self.events.append("mapping_progress")
        self.mapping_progress.append((percent, total_points))

    def on_mapping_result(self, result: MappingResult) -> None:
        self.events.append("mapping_result")
        self.mapping_results.append(result)

    def on_safety_uncertain(self, issue: CT400SafetyIssue) -> None:
        self.events.append("safety_uncertain")
        self.safety_issues.append(issue)

    def on_operation_finished(self) -> None:
        self.events.append("operation_finished")
        self.operation_finished_count += 1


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


def _make_engine(
    ct,
    left,
    right,
    *,
    config: AppConfig | None = None,
    clock: VirtualClock | None = None,
    sink: _RecordingSink | None = None,
    hooks: AlignmentExecutionHooks | None = None,
) -> tuple[AlignmentEngine, _RecordingSink, VirtualClock]:
    rec = sink if sink is not None else _RecordingSink()
    clk = clock if clock is not None else VirtualClock()
    exec_hooks = hooks if hooks is not None else AlignmentExecutionHooks(sleep_ms=clk.sleep_ms, monotonic=clk.monotonic)
    engine = AlignmentEngine(ct, left, right, config=config, sink=rec, hooks=exec_hooks)
    return engine, rec, clk


def _make_dummy_piezo_engine() -> tuple[AlignmentEngine, DummyPiezo, _ScriptedCT400, dict[str, object], _RecordingSink]:
    piezo = DummyPiezo(
        min_voltage=0.0,
        max_voltage=10.0,
        initial_voltage=5.0,
        volts_per_nm=PiezoController.VOLTS_PER_NM,
        connected=True,
        port="SIMULATED-PIEZO",
    )
    state: dict[str, object] = {"fail_after": None, "override": None}

    def _pwr() -> float:
        if state["fail_after"] is not None and ct.read_calls >= int(state["fail_after"]):  # type: ignore[arg-type]
            raise RuntimeError("injected synthetic power read failure")
        if state["override"] is not None:
            return float(state["override"])  # type: ignore[arg-type]
        return -30.0 + 2.0 * (piezo.get_voltage("x") - 5.0) + 3.0 * (piezo.get_voltage("y") - 5.0)

    ct = _ScriptedCT400(_pwr)
    engine, sink, _ = _make_engine(ct, piezo, piezo)
    return engine, piezo, ct, state, sink


# =============================================================================
# 1. Lifecycle, Mapping Orientation, Error Recovery & Fine/Spiral Bounds
# =============================================================================


def test_alignment_cancelled_error_and_running_event_lifecycle() -> None:
    assert issubclass(AlignmentCancelledError, Exception)
    assert AlignmentCancelledError is not builtins.InterruptedError

    engine, _, _ = _make_engine(DummyCT400(scan_duration=0.0), _tracking_piezo("L"), _tracking_piezo("R"))
    assert isinstance(engine.running_event, threading.Event)
    assert not engine.running_event.is_set() and not engine.is_running
    engine.begin_operation()
    assert engine.running_event.is_set() and engine.is_running
    engine.stop()
    assert not engine.running_event.is_set() and not engine.is_running


def test_mapping_orientation_restore_and_read_error_recovery() -> None:
    engine, piezo, ct, _, sink = _make_dummy_piezo_engine()
    engine.begin_operation()
    res = engine.run_mapping(_mapping_settings(x_max_nm=1, y_max_nm=2, samples_per_point=2, settling_time_ms=3))
    assert res is not None and sink.mapping_results == [res] and engine.last_mapping_result is res
    expected_dbm = -30.0 + (
        2.0 * res.x_coords_um[:, None] * PiezoController.VOLTS_PER_NM * 1000.0
        + 3.0 * res.y_coords_um[None, :] * PiezoController.VOLTS_PER_NM * 1000.0
    )
    assert sink.errors == [] and res.power_grid_mw.shape == (2, 3) and len(sink.mapping_progress) == 6
    assert ct.read_calls == 12 and ct.laser_ops == [Enable.ENABLE, Enable.DISABLE] and not engine.is_running
    np.testing.assert_allclose(res.power_grid_mw, 10 ** (expected_dbm / 10.0))
    assert np.isclose(piezo.get_voltage("x"), 5.0) and np.isclose(piezo.get_voltage("y"), 5.0)

    # Read error restores stage position & disables laser.
    engine2, piezo2, ct2, state2, sink2 = _make_dummy_piezo_engine()
    state2["fail_after"] = 2
    engine2.begin_operation()
    res2 = engine2.run_mapping(_mapping_settings(x_max_nm=1, y_max_nm=2, settling_time_ms=3))
    assert res2 is None and sink2.errors and "injected synthetic power read failure" in sink2.errors[0]
    assert sink2.operation_finished_count == 1 and ct2.laser_ops == [Enable.ENABLE, Enable.DISABLE]
    assert not engine2.is_running
    assert np.isclose(piezo2.get_voltage("x"), 5.0) and np.isclose(piezo2.get_voltage("y"), 5.0)


@pytest.mark.parametrize("mode", ["fine", "spiral"])
def test_fine_and_spiral_alignment_disable_laser_and_respect_bounds(mode: str) -> None:
    engine, piezo, ct, state, sink = _make_dummy_piezo_engine()
    state["override"] = -30.0
    settings = _align_settings(step_nm=5.0, settling_time_ms=3)
    engine.begin_operation()
    if mode == "fine":
        engine.run_alignment(settings)
    else:
        engine.run_spiral_alignment(settings, SpiralSearchSettings(radius_um=0.1, step_um=0.1))
    assert sink.errors == [] and len(sink.finished) == 1 and "successful" in sink.finished[0][0]
    assert ct.read_calls > 0 and ct.laser_ops == [Enable.ENABLE, Enable.DISABLE] and not engine.is_running
    assert all(0.0 <= applied <= 10.0 for _ax, _cmd, applied in piezo.voltage_history)


# =============================================================================
# 2. Butt-Coupling Z Cap, Left-Stage Axis Restriction & Zero Post-Cancel Motion
# =============================================================================


def test_butt_coupling_z_cap_fine_alignment() -> None:
    left, right = _tracking_piezo("L", z=10.0), _tracking_piezo("R", z=10.0)
    ct = _ScriptedCT400(lambda: -40.0 + 0.3 * left.v["z"])
    engine, _, _ = _make_engine(ct, left, right)
    expected_max_v = 10.0 + DEFAULT_BUTT_Z_MAX_DELTA_UM * 1000.0 * left.volts_per_nm
    engine.begin_operation()
    engine.run_alignment(_align_settings(iterations=3))
    assert max(v for ax, v in left.writes if ax == "z") <= expected_max_v + 1e-6 and left.v["z"] < 75.0
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE]


def test_butt_coupling_z_cap_override_and_spiral_axes() -> None:
    left, right = _tracking_piezo("L2", x=30.0, y=30.0, z=10.0), _tracking_piezo("R2", x=30.0, y=30.0, z=10.0)
    ct = _ScriptedCT400(lambda: -20.0 - (left.v["x"] - 31.0) ** 2 - (left.v["z"] - 11.0) ** 2)
    engine, _, _ = _make_engine(ct, left, right)
    engine.begin_operation()
    engine.run_spiral_alignment(
        _align_settings(butt_z_max_delta_v=2.0),
        SpiralSearchSettings(radius_um=2.0, step_um=0.5),
    )
    assert {ax for ax, _ in left.writes} == {"x", "z"} and "y" in {ax for ax, _ in right.writes}
    assert max(abs(v - 10.0) for ax, v in left.writes if ax == "z") <= 2.0 + 1e-6


def test_butt_coupling_mapping_left_stage_sweeps_xz_only() -> None:
    lm, rm = _tracking_piezo("LM", x=20.0, y=25.0, z=15.0), _tracking_piezo("RM", x=20.0, y=25.0, z=15.0)
    engine, sink, _ = _make_engine(_ScriptedCT400(lambda: -15.0), lm, rm)
    engine.begin_operation()
    engine.run_mapping(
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
    assert (
        {ax for ax, _ in lm.writes} == {"x", "z"} and lm.v["y"] == 25.0 and sink.mapping_results[0].axes == ("x", "z")
    )


@pytest.mark.parametrize(("mode", "stop_on_read"), [("fine", 3), ("spiral", 4), ("mapping", 2)])
def test_zero_post_cancel_piezo_moves_across_all_modes(mode: str, stop_on_read: int) -> None:
    """BLIND-006 / IOP-004 / IOP-052: cancelling emits zero post-cancel piezo moves and still disables laser."""
    left, right = _tracking_piezo("L", x=20.0, y=20.0, z=20.0), _tracking_piezo("R", x=20.0, y=20.0, z=20.0)
    writes_at_cancel: list[int] = []
    holder: list[AlignmentEngine] = []

    def _pwr() -> float:
        if ct.read_calls == stop_on_read:
            holder[0].stop()
            writes_at_cancel.append(len(left.writes) + len(right.writes))
        return -40.0 + 0.3 * left.v["z"] + 0.1 * ct.read_calls

    ct = _ScriptedCT400(_pwr)
    engine, sink, _ = _make_engine(ct, left, right)
    holder.append(engine)
    engine.begin_operation()
    if mode == "fine":
        engine.run_alignment(_align_settings(step_nm=500.0))
    elif mode == "spiral":
        engine.run_spiral_alignment(_align_settings(), SpiralSearchSettings(radius_um=2.0, step_um=0.5))
    else:
        engine.run_mapping(
            _mapping_settings(
                x_min_nm=-1000, x_max_nm=1000, x_step_nm=1000, y_min_nm=-1000, y_max_nm=1000, y_step_nm=1000
            )
        )

    assert len(writes_at_cancel) == 1 and (len(left.writes) + len(right.writes)) == writes_at_cancel[0]
    assert ct.laser_ops == [Enable.ENABLE, Enable.DISABLE] and not engine.is_running
    if mode == "mapping":
        assert sink.mapping_results == []
    else:
        assert len(sink.finished) == 1 and sink.finished[0][0] == "Alignment cancelled"
        if mode == "fine":
            assert math.isnan(sink.finished[0][1]) and math.isnan(sink.finished[0][2])


# =============================================================================
# 3. Linear-mW Averaging, Validation, Clamping & Throttling
# =============================================================================


def test_read_power_linear_mw_averaging_edge_values_and_cancel() -> None:
    left, right = _tracking_piezo("L"), _tracking_piezo("R")
    for samples, expected in (
        ([-10.0, -20.0], 10.0 * math.log10((0.1 + 0.01) / 2.0)),
        ([-20.0, -20.0, -100.0], 10.0 * math.log10((0.01 + 0.01 + 1e-10) / 3.0)),
        ([-10.0, float("-inf")], 10.0 * math.log10(0.05)),
    ):
        it = iter(samples)
        engine, _, _ = _make_engine(_ScriptedCT400(lambda i=it: next(i)), left, right)
        engine.begin_operation()
        assert engine.read_power(len(samples)) == pytest.approx(expected, rel=1e-6)

    it_nan = iter([float("nan"), float("inf")])
    eng_nan, _, _ = _make_engine(_ScriptedCT400(lambda: next(it_nan)), left, right)
    eng_nan.begin_operation()
    assert math.isnan(eng_nan.read_power(2))

    it_neg = iter([float("-inf"), float("-inf")])
    eng_neg, _, _ = _make_engine(_ScriptedCT400(lambda: next(it_neg)), left, right)
    eng_neg.begin_operation()
    assert eng_neg.read_power(2) == float("-inf")

    eng_unphys, _, _ = _make_engine(_ScriptedCT400(lambda: 3500.0), left, right)
    eng_unphys.begin_operation()
    with pytest.raises(ValueError, match="Unphysical optical power"):
        eng_unphys.read_power(2)

    holder: list[AlignmentEngine] = []
    ct_c = _ScriptedCT400(lambda: (holder[0].stop() if ct_c.read_calls == 2 else None, -15.0)[1])
    eng_c, _, _ = _make_engine(ct_c, left, right)
    holder.append(eng_c)
    eng_c.begin_operation()
    with pytest.raises(AlignmentCancelledError):
        eng_c.read_power(4)

    # Progress & finished callbacks never emit -999 sentinel; invalid power units rejected.
    eng_sig, sink_sig, _ = _make_engine(_ScriptedCT400(lambda: -22.5), left, right)
    eng_sig.begin_operation()
    eng_sig.run_alignment(_align_settings())
    assert all(not (math.isfinite(p) and abs(p + 999.0) < 1e-6) for _, p, _ in sink_sig.progress)
    assert all(
        not (math.isfinite(p) and abs(p + 999.0) < 1e-6) for _, p0, p1, _, _ in sink_sig.finished for p in (p0, p1)
    )
    for bad_unit in ("W", "uW", "", "watts"):
        with pytest.raises(ValueError):
            laser_power_to_mw(1.0, bad_unit)


def test_spiral_and_mapping_validation_overflow_and_coupling_type() -> None:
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
    assert MAX_MAPPING_POINTS == 10_000 and MAX_SPIRAL_POINTS == 10_000


def test_mapping_fractional_bounds_clamped_coordinates_and_progress_throttling() -> None:
    # Fractional/non-divisible bounds never overshoot or exceed 100%.
    for x_min, x_max, x_step, max_pts in ((0.0, 0.0, 0.05, 5), (0.0, 9.5, 10.0, 2)):
        p = _tracking_piezo("L", x=20.0, y=20.0, z=20.0, volts_per_nm=0.001)
        engine, sink, _ = _make_engine(_ScriptedCT400(lambda: -15.0), p, p)
        engine.begin_operation()
        engine.run_mapping(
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
        res = sink.mapping_results[0]
        assert res.power_grid_mw.shape == (1, 1)
        assert float(np.max(res.nominal_x_coords_um * 1000.0)) == pytest.approx(0.0)
        assert sink.mapping_progress[-1] == (100, 1) and max(pct for pct, _ in sink.mapping_progress) <= 100

    # Clamped voltages mask & actual peak coordinate.
    p_clamp = _tracking_piezo("L", x=9.0, y=5.0, z=5.0, min_v=0.0, max_v=10.0, volts_per_nm=0.001)
    engine_c, sink_c, _ = _make_engine(
        _ScriptedCT400(lambda: 10.0 * math.log10(math.exp(-((p_clamp.v["x"] - 11.0) ** 2) / 2.0) + 1e-4)),
        p_clamp,
        p_clamp,
    )
    engine_c.begin_operation()
    engine_c.run_mapping(
        _mapping_settings(
            x_min_nm=-1000, x_max_nm=3000, x_step_nm=500, y_min_nm=0, y_max_nm=0, y_step_nm=500, coupling_type="top"
        )
    )
    r_c = sink_c.mapping_results[0]
    assert (
        engine_c.last_mapping_result is r_c
        and np.all(r_c.x_coords_um <= 1.0 + 1e-9)
        and np.all(r_c.actual_axis1_voltages <= 10.0 + 1e-9)
    )
    assert not np.any(r_c.clamped_mask[:5, 0]) and np.all(r_c.clamped_mask[5:, 0])
    assert r_c.x_coords_um[int(np.argmax(r_c.power_grid_mw[:, 0]))] == pytest.approx(1.0)
    assert r_c.nominal_x_coords_um[-1] == pytest.approx(3.0)

    # Progress throttled to <= 101 callbacks on 200-point raster.
    p_thr = _tracking_piezo("L", x=30.0, y=30.0, z=30.0, volts_per_nm=0.0001)
    engine_t, sink_t, _ = _make_engine(_ScriptedCT400(lambda: -20.0), p_thr, p_thr)
    engine_t.begin_operation()
    engine_t.run_mapping(_mapping_settings(x_min_nm=0, x_max_nm=19, x_step_nm=1, y_min_nm=0, y_max_nm=9, y_step_nm=1))
    assert len(sink_t.mapping_progress) <= 101 and sink_t.mapping_progress[-1] == (100, 200)


# =============================================================================
# 4. Exact VirtualClock Delays, Progress Sink, Hooks & Non-Simulated Safety
# =============================================================================


def test_virtual_clock_exact_delays_for_prepare_power_fine_spiral_and_mapping() -> None:
    """Verify exact 200/100/50/20/settling_time_ms delays via VirtualClock with zero wall-clock sleeps."""
    left, right = _tracking_piezo("L", x=20.0, y=20.0, z=20.0), _tracking_piezo("R", x=20.0, y=20.0, z=20.0)

    # 1. prepare_laser sleeps exactly 200 ms.
    clk_prep = VirtualClock()
    eng_prep, _, _ = _make_engine(_ScriptedCT400(lambda: -25.0), left, right, clock=clk_prep)
    eng_prep.prepare_laser(_align_settings())
    assert [round(s * 1000) for s in clk_prep.sleeps] == [200]

    # 2. Multi-sample read_power sleeps exactly 20 ms per sample.
    clk_pwr = VirtualClock()
    eng_pwr, _, _ = _make_engine(_ScriptedCT400(lambda: -25.0), left, right, clock=clk_pwr)
    eng_pwr.begin_operation()
    eng_pwr.read_power(3)
    assert [round(s * 1000) for s in clk_pwr.sleeps] == [20, 20, 20]

    # 3. Single-axis climb_hill with flat power: 50ms reset + settling_time_ms step x2 directions + final settling.
    clk_climb = VirtualClock()
    eng_climb, _, _ = _make_engine(_ScriptedCT400(lambda: -25.0), left, right, clock=clk_climb)
    eng_climb.begin_operation()
    eng_climb.climb_hill(left, "x", _align_settings(settling_time_ms=77))
    assert [round(s * 1000) for s in clk_climb.sleeps] == [50, 77, 50, 77, 77]

    # 4. Spiral alignment records 200ms prepare, 50ms per spiral step, 100ms per stage peak settle, and settling_time_ms.
    clk_spiral = VirtualClock()
    eng_spiral, _, _ = _make_engine(_ScriptedCT400(lambda: -25.0), left, right, clock=clk_spiral)
    eng_spiral.begin_operation()
    eng_spiral.run_spiral_alignment(
        _align_settings(settling_time_ms=33),
        SpiralSearchSettings(radius_um=0.1, step_um=0.1),
    )
    spiral_ms = [round(s * 1000) for s in clk_spiral.sleeps]
    assert spiral_ms[0] == 200
    assert spiral_ms.count(100) == 2  # Left + Right spiral peak settle
    assert 50 in spiral_ms and 33 in spiral_ms

    # 5. Mapping records 200ms prepare + settling_time_ms per raster point (2x2 = 4 points).
    clk_map = VirtualClock()
    eng_map, _, _ = _make_engine(_ScriptedCT400(lambda: -25.0), left, right, clock=clk_map)
    eng_map.begin_operation()
    eng_map.run_mapping(
        _mapping_settings(x_min_nm=0, x_max_nm=1, x_step_nm=1, y_min_nm=0, y_max_nm=1, y_step_nm=1, settling_time_ms=41)
    )
    assert [round(s * 1000) for s in clk_map.sleeps] == [200, 41, 41, 41, 41]


def test_progress_sink_protocol_receives_all_alignment_and_mapping_callbacks() -> None:
    left, right = _tracking_piezo("L", x=20.0, y=20.0, z=20.0), _tracking_piezo("R", x=25.0, y=25.0, z=25.0)
    ct = _ScriptedCT400(lambda: -15.0 - (left.v["x"] - 20.5) ** 2 - (right.v["y"] - 25.5) ** 2)
    engine, sink, _ = _make_engine(ct, left, right)

    engine.begin_operation()
    engine.run_alignment(_align_settings(step_nm=100.0))
    assert "progress" in sink.events and "alignment_finished" in sink.events
    assert sink.events[-1] == "operation_finished" and sink.operation_finished_count == 1
    assert any(is_final for _, _, is_final in sink.progress)
    assert sink.finished[0][0] == "Alignment successful" and sink.finished[0][3] is not None

    engine.begin_operation()
    res = engine.run_mapping(
        _mapping_settings(x_min_nm=0, x_max_nm=1, x_step_nm=1, y_min_nm=0, y_max_nm=0, y_step_nm=1)
    )
    assert res is not None and sink.mapping_results == [res] and sink.operation_finished_count == 2
    assert sink.mapping_progress[-1] == (100, 2)


def test_non_simulated_ct400_disable_failure_returns_safety_issue_and_notifies_sink() -> None:
    """Non-simulated CT400 laser-disable failure produces CT400SafetyIssue; simulated CT400 returns None."""
    dev = NonSubclassProtocolCT400(fail_disable=True)
    left, right = _tracking_piezo("LEFT"), _tracking_piezo("RIGHT")
    engine, sink, _ = _make_engine(dev, left, right)
    settings = _align_settings(coupling_type="top")

    engine.begin_operation()
    engine.run_alignment(settings)

    assert engine.recovery_required is True
    issue = engine.safety_issue()
    assert issue is not None
    assert (
        issue.device is dev
        and issue.laser_input is LaserInput.LI_1
        and issue.cleanup_failed is True
        and issue.failed_stages == ("alignment_laser_disable",)
        and issue.source == "alignment"
    )
    assert sink.safety_issues == [issue]
    assert len(sink.errors) == 1 and "Laser disable could not be confirmed" in sink.errors[0]
    tail = sink.events[-3:]
    assert tail == ["safety_uncertain", "error", "operation_finished"]

    engine.clear_safety_issue()
    assert engine.recovery_required is False and engine.safety_issue() is None

    # Direct finish_operation return contract on non-simulated vs simulated backends.
    direct_issue = engine.finish_operation(settings)
    assert direct_issue is not None and direct_issue.device is dev

    sim_ct = _ScriptedCT400(lambda: -20.0, fail_disable=True)
    sim_engine, sim_sink, _ = _make_engine(sim_ct, left, right)
    sim_issue = sim_engine.finish_operation(settings)
    assert sim_issue is None and sim_engine.recovery_required is False and sim_engine.safety_issue() is None
    assert sim_sink.safety_issues == [] and len(sim_sink.errors) == 1 and sim_sink.operation_finished_count == 1


def test_execution_hooks_override_prepare_read_shutdown_and_finish() -> None:
    calls: list[str] = []
    left, right = _tracking_piezo("L"), _tracking_piezo("R")
    ct = DummyCT400(scan_duration=0.0)
    clock = VirtualClock()
    sink = _RecordingSink()
    holder: list[AlignmentEngine] = []

    hooks = AlignmentExecutionHooks(
        sleep_ms=clock.sleep_ms,
        monotonic=clock.monotonic,
        prepare_laser=lambda s: calls.append(f"prepare:{s.input_port}"),
        read_power=lambda n: (calls.append(f"read:{n}"), -18.0)[1],
        shutdown_laser=lambda s: calls.append(f"shutdown:{s.input_port}"),
        finish_operation=lambda s: (calls.append(f"finish:{s.input_port}"), holder[0].finish_operation(s))[1],
    )
    engine = AlignmentEngine(ct, left, right, sink=sink, hooks=hooks)
    holder.append(engine)
    engine.begin_operation()
    engine.run_alignment(_align_settings(input_port=2))

    assert calls[0] == "prepare:2"
    assert "read:1" in calls
    assert calls[-2:] == ["finish:2", "shutdown:2"]
    assert sink.operation_finished_count == 1 and ct.cmd_laser_calls == []


def test_spiral_stage_plan_direct_find_coarse_peak_and_volts_per_nm_validation() -> None:
    assert AlignmentEngine.stage_axes_for_2d("left", "butt") == ("x", "z")
    assert AlignmentEngine.stage_axes_for_2d("right", "butt") == ("x", "y")
    assert AlignmentEngine.stage_axes_for_2d("left", "top") == ("x", "y")
    assert AlignmentEngine.stage_axes_for_2d("right", "top") == ("x", "y")

    left = _tracking_piezo("L", x=30.0, y=30.0, z=10.0, volts_per_nm=0.002)
    right = _tracking_piezo("R", x=30.0, y=30.0, z=10.0, volts_per_nm=0.002)
    ct = _ScriptedCT400(lambda: -10.0 - (left.v["x"] - 31.0) ** 2 - (left.v["z"] - 11.2) ** 2)
    engine, _, _ = _make_engine(ct, left, right)
    engine.begin_operation()
    best_x, best_z = engine.find_coarse_peak_spiral(
        left,
        SpiralSearchSettings(radius_um=2.0, step_um=0.5),
        1,
        plan=SpiralStagePlan(axes=("x", "z"), z_origin_v=10.0, z_max_delta_v=1.5),
    )
    assert abs(best_z - 10.0) <= 1.5 + 1e-6 and best_x >= 30.0

    bad_piezo = _tracking_piezo("BAD", volts_per_nm=0.001)
    bad_piezo.volts_per_nm = -1.0
    engine.begin_operation()
    with pytest.raises(ValueError, match="volts_per_nm"):
        engine.find_coarse_peak_spiral(bad_piezo, SpiralSearchSettings(radius_um=0.5, step_um=0.5), 1)  # type: ignore[arg-type]

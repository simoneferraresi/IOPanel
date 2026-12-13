"""Zero-sleep alignment worker safety and mode invariants."""

from __future__ import annotations

from ctypes import POINTER, c_double, cast
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from hardware import alignment_worker
from hardware.alignment_worker import AlignmentSettings, AlignmentWorker, MappingSettings, SpiralSearchSettings
from hardware.ct400_types import Detector, PowerData
from hardware.piezo import PiezoController
from tests.pure_helpers import VirtualClock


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


def test_mapping_stop_cancels_following_points_and_restores_stage():
    clock = VirtualClock()
    worker, dll, meter = _make_worker()
    meter.on_read = lambda: worker.stop() if meter.read_calls == 2 else None
    results = []
    worker.mapping_finished.connect(lambda *values: results.append(values))
    worker.begin_operation()

    with patch.object(alignment_worker, "QThread", SimpleNamespace(msleep=clock.sleep_ms)):
        worker.run_mapping(_mapping_settings(3, 4, 1))

    assert not results
    assert meter.read_calls == 2
    assert meter.laser_states == [1, 0]
    assert not worker._is_running
    assert np.isclose(dll.voltage["x"], 5.0)
    assert np.isclose(dll.voltage["y"], 5.0)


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

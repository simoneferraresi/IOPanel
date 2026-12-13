"""Consolidated CT400 ScanWorker phase boundaries, cancellation, detector selection, and stage-timing tests."""

from __future__ import annotations

import json
import logging
import threading

import numpy as np
import pytest
from PySide6.QtCore import Qt

from hardware.ct400 import CT400Error
from hardware.ct400_types import CT400ScanResultKind, Detector, Enable, LaserInput
from hardware.dummy_ct400 import DummyCT400
from tests.pure_helpers import VirtualClock, make_scan_acquisition_settings
from ui import control_panel as control_panel_module
from ui.control_panel import ScanWorker


def _connect_worker(worker: ScanWorker, *, direct: bool = False):
    measurements, errors, finished, warnings = [], [], [], []
    conn = (Qt.ConnectionType.DirectConnection,) if direct else ()
    worker.measurement_ready.connect(measurements.append, *conn)
    worker.error_signal.connect(errors.append, *conn)
    worker.finished.connect(lambda: finished.append(True), *conn)
    worker.warning_signal.connect(lambda *args: warnings.append(args), *conn)
    return measurements, errors, finished, warnings


def _make_worker(
    monkeypatch,
    device=None,
    laser_input: LaserInput = LaserInput.LI_1,
    *,
    power_mw: float = 1.0,
    direct: bool = False,
    **worker_kwargs,
):
    monkeypatch.setattr(ScanWorker, "_LASER_COMMAND_DELAY_MS", 0)
    dev = DummyCT400(scan_duration=0) if device is None else device
    w = ScanWorker(dev, 1500.0, 1501.0, 100, power_mw, laser_input, **worker_kwargs)
    return w, dev, *_connect_worker(w, direct=direct)


def _start_gated_dummy(dummy_cls=DummyCT400, **kwargs):
    started, gate = threading.Event(), threading.Event()

    class GatedDummy(dummy_cls):
        def start_scan(self):
            super().start_scan()
            started.set()

    return GatedDummy(wait_gate=gate, **kwargs), started, gate


@pytest.fixture
def timed_worker(monkeypatch):
    clock, events, device = VirtualClock(), [], DummyCT400(scan_duration=0)
    durations = {
        "set_scan": 0.02,
        "set_sampling_res": 0.03,
        "set_detector_array": 0.04,
        "start_scan": 0.05,
        "scan_wait_end": 0.06,
        "get_data_points": 0.07,
        "get_output_power_resampled": 0.055,
        "get_all_powers": 0.08,
    }
    monkeypatch.setattr(ScanWorker, "_LASER_COMMAND_DELAY_MS", 150)
    monkeypatch.setattr(control_panel_module.time, "perf_counter", clock.monotonic)
    command_count = [0]
    original_command = device.cmd_laser

    def timed_command(*args, **kwargs):
        command_count[0] += 1
        events.append("initial_laser_disable" if command_count[0] == 1 else "final_laser_disable")
        clock.sleep(0.01 if command_count[0] == 1 else 0.09)
        return original_command(*args, **kwargs)

    monkeypatch.setattr(device, "cmd_laser", timed_command)
    for name, dur in durations.items():
        orig = getattr(device, name)
        monkeypatch.setattr(
            device,
            name,
            lambda *a, _n=name, _d=dur, _o=orig, **kw: (events.append(_n), clock.sleep(_d), _o(*a, **kw))[2],
        )
    monkeypatch.setattr(
        control_panel_module.QThread, "msleep", lambda ms: (events.append("stabilization_delay"), clock.sleep_ms(ms))
    )
    settings = make_scan_acquisition_settings(
        (Detector.DE_1, Detector.DE_3),
        start_wavelength_nm=1500.0,
        end_wavelength_nm=1501.0,
        resolution_pm=100,
        speed_nm_s="5",
        entered_laser_power="1",
        entered_laser_power_unit="mW",
        laser_power_mw=1.0,
        laser_input=LaserInput.LI_1,
    )
    worker = ScanWorker(
        device, 1500.0, 1501.0, 100, 1.0, LaserInput.LI_1, acquisition_settings=settings, configured_speed_nm_s=10
    )
    measurements, errors, _finished, _warnings = _connect_worker(worker)
    return worker, device, clock, events, measurements, errors, command_count


def _summary(caplog):
    rec = next(r for r in caplog.records if r.getMessage().startswith("Scan timing summary: "))
    return json.loads(rec.getMessage().split(": ", 1)[1])


# =============================================================================
# 1. ScanWorker Acquisition, Detector Selection, Warnings & Cancellation
# =============================================================================


def test_scan_worker_acquires_dummy_data_captures_power_and_cleans_up(monkeypatch):
    w, d, measurements, errors, finished, _ = _make_worker(monkeypatch, laser_input=LaserInput.LI_3)
    w.do_scan()

    assert errors == [] and len(measurements) == 1 and finished == [True]
    m = measurements[0]
    np.testing.assert_allclose(m.wavelengths_nm, np.linspace(1500.0, 1501.0, 11))
    assert m.detector_data.shape == (1, 11)
    np.testing.assert_array_equal(m.laser_output_power_dbm, d.get_output_power_resampled(11))
    assert m.final_pout == -20.0 and m.result_kind == CT400ScanResultKind.SUCCESS and m.raw_result_code == 0
    assert m.detectors == (Detector.DE_1,) and m.simulated is True and "DummyCT400" in m.backend
    assert m.settings.laser_power_mw == 1.0 and m.completed_at_utc.tzinfo is not None
    assert not w.recovery_required and not d._is_scanning and not d._laser_enabled
    assert (d.scan_wait_end_calls, d.get_data_points_calls, d.stop_scan_calls) == (1, 1, 0)
    assert len(d.cmd_laser_calls) == 2
    assert all(c[1]["laser_input"] == LaserInput.LI_3 and c[1]["enable"] == Enable.DISABLE for c in d.cmd_laser_calls)


def test_final_power_read_failure_preserves_successful_scan_measurement(monkeypatch, capfd):
    w, d, measurements, errors, finished, _ = _make_worker(monkeypatch, laser_input=LaserInput.LI_3)
    monkeypatch.setattr(d, "get_all_powers", lambda: (_ for _ in ()).throw(RuntimeError("final power unavailable")))
    w.do_scan()

    assert len(measurements) == 1 and errors == [] and finished == [True]
    m = measurements[0]
    assert m.final_pout is None and m.result_kind == CT400ScanResultKind.SUCCESS and m.raw_result_code == 0
    np.testing.assert_allclose(m.wavelengths_nm, np.linspace(1500.0, 1501.0, 11))
    assert m.detector_data.shape == (1, 11)
    assert "_pythonToCppCopy" not in capfd.readouterr().err


def test_optional_power_error_preserves_completed_detector_acquisition(monkeypatch):
    w, d, measurements, errors, _, _ = _make_worker(monkeypatch)
    monkeypatch.setattr(
        d, "get_output_power_resampled", lambda _n: (_ for _ in ()).throw(RuntimeError("Reference unavailable"))
    )
    w.do_scan()

    assert not errors and len(measurements) == 1
    assert measurements[0].laser_output_power_dbm is None and measurements[0].detector_data.shape == (1, 11)
    assert not w.recovery_required and len(d.cmd_laser_calls) == 2


@pytest.mark.parametrize(
    ("detectors", "expected_flags"),
    [
        ((Detector.DE_1,), (Enable.DISABLE, Enable.DISABLE, Enable.DISABLE, Enable.DISABLE)),
        ((Detector.DE_3, Detector.DE_1), (Enable.DISABLE, Enable.ENABLE, Enable.DISABLE, Enable.DISABLE)),
        ((Detector.DE_2, Detector.DE_4), (Enable.ENABLE, Enable.DISABLE, Enable.ENABLE, Enable.DISABLE)),
        ((Detector.DE_5,), (Enable.DISABLE, Enable.DISABLE, Enable.DISABLE, Enable.ENABLE)),
    ],
)
def test_scan_worker_configures_detector_array_and_preserves_frozen_order(monkeypatch, detectors, expected_flags):
    settings = make_scan_acquisition_settings(
        detectors,
        start_wavelength_nm=1500,
        end_wavelength_nm=1501,
        resolution_pm=100,
        speed_nm_s="5",
        laser_power_mw=1.995,
    )
    w, d, measurements, errors, _, _ = _make_worker(
        monkeypatch, laser_input=LaserInput.LI_2, power_mw=1.995, acquisition_settings=settings
    )
    events, requests = [], []
    for name in ("set_scan", "set_sampling_res"):
        orig = getattr(d, name)
        monkeypatch.setattr(d, name, lambda *a, _n=name, _o=orig: (events.append(_n), _o(*a))[1])
    monkeypatch.setattr(d, "set_detector_array", lambda *flags: events.append(("set_detector_array", flags)))
    monkeypatch.setattr(d, "start_scan", lambda: (events.append("start_scan"), setattr(d, "_is_scanning", True)))
    orig_data = d.get_data_points
    monkeypatch.setattr(d, "get_data_points", lambda req: (requests.append(list(req)), orig_data(req))[1])

    w.do_scan()

    det_idx = next(i for i, ev in enumerate(events) if isinstance(ev, tuple) and ev[0] == "set_detector_array")
    assert events.index("set_sampling_res") < det_idx < events.index("start_scan")
    assert events[det_idx] == ("set_detector_array", expected_flags) and requests == [list(detectors)]
    assert errors == [] and len(measurements) == 1
    m = measurements[0]
    assert m.settings.detectors == detectors and m.detectors == detectors
    assert m.detector_data.shape == (len(detectors), len(m.wavelengths_nm))
    if detectors == (Detector.DE_3, Detector.DE_1):
        exp_d = DummyCT400(scan_duration=0)
        exp_d.set_scan(1.995, 1500, 1501)
        exp_d.set_sampling_res(100)
        exp_wl, exp_data = exp_d.get_data_points(list(detectors))
        np.testing.assert_array_equal(m.wavelengths_nm, exp_wl)
        np.testing.assert_array_equal(m.detector_data, exp_data)
        assert not np.array_equal(m.detector_data[0], m.detector_data[1])


def test_scan_worker_reapplies_each_scans_frozen_detector_selection(monkeypatch):
    monkeypatch.setattr(ScanWorker, "_LASER_COMMAND_DELAY_MS", 0)
    d = DummyCT400(scan_duration=0)
    calls, measurements = [], []
    monkeypatch.setattr(d, "set_detector_array", lambda *flags: calls.append(flags))
    selections = ((Detector.DE_1,), (Detector.DE_1, Detector.DE_3))
    for detectors in selections:
        settings = make_scan_acquisition_settings(
            detectors,
            start_wavelength_nm=1500,
            end_wavelength_nm=1501,
            resolution_pm=100,
            speed_nm_s="5",
            laser_power_mw=1.995,
        )
        w = ScanWorker(d, 1500, 1501, 100, 1.995, LaserInput.LI_2, acquisition_settings=settings)
        w.measurement_ready.connect(measurements.append)
        w.do_scan()
    assert calls == [
        (Enable.DISABLE, Enable.DISABLE, Enable.DISABLE, Enable.DISABLE),
        (Enable.DISABLE, Enable.ENABLE, Enable.DISABLE, Enable.DISABLE),
    ]
    assert [m.detectors for m in measurements] == list(selections)


def test_detector_array_configuration_failure_prevents_start_and_cleans_up(monkeypatch):
    w, d, measurements, errors, finished, _ = _make_worker(monkeypatch)
    start_calls = []
    monkeypatch.setattr(
        d, "set_detector_array", lambda *_f: (_ for _ in ()).throw(CT400Error("fake detector configuration failure"))
    )
    monkeypatch.setattr(d, "start_scan", lambda: start_calls.append(True))
    w.do_scan()

    assert start_calls == [] and measurements == [] and finished == [True]
    assert len(errors) == 1 and errors[0].message == "fake detector configuration failure"
    assert len(d.cmd_laser_calls) == 2 and d.cmd_laser_calls[-1][1]["enable"] == Enable.DISABLE and not d._laser_enabled


def test_blocked_wait_is_released_by_one_stop_and_reports_vendor_cancellation(monkeypatch):
    dev, started, _gate = _start_gated_dummy()
    w, d, measurements, errors, finished, _ = _make_worker(monkeypatch, dev, LaserInput.LI_3, direct=True)
    thread = threading.Thread(target=w.do_scan)
    thread.start()
    assert started.wait(timeout=1.0) and d._is_scanning
    assert w.stop() and not w.stop()
    thread.join(timeout=1.0)
    assert not thread.is_alive()

    assert len(errors) == 1 and measurements == [] and finished == [True]
    assert errors[0].code == 1 and errors[0].kind == CT400ScanResultKind.USER_CANCELLED
    assert d.cmd_laser_calls[-1][1]["laser_input"] == LaserInput.LI_3
    assert d.cmd_laser_calls[-1][1]["enable"] == Enable.DISABLE and len(d.cmd_laser_calls) == 2
    assert d.stop_scan_calls == 1 and not d._is_scanning and not d._laser_enabled


@pytest.mark.parametrize("cancel_stage", ["before_start", "during_setup"])
def test_early_cancellation_sets_final_kind_and_cleans_up_once(monkeypatch, cancel_stage):
    w, d, measurements, errors, _, _ = _make_worker(monkeypatch)
    events = []
    if cancel_stage == "before_start":
        w.stop()
    else:
        d.set_scan = lambda *_args: (events.append("set_scan"), w.stop())
    for attr, label in (
        ("set_sampling_res", "sampling"),
        ("start_scan", "start"),
        ("scan_wait_end", "wait"),
        ("get_data_points", "data"),
    ):
        setattr(d, attr, lambda *_a, _lbl=label: events.append(_lbl))
    w.do_scan()

    assert len(errors) == 1 and measurements == []
    assert errors[0].kind == CT400ScanResultKind.USER_CANCELLED and w._final_kind == CT400ScanResultKind.USER_CANCELLED
    assert events == ([] if cancel_stage == "before_start" else ["set_scan"])
    assert len(d.cmd_laser_calls) == (1 if cancel_stage == "before_start" else 2)
    assert d.cmd_laser_calls[-1][1]["enable"] == Enable.DISABLE


@pytest.mark.parametrize("code", [2, 3, 4, 5])
def test_documented_fatal_scan_codes_do_not_retrieve_data_and_clean_up(monkeypatch, code):
    dev = DummyCT400(scan_duration=0, scan_error=f"error {code}", scan_result_code=code)
    w, d, measurements, errors, finished, _ = _make_worker(monkeypatch, dev, LaserInput.LI_3)
    w.do_scan()

    assert measurements == [] and finished == [True] and len(errors) == 1
    assert errors[0].code == code and errors[0].kind == CT400ScanResultKind.FATAL_ERROR
    assert errors[0].message == f"error {code}" and not d._is_scanning and not d._laser_enabled
    assert d.cmd_laser_calls[-1][1]["laser_input"] == LaserInput.LI_3
    assert d.cmd_laser_calls[-1][1]["enable"] == Enable.DISABLE and len(d.cmd_laser_calls) == 2


@pytest.mark.parametrize("code", [100, 999])
def test_documented_warnings_preserve_settings_retrieve_data_and_skip_scan_stop(monkeypatch, code):
    settings = make_scan_acquisition_settings(
        (Detector.DE_3, Detector.DE_1),
        start_wavelength_nm=1500,
        end_wavelength_nm=1501,
        resolution_pm=100,
        speed_nm_s="5",
        laser_power_mw=1.995,
    )
    dev = DummyCT400(scan_duration=0, scan_error=f"warning {code}", scan_result_code=code)
    w, d, measurements, errors, _, warnings = _make_worker(
        monkeypatch, dev, LaserInput.LI_2, power_mw=1.995, acquisition_settings=settings
    )
    w.do_scan()

    assert len(measurements) == 1 and errors == [] and warnings == [(code, f"warning {code}")]
    assert d.stop_scan_calls == 0
    m = measurements[0]
    assert m.result_kind == CT400ScanResultKind.WARNING and m.raw_result_code == code
    assert m.result_message == f"warning {code}" and m.settings.entered_laser_power == "3"
    assert m.settings.entered_laser_power_unit == "dBm" and m.settings.laser_power_mw == 1.995
    assert m.settings.detectors == (Detector.DE_3, Detector.DE_1) and m.detectors == (Detector.DE_3, Detector.DE_1)
    assert m.detector_data.shape == (2, 11)


@pytest.mark.parametrize("code", [6, -1, -10])
def test_unknown_or_negative_scan_code_is_preserved_and_not_plotted(monkeypatch, code):
    dev = DummyCT400(scan_duration=0, scan_error=f"raw {code}", scan_result_code=code)
    w, _d, measurements, errors, _, _ = _make_worker(monkeypatch, dev)
    w.do_scan()
    assert measurements == [] and errors[0].code == code and errors[0].kind == CT400ScanResultKind.UNEXPECTED
    assert errors[0].message == f"raw {code}"


def test_stop_completion_race_uses_waitend_success_result(monkeypatch):
    class StopDoesNotInterrupt(DummyCT400):
        def stop_scan(self):
            self.stop_scan_calls += 1

    dev, started, gate = _start_gated_dummy(StopDoesNotInterrupt)
    w, d, measurements, errors, _, _ = _make_worker(monkeypatch, dev, direct=True)
    thread = threading.Thread(target=w.do_scan)
    thread.start()
    assert started.wait(timeout=1.0) and w.stop()
    gate.set()
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert (d.stop_scan_calls, d.scan_wait_end_calls, d.get_data_points_calls) == (1, 1, 1)
    assert errors == [] and len(measurements) == 1


def test_stop_failure_is_reported_and_worker_waits_for_waitend(monkeypatch):
    stop_failed_event = threading.Event()

    class StopFails(DummyCT400):
        def stop_scan(self):
            self.stop_scan_calls += 1
            raise RuntimeError("controlled stop failure")

    dev, started, gate = _start_gated_dummy(StopFails)
    w, d, _, _, finished, _ = _make_worker(monkeypatch, dev, direct=True)
    stop_failures = []
    w.stop_failed_signal.connect(
        lambda msg: (stop_failures.append(msg), stop_failed_event.set()), Qt.ConnectionType.DirectConnection
    )
    thread = threading.Thread(target=w.do_scan)
    thread.start()
    assert started.wait(timeout=1.0)
    w.stop()
    assert stop_failed_event.wait(timeout=1.0) and thread.is_alive() and finished == []
    assert "controlled stop failure" in stop_failures[0]
    gate.set()
    thread.join(timeout=1.0)
    assert not thread.is_alive() and finished == [True] and d.stop_scan_calls == 1


# =============================================================================
# 2. ScanWorker Phase Boundaries, Cancellation Gates & Stage Timing
# =============================================================================


@pytest.mark.parametrize(
    ("cancel_at", "expected"),
    [
        ("initial_disable", ("initial_disable", "stabilize", "final_disable")),
        ("stabilize", ("initial_disable", "stabilize", "final_disable")),
        ("set_scan", ("initial_disable", "stabilize", "set_scan", "final_disable")),
        ("set_sampling_res", ("initial_disable", "stabilize", "set_scan", "set_sampling_res", "final_disable")),
        (
            "set_detector_array",
            ("initial_disable", "stabilize", "set_scan", "set_sampling_res", "set_detector_array", "final_disable"),
        ),
    ],
)
def test_cancellation_gates_preserve_command_order_and_final_disable(monkeypatch, cancel_at, expected):
    w, d, measurements, errors, finished, _ = _make_worker(monkeypatch, laser_input=LaserInput.LI_3)
    calls = []

    def step(name, original):
        def invoke(*args, **kwargs):
            calls.append(name)
            value = original(*args, **kwargs)
            if name == cancel_at:
                assert w.stop()
            return value

        return invoke

    orig_laser = d.cmd_laser
    monkeypatch.setattr(
        d,
        "cmd_laser",
        lambda *a, **kw: step("initial_disable" if not d.cmd_laser_calls else "final_disable", orig_laser)(*a, **kw),
    )
    monkeypatch.setattr(
        control_panel_module.QThread,
        "msleep",
        lambda _ms: (calls.append("stabilize"), w.stop() if cancel_at == "stabilize" else None),
    )
    for name in ("set_scan", "set_sampling_res", "set_detector_array", "start_scan"):
        monkeypatch.setattr(d, name, step(name, getattr(d, name)))
    w.do_scan()

    assert tuple(calls) == expected and len(errors) == 1 and errors[0].kind is CT400ScanResultKind.USER_CANCELLED
    assert measurements == [] and finished == [True]
    assert d.stop_scan_calls == 0 and d.scan_wait_end_calls == 0
    assert w.final_kind is CT400ScanResultKind.USER_CANCELLED and w.final_timing_summary["outcome"] == "cancellation"
    assert not w.recovery_required and d.cmd_laser_calls[-1][1]["laser_input"] is LaserInput.LI_3


def test_stop_requested_inside_scan_start_waits_for_start_return(monkeypatch):
    w, d, measurements, errors, _, _ = _make_worker(monkeypatch, laser_input=LaserInput.LI_2)
    events = []
    orig_start, orig_stop, orig_wait = d.start_scan, d.stop_scan, d.scan_wait_end

    def start():
        events.append("start_enter")
        assert w.stop() and d.stop_scan_calls == 0 and not w._started
        orig_start()
        events.append("start_return")

    monkeypatch.setattr(d, "start_scan", start)
    monkeypatch.setattr(d, "stop_scan", lambda: (events.append("stop"), orig_stop())[1])
    monkeypatch.setattr(d, "scan_wait_end", lambda: (events.append("wait"), orig_wait())[1])
    w.do_scan()

    assert events == ["start_enter", "start_return", "stop", "wait"]
    assert (d.stop_scan_calls, d.scan_wait_end_calls, len(d.cmd_laser_calls)) == (1, 1, 2)
    assert len(errors) == 1 and errors[0].kind is CT400ScanResultKind.USER_CANCELLED and measurements == []
    assert w.final_timing_summary["outcome"] == "cancellation"


@pytest.mark.parametrize(
    ("failed_method", "failed_stage"),
    [
        ("set_scan", "set_scan_seconds"),
        ("set_sampling_res", "set_sampling_res_seconds"),
        ("set_detector_array", "set_detector_array_seconds"),
        ("start_scan", "start_scan_seconds"),
        ("scan_wait_end", "scan_wait_end_seconds"),
        ("get_data_points", "get_data_points_seconds"),
    ],
)
def test_failed_phase_still_attempts_final_disable_and_reports_stage_timing(monkeypatch, failed_method, failed_stage):
    clock = VirtualClock()
    monkeypatch.setattr(control_panel_module.time, "perf_counter", clock.monotonic)
    w, d, measurements, errors, finished, _ = _make_worker(monkeypatch)
    monkeypatch.setattr(
        d,
        failed_method,
        lambda *_a, **_kw: (
            clock.sleep(0.025),
            (_ for _ in ()).throw(CT400Error(f"simulated {failed_method} failure")),
        ),
    )
    w.do_scan()

    assert len(errors) == 1 and errors[0].message == f"simulated {failed_method} failure" and errors[0].code is None
    assert measurements == [] and finished == [True] and d.stop_scan_calls == 0
    assert len(d.cmd_laser_calls) == 2 and not d._laser_enabled
    s = w.final_timing_summary
    assert s["outcome"] == "error" and s["failure_stage"] == failed_stage and s["failed_stages"] == [failed_stage]
    assert (
        s["stage_seconds"][failed_stage] == pytest.approx(0.025) and "final_laser_disable_seconds" in s["stage_seconds"]
    )
    assert s["cleanup_failed"] is False and w.recovery_required


@pytest.mark.parametrize(
    ("result_code", "expected_outcome", "measurement_count", "recovery_required"),
    [(0, "success", 1, False), (100, "warning", 1, False), (1, "cancellation", 0, False), (2, "error", 0, True)],
)
def test_timing_summary_measures_stages_and_preserves_scan_result(
    timed_worker, caplog, result_code, expected_outcome, measurement_count, recovery_required
):
    w, d, _clock, events, measurements, errors, _ = timed_worker
    if result_code:
        d._scan_result_code, d._scan_error = result_code, "controlled result"
    with caplog.at_level(logging.INFO, logger="LabApp.control_panel"):
        w.do_scan()

    s = _summary(caplog)
    assert s["outcome"] == expected_outcome and w.recovery_required is recovery_required
    assert (s["requested_start_wavelength_nm"], s["requested_end_wavelength_nm"]) == (1500.0, 1501.0)
    assert s["configured_speed_nm_s_at_connect"] == 10 and s["scan_panel_speed_nm_s"] == "5"
    assert s["scan_panel_speed_differs_from_configured"] is True and s["resolution_pm"] == 100
    assert s["active_detector_count"] == 2 and s["returned_sample_count"] == (11 if measurement_count else None)
    assert s["simulated"] is True and w.final_timing_summary["scan_id"] == s["scan_id"]
    assert "DummyCT400" in s["backend"] and s["known_stabilization_delay_seconds"] == 0.15
    assert s["worker_duration_seconds"] == pytest.approx(0.45 if not measurement_count else 0.655)
    assert s["failed_stages"] == []
    expected_stages = {
        "initial_laser_disable_seconds": 0.01,
        "stabilization_delay_observed_seconds": 0.15,
        "set_scan_seconds": 0.02,
        "set_sampling_res_seconds": 0.03,
        "set_detector_array_seconds": 0.04,
        "start_scan_seconds": 0.05,
        "scan_wait_end_seconds": 0.06,
        "final_laser_disable_seconds": 0.09,
    }
    if measurement_count:
        expected_stages.update(
            {
                "get_data_points_seconds": 0.07,
                "get_output_power_resampled_seconds": 0.055,
                "get_all_powers_seconds": 0.08,
            }
        )
    assert s["stage_seconds"] == pytest.approx(expected_stages)
    assert events == [
        "initial_laser_disable",
        "stabilization_delay",
        "set_scan",
        "set_sampling_res",
        "set_detector_array",
        "start_scan",
        "scan_wait_end",
        *(["get_data_points", "get_output_power_resampled", "get_all_powers"] if measurement_count else []),
        "final_laser_disable",
    ]
    assert len(measurements) == measurement_count and d.scan_wait_end_calls == 1
    if not measurement_count:
        expected_kind = (
            CT400ScanResultKind.USER_CANCELLED
            if expected_outcome == "cancellation"
            else CT400ScanResultKind.FATAL_ERROR
        )
        assert len(errors) == 1 and errors[0].kind is expected_kind
    else:
        m = measurements[0]
        assert errors == [] and m.scan_id == s["scan_id"] and m.settings is w.acquisition_settings
        assert m.detectors == (Detector.DE_1, Detector.DE_3) and m.detector_data.shape == (2, 11)
        exp_wl = np.linspace(1500.0, 1501.0, 11)
        exp_curve = -10 * np.exp(-((exp_wl - 1500.5) ** 2) / (2 * (1.0 / 6) ** 2)) - 30
        np.testing.assert_allclose(m.wavelengths_nm, exp_wl)
        np.testing.assert_allclose(m.detector_data, np.vstack((exp_curve, exp_curve + 1.0)))


def test_timing_summary_records_cleanup_failure_without_changing_measurement(timed_worker, monkeypatch, caplog):
    w, d, clock, events, measurements, errors, _ = timed_worker
    orig = d.cmd_laser
    calls = [0]

    def fail_cleanup(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 1:
            return orig(*args, **kwargs)
        events.append("final_laser_disable")
        clock.sleep(0.09)
        raise RuntimeError("cleanup command failed")

    monkeypatch.setattr(d, "cmd_laser", fail_cleanup)
    with caplog.at_level(logging.INFO, logger="LabApp.control_panel"):
        w.do_scan()
    s = _summary(caplog)
    assert s["outcome"] == "success" and s["cleanup_failed"] is True
    assert s["stage_seconds"]["final_laser_disable_seconds"] == pytest.approx(0.09)
    assert s["failed_stages"] == ["final_laser_disable_seconds"] and w.recovery_required
    assert len(measurements) == 1 and errors == [] and d.scan_wait_end_calls == 1

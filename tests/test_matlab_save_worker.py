import json
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import Q_ARG, QMetaObject, Qt
from PySide6.QtTest import QSignalSpy

from ui import plot_widgets
from ui.plot_widgets import MatlabSaveWorker


class _FakeMatlabEngine:
    def __init__(self, *, fail_on=None):
        self.calls = []
        self.fail_on = fail_on

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if name == self.fail_on:
            raise RuntimeError(f"{name} failed")

    def figure(self, **kwargs):
        self._record("figure", **kwargs)
        return "worker-figure"

    def __getattr__(self, name):
        return lambda *args, **kwargs: self._record(name, *args, **kwargs)


class _MatlabArraySentinel:
    def __init__(self, values):
        self.values = list(values)


def _matlab_values(value):
    return getattr(value, "values", None)


def _setup_worker(monkeypatch, engine, *, prepared_payload=None):
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", True)
    matlab_stub = SimpleNamespace(double=_MatlabArraySentinel, engine=SimpleNamespace())
    monkeypatch.setattr(plot_widgets, "matlab", matlab_stub, raising=False)
    return MatlabSaveWorker(shared_engine=engine, prepared_payload=prepared_payload)


def _call(worker, payload):
    spy = QSignalSpy(worker.finished_saving)
    worker.save_matlab_fig(payload, "unused.fig", "Scan 1 - 2 nm", "Wavelength (nm)", "Transfer function (dB)")
    assert spy.count() == 1
    return spy.at(0)


def _invoke_queued(qtbot, worker, slot, *args):
    spy = QSignalSpy(worker.finished_saving)
    assert QMetaObject.invokeMethod(worker, slot, Qt.ConnectionType.QueuedConnection, *(Q_ARG(str, a) for a in args))
    qtbot.waitUntil(lambda: spy.count() == 1, timeout=1000)
    return spy.at(0)


def _payload(traces):
    return json.dumps({"wavelengths_nm": [1510.0, 1520.0], "traces": traces})


def _trace(detector_id, values, color="#1f78b4"):
    return {"detector_id": detector_id, "label": f"Det {detector_id}", "values": values, "color": color}


def test_worker_renders_all_acquired_traces_with_identity_and_closes_only_owned_figure(qapp, monkeypatch):
    engine = _FakeMatlabEngine()
    worker = _setup_worker(monkeypatch, engine)
    result = _call(worker, _payload([_trace(3, [-30.0, -31.0], "#33a02c"), _trace(1, [-10.0, -11.0])]))

    assert result == ["fig", True, "unused.fig"]
    plots = [c for c in engine.calls if c[0] == "plot"]
    assert [_matlab_values(c[1][0]) for c in plots] == [[1510.0, 1520.0], [1510.0, 1520.0]]
    assert [_matlab_values(c[1][1]) for c in plots] == [[-30.0, -31.0], [-10.0, -11.0]]
    assert [c[1][5] for c in plots] == ["Det 3", "Det 1"]
    rgb_mat = plots[0][1][3]
    assert not isinstance(rgb_mat, list) and _matlab_values(rgb_mat) == [51 / 255, 160 / 255, 44 / 255]
    assert any(c[0] == "legend" for c in engine.calls)
    savefig = [c for c in engine.calls if c[0] == "savefig"]
    assert len(savefig) == 1 and savefig[0][1] == ("worker-figure", "unused.fig")
    assert [c[1] for c in engine.calls if c[0] == "ylabel"] == [("Transfer function (dB)",)]
    assert [c[1] for c in engine.calls if c[0] == "close"] == [("worker-figure",)]
    assert not any(c[0] == "close" and c[1] == ("all",) for c in engine.calls)
    assert not any(c[0] == "quit" for c in engine.calls)


def test_worker_does_not_start_local_engine_without_shared_engine(qapp, monkeypatch):
    worker = _setup_worker(monkeypatch, None)
    starts = []
    plot_widgets.matlab.engine.start_matlab = lambda **kw: starts.append(kw)
    result = _call(worker, _payload([_trace(1, [1.0, 2.0])]))
    assert result[1] is False and "refusing to start a second Engine" in result[2] and starts == []


def test_worker_passes_nan_and_infinities_through_to_matlab(qapp, monkeypatch):
    engine = _FakeMatlabEngine()
    result = _call(_setup_worker(monkeypatch, engine), _payload([_trace(1, [float("nan"), float("inf")])]))
    values = _matlab_values(next(c[1][1] for c in engine.calls if c[0] == "plot"))
    assert result[1] is True and values[0] != values[0] and values[1] == float("inf")


@pytest.mark.parametrize(
    "payload",
    [
        "{",
        json.dumps({"wavelengths_nm": [], "traces": [_trace(1, [])]}),
        json.dumps({"wavelengths_nm": [1.0], "traces": []}),
        _payload([_trace(1, [1.0, 2.0]), _trace(1, [3.0, 4.0])]),
        _payload([_trace(5, [1.0, 2.0])]),
        _payload([_trace(1, [1.0])]),
        _payload([_trace(1, [1.0, 2.0], "not-a-color")]),
    ],
)
def test_worker_rejects_invalid_payload_without_matlab_calls(qapp, monkeypatch, payload):
    engine = _FakeMatlabEngine()
    result = _call(_setup_worker(monkeypatch, engine), payload)
    assert result[0:2] == ["fig", False] and "validating JSON data" in result[2] and engine.calls == []


def test_worker_closes_owned_figure_after_matlab_operation_failure(qapp, monkeypatch):
    engine = _FakeMatlabEngine(fail_on="savefig")
    result = _call(_setup_worker(monkeypatch, engine), _payload([_trace(1, [1.0, 2.0])]))
    assert result[0:2] == ["fig", False] and "savefig failed" in result[2]
    assert [c[1] for c in engine.calls if c[0] == "close"] == [("worker-figure",)]
    assert not any(c[0] == "quit" for c in engine.calls)


def test_fig_worker_five_string_arguments_can_be_invoked_through_qt_queue(qapp, qtbot, monkeypatch):
    engine = _FakeMatlabEngine()
    worker = _setup_worker(monkeypatch, engine)
    args = (_payload([_trace(1, [-10.0, -11.0])]), "queued.fig", "Title", "Wavelength (nm)", "Transfer function (dB)")
    assert _invoke_queued(qtbot, worker, "save_matlab_fig", *args) == ["fig", True, "queued.fig"]
    assert any(c[0] == "savefig" for c in engine.calls)


def test_prepared_fig_worker_uses_readonly_arrays_and_queued_four_string_slot(qapp, qtbot, monkeypatch):
    engine = _FakeMatlabEngine()
    wavelengths = np.array([1510.0, 1520.0])
    detector_3, detector_1 = np.array([float("nan"), float("inf")]), np.array([-10.0, -11.0])
    for arr in (wavelengths, detector_3, detector_1):
        arr.setflags(write=False)
    payload = plot_widgets.PreparedMatlabFigPayload(
        wavelengths,
        (
            plot_widgets.PreparedMatlabFigTrace("Det 3", detector_3, (0.3, 0.5, 0.7)),
            plot_widgets.PreparedMatlabFigTrace("Det 1", detector_1, (0.2, 0.4, 0.6)),
        ),
    )
    worker = _setup_worker(monkeypatch, engine, prepared_payload=payload)
    res = _invoke_queued(
        qtbot, worker, "save_prepared_matlab_fig", "prepared.fig", "Title", "Wavelength (nm)", "Transfer function (dB)"
    )
    assert res == ["fig", True, "prepared.fig"]
    plots = [c for c in engine.calls if c[0] == "plot"]
    assert [c[1][5] for c in plots] == ["Det 3", "Det 1"]
    assert [_matlab_values(c[1][0]) for c in plots] == [[1510.0, 1520.0]] * 2
    assert _matlab_values(plots[0][1][1])[1] == float("inf") and np.isnan(_matlab_values(plots[0][1][1])[0])
    assert _matlab_values(plots[1][1][1]) == [-10.0, -11.0]
    assert not any(c[0] == "quit" for c in engine.calls)

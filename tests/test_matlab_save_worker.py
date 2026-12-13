import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import Q_ARG, QMetaObject, Qt
from PySide6.QtTest import QSignalSpy

from ui import plot_widgets
from ui.plot_widgets import MatlabSaveWorker


class _FakeMatlabEngine:
    def __init__(
        self, *, fail_on=None, write_bytes: bytes = b"MATLAB-FIG-DATA", support_optional_methods: bool = False
    ):
        self.calls = []
        self.fail_on = fail_on
        self.write_bytes = write_bytes
        if support_optional_methods:
            self.subtitle = self._subtitle
            self.set = self._set
            self.yyaxis = self._yyaxis

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if name == self.fail_on:
            raise RuntimeError(f"{name} failed")

    def _subtitle(self, *args, **kwargs):
        self._record("subtitle", *args, **kwargs)

    def _set(self, *args, **kwargs):
        self._record("set", *args, **kwargs)

    def _yyaxis(self, *args, **kwargs):
        self._record("yyaxis", *args, **kwargs)

    def eval(self, *args, **kwargs):
        self._record("eval", *args, **kwargs)

    def figure(self, **kwargs):
        self._record("figure", **kwargs)
        return "worker-figure"

    def plot(self, *args, **kwargs):
        self._record("plot", *args, **kwargs)

    def hold(self, *args, **kwargs):
        self._record("hold", *args, **kwargs)

    def xlabel(self, *args, **kwargs):
        self._record("xlabel", *args, **kwargs)

    def ylabel(self, *args, **kwargs):
        self._record("ylabel", *args, **kwargs)

    def title(self, *args, **kwargs):
        self._record("title", *args, **kwargs)

    def grid(self, *args, **kwargs):
        self._record("grid", *args, **kwargs)

    def legend(self, **kwargs):
        self._record("legend", **kwargs)

    def savefig(self, *args, **kwargs):
        self._record("savefig", *args, **kwargs)
        if len(args) >= 2 and self.write_bytes:
            Path(args[1]).write_bytes(self.write_bytes)

    def close(self, *args, **kwargs):
        self._record("close", *args, **kwargs)

    def quit(self):
        self._record("quit")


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


def _call(worker, payload, destination: Path):
    spy = QSignalSpy(worker.finished_saving)
    worker.save_matlab_fig(payload, str(destination), "Scan 1 - 2 nm", "Wavelength (nm)", "Transfer function (dB)")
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


def test_worker_renders_all_acquired_traces_with_identity_and_closes_only_owned_figure(qapp, monkeypatch, tmp_path):
    engine = _FakeMatlabEngine()
    worker = _setup_worker(monkeypatch, engine)
    dest = tmp_path / "unused.fig"
    result = _call(worker, _payload([_trace(3, [-30.0, -31.0], "#33a02c"), _trace(1, [-10.0, -11.0])]), dest)

    assert result == ["fig", True, str(dest)]
    assert dest.read_bytes() == b"MATLAB-FIG-DATA"
    assert not list(tmp_path.glob(".iopanel-fig-*"))
    plots = [c for c in engine.calls if c[0] == "plot"]
    assert [_matlab_values(c[1][0]) for c in plots] == [[1510.0, 1520.0], [1510.0, 1520.0]]
    assert [_matlab_values(c[1][1]) for c in plots] == [[-30.0, -31.0], [-10.0, -11.0]]
    assert [c[1][5] for c in plots] == ["Det 3", "Det 1"]
    rgb_mat = plots[0][1][3]
    assert not isinstance(rgb_mat, list) and _matlab_values(rgb_mat) == [51 / 255, 160 / 255, 44 / 255]
    assert any(c[0] == "legend" for c in engine.calls)
    savefig = [c for c in engine.calls if c[0] == "savefig"]
    assert len(savefig) == 1 and savefig[0][1][0] == "worker-figure"
    staged_path = Path(savefig[0][1][1])
    assert staged_path.parent == tmp_path
    assert staged_path.name.startswith(".iopanel-fig-")
    assert staged_path != dest
    assert [c[1] for c in engine.calls if c[0] == "ylabel"] == [("Transfer function (dB)",)]
    assert [c[1] for c in engine.calls if c[0] == "close"] == [("worker-figure",)]
    assert not any(c[0] == "close" and c[1] == ("all",) for c in engine.calls)
    assert not any(c[0] == "quit" for c in engine.calls)


def test_worker_keeps_single_detector_fig_supported(qapp, monkeypatch, tmp_path):
    engine = _FakeMatlabEngine()
    worker = _setup_worker(monkeypatch, engine)
    dest = tmp_path / "single.fig"

    result = _call(worker, _payload([_trace(2, [-5.0, -6.0], "#e31a1c")]), dest)

    assert result[1] is True
    assert dest.is_file()
    plots = [c for c in engine.calls if c[0] == "plot"]
    assert len(plots) == 1
    assert _matlab_values(plots[0][1][0]) == [1510.0, 1520.0]
    assert _matlab_values(plots[0][1][1]) == [-5.0, -6.0]
    assert plots[0][1][5] == "Det 2"
    assert not any(c[0] == "quit" for c in engine.calls)


def test_worker_does_not_start_local_engine_without_shared_engine(qapp, monkeypatch, tmp_path):
    worker = _setup_worker(monkeypatch, None)
    starts = []
    plot_widgets.matlab.engine.start_matlab = lambda **kw: starts.append(kw)
    result = _call(worker, _payload([_trace(1, [1.0, 2.0])]), tmp_path / "unused.fig")
    assert result[1] is False and "refusing to start a second Engine" in result[2] and starts == []


def test_worker_passes_nan_and_infinities_through_to_matlab(qapp, monkeypatch, tmp_path):
    engine = _FakeMatlabEngine()
    result = _call(
        _setup_worker(monkeypatch, engine),
        _payload([_trace(1, [float("nan"), float("inf")])]),
        tmp_path / "nonfinite.fig",
    )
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
def test_worker_rejects_invalid_payload_without_matlab_calls(qapp, monkeypatch, tmp_path, payload):
    engine = _FakeMatlabEngine()
    result = _call(_setup_worker(monkeypatch, engine), payload, tmp_path / "invalid.fig")
    assert result[0:2] == ["fig", False] and "validating JSON data" in result[2] and engine.calls == []


def test_worker_closes_owned_figure_after_matlab_operation_failure(qapp, monkeypatch, tmp_path):
    engine = _FakeMatlabEngine(fail_on="savefig")
    dest = tmp_path / "existing.fig"
    dest.write_bytes(b"original-fig-content")
    result = _call(_setup_worker(monkeypatch, engine), _payload([_trace(1, [1.0, 2.0])]), dest)
    assert result[0:2] == ["fig", False] and "savefig failed" in result[2]
    assert dest.read_bytes() == b"original-fig-content"
    assert not list(tmp_path.glob(".iopanel-fig-*"))
    assert [c[1] for c in engine.calls if c[0] == "close"] == [("worker-figure",)]
    assert not any(c[0] == "quit" for c in engine.calls)


def test_fig_worker_five_string_arguments_can_be_invoked_through_qt_queue(qapp, qtbot, monkeypatch, tmp_path):
    engine = _FakeMatlabEngine()
    worker = _setup_worker(monkeypatch, engine)
    dest = tmp_path / "queued.fig"
    args = (_payload([_trace(1, [-10.0, -11.0])]), str(dest), "Title", "Wavelength (nm)", "Transfer function (dB)")
    assert _invoke_queued(qtbot, worker, "save_matlab_fig", *args) == ["fig", True, str(dest)]
    assert dest.read_bytes() == b"MATLAB-FIG-DATA"
    assert any(c[0] == "savefig" for c in engine.calls)


def test_prepared_fig_worker_uses_readonly_arrays_and_queued_four_string_slot(qapp, qtbot, monkeypatch, tmp_path):
    engine = _FakeMatlabEngine()
    dest = tmp_path / "prepared.fig"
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
        qtbot, worker, "save_prepared_matlab_fig", str(dest), "Title", "Wavelength (nm)", "Transfer function (dB)"
    )
    assert res == ["fig", True, str(dest)]
    assert dest.read_bytes() == b"MATLAB-FIG-DATA"
    plots = [c for c in engine.calls if c[0] == "plot"]
    assert [c[1][5] for c in plots] == ["Det 3", "Det 1"]
    assert [_matlab_values(c[1][0]) for c in plots] == [[1510.0, 1520.0]] * 2
    assert _matlab_values(plots[0][1][1])[1] == float("inf") and np.isnan(_matlab_values(plots[0][1][1])[0])
    assert _matlab_values(plots[1][1][1]) == [-10.0, -11.0]
    assert not any(c[0] == "quit" for c in engine.calls)


def test_prepared_fig_worker_tags_simulated_preserves_comment_and_plots_pout(qapp, monkeypatch, tmp_path):
    engine = _FakeMatlabEngine(support_optional_methods=True)
    dest = tmp_path / "sim.fig"
    wavelengths = np.array([1510.0, 1520.0])
    detector_1 = np.array([-10.0, -11.0])
    pout = np.array([0.2, 0.3])
    payload = plot_widgets.PreparedMatlabFigPayload(
        wavelengths,
        (plot_widgets.PreparedMatlabFigTrace("Det 1", detector_1, (0.2, 0.4, 0.6)),),
        comment="TE polarized baseline",
        simulated=True,
        laser_output_power_dbm=pout,
    )
    worker = _setup_worker(monkeypatch, engine, prepared_payload=payload)
    spy = QSignalSpy(worker.finished_saving)
    worker.save_prepared_matlab_fig(str(dest), "Scan 1510 - 1520 nm", "Wavelength (nm)", "Transfer function (dB)")

    assert spy.count() == 1
    assert spy.at(0) == ["fig", True, str(dest)]
    assert dest.read_bytes() == b"MATLAB-FIG-DATA"
    titles = [call[1][0] for call in engine.calls if call[0] == "title"]
    assert titles == ["[SIMULATED] Scan 1510 - 1520 nm"]
    assert any(call[0] == "subtitle" and call[1][0] == "TE polarized baseline" for call in engine.calls)
    assert any(
        call[0] == "set" and call[1] == ("worker-figure", "UserData", "TE polarized baseline") for call in engine.calls
    )
    yyaxis_calls = [call[1][0] for call in engine.calls if call[0] == "yyaxis"]
    assert yyaxis_calls == ["right", "left"]

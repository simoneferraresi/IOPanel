"""MATLAB FIG save worker serialization, atomic staging, queued-slot, and error-cleanup tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PySide6.QtCore import Q_ARG, QMetaObject, Qt
from PySide6.QtTest import QSignalSpy

from ui.plots import matlab_fig_export
from ui.plots.matlab_fig_export import MatlabSaveWorker

_OPTIONAL_METHODS = frozenset({"subtitle", "set", "yyaxis"})
_RECORDED_METHODS = frozenset({"eval", "plot", "hold", "xlabel", "ylabel", "title", "grid", "legend", "close", "quit"})


class _FakeMatlabEngine:
    def __init__(
        self, *, fail_on: str | None = None, write_bytes: bytes = b"MATLAB-FIG-DATA", support_optional: bool = False
    ) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.fail_on = fail_on
        self.write_bytes = write_bytes
        self._support_optional = support_optional

    def _record(self, name: str, *args, **kwargs) -> None:
        self.calls.append((name, args, kwargs))
        if name == self.fail_on:
            raise RuntimeError(f"{name} failed")

    def figure(self, **kwargs) -> str:
        self._record("figure", **kwargs)
        return "worker-figure"

    def savefig(self, *args, **kwargs) -> None:
        self._record("savefig", *args, **kwargs)
        if len(args) >= 2 and self.write_bytes:
            Path(args[1]).write_bytes(self.write_bytes)

    def __getattr__(self, name: str):
        if name in _RECORDED_METHODS or (self._support_optional and name in _OPTIONAL_METHODS):
            return lambda *a, **kw: self._record(name, *a, **kw)
        raise AttributeError(name)


class _MatlabArraySentinel:
    def __init__(self, values) -> None:
        self.values = list(values)


def _matlab_values(value):
    return getattr(value, "values", None)


def _setup_worker(monkeypatch, engine, *, prepared_payload=None) -> MatlabSaveWorker:
    monkeypatch.setattr(matlab_fig_export, "MATLAB_ENGINE_AVAILABLE", True)
    matlab_stub = SimpleNamespace(double=_MatlabArraySentinel, engine=SimpleNamespace())
    monkeypatch.setattr(matlab_fig_export, "matlab", matlab_stub, raising=False)
    return MatlabSaveWorker(shared_engine=engine, prepared_payload=prepared_payload)


def _call(worker: MatlabSaveWorker, payload: str, destination: Path):
    spy = QSignalSpy(worker.finished_saving)
    worker.save_matlab_fig(payload, str(destination), "Scan 1 - 2 nm", "Wavelength (nm)", "Transfer function (dB)")
    assert spy.count() == 1
    return spy.at(0)


def _invoke_queued(qtbot, worker: MatlabSaveWorker, slot: str, *args: str):
    spy = QSignalSpy(worker.finished_saving)
    assert QMetaObject.invokeMethod(worker, slot, Qt.ConnectionType.QueuedConnection, *(Q_ARG(str, a) for a in args))
    qtbot.waitUntil(lambda: spy.count() == 1, timeout=1000)
    return spy.at(0)


def _payload(traces) -> str:
    return json.dumps({"wavelengths_nm": [1510.0, 1520.0], "traces": traces})


def _trace(detector_id: int, values, color: str = "#1f78b4") -> dict:
    return {"detector_id": detector_id, "label": f"Det {detector_id}", "values": values, "color": color}


def test_worker_renders_traces_with_dropouts_via_queued_slot_and_closes_only_owned_figure(
    qapp, qtbot, monkeypatch, tmp_path
):
    engine = _FakeMatlabEngine()
    worker = _setup_worker(monkeypatch, engine)
    dest = tmp_path / "queued.fig"
    payload = _payload([_trace(3, [float("nan"), float("inf")], "#33a02c"), _trace(1, [-10.0, -11.0])])
    result = _invoke_queued(
        qtbot,
        worker,
        "save_matlab_fig",
        payload,
        str(dest),
        "Scan 1 - 2 nm",
        "Wavelength (nm)",
        "Transfer function (dB)",
    )

    assert result == ["fig", True, str(dest)] and dest.read_bytes() == b"MATLAB-FIG-DATA"
    assert not list(tmp_path.glob(".iopanel-fig-*"))
    plots = [c for c in engine.calls if c[0] == "plot"]
    assert [_matlab_values(c[1][0]) for c in plots] == [[1510.0, 1520.0], [1510.0, 1520.0]]
    det3_vals = _matlab_values(plots[0][1][1])
    assert det3_vals[0] != det3_vals[0] and det3_vals[1] == float("inf")
    assert _matlab_values(plots[1][1][1]) == [-10.0, -11.0]
    assert [c[1][5] for c in plots] == ["Det 3", "Det 1"]
    rgb_mat = plots[0][1][3]
    assert not isinstance(rgb_mat, list) and _matlab_values(rgb_mat) == [51 / 255, 160 / 255, 44 / 255]
    assert any(c[0] == "legend" for c in engine.calls)
    savefig = [c for c in engine.calls if c[0] == "savefig"]
    assert len(savefig) == 1 and savefig[0][1][0] == "worker-figure"
    staged_path = Path(savefig[0][1][1])
    assert staged_path.parent == tmp_path and staged_path.name.startswith(".iopanel-fig-") and staged_path != dest
    assert [c[1] for c in engine.calls if c[0] == "ylabel"] == [("Transfer function (dB)",)]
    assert [c[1] for c in engine.calls if c[0] == "close"] == [("worker-figure",)]
    assert not any(c[0] == "close" and c[1] == ("all",) for c in engine.calls)
    assert not any(c[0] == "quit" for c in engine.calls)


def test_worker_refuses_second_engine_rejects_invalid_payloads_and_cleans_up_on_failure(qapp, monkeypatch, tmp_path):
    worker_no_eng = _setup_worker(monkeypatch, None)
    starts = []
    assert matlab_fig_export.matlab is not None
    matlab_fig_export.matlab.engine.start_matlab = lambda **kw: starts.append(kw)
    no_eng_res = _call(worker_no_eng, _payload([_trace(1, [1.0, 2.0])]), tmp_path / "unused.fig")
    assert no_eng_res[1] is False and "refusing to start a second Engine" in no_eng_res[2] and starts == []

    for bad_payload in (
        "{",
        json.dumps({"wavelengths_nm": [], "traces": [_trace(1, [])]}),
        json.dumps({"wavelengths_nm": [1.0], "traces": []}),
        _payload([_trace(1, [1.0, 2.0]), _trace(1, [3.0, 4.0])]),
        _payload([_trace(5, [1.0, 2.0])]),
        _payload([_trace(1, [1.0])]),
        _payload([_trace(1, [1.0, 2.0], "not-a-color")]),
    ):
        engine = _FakeMatlabEngine()
        res = _call(_setup_worker(monkeypatch, engine), bad_payload, tmp_path / "invalid.fig")
        assert res[0:2] == ["fig", False] and "validating JSON data" in res[2] and engine.calls == []

    fail_engine = _FakeMatlabEngine(fail_on="savefig")
    dest = tmp_path / "existing.fig"
    dest.write_bytes(b"original-fig-content")
    fail_res = _call(_setup_worker(monkeypatch, fail_engine), _payload([_trace(1, [1.0, 2.0])]), dest)
    assert fail_res[0:2] == ["fig", False] and "savefig failed" in fail_res[2]
    assert dest.read_bytes() == b"original-fig-content" and not list(tmp_path.glob(".iopanel-fig-*"))
    assert [c[1] for c in fail_engine.calls if c[0] == "close"] == [("worker-figure",)]
    assert not any(c[0] == "quit" for c in fail_engine.calls)


def test_prepared_fig_worker_readonly_queued_slot_simulated_tag_comment_and_pout(qapp, qtbot, monkeypatch, tmp_path):
    engine = _FakeMatlabEngine()
    dest = tmp_path / "prepared.fig"
    wavelengths = np.array([1510.0, 1520.0])
    det3, det1 = np.array([float("nan"), float("inf")]), np.array([-10.0, -11.0])
    for arr in (wavelengths, det3, det1):
        arr.setflags(write=False)
    payload = matlab_fig_export.PreparedMatlabFigPayload(
        wavelengths,
        (
            matlab_fig_export.PreparedMatlabFigTrace("Det 3", det3, (0.3, 0.5, 0.7)),
            matlab_fig_export.PreparedMatlabFigTrace("Det 1", det1, (0.2, 0.4, 0.6)),
        ),
    )
    worker = _setup_worker(monkeypatch, engine, prepared_payload=payload)
    res = _invoke_queued(
        qtbot, worker, "save_prepared_matlab_fig", str(dest), "Title", "Wavelength (nm)", "Transfer function (dB)"
    )
    assert res == ["fig", True, str(dest)] and dest.read_bytes() == b"MATLAB-FIG-DATA"
    plots = [c for c in engine.calls if c[0] == "plot"]
    assert [c[1][5] for c in plots] == ["Det 3", "Det 1"]
    assert [_matlab_values(c[1][0]) for c in plots] == [[1510.0, 1520.0]] * 2
    assert _matlab_values(plots[0][1][1])[1] == float("inf") and np.isnan(_matlab_values(plots[0][1][1])[0])
    assert _matlab_values(plots[1][1][1]) == [-10.0, -11.0] and not any(c[0] == "quit" for c in engine.calls)

    # Simulated tag, subtitle/UserData comment, and yyaxis output-power overlay.
    opt_engine = _FakeMatlabEngine(support_optional=True)
    sim_dest = tmp_path / "sim.fig"
    sim_payload = matlab_fig_export.PreparedMatlabFigPayload(
        wavelengths,
        (matlab_fig_export.PreparedMatlabFigTrace("Det 1", det1, (0.2, 0.4, 0.6)),),
        comment="TE polarized baseline",
        simulated=True,
        laser_output_power_dbm=np.array([0.2, 0.3]),
    )
    sim_worker = _setup_worker(monkeypatch, opt_engine, prepared_payload=sim_payload)
    spy = QSignalSpy(sim_worker.finished_saving)
    sim_worker.save_prepared_matlab_fig(
        str(sim_dest), "Scan 1510 - 1520 nm", "Wavelength (nm)", "Transfer function (dB)"
    )
    assert (
        spy.count() == 1 and spy.at(0) == ["fig", True, str(sim_dest)] and sim_dest.read_bytes() == b"MATLAB-FIG-DATA"
    )
    assert [c[1][0] for c in opt_engine.calls if c[0] == "title"] == ["[SIMULATED] Scan 1510 - 1520 nm"]
    assert any(c[0] == "subtitle" and c[1][0] == "TE polarized baseline" for c in opt_engine.calls)
    assert any(
        c[0] == "set" and c[1] == ("worker-figure", "UserData", "TE polarized baseline") for c in opt_engine.calls
    )
    assert [c[1][0] for c in opt_engine.calls if c[0] == "yyaxis"] == ["right", "left"]

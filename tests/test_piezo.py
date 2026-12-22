"""Zero-Qt safety, concurrency, DLL lifecycle, and USB port-resolution tests for PiezoController (PR-06)."""

from __future__ import annotations

import logging
import math
import threading
from ctypes import POINTER, c_double, cast
from pathlib import Path
from typing import Any

import pytest

from hardware import piezo as piezo_module
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_edfa import DummyEDFA
from hardware.dummy_piezo import DummyPiezo
from hardware.dummy_pm5020 import DummyPM5020
from hardware.interfaces import (
    AbstractCT400,
    AbstractEDFA,
    AbstractPiezo,
    AbstractPM5020,
    is_simulated_piezo,
)
from hardware.piezo import PiezoConnectionError, PiezoController, PiezoError
from hardware.piezo_ports import PiezoPortInfo, resolve_piezo_port, unique_usb_serials


class FakeMDTDLL:
    """Fake Thorlabs MDT69xB DLL recording calls, enforcing limits, and checking concurrency."""

    signatures_configured = True

    def __init__(
        self,
        *,
        min_v: float = 0.0,
        max_v: float = 75.0,
        initial_v: float = 10.0,
        id_bytes: bytes = b"THORLABS MDT693B v1.0",
        get_id_rc: int = 0,
        close_rc: int = 0,
        on_enter=None,
    ) -> None:
        self.min_v, self.max_v, self.initial_v = min_v, max_v, initial_v
        self.id_bytes, self.get_id_rc, self.close_rc = id_bytes, get_id_rc, close_rc
        self.on_enter = on_enter
        self.voltages: dict[int, dict[str, float]] = {}
        self._next_handle = 0
        self.calls: list[tuple[str, Any]] = []
        self.writes: list[tuple[int, str, float]] = []
        self.closed_handles: list[int] = []
        self._in_dll = self.max_concurrent_dll_calls = 0
        self._probe_lock = threading.Lock()

    def _enter(self, name: str) -> None:
        with self._probe_lock:
            self._in_dll += 1
            self.max_concurrent_dll_calls = max(self.max_concurrent_dll_calls, self._in_dll)
        if self.on_enter is not None:
            self.on_enter(name)

    def _exit(self) -> None:
        with self._probe_lock:
            self._in_dll -= 1

    def _call(self, name: str, fn):
        self._enter(name)
        try:
            return fn()
        finally:
            self._exit()

    def List(self, _buffer, size: int) -> int:
        return self._call("List", lambda: (self.calls.append(("List", size)), 2)[1])

    def Open(self, port: bytes, baud: int, timeout: int) -> int:
        def _open() -> int:
            h = self._next_handle
            self._next_handle += 1
            self.voltages[h] = {"x": self.initial_v, "y": self.initial_v, "z": self.initial_v}
            self.calls.append(("Open", (port, baud, timeout, h)))
            return h

        return self._call("Open", _open)

    def GetId(self, handle: int, buffer) -> int:
        def _get_id() -> int:
            self.calls.append(("GetId", (handle, len(buffer))))
            if self.get_id_rc < 0:
                return self.get_id_rc
            for idx, byte in enumerate(self.id_bytes[: len(buffer) - 1]):
                buffer[idx] = bytes([byte])
            buffer[min(len(self.id_bytes), len(buffer) - 1)] = b"\x00"
            return 0

        return self._call("GetId", _get_id)

    def Close(self, handle: int) -> int:
        return self._call(
            "Close",
            lambda: (self.calls.append(("Close", handle)), self.closed_handles.append(handle), self.close_rc)[2],
        )

    def __getattr__(self, name: str):
        for axis in ("x", "y", "z"):
            up = axis.upper()
            for suffix, kind in (("MinVoltage", "Min"), ("MaxVoltage", "Max"), ("Voltage", "Voltage")):
                if name == f"Get{up}Axis{suffix}":

                    def _get(handle: int, ref, ax=axis, k=kind) -> int:
                        def _run() -> int:
                            self.calls.append((f"Get{ax.upper()}{k}", handle))
                            val = self.min_v if k == "Min" else self.max_v if k == "Max" else self.voltages[handle][ax]
                            cast(ref, POINTER(c_double))[0] = val
                            return 0

                        return self._call(name, _run)

                    return _get
            if name == f"Set{up}AxisVoltage":

                def _set(handle: int, value, ax=axis) -> int:
                    def _run() -> int:
                        val = float(value.value)
                        self.voltages[handle][ax] = val
                        self.writes.append((handle, ax, val))
                        self.calls.append((f"Set{ax.upper()}", (handle, val)))
                        return 0

                    return self._call(name, _run)

                return _set
        raise AttributeError(name)


def _make_connected_controller(
    monkeypatch,
    tmp_path: Path,
    dll: FakeMDTDLL,
    *,
    filename: str = "fake_mdt.dll",
    volts_per_nm: float | None = None,
) -> PiezoController:
    dll_path = tmp_path / filename
    monkeypatch.setattr(PiezoController, "_dll_cache", {dll_path.resolve(): dll})
    monkeypatch.setattr(PiezoController, "_primed_dlls", {})
    ctrl = PiezoController(dll_path, volts_per_nm=volts_per_nm)
    ctrl.connect("COM3")
    dll.calls.clear()
    dll.writes.clear()
    return ctrl


def test_non_finite_bool_and_invalid_axis_rejected_with_zero_dll_calls(monkeypatch, tmp_path, caplog):
    """IOP-004 / BLIND-002 / IOP-027: invalid voltage, distance, or axis fails before any DLL call."""
    dll = FakeMDTDLL(min_v=0.0, max_v=75.0)
    ctrl = _make_connected_controller(monkeypatch, tmp_path, dll)

    for bad_v in (float("nan"), float("inf"), float("-inf"), True, False, "10.0", None):
        with pytest.raises(ValueError, match="finite real number"):
            ctrl.set_voltage("z", bad_v)  # type: ignore[arg-type]
    for bad_d in (float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError, match="finite real number"):
            ctrl.move_nm("x", bad_d)  # type: ignore[arg-type]
    for bad_axis in ("q", "", "xy", "axis_x", 1, None):
        for method in (
            lambda a: ctrl.get_voltage(a),
            lambda a: ctrl.get_min_voltage(a),
            lambda a: ctrl.get_max_voltage(a),
            lambda a: ctrl.set_voltage(a, 5.0),
            lambda a: ctrl.move_nm(a, 10.0),
        ):
            with pytest.raises(ValueError, match="Invalid piezo axis"):
                method(bad_axis)  # type: ignore[arg-type]
    assert dll.calls == [] and dll.writes == []

    # Invalid connect() arguments fail before acquiring locks or calling DLL List/Open.
    for bad_port in ("", "   ", "COM1\0bad", 123, None):
        with pytest.raises(ValueError, match="port"):
            ctrl.connect(bad_port)  # type: ignore[arg-type]
    for bad_baud in (0, -1, True, False, 115200.5):
        with pytest.raises(ValueError, match="baud_rate"):
            ctrl.connect("COM3", baud_rate=bad_baud)  # type: ignore[arg-type]
    for bad_timeout in (0, -3, True, False, 1.5):
        with pytest.raises(ValueError, match="timeout"):
            ctrl.connect("COM3", timeout=bad_timeout)  # type: ignore[arg-type]
    assert dll.calls == [] and dll.writes == []

    # Finite out-of-range clamping and case/whitespace axis normalization.
    with caplog.at_level(logging.WARNING, logger="LabApp.Piezo"):
        ctrl.set_voltage("x", 99.0)
        ctrl.set_voltage("y", -5.0)
        ctrl.set_voltage(" Z ", 22.5)
    assert dll.writes == [(0, "x", 75.0), (0, "y", 0.0), (0, "z", 22.5)]
    assert ctrl.get_voltage("z") == pytest.approx(22.5) and "out of range" in caplog.text


def test_dll_io_rlock_serializes_concurrent_multi_stage_access(monkeypatch, tmp_path):
    """IOP-027 / NEW-006: concurrent Left/Right piezo threads never overlap inside the DLL (event-gated, zero sleep)."""
    holder_inside = threading.Event()
    release_holder = threading.Event()
    contender_entered = threading.Event()
    blocked_first_call = {"done": False}

    def _gate(name: str) -> None:
        if name == "SetXAxisVoltage" and not blocked_first_call["done"]:
            blocked_first_call["done"] = True
            holder_inside.set()
            assert release_holder.wait(timeout=3.0)
        elif name == "GetId" and holder_inside.is_set():
            contender_entered.set()

    dll = FakeMDTDLL(on_enter=_gate)
    dll_path = tmp_path / "shared_mdt.dll"
    monkeypatch.setattr(PiezoController, "_dll_cache", {dll_path.resolve(): dll})
    monkeypatch.setattr(PiezoController, "_primed_dlls", {})
    left, right = PiezoController(dll_path), PiezoController(dll_path)
    left.connect("COM3")
    right.connect("COM4")

    errors: list[Exception] = []

    def _run(fn) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_run, args=(lambda: (left.set_voltage("x", 15.0), left.move_nm("z", 100.0)),))
    t2 = threading.Thread(target=_run, args=(lambda: (right.get_id(), right.set_voltage("x", 30.0)),))
    t1.start()
    assert holder_inside.wait(timeout=2.0)
    t2.start()
    # Contender must remain blocked outside the DLL while holder is paused inside SetXAxisVoltage.
    assert not contender_entered.wait(timeout=0.01)
    release_holder.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not t1.is_alive() and not t2.is_alive() and errors == []
    assert contender_entered.is_set() and dll.max_concurrent_dll_calls == 1


def test_connect_get_id_disconnect_dll_cache_and_volts_per_nm(monkeypatch, tmp_path, caplog):
    """IOP-027 / IOP-004 / IOP-016: GetId rollback, UTF-8 replace, Close rc, resolved DLL cache, volts_per_nm."""
    for label, kwargs in (
        ("negative_rc", {"get_id_rc": -3}),
        ("empty_id", {"id_bytes": b""}),
        ("whitespace_id", {"id_bytes": b"   \t\n"}),
        ("invalid_utf8_only", {"id_bytes": b"\xff\xfe"}),
    ):
        dll = FakeMDTDLL(**kwargs)
        dll_path = tmp_path / f"mdt_{label}.dll"
        monkeypatch.setattr(PiezoController, "_dll_cache", {dll_path.resolve(): dll})
        monkeypatch.setattr(PiezoController, "_primed_dlls", {})
        ctrl = PiezoController(dll_path)
        with pytest.raises(PiezoConnectionError, match="GetId verification"):
            ctrl.connect("COM3")
        assert not ctrl.is_connected() and ctrl.hdl is None and dll.closed_handles == [0]

    # Invalid UTF-8 replacement & 256-byte bounded buffer + Close() error rc.
    dll_utf8 = FakeMDTDLL(id_bytes=b"THORLABS MDT\xff\xfe693B", close_rc=-1)
    ctrl_utf8 = _make_connected_controller(monkeypatch, tmp_path, dll_utf8)
    assert ctrl_utf8.get_id() == "THORLABS MDT\ufffd\ufffd693B" and ("GetId", (0, 256)) in dll_utf8.calls
    with caplog.at_level(logging.ERROR, logger="LabApp.Piezo"), pytest.raises(PiezoError, match="DLL error code: -1"):
        ctrl_utf8.disconnect()
    assert not ctrl_utf8.is_connected() and dll_utf8.closed_handles == [0] and "Piezo Close() failed" in caplog.text
    ctrl_utf8.disconnect()  # safe no-op once disconnected
    assert dll_utf8.closed_handles == [0]

    # Resolved-path DLL cache isolation & missing path error.
    dll_a, dll_b = tmp_path / "dir_a" / "MDT.dll", tmp_path / "dir_b" / "MDT.dll"
    for p in (dll_a, dll_b):
        p.parent.mkdir()
        p.write_bytes(b"stub")
    loaded: list[str] = []
    monkeypatch.setattr(PiezoController, "_dll_cache", {})
    monkeypatch.setattr(PiezoController, "_primed_dlls", {})
    monkeypatch.setattr(piezo_module, "WinDLL", lambda s: (loaded.append(s), FakeMDTDLL())[1])
    assert PiezoController(dll_a)._dll is PiezoController(dll_a.parent / "." / dll_a.name)._dll
    assert PiezoController(dll_a)._dll is not PiezoController(dll_b)._dll and len(loaded) == 2
    with pytest.raises(FileNotFoundError, match="Piezo DLL not found"):
        PiezoController(tmp_path / "missing.dll")

    # Configurable volts_per_nm & validation.
    dll_scale = FakeMDTDLL(initial_v=10.0)
    c_def = _make_connected_controller(monkeypatch, tmp_path, dll_scale)
    assert math.isclose(PiezoController.VOLTS_PER_NM, 0.0037) and math.isclose(c_def.volts_per_nm, 0.0037)
    c_def.move_nm("x", 1000.0)
    assert dll_scale.writes[-1] == (0, "x", pytest.approx(13.7))
    c_custom = _make_connected_controller(monkeypatch, tmp_path, dll_scale, filename="custom.dll", volts_per_nm=0.0075)
    c_custom.move_nm("y", 1000.0)
    assert dll_scale.writes[-1] == (1, "y", pytest.approx(17.5))
    for bad_scale in (0.0, -0.001, float("nan"), float("inf"), True, False):
        with pytest.raises(ValueError, match="volts_per_nm"):
            PiezoController(tmp_path / "unused.dll", volts_per_nm=bad_scale)  # type: ignore[arg-type]


def test_port_resolution_usb_serial_fallback_and_duplicate_rules():
    def _port(name: str, serial: str = "") -> PiezoPortInfo:
        return PiezoPortInfo(name, "Thorlabs MDT693B", "Thorlabs", "MDT693B", serial, 0x1313, 0x1003, f"SER={serial}")

    ports = (_port("COM17", "ABC"), _port("COM5", "XYZ"))
    assert resolve_piezo_port(ports, configured_port="COM3", usb_serial="abc") == "COM17"
    assert resolve_piezo_port(ports, configured_port="COM5", usb_serial="XYZ") == "COM5"
    dup_ports = (_port("COM3", "OTHER"), _port("COM4", "SERIAL"), _port("COM7", "serial"))
    assert resolve_piezo_port(dup_ports, configured_port="COM3", usb_serial="MISSING") is None
    assert resolve_piezo_port(dup_ports, configured_port="COM4", usb_serial="SERIAL") is None
    assert "serial" not in unique_usb_serials(dup_ports)
    legacy = (_port("COM3"), _port("COM4"))
    assert resolve_piezo_port(legacy, configured_port="com3") == "COM3"
    assert resolve_piezo_port(legacy, configured_port="COM5") is None and resolve_piezo_port(legacy) is None


def test_abstract_piezo_and_is_simulated_interface_conformance(monkeypatch, tmp_path) -> None:
    """IOP-057 / ARCH-010: PiezoController & DummyPiezo conform to AbstractPiezo; is_simulated parity across all dummies."""
    assert issubclass(PiezoController, AbstractPiezo)
    assert issubclass(DummyPiezo, AbstractPiezo)

    dll = FakeMDTDLL()
    phys = _make_connected_controller(monkeypatch, tmp_path, dll)
    sim = DummyPiezo()
    assert isinstance(phys, AbstractPiezo) and phys.is_simulated is False and not is_simulated_piezo(phys)
    assert isinstance(sim, AbstractPiezo) and sim.is_simulated is True and is_simulated_piezo(sim)
    assert not is_simulated_piezo(None)

    # Consistent is_simulated contract across all four instrument abstractions.
    ct = DummyCT400(scan_duration=0)
    pm = DummyPM5020()
    edfa = DummyEDFA()
    assert isinstance(ct, AbstractCT400) and ct.is_simulated is True
    assert isinstance(pm, AbstractPM5020) and pm.is_simulated is True
    assert isinstance(edfa, AbstractEDFA) and edfa.is_simulated is True

    # AbstractPiezo.close() delegates to disconnect() for uniform lifecycle parity.
    phys.close()
    assert not phys.is_connected() and dll.closed_handles == [0]


def test_dummy_piezo_contract_validation_bounds_clamping_and_faults(caplog) -> None:
    """IOP-057 / ARCH-010: DummyPiezo mirrors PiezoController validation, bounds, clamping, faults, and threading."""
    # Constructor validation.
    for bad_scale in (0.0, -0.001, float("nan"), float("inf"), True, False):
        with pytest.raises(ValueError, match="volts_per_nm"):
            DummyPiezo(volts_per_nm=bad_scale)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="device_id"):
        DummyPiezo(device_id="   ")
    with pytest.raises(ValueError, match="Invalid voltage limits"):
        DummyPiezo(min_voltage=50.0, max_voltage=10.0)
    with pytest.raises(ValueError, match="initial_voltage"):
        DummyPiezo(min_voltage=0.0, max_voltage=75.0, initial_voltage=80.0)
    with pytest.raises(ValueError, match="Invalid piezo axis"):
        DummyPiezo(min_voltage={"w": 0.0})

    # Per-axis maps and initial disconnected state.
    piezo = DummyPiezo(
        min_voltage={"x": 0.0, "y": 5.0, "z": 10.0},
        max_voltage={"x": 75.0, "y": 70.0, "z": 60.0},
        initial_voltage={"x": 20.0, "y": 25.0},
        volts_per_nm=0.005,
        device_id="THORLABS MDT693B SIM-UNIT",
    )
    assert not piezo.is_connected() and piezo.hdl is None and piezo.port is None and piezo.device_id is None

    # Invalid axis / non-finite / bool rejected BEFORE connection check (matching PiezoController).
    for bad_v in (float("nan"), float("inf"), float("-inf"), True, False, "5.0", None):
        with pytest.raises(ValueError, match="finite real number"):
            piezo.set_voltage("x", bad_v)  # type: ignore[arg-type]
    for bad_d in (float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError, match="finite real number"):
            piezo.move_nm("y", bad_d)  # type: ignore[arg-type]
    for bad_axis in ("w", "", "xy", 1, None):
        with pytest.raises(ValueError, match="Invalid piezo axis"):
            piezo.get_voltage(bad_axis)  # type: ignore[arg-type]

    # Disconnected access raises PiezoConnectionError.
    for op in (
        lambda: piezo.get_id(),
        lambda: piezo.get_min_voltage("x"),
        lambda: piezo.get_max_voltage("x"),
        lambda: piezo.get_voltage("x"),
        lambda: piezo.set_voltage("x", 10.0),
        lambda: piezo.move_nm("x", 100.0),
    ):
        with pytest.raises(PiezoConnectionError):
            op()

    # Connect argument validation & connect/reconnect/close semantics.
    with pytest.raises(ValueError, match="port"):
        piezo.connect("  ")
    with pytest.raises(ValueError, match="port"):
        piezo.connect("COM1\0bad")
    with pytest.raises(ValueError, match="baud_rate"):
        piezo.connect("COM3", baud_rate=0)
    with pytest.raises(ValueError, match="timeout"):
        piezo.connect("COM3", timeout=0)

    piezo.connect("COM3")
    assert piezo.is_connected() and piezo.hdl == 0 and piezo.port == "COM3"
    assert piezo.get_id() == "THORLABS MDT693B SIM-UNIT"
    assert piezo.get_min_voltage("y") == pytest.approx(5.0)
    assert piezo.get_max_voltage("z") == pytest.approx(60.0)
    assert piezo.get_voltage("z") == pytest.approx(35.0)  # midpoint of [10, 60]

    # Reconnect cleanly swaps handle and port.
    piezo.connect("COM4")
    assert piezo.is_connected() and piezo.hdl == 1 and piezo.port == "COM4"

    # Clamping, case/whitespace axis normalization, move_nm, and history.
    with caplog.at_level(logging.WARNING, logger="LabApp.DummyPiezo"):
        piezo.set_voltage(" X ", 120.0)
        piezo.set_voltage("y", -10.0)
        piezo.move_nm("z", 1000.0)
    assert piezo.get_voltage("x") == pytest.approx(75.0)
    assert piezo.get_voltage("y") == pytest.approx(5.0)
    assert piezo.get_voltage("z") == pytest.approx(40.0)
    assert "out of range" in caplog.text
    assert piezo.voltage_history[-3:] == [
        ("x", 120.0, 75.0),
        ("y", -10.0, 5.0),
        ("z", 40.0, 40.0),
    ]

    # Inverted limits raise PiezoError without mutating voltage.
    piezo.set_voltage_limits("x", 50.0, 10.0)
    with pytest.raises(PiezoError, match="Invalid voltage limits"):
        piezo.set_voltage("x", 20.0)
    piezo.set_voltage_limits("x", 0.0, 75.0)

    # Fault injection across every operation including failed close clearing handle.
    for op_name, call in (
        ("get_id", lambda: piezo.get_id()),
        ("get_min_voltage", lambda: piezo.get_min_voltage("x")),
        ("get_max_voltage", lambda: piezo.get_max_voltage("x")),
        ("get_voltage", lambda: piezo.get_voltage("x")),
        ("set_voltage", lambda: piezo.set_voltage("x", 12.0)),
    ):
        piezo.set_fail_operations({op_name})
        with pytest.raises(PiezoError):
            call()
    piezo.set_fail_operations(set())
    assert piezo.get_voltage("x") == pytest.approx(75.0)  # failed set_voltage did not mutate state

    piezo.set_fail_operations({"close"})
    with pytest.raises(PiezoError, match="close failure"):
        piezo.close()
    assert not piezo.is_connected() and piezo.hdl is None and piezo.port is None and piezo.device_id is None
    piezo.disconnect()  # idempotent once disconnected

    # Failed connect / GetId rollback leaves device disconnected.
    for fail_op in ("connect", "get_id"):
        piezo.set_fail_operations({fail_op})
        with pytest.raises(PiezoConnectionError):
            piezo.connect("COM9")
        assert not piezo.is_connected() and piezo.hdl is None

    # Concurrent multi-thread access remains thread-safe.
    sim_live = DummyPiezo(connected=True, port="SIM_CONC", initial_voltage=20.0)
    errors: list[Exception] = []

    def _worker(axis: str) -> None:
        try:
            for step in range(40):
                sim_live.set_voltage(axis, 10.0 + step * 0.5)
                sim_live.move_nm(axis, 50.0)
                _ = sim_live.get_voltage(axis)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(ax,)) for ax in ("x", "y", "z")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()
    assert errors == [] and sim_live.is_connected()
    sim_live.close()
    assert not sim_live.is_connected()

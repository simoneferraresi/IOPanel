"""Pure-Python contract tests for check_environment diagnostics and standalone camera/piezo discovery CLIs."""

from __future__ import annotations

import builtins
import importlib
import json
import struct
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import cameras_info
import find_piezos
from tools import check_environment as diagnostics


def _write_pe(path: Path, machine: int = 0x8664) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = bytearray(0x84 + 6)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", data, 0x84, machine)
    path.write_bytes(data)
    return path


def _statuses(checks) -> dict[str, diagnostics.Status]:
    return {check.id: check.status for check in checks}


# --- 1. tools/check_environment.py static diagnostics ---


def test_python_dependency_and_optional_package_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    for version_info, py_ver, system, machine, prefix, base, expected in (
        (
            (3, 12, 8),
            "3.12.8",
            "Windows",
            "AMD64",
            "venv",
            "base",
            {
                "python.version": diagnostics.Status.OK,
                "python.venv": diagnostics.Status.OK,
                "python.lab_profile_architecture": diagnostics.Status.OK,
            },
        ),
        (
            (3, 11, 9),
            "3.11.9",
            "Linux",
            "aarch64",
            "same",
            "same",
            {
                "python.version": diagnostics.Status.MISCONFIGURED,
                "python.venv": diagnostics.Status.NOT_CHECKED,
                "python.lab_profile_architecture": diagnostics.Status.NOT_CHECKED,
            },
        ),
    ):
        for mod, attr, val in (
            (diagnostics.platform, "python_version", lambda v=py_ver: v),
            (diagnostics.platform, "platform", lambda s=system: f"{s}-test"),
            (diagnostics.platform, "system", lambda s=system: s),
            (diagnostics.platform, "machine", lambda m=machine: m),
            (diagnostics.sys, "version_info", version_info),
            (diagnostics.sys, "prefix", prefix),
            (diagnostics.sys, "base_prefix", base),
        ):
            monkeypatch.setattr(mod, attr, val)
        result = {check.id: check for check in diagnostics._python_checks()}
        assert all(result[k].status == v for k, v in expected.items())
        if prefix != base:
            assert result["python.venv"].observed == prefix

    monkeypatch.setattr(diagnostics, "_version", lambda pkg: None if pkg == "numpy" else "2.0")
    assert _statuses(diagnostics._dependency_checks())["dependency.numpy"] == diagnostics.Status.MISCONFIGURED
    assert _statuses(diagnostics._dependency_checks())["dependency.pydantic"] == diagnostics.Status.OK
    monkeypatch.setattr(diagnostics, "_version", lambda pkg: "1.0" if pkg == "pydantic" else "99.0")
    assert _statuses(diagnostics._dependency_checks())["dependency.pydantic"] == diagnostics.Status.MISCONFIGURED

    for pkg, compat, cat, ver, exp in (
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", None, diagnostics.Status.MISSING_OPTIONAL),
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", "1.2.2", diagnostics.Status.OK),
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", "1.0.5", diagnostics.Status.OK),
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", "1.1.0", diagnostics.Status.NOT_CHECKED),
        ("matlabengine", {"24.2.2"}, "MATLAB", None, diagnostics.Status.MISSING_OPTIONAL),
        ("matlabengine", {"24.2.2"}, "MATLAB", "24.2.2", diagnostics.Status.OK),
        ("matlabengine", {"24.2.2"}, "MATLAB", "23.2.1", diagnostics.Status.NOT_CHECKED),
    ):
        monkeypatch.setattr(diagnostics, "_version", lambda _, v=ver: v)
        assert diagnostics._optional_check(pkg, "profile", compat, cat).status == exp


def test_config_and_static_dll_pe_architecture_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for filename, contents, expected in (
        (
            "valid config.ini",
            "[Instruments]\nct400_backend = simulation\n",
            {"config.validation": diagnostics.Status.OK, "ct400.dll": diagnostics.Status.NOT_CHECKED},
        ),
        ("missing.ini", None, {"config.file": diagnostics.Status.MISCONFIGURED}),
        ("malformed.ini", "[Instruments\n", {"config.file": diagnostics.Status.MISCONFIGURED}),
        ("invalid.ini", "[ScanDefaults]\nresolution_pm = 0\n", {"config.validation": diagnostics.Status.MISCONFIGURED}),
        (
            "missing-dll.ini",
            "[Instruments]\nct400_dll_path = missing path/CT400.dll\n",
            {"ct400.dll": diagnostics.Status.MISCONFIGURED},
        ),
    ):
        p = tmp_path / filename
        if contents is not None:
            p.write_text(contents, encoding="utf-8")
        found = _statuses(diagnostics._config_checks(p)[0])
        assert all(found[k] == v for k, v in expected.items())

    monkeypatch.setattr(diagnostics.struct, "calcsize", lambda _: 8)
    good_dll = _write_pe(tmp_path / "folder with spaces" / "CT400_lib.dll")
    cfg = tmp_path / "dll.ini"
    cfg.write_text(f"[Instruments]\nct400_dll_path = {good_dll}\n", encoding="utf-8")
    assert _statuses(diagnostics._config_checks(cfg)[0])["ct400.dll"] == diagnostics.Status.OK
    wrong_dll = _write_pe(tmp_path / "wrong.dll", machine=0x14C)
    cfg.write_text(f"[Instruments]\nct400_dll_path = {wrong_dll}\n", encoding="utf-8")
    assert _statuses(diagnostics._config_checks(cfg)[0])["ct400.dll"] == diagnostics.Status.MISCONFIGURED

    for content in (b"short", b"MZ", b"MZ" + bytes(2)):
        inv = tmp_path / "invalid.dll"
        inv.write_bytes(content)
        assert diagnostics._pe_architecture(inv) is None

    non_pe = tmp_path / "not-a-pe.dll"
    non_pe.write_bytes(b"not pe")
    cfg.write_text(f"[Instruments]\nct400_dll_path = {non_pe}\n", encoding="utf-8")
    assert _statuses(diagnostics._config_checks(cfg)[0])["ct400.dll"] == diagnostics.Status.NOT_CHECKED

    orig_open = Path.open
    monkeypatch.setattr(
        Path,
        "open",
        lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError) if self == non_pe else orig_open(self, *a, **kw),
    )
    assert _statuses(diagnostics._config_checks(cfg)[0])["ct400.dll"] == diagnostics.Status.MISCONFIGURED


def test_diagnostics_cli_json_schema_missing_optionals_and_zero_hardware_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "sim.ini"
    config.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")

    # Zero hardware imports + both optional packages missing cleanly.
    orig_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "matlab" or name.startswith(("vmbpy", "hardware.ct400", "hardware.camera")):
            raise AssertionError(f"hardware/optional runtime import attempted: {name}")
        return orig_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(diagnostics, "_version", lambda pkg: None if pkg in ("vmbpy", "matlabengine") else "99.0")
    monkeypatch.setattr(diagnostics.platform, "platform", lambda: "Windows-Test")

    report = diagnostics.collect_diagnostics(config)
    assert report["schema_version"] == 1
    assert all(
        {"id", "category", "status", "description", "observed", "recommendation"} <= set(c) for c in report["checks"]
    )
    found = _statuses([diagnostics.Check(**c) for c in report["checks"]])
    assert found["optional.vmbpy"] == diagnostics.Status.MISSING_OPTIONAL
    assert found["optional.matlabengine"] == diagnostics.Status.MISSING_OPTIONAL

    assert diagnostics.main(["--json", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert diagnostics.main(["--config", str(config)]) == 0
    human = capsys.readouterr().out
    assert human.startswith("IOPanel environment diagnostics\n") and "Overall assessment:" in human
    assert human.rstrip().endswith("Static diagnostics do not qualify physical hardware.")


# --- 2. Standalone operator discovery CLIs (cameras_info.py & find_piezos.py) ---


def test_camera_inventory_cli_import_help_listing_and_missing_sdk(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    orig_import = builtins.__import__
    monkeypatch.setattr(
        builtins,
        "__import__",
        lambda name, *a, **kw: (
            (_ for _ in ()).throw(AssertionError("Import/help must not load VmbPy"))
            if name == "vmbpy"
            else orig_import(name, *a, **kw)
        ),
    )
    importlib.reload(cameras_info)
    with pytest.raises(SystemExit) as exc:
        cameras_info.main(["--help"])
    assert exc.value.code == 0 and "camera" in capsys.readouterr().out.lower()

    monkeypatch.undo()
    events: list[str] = []

    class FakeVmbSystem:
        def __enter__(self):
            events.append("enter")
            return self

        def get_all_cameras(self):
            events.append("list")
            return ["DEV_TEST_TOP", "DEV_TEST_SIDE"]

        def __exit__(self, *_args):
            events.append("exit")

    fake_api = ModuleType("vmbpy")
    fake_api.VmbSystem = SimpleNamespace(get_instance=lambda: FakeVmbSystem())  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "vmbpy", fake_api)
    assert cameras_info.main([]) == 0
    assert capsys.readouterr().out.splitlines() == ["DEV_TEST_TOP", "DEV_TEST_SIDE"]
    assert events == ["enter", "list", "exit"]

    monkeypatch.setitem(sys.modules, "vmbpy", None)
    assert cameras_info.main([]) == 1
    assert "Camera inventory unavailable" in capsys.readouterr().err


def test_piezo_discovery_cli_parser_help_missing_dll_and_vendor_list_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for raw, expected in (
        ("COM3,COM5,", ["COM3", "COM5"]),
        ("COM4,1234567890,junk,", ["COM4", "1234567890"]),
        ("com9,COM10", ["com9", "COM10"]),
        ("unrecognized,,12345", []),
        ("", []),
    ):
        assert find_piezos.parse_device_identifiers(raw) == expected

    monkeypatch.setattr(
        find_piezos.cdll, "LoadLibrary", lambda _p: (_ for _ in ()).throw(AssertionError("Must not load vendor DLL"))
    )
    importlib.reload(find_piezos)
    with pytest.raises(SystemExit) as exc:
        find_piezos.main(["--help"])
    assert exc.value.code == 0 and "--dll" in capsys.readouterr().out

    assert find_piezos.main(["--dll", str(tmp_path / "not-installed.dll")]) == 1
    assert "DLL was not found" in capsys.readouterr().out

    dll_path = tmp_path / "vendor.dll"
    dll_path.write_bytes(b"test-only stand-in")
    for raw_output, result_code, exit_code, message in (
        (b"COM3,COM5,1234567890,", 3, 0, "Device #3:"),
        (b"", 0, 0, "No Piezo devices were found"),
        (b"unknown,invalid,", 2, 1, "Could not parse"),
        (b"", -5, 1, "error code: -5"),
        (bytes([0xFF]), 1, 1, "undecodable"),
    ):
        calls: list[tuple] = []

        class VendorList:
            argtypes = restype = None

            def __call__(self, buffer, size, *, _out=raw_output, _rc=result_code, _calls=calls):
                _calls.append(("List", size))
                buffer.value = _out
                return _rc

        vendor_list = VendorList()
        monkeypatch.setattr(
            find_piezos.cdll,
            "LoadLibrary",
            lambda p, _vl=vendor_list, _c=calls: (_c.append(("LoadLibrary", p)), SimpleNamespace(List=_vl))[1],
        )
        assert find_piezos.main(["--dll", str(dll_path)]) == exit_code
        assert message in capsys.readouterr().out
        assert calls == [("LoadLibrary", str(dll_path)), ("List", 10240)]
        assert vendor_list.argtypes is not None and vendor_list.restype is not None

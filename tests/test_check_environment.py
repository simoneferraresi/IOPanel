"""Pure-Python contract tests for check_environment diagnostics and standalone camera/piezo discovery CLIs."""

from __future__ import annotations

import builtins
import hashlib
import importlib
import json
import re
import struct
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from hardware import pm5020_sdk_loader
from logic import dll_diagnostics
from logic import environment_diagnostics as diagnostics
from tools import check_environment as cli_diagnostics
from tools.discover import cameras as cameras_info
from tools.discover import piezos as find_piezos

ROOT = Path(__file__).resolve().parents[1]

_VALID_CORE_VERSIONS: dict[str, str] = {
    "PySide6-Essentials": "6.12.0",
    "numpy": "2.5.3",
    "pyqtgraph": "0.14.0",
    "scipy": "1.18.1",
    "pydantic": "2.13.5",
    "pyserial": "3.5",
    "PyOpenGL": "3.1.10",
    "pyvisa": "1.16.2",
}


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


# --- 1. logic/environment_diagnostics.py, logic/dll_diagnostics.py & tools/check_environment.py ---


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
        result = {check.id: check for check in diagnostics.python_checks()}
        assert all(result[k].status == v for k, v in expected.items())
        if prefix != base:
            assert result["python.venv"].observed == prefix
        assert py_ver in result["python.project"].description
        assert "3.12.8" not in result["python.project"].description or py_ver == "3.12.8"
        assert result["python.project"].observed["running_python"] == py_ver

    monkeypatch.setattr(
        diagnostics,
        "package_version",
        lambda pkg: None if pkg == "numpy" else _VALID_CORE_VERSIONS.get(pkg, "2.0"),
    )
    assert _statuses(diagnostics.dependency_checks())["dependency.numpy"] == diagnostics.Status.MISCONFIGURED
    assert _statuses(diagnostics.dependency_checks())["dependency.pydantic"] == diagnostics.Status.OK
    monkeypatch.setattr(
        diagnostics,
        "package_version",
        lambda pkg: "1.0" if pkg == "pydantic" else _VALID_CORE_VERSIONS.get(pkg, "99.0"),
    )
    assert _statuses(diagnostics.dependency_checks())["dependency.pydantic"] == diagnostics.Status.MISCONFIGURED
    monkeypatch.setattr(
        diagnostics,
        "package_version",
        lambda pkg: "6.11.2" if pkg == "PySide6-Essentials" else _VALID_CORE_VERSIONS.get(pkg),
    )
    assert (
        _statuses(diagnostics.dependency_checks())["dependency.pyside6-essentials"] == diagnostics.Status.MISCONFIGURED
    )
    monkeypatch.setattr(
        diagnostics,
        "package_version",
        lambda pkg: "1.15.0" if pkg == "pyvisa" else _VALID_CORE_VERSIONS.get(pkg),
    )
    assert _statuses(diagnostics.dependency_checks())["dependency.pyvisa"] == diagnostics.Status.MISCONFIGURED

    for pkg, compat, cat, ver, exp in (
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", None, diagnostics.Status.MISSING_OPTIONAL),
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", "1.2.2", diagnostics.Status.OK),
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", "1.0.5", diagnostics.Status.OK),
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", "1.1.0", diagnostics.Status.NOT_CHECKED),
        ("matlabengine", {"24.2.2"}, "MATLAB", None, diagnostics.Status.MISSING_OPTIONAL),
        ("matlabengine", {"24.2.2"}, "MATLAB", "24.2.2", diagnostics.Status.OK),
        ("matlabengine", {"24.2.2"}, "MATLAB", "23.2.1", diagnostics.Status.NOT_CHECKED),
    ):
        monkeypatch.setattr(diagnostics, "package_version", lambda _, v=ver: v)
        assert diagnostics.optional_check(pkg, "profile", compat, cat).status == exp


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
        found = _statuses(diagnostics.config_checks(p)[0])
        assert all(found[k] == v for k, v in expected.items())

    monkeypatch.setattr(diagnostics.struct, "calcsize", lambda _: 8)
    good_dll = _write_pe(tmp_path / "folder with spaces" / "CT400_lib.dll")
    cfg = tmp_path / "dll.ini"
    cfg.write_text(f"[Instruments]\nct400_dll_path = {good_dll}\n", encoding="utf-8")
    assert _statuses(diagnostics.config_checks(cfg)[0])["ct400.dll"] == diagnostics.Status.OK
    wrong_dll = _write_pe(tmp_path / "wrong.dll", machine=0x14C)
    cfg.write_text(f"[Instruments]\nct400_dll_path = {wrong_dll}\n", encoding="utf-8")
    assert _statuses(diagnostics.config_checks(cfg)[0])["ct400.dll"] == diagnostics.Status.MISCONFIGURED

    for content in (b"short", b"MZ", b"MZ" + bytes(2)):
        inv = tmp_path / "invalid.dll"
        inv.write_bytes(content)
        assert dll_diagnostics.pe_architecture(inv) is None

    non_pe = tmp_path / "not-a-pe.dll"
    non_pe.write_bytes(b"not pe")
    cfg.write_text(f"[Instruments]\nct400_dll_path = {non_pe}\n", encoding="utf-8")
    assert _statuses(diagnostics.config_checks(cfg)[0])["ct400.dll"] == diagnostics.Status.NOT_CHECKED

    pinned_spec = dll_diagnostics.DllStaticCheckSpec(
        identifier="pm5020.dll",
        category="PM5020 configuration",
        label="PM5020",
        setting_name="Instruments.pm5020_dll_path",
        expected_sha256=dll_diagnostics.VERIFIED_PM5020_DLL_X64_SHA256,
        known_broken_sha256=dll_diagnostics.KNOWN_BROKEN_PM5020_DLL_X64_SHA256,
    )
    assert dll_diagnostics.inspect_dll_static(str(non_pe), pinned_spec).status == diagnostics.Status.MISCONFIGURED

    orig_open = Path.open
    monkeypatch.setattr(
        Path,
        "open",
        lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError) if self == non_pe else orig_open(self, *a, **kw),
    )
    assert _statuses(diagnostics.config_checks(cfg)[0])["ct400.dll"] == diagnostics.Status.MISCONFIGURED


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
    monkeypatch.setattr(
        diagnostics,
        "package_version",
        lambda pkg: None if pkg in ("vmbpy", "matlabengine") else _VALID_CORE_VERSIONS.get(pkg, "99.0"),
    )
    monkeypatch.setattr(diagnostics.platform, "platform", lambda: "Windows-Test")

    report = diagnostics.collect_diagnostics(config)
    assert report["schema_version"] == 1
    assert all(
        {"id", "category", "status", "description", "observed", "recommendation"} <= set(c) for c in report["checks"]
    )
    found = _statuses([diagnostics.CheckResult(**c) for c in report["checks"]])
    assert found["optional.vmbpy"] == diagnostics.Status.MISSING_OPTIONAL
    assert found["optional.matlabengine"] == diagnostics.Status.MISSING_OPTIONAL
    assert found["pm5020.backend"] == diagnostics.Status.NOT_CHECKED
    assert found["piezo.dll"] == diagnostics.Status.NOT_CHECKED
    assert found["edfa.config"] == diagnostics.Status.NOT_CHECKED

    assert cli_diagnostics.main(["--json", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert cli_diagnostics.main(["--config", str(config)]) == 0
    human = capsys.readouterr().out
    assert human.startswith("IOPanel environment diagnostics\n") and "Overall assessment:" in human
    assert human.rstrip().endswith("Static diagnostics do not qualify physical hardware.")


def test_core_dependency_specs_cover_all_pyproject_dependencies_and_frozen_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared: list[tuple[str, str, str]] = []
    for raw in pyproject["project"]["dependencies"]:
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)\s*(==|>=)\s*([0-9.]+)", raw.strip())
        assert match is not None, raw
        declared.append((match.group(1), match.group(2), match.group(3)))

    assert len(declared) == 8
    assert list(diagnostics.CORE_DEPENDENCY_SPECS) == declared
    assert cli_diagnostics.CORE_DEPENDENCY_SPECS == diagnostics.CORE_DEPENDENCY_SPECS

    monkeypatch.setattr(diagnostics, "package_version", lambda pkg: _VALID_CORE_VERSIONS.get(pkg))
    all_ok = diagnostics.dependency_checks()
    assert len(all_ok) == 8 and all(c.status == diagnostics.Status.OK for c in all_ok)

    # Frozen mode changes remediation advice away from `uv sync --locked` and resolves config beside EXE.
    monkeypatch.setattr(diagnostics.sys, "frozen", True, raising=False)
    monkeypatch.setattr(diagnostics.sys, "executable", str(tmp_path / "dist" / "IOPanel.exe"))
    assert diagnostics.default_config_path() == tmp_path / "dist" / "config.ini"
    monkeypatch.setattr(
        diagnostics, "package_version", lambda pkg: None if pkg == "pyvisa" else _VALID_CORE_VERSIONS.get(pkg)
    )
    missing_pyvisa = next(c for c in diagnostics.dependency_checks() if c.id == "dependency.pyvisa")
    assert missing_pyvisa.status == diagnostics.Status.MISCONFIGURED
    assert missing_pyvisa.recommendation is not None and "uv sync" not in missing_pyvisa.recommendation

    monkeypatch.delattr(diagnostics.sys, "frozen", raising=False)
    assert diagnostics.default_config_path() == Path("config.ini")


def test_static_pm5020_piezo_and_edfa_config_preflight_without_hardware_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        dll_diagnostics.VERIFIED_PM5020_DLL_X64_SHA256
        == diagnostics.VERIFIED_PM5020_DLL_X64_SHA256
        == cli_diagnostics.VERIFIED_PM5020_DLL_X64_SHA256
        == pm5020_sdk_loader.VERIFIED_PM5020_DLL_X64_SHA256
    )
    assert (
        dll_diagnostics.KNOWN_BROKEN_PM5020_DLL_X64_SHA256
        == diagnostics.KNOWN_BROKEN_PM5020_DLL_X64_SHA256
        == cli_diagnostics.KNOWN_BROKEN_PM5020_DLL_X64_SHA256
        == pm5020_sdk_loader.KNOWN_BROKEN_PM5020_DLL_X64_SHA256
    )

    orig_import = builtins.__import__

    def forbid_hardware_imports(name, *args, **kwargs):
        if name == "pyvisa" or name.startswith(("pyvisa.", "hardware.pm5020", "hardware.piezo", "hardware.ipg_ead2kc")):
            raise AssertionError(f"Static preflight must not import hardware/VISA module: {name}")
        return orig_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", forbid_hardware_imports)
    monkeypatch.setattr(diagnostics.struct, "calcsize", lambda _: 8)
    monkeypatch.setattr(diagnostics.platform, "machine", lambda: "AMD64")

    # 1. Physical PM5020: missing files, bad DLL hash, known-broken hash, mismatched wrapper hash, then valid hashes.
    pm_dll = _write_pe(tmp_path / "TLPMX_64.dll")
    pm_wrapper = tmp_path / "TLPMX.py"
    pm_wrapper.write_text("class TLPMX:\n    pass\n", encoding="utf-8")
    wrapper_sha = hashlib.sha256(pm_wrapper.read_bytes()).hexdigest()
    assert dll_diagnostics.inspect_pm5020_wrapper(str(pm_wrapper), "").status == diagnostics.Status.MISCONFIGURED

    cfg = tmp_path / "pm5020.ini"
    cfg.write_text("[Instruments]\nct400_backend = simulation\npm5020_backend = physical\n", encoding="utf-8")
    found = _statuses(diagnostics.config_checks(cfg)[0])
    assert found["pm5020.resource"] == diagnostics.Status.MISCONFIGURED
    assert found["pm5020.dll"] == diagnostics.Status.MISCONFIGURED
    assert found["pm5020.wrapper"] == diagnostics.Status.MISCONFIGURED

    cfg.write_text(
        "[Instruments]\nct400_backend = simulation\npm5020_backend = physical\n"
        f"pm5020_resource_name = USB0::0x1313::0x807B::P0000001::INSTR\n"
        f"pm5020_dll_path = {pm_dll}\npm5020_wrapper_path = {pm_wrapper}\npm5020_wrapper_sha256 = {'0' * 64}\n",
        encoding="utf-8",
    )
    found = _statuses(diagnostics.config_checks(cfg)[0])
    assert found["pm5020.resource"] == diagnostics.Status.OK
    assert found["pm5020.dll"] == diagnostics.Status.MISCONFIGURED
    assert found["pm5020.wrapper"] == diagnostics.Status.MISCONFIGURED

    monkeypatch.setattr(
        dll_diagnostics,
        "file_sha256",
        lambda path: dll_diagnostics.KNOWN_BROKEN_PM5020_DLL_X64_SHA256 if path == pm_dll else wrapper_sha,
    )
    broken_checks = {c.id: c for c in diagnostics.config_checks(cfg)[0]}
    assert broken_checks["pm5020.dll"].status == diagnostics.Status.MISCONFIGURED
    assert "known-broken" in broken_checks["pm5020.dll"].description

    cfg.write_text(
        "[Instruments]\nct400_backend = simulation\npm5020_backend = physical\n"
        f"pm5020_resource_name = USB0::0x1313::0x807B::P0000001::INSTR\n"
        f"pm5020_dll_path = {pm_dll}\npm5020_wrapper_path = {pm_wrapper}\npm5020_wrapper_sha256 = {wrapper_sha}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        dll_diagnostics,
        "file_sha256",
        lambda path: dll_diagnostics.VERIFIED_PM5020_DLL_X64_SHA256 if path == pm_dll else wrapper_sha,
    )
    found = _statuses(diagnostics.config_checks(cfg)[0])
    assert found["pm5020.dll"] == diagnostics.Status.OK
    assert found["pm5020.wrapper"] == diagnostics.Status.OK

    # 2. Piezo static DLL check: bindings without DLL -> MISCONFIGURED; valid x64 DLL -> OK; x86 DLL -> MISCONFIGURED.
    piezo_cfg = tmp_path / "piezo.ini"
    piezo_cfg.write_text("[Instruments]\nct400_backend = simulation\npiezo_left_serial = COM3\n", encoding="utf-8")
    assert _statuses(diagnostics.config_checks(piezo_cfg)[0])["piezo.dll"] == diagnostics.Status.MISCONFIGURED

    piezo_dll = _write_pe(tmp_path / "MDT_COMMAND_LIB_x64.dll", machine=0x8664)
    piezo_cfg.write_text(
        f"[Instruments]\nct400_backend = simulation\npiezo_left_serial = COM3\npiezo_dll_path = {piezo_dll}\n",
        encoding="utf-8",
    )
    assert _statuses(diagnostics.config_checks(piezo_cfg)[0])["piezo.dll"] == diagnostics.Status.OK

    piezo_x86 = _write_pe(tmp_path / "MDT_32.dll", machine=0x14C)
    piezo_cfg.write_text(
        f"[Instruments]\nct400_backend = simulation\npiezo_left_serial = COM3\npiezo_dll_path = {piezo_x86}\n",
        encoding="utf-8",
    )
    assert _statuses(diagnostics.config_checks(piezo_cfg)[0])["piezo.dll"] == diagnostics.Status.MISCONFIGURED

    # 3. Physical EDFA static preflight: unmocked find_spec must not import pyvisa, and ImportError/missing ctwrapper -> MISCONFIGURED.
    edfa_cfg = tmp_path / "edfa.ini"
    edfa_cfg.write_text("[Instruments]\nct400_backend = simulation\nedfa_backend = physical\n", encoding="utf-8")
    monkeypatch.setattr(diagnostics, "package_version", lambda _pkg: None)
    found = _statuses(diagnostics.config_checks(edfa_cfg)[0])
    assert found["edfa.resource"] == diagnostics.Status.MISCONFIGURED
    assert found["edfa.pyvisa"] == diagnostics.Status.MISCONFIGURED

    edfa_cfg.write_text(
        "[Instruments]\nct400_backend = simulation\nedfa_backend = physical\nedfa_gpib_resource_name = GPIB0::12::INSTR\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(diagnostics, "package_version", lambda pkg: "1.16.2" if pkg == "pyvisa" else None)

    # Unmocked find_spec against the real environment succeeds without importing pyvisa (guarded by forbid_hardware_imports).
    pyvisa_loaded_before = "pyvisa" in sys.modules
    found = _statuses(diagnostics.config_checks(edfa_cfg)[0])
    assert found["edfa.resource"] == diagnostics.Status.OK
    assert found["edfa.pyvisa"] == diagnostics.Status.OK
    assert ("pyvisa" in sys.modules) is pyvisa_loaded_before

    # find_spec returning None or raising ModuleNotFoundError/ValueError returns MISCONFIGURED cleanly without crashing.
    for fake_find_spec in (
        lambda _name: None,
        lambda _name: (_ for _ in ()).throw(ModuleNotFoundError("No module named 'pyvisa'")),
        lambda _name: (_ for _ in ()).throw(ValueError("pyvisa.__spec__ is None")),
        lambda name: (
            SimpleNamespace(submodule_search_locations=None, loader=None)
            if name == "pyvisa"
            else (_ for _ in ()).throw(ModuleNotFoundError("No module named 'pyvisa.ctwrapper'"))
        ),
    ):
        monkeypatch.setattr(diagnostics.importlib.util, "find_spec", fake_find_spec)
        found = _statuses(diagnostics.config_checks(edfa_cfg)[0])
        assert found["edfa.pyvisa"] == diagnostics.Status.MISCONFIGURED

    # Filesystem package location without ctwrapper -> MISCONFIGURED without importing pyvisa.
    empty_pkg_dir = tmp_path / "empty_pyvisa"
    empty_pkg_dir.mkdir()
    monkeypatch.setattr(
        diagnostics.importlib.util,
        "find_spec",
        lambda name: (
            SimpleNamespace(submodule_search_locations=[str(empty_pkg_dir)], loader=None) if name == "pyvisa" else None
        ),
    )
    assert _statuses(diagnostics.config_checks(edfa_cfg)[0])["edfa.pyvisa"] == diagnostics.Status.MISCONFIGURED

    # FrozenImporter-style TOC loader checks pyvisa.ctwrapper statically without importing pyvisa.
    monkeypatch.setattr(
        diagnostics.importlib.util,
        "find_spec",
        lambda name: (
            SimpleNamespace(submodule_search_locations=None, loader=SimpleNamespace(toc={"pyvisa"}))
            if name == "pyvisa"
            else None
        ),
    )
    assert _statuses(diagnostics.config_checks(edfa_cfg)[0])["edfa.pyvisa"] == diagnostics.Status.MISCONFIGURED
    monkeypatch.setattr(
        diagnostics.importlib.util,
        "find_spec",
        lambda name: (
            SimpleNamespace(submodule_search_locations=None, loader=SimpleNamespace(toc={"pyvisa", "pyvisa.ctwrapper"}))
            if name == "pyvisa"
            else None
        ),
    )
    assert _statuses(diagnostics.config_checks(edfa_cfg)[0])["edfa.pyvisa"] == diagnostics.Status.OK


# --- 2. Standalone operator discovery CLIs (tools/discover/cameras.py & piezos.py) ---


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

import builtins
import json
import struct
from pathlib import Path

import pytest

from tools import check_environment as diagnostics


def write_pe(path: Path, machine: int = 0x8664) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = bytearray(0x84 + 6)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", data, 0x84, machine)
    path.write_bytes(data)
    return path


def statuses(checks):
    return {check.id: check.status for check in checks}


@pytest.mark.parametrize(
    ("version_info", "py_ver", "system", "machine", "prefix", "base", "checks"),
    [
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
    ],
)
def test_python_checks_report_interpreter_venv_and_architecture(
    monkeypatch, version_info, py_ver, system, machine, prefix, base, checks
):
    for mod, attr, val in (
        (diagnostics.platform, "python_version", lambda: py_ver),
        (diagnostics.platform, "platform", lambda: f"{system}-test"),
        (diagnostics.platform, "system", lambda: system),
        (diagnostics.platform, "machine", lambda: machine),
        (diagnostics.sys, "version_info", version_info),
        (diagnostics.sys, "prefix", prefix),
        (diagnostics.sys, "base_prefix", base),
    ):
        monkeypatch.setattr(mod, attr, val)
    result = {check.id: check for check in diagnostics._python_checks()}
    for check_id, status in checks.items():
        assert result[check_id].status == status
    if prefix != base:
        assert result["python.venv"].observed == prefix


def test_dependency_and_optional_metadata_checks(monkeypatch):
    monkeypatch.setattr(diagnostics, "_version", lambda package: None if package == "numpy" else "2.0")
    assert statuses(diagnostics._dependency_checks())["dependency.numpy"] == diagnostics.Status.MISCONFIGURED
    assert statuses(diagnostics._dependency_checks())["dependency.pydantic"] == diagnostics.Status.OK
    monkeypatch.setattr(diagnostics, "_version", lambda package: "1.0" if package == "pydantic" else "99.0")
    assert statuses(diagnostics._dependency_checks())["dependency.pydantic"] == diagnostics.Status.MISCONFIGURED
    monkeypatch.setattr(diagnostics, "_version", lambda _: None)
    assert (
        diagnostics._optional_check("vmbpy", "profile", {"1.2.2"}, "Camera software").status
        == diagnostics.Status.MISSING_OPTIONAL
    )


@pytest.mark.parametrize(
    ("pkg", "compatible", "category", "version", "expected"),
    [
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", "1.2.2", diagnostics.Status.OK),
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", "1.0.5", diagnostics.Status.OK),
        ("vmbpy", {"1.2.2", "1.0.5"}, "Camera software", "1.1.0", diagnostics.Status.NOT_CHECKED),
        ("matlabengine", {"24.2.2"}, "MATLAB", None, diagnostics.Status.MISSING_OPTIONAL),
        ("matlabengine", {"24.2.2"}, "MATLAB", "24.2.2", diagnostics.Status.OK),
        ("matlabengine", {"24.2.2"}, "MATLAB", "23.2.1", diagnostics.Status.NOT_CHECKED),
    ],
)
def test_optional_package_profiles(monkeypatch, pkg, compatible, category, version, expected):
    monkeypatch.setattr(diagnostics, "_version", lambda _: version)
    assert diagnostics._optional_check(pkg, "profile", compatible, category).status == expected


def test_both_optional_packages_missing_does_not_break_report(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "_version", lambda _: None)
    config = tmp_path / "config.ini"
    config.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")
    report = diagnostics.collect_diagnostics(config)
    found = statuses([diagnostics.Check(**check) for check in report["checks"]])
    assert found["optional.vmbpy"] == diagnostics.Status.MISSING_OPTIONAL
    assert found["optional.matlabengine"] == diagnostics.Status.MISSING_OPTIONAL


@pytest.mark.parametrize(
    ("filename", "contents", "expected_statuses"),
    [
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
    ],
)
def test_config_valid_missing_malformed_and_invalid(tmp_path, filename, contents, expected_statuses):
    path = tmp_path / filename
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    found = statuses(diagnostics._config_checks(path)[0])
    assert all(found[key] == expected for key, expected in expected_statuses.items())


def test_dll_static_architecture_checks_and_spaces(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.struct, "calcsize", lambda _: 8)
    path = write_pe(tmp_path / "folder with spaces" / "CT400_lib.dll")
    config = tmp_path / "dll.ini"
    config.write_text(f"[Instruments]\nct400_dll_path = {path}\n", encoding="utf-8")
    assert statuses(diagnostics._config_checks(config)[0])["ct400.dll"] == diagnostics.Status.OK
    wrong = write_pe(tmp_path / "wrong.dll", machine=0x14C)
    config.write_text(f"[Instruments]\nct400_dll_path = {wrong}\n", encoding="utf-8")
    assert statuses(diagnostics._config_checks(config)[0])["ct400.dll"] == diagnostics.Status.MISCONFIGURED


@pytest.mark.parametrize("content", [b"short", b"MZ", b"MZ" + bytes(2)])
def test_invalid_pe_header_is_not_loaded(tmp_path, content):
    path = tmp_path / "invalid.dll"
    path.write_bytes(content)
    assert diagnostics._pe_architecture(path) is None


def test_unreadable_dll_and_non_pe(tmp_path, monkeypatch):
    dll = tmp_path / "not-a-pe.dll"
    dll.write_bytes(b"not pe")
    config = tmp_path / "config.ini"
    config.write_text(f"[Instruments]\nct400_dll_path = {dll}\n", encoding="utf-8")
    assert statuses(diagnostics._config_checks(config)[0])["ct400.dll"] == diagnostics.Status.NOT_CHECKED

    original_open = Path.open

    def selective_open(self, *args, **kwargs):
        if self == dll:
            raise PermissionError
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", selective_open)
    assert statuses(diagnostics._config_checks(config)[0])["ct400.dll"] == diagnostics.Status.MISCONFIGURED


def test_json_schema_and_cli_outputs(tmp_path, capsys):
    config = tmp_path / "sim.ini"
    config.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")
    report = diagnostics.collect_diagnostics(config)
    assert report["schema_version"] == 1
    assert all(
        {"id", "category", "status", "description", "observed", "recommendation"} <= set(c) for c in report["checks"]
    )
    assert diagnostics.main(["--json", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert diagnostics.main(["--config", str(config)]) == 0
    human = capsys.readouterr().out
    assert human.startswith("IOPanel environment diagnostics\n") and "Overall assessment:" in human
    assert human.rstrip().endswith("Static diagnostics do not qualify physical hardware.")


def test_hardware_entry_points_are_never_imported_or_called(monkeypatch, tmp_path):
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "matlab" or name.startswith(("vmbpy", "hardware.ct400", "hardware.camera")):
            raise AssertionError(f"hardware/optional runtime import attempted: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(diagnostics, "_version", lambda _: None)
    config = tmp_path / "sim.ini"
    config.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")
    report = diagnostics.collect_diagnostics(config)
    assert report["checks"]

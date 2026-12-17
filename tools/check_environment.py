"""Read-only diagnostics for the Python environment and IOPanel configuration.

This module deliberately uses package metadata and static file inspection. It
does not import camera/MATLAB SDKs or any application hardware adapters.
"""

from __future__ import annotations

import argparse
import configparser
import hashlib
import hmac
import importlib.util
import json
import os
import platform
import re
import struct
import sys
from dataclasses import asdict, dataclass
from enum import StrEnum
from importlib import metadata
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from config_model import AppConfig, ConfigSemanticError

# Keep synchronized with pyproject.toml [project.dependencies].
CORE_DEPENDENCY_SPECS: tuple[tuple[str, str, str], ...] = (
    ("PySide6-Essentials", "==", "6.12.0"),
    ("numpy", ">=", "1.23.0"),
    ("pyqtgraph", ">=", "0.13.0"),
    ("scipy", ">=", "1.9.0"),
    ("opencv-python-headless", ">=", "4.7.0"),
    ("pydantic", ">=", "2.0.0"),
    ("pyserial", ">=", "3.5"),
    ("PyOpenGL", ">=", "3.1.6"),
    ("pyvisa", "==", "1.16.2"),
)

# Keep synchronized with hardware/pm5020.py (duplicated intentionally so this
# static diagnostics module never imports hardware adapter modules).
VERIFIED_PM5020_DLL_X64_SHA256 = "0e340f2abab40b15ad692d3b7621d5738ae40a571404fcaa986ae7860d4a08b8"
KNOWN_BROKEN_PM5020_DLL_X64_SHA256 = "fbbe8cc3ebea45a5a42b437413adf862e9becbdf0d4bb132e2b768eafa2a4fef"


class Status(StrEnum):
    OK = "OK"
    MISSING_OPTIONAL = "MISSING_OPTIONAL"
    MISCONFIGURED = "MISCONFIGURED"
    NOT_CHECKED = "NOT_CHECKED"


@dataclass(frozen=True)
class Check:
    id: str
    category: str
    status: Status
    description: str
    observed: Any = None
    recommendation: str | None = None


def _check(
    identifier: str,
    category: str,
    status: Status,
    description: str,
    observed: Any = None,
    recommendation: str | None = None,
) -> Check:
    return Check(identifier, category, status, description, observed, recommendation)


def default_config_path() -> Path:
    """Resolve default config.ini beside the frozen executable or in CWD for source runs."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "config.ini"
    return Path("config.ini")


def _version(package: str) -> str | None:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = [int(part) for part in re.findall(r"\d+", version)[:4]]
    return tuple(parts + [0] * (3 - len(parts)))


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _expected_pe_architecture() -> str:
    machine = platform.machine().lower()
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    return "x86_64" if struct.calcsize("P") == 8 else "x86"


def _pe_architecture(path: Path) -> str | None:
    """Return PE machine architecture, or None for non-PE/truncated files."""
    with path.open("rb") as file:
        if file.read(2) != b"MZ":
            return None
        file.seek(0x3C)
        offset_data = file.read(4)
        if len(offset_data) != 4:
            return None
        offset = struct.unpack("<I", offset_data)[0]
        file.seek(offset)
        if file.read(4) != b"PE\0\0":
            return None
        machine_data = file.read(2)
        if len(machine_data) != 2:
            return None
        return {0x8664: "x86_64", 0x14C: "x86", 0xAA64: "arm64"}.get(struct.unpack("<H", machine_data)[0], "unknown")


def _dll_static_check(
    *,
    identifier: str,
    category: str,
    label: str,
    dll_setting: str,
    setting_name: str,
    expected_sha256: str | None = None,
    known_broken_sha256: str | None = None,
) -> Check:
    """Inspect a configured native DLL statically without loading it."""
    if not dll_setting:
        return _check(
            identifier,
            category,
            Status.MISCONFIGURED,
            f"No {label} DLL path is configured.",
            None,
            f"Set {setting_name} when using the physical {label} backend.",
        )
    path = Path(dll_setting).expanduser()
    try:
        if not path.is_file():
            return _check(
                identifier,
                category,
                Status.MISCONFIGURED,
                f"Configured {label} DLL does not exist.",
                str(path),
                f"Correct {setting_name} in the configuration.",
            )
        architecture = _pe_architecture(path)
        expected_arch = _expected_pe_architecture()
        if architecture is None:
            if expected_sha256 is not None:
                return _check(
                    identifier,
                    category,
                    Status.MISCONFIGURED,
                    f"Configured {label} DLL is not a valid PE binary.",
                    str(path),
                    f"Verify {setting_name} points to the genuine vendor DLL; it was not loaded.",
                )
            return _check(
                identifier,
                category,
                Status.NOT_CHECKED,
                f"{label} DLL file exists, but its PE architecture could not be read.",
                str(path),
                "Verify the vendor DLL file; it was not loaded.",
            )
        if architecture != expected_arch:
            return _check(
                identifier,
                category,
                Status.MISCONFIGURED,
                f"{label} DLL architecture {architecture} does not match interpreter architecture {expected_arch}.",
                {"path": str(path), "architecture": architecture, "expected": expected_arch},
                f"Use the {label} DLL matching this Python interpreter.",
            )
        if expected_sha256 is not None:
            actual_sha256 = _file_sha256(path)
            if known_broken_sha256 is not None and hmac.compare_digest(actual_sha256, known_broken_sha256):
                return _check(
                    identifier,
                    category,
                    Status.MISCONFIGURED,
                    f"Configured {label} DLL matches the known-broken vendor build (SHA-256 {actual_sha256[:12]}…).",
                    {"path": str(path), "architecture": architecture, "sha256": actual_sha256},
                    f"Replace {setting_name} with the verified vendor DLL build.",
                )
            if not hmac.compare_digest(actual_sha256, expected_sha256):
                return _check(
                    identifier,
                    category,
                    Status.MISCONFIGURED,
                    f"Configured {label} DLL SHA-256 ({actual_sha256[:12]}…) does not match the verified build.",
                    {
                        "path": str(path),
                        "architecture": architecture,
                        "sha256": actual_sha256,
                        "expected_sha256": expected_sha256,
                    },
                    f"Verify {setting_name} points to the qualified vendor DLL.",
                )
            return _check(
                identifier,
                category,
                Status.OK,
                f"{label} DLL exists, PE architecture matches ({architecture}), and SHA-256 matches the verified build; "
                "hardware operation is unverified.",
                {
                    "path": str(path),
                    "architecture": architecture,
                    "sha256": actual_sha256,
                    "hardware_verified": False,
                },
            )
        return _check(
            identifier,
            category,
            Status.OK,
            f"{label} DLL exists and PE architecture matches ({architecture}); hardware operation is unverified.",
            {"path": str(path), "architecture": architecture, "hardware_verified": False},
        )
    except OSError as error:
        return _check(
            identifier,
            category,
            Status.MISCONFIGURED,
            f"Configured {label} DLL could not be inspected ({type(error).__name__}).",
            str(path),
            "Check file permissions and the configured path.",
        )


def _python_checks() -> list[Check]:
    version = platform.python_version()
    bits = struct.calcsize("P") * 8
    virtual_env = sys.prefix if sys.prefix != sys.base_prefix else None
    supported = sys.version_info >= (3, 12)
    is_win_x64 = platform.system() == "Windows" and platform.machine().lower() in {"amd64", "x86_64"} and bits == 64
    return [
        _check(
            "python.version",
            "Python environment",
            Status.OK if supported else Status.MISCONFIGURED,
            f"Python {version}; IOPanel requires Python 3.12 or newer.",
            version,
            None if supported else "Use Python 3.12 or newer.",
        ),
        _check("python.executable", "Python environment", Status.OK, "Interpreter executable path.", sys.executable),
        _check(
            "python.architecture",
            "Python environment",
            Status.OK,
            f"{platform.machine()} ({bits}-bit interpreter).",
            {"machine": platform.machine(), "bits": bits},
        ),
        _check(
            "python.lab_profile_architecture",
            "Python environment",
            Status.OK if is_win_x64 else Status.NOT_CHECKED,
            "Interpreter matches the documented Windows x64 laboratory architecture."
            if is_win_x64
            else "Interpreter does not match the documented Windows x64 laboratory profile; this is not a general IOPanel failure.",
            {"expected": "Windows x64", "observed": f"{platform.system()} {platform.machine()} {bits}-bit"},
        ),
        _check("python.os", "Python environment", Status.OK, platform.platform(), platform.system()),
        _check(
            "python.venv",
            "Python environment",
            Status.OK if virtual_env else Status.NOT_CHECKED,
            "A virtual environment is active." if virtual_env else "No virtual environment detected.",
            virtual_env,
            None
            if virtual_env or getattr(sys, "frozen", False)
            else "Use an isolated project environment for development.",
        ),
        _check(
            "python.project",
            "Python environment",
            Status.OK,
            f"Project requires Python >=3.12 (running Python {version}); qualified laboratory profile is Windows x64 / Python 3.12.",
            {
                "requires_python": ">=3.12",
                "running_python": version,
                "qualified_profile": "Windows x64 / Python 3.12",
            },
        ),
    ]


def _dependency_checks() -> list[Check]:
    frozen = bool(getattr(sys, "frozen", False))
    remediation = "Reinstall or rebuild the packaged IOPanel distribution." if frozen else "Run `uv sync --locked`."
    checks: list[Check] = []
    for name, operator, required in CORE_DEPENDENCY_SPECS:
        version = _version(name)
        if version is None:
            valid = False
        elif operator == "==":
            valid = version.strip() == required
        else:
            valid = _version_tuple(version) >= _version_tuple(required)
        if valid:
            description = f"{name} {version} installed (project requirement {operator} {required})."
        elif version is None:
            description = f"Required package {name} is missing (project requirement {operator} {required})."
        else:
            description = (
                f"Required package {name} {version} does not satisfy project requirement {operator} {required}."
            )
        checks.append(
            _check(
                f"dependency.{name.lower()}",
                "Core dependencies",
                Status.OK if valid else Status.MISCONFIGURED,
                description,
                version,
                None if valid else remediation,
            )
        )
    return checks


def _optional_check(name: str, profile: str, compatible: set[str], category: str) -> Check:
    version = _version(name)
    if version is None:
        return _check(
            f"optional.{name}",
            category,
            Status.MISSING_OPTIONAL,
            f"{name} is not installed; its optional feature is unavailable.",
            None,
            f"Install the {name} package only if you need this feature.",
        )
    matches = version in compatible
    return _check(
        f"optional.{name}",
        category,
        Status.OK if matches else Status.NOT_CHECKED,
        f"{name} {version} metadata found; {profile}. Native runtime compatibility and feature operation were not tested.",
        {"version": version, "documented_versions": sorted(compatible), "native_runtime_verified": False},
        None if matches else f"Review the documented {profile} before laboratory use.",
    )


def _pm5020_config_checks(app_config: AppConfig) -> list[Check]:
    instruments = app_config.instruments
    category = "PM5020 configuration"
    if instruments.pm5020_backend == "simulation":
        return [
            _check(
                "pm5020.backend",
                category,
                Status.NOT_CHECKED,
                "PM5020 backend is simulation; physical SDK files and resource were not required.",
                None,
            )
        ]

    checks: list[Check] = []
    resource = instruments.pm5020_resource_name.strip()
    if resource:
        checks.append(
            _check(
                "pm5020.resource",
                category,
                Status.OK,
                "Physical PM5020 VISA resource name is configured; hardware connection was not tested.",
                {"configured": True, "hardware_verified": False},
            )
        )
    else:
        checks.append(
            _check(
                "pm5020.resource",
                category,
                Status.MISCONFIGURED,
                "No physical PM5020 VISA resource name is configured.",
                None,
                "Set Instruments.pm5020_resource_name when using the physical PM5020 backend.",
            )
        )

    checks.append(
        _dll_static_check(
            identifier="pm5020.dll",
            category=category,
            label="PM5020",
            dll_setting=instruments.pm5020_dll_path,
            setting_name="Instruments.pm5020_dll_path",
            expected_sha256=VERIFIED_PM5020_DLL_X64_SHA256,
            known_broken_sha256=KNOWN_BROKEN_PM5020_DLL_X64_SHA256,
        )
    )

    wrapper_setting = instruments.pm5020_wrapper_path.strip()
    expected_wrapper_sha = instruments.pm5020_wrapper_sha256.strip().lower()
    if not wrapper_setting:
        checks.append(
            _check(
                "pm5020.wrapper",
                category,
                Status.MISCONFIGURED,
                "No PM5020 Python wrapper path is configured.",
                None,
                "Set Instruments.pm5020_wrapper_path when using the physical PM5020 backend.",
            )
        )
    else:
        wrapper_path = Path(wrapper_setting).expanduser()
        try:
            if not wrapper_path.is_file():
                checks.append(
                    _check(
                        "pm5020.wrapper",
                        category,
                        Status.MISCONFIGURED,
                        "Configured PM5020 Python wrapper does not exist.",
                        str(wrapper_path),
                        "Correct Instruments.pm5020_wrapper_path in the configuration.",
                    )
                )
            elif not expected_wrapper_sha:
                checks.append(
                    _check(
                        "pm5020.wrapper",
                        category,
                        Status.MISCONFIGURED,
                        "PM5020 wrapper exists, but Instruments.pm5020_wrapper_sha256 is not configured.",
                        str(wrapper_path),
                        "Pin Instruments.pm5020_wrapper_sha256 to the SHA-256 digest of the qualified TLPMX.py wrapper.",
                    )
                )
            else:
                actual_wrapper_sha = _file_sha256(wrapper_path)
                if not hmac.compare_digest(actual_wrapper_sha, expected_wrapper_sha):
                    checks.append(
                        _check(
                            "pm5020.wrapper",
                            category,
                            Status.MISCONFIGURED,
                            f"Configured PM5020 wrapper SHA-256 ({actual_wrapper_sha[:12]}…) does not match pm5020_wrapper_sha256.",
                            {
                                "path": str(wrapper_path),
                                "sha256": actual_wrapper_sha,
                                "expected_sha256": expected_wrapper_sha,
                            },
                            "Verify Instruments.pm5020_wrapper_path and Instruments.pm5020_wrapper_sha256 match.",
                        )
                    )
                else:
                    checks.append(
                        _check(
                            "pm5020.wrapper",
                            category,
                            Status.OK,
                            "PM5020 Python wrapper exists and SHA-256 matches pm5020_wrapper_sha256; wrapper was not imported.",
                            {"path": str(wrapper_path), "sha256": actual_wrapper_sha, "imported": False},
                        )
                    )
        except OSError as error:
            checks.append(
                _check(
                    "pm5020.wrapper",
                    category,
                    Status.MISCONFIGURED,
                    f"Configured PM5020 wrapper could not be inspected ({type(error).__name__}).",
                    str(wrapper_path),
                    "Check file permissions and the configured path.",
                )
            )
    return checks


def _piezo_config_checks(app_config: AppConfig) -> list[Check]:
    instruments = app_config.instruments
    category = "Piezo configuration"
    has_binding = any(
        (
            instruments.piezo_left_serial,
            instruments.piezo_right_serial,
            instruments.piezo_left_usb_serial,
            instruments.piezo_right_usb_serial,
        )
    )
    if not has_binding and not instruments.piezo_dll_path:
        return [
            _check(
                "piezo.dll",
                category,
                Status.NOT_CHECKED,
                "No piezo serial/USB bindings or DLL path configured; piezo DLL check skipped.",
                None,
            )
        ]
    return [
        _dll_static_check(
            identifier="piezo.dll",
            category=category,
            label="Piezo",
            dll_setting=instruments.piezo_dll_path,
            setting_name="Instruments.piezo_dll_path",
        )
    ]


def _has_pyvisa_ctwrapper() -> bool:
    """Check whether pyvisa and pyvisa.ctwrapper are discoverable without importing pyvisa."""
    try:
        pyvisa_spec = importlib.util.find_spec("pyvisa")
    except (ImportError, ValueError):
        return False
    if pyvisa_spec is None:
        return False
    locations = pyvisa_spec.submodule_search_locations
    if locations:
        for raw_location in locations:
            base = Path(raw_location)
            if (base / "ctwrapper" / "__init__.py").is_file() or (base / "ctwrapper.py").is_file():
                return True
    toc = getattr(pyvisa_spec.loader, "toc", None)
    if isinstance(toc, (set, frozenset)):
        return "pyvisa.ctwrapper" in toc
    if locations:
        return False
    try:
        return importlib.util.find_spec("pyvisa.ctwrapper") is not None
    except (ImportError, ValueError):
        return False


def _edfa_config_checks(app_config: AppConfig) -> list[Check]:
    instruments = app_config.instruments
    category = "EDFA configuration"
    if instruments.edfa_backend == "simulation":
        return [
            _check(
                "edfa.config",
                category,
                Status.NOT_CHECKED,
                "EDFA backend is simulation; GPIB resource and PyVISA runtime were not required.",
                None,
            )
        ]

    checks: list[Check] = []
    if instruments.edfa_gpib_resource_name:
        checks.append(
            _check(
                "edfa.resource",
                category,
                Status.OK,
                "Explicit physical EDFA GPIB resource address is configured; GPIB bus was not probed.",
                {"resource_name": instruments.edfa_gpib_resource_name, "hardware_verified": False},
            )
        )
    else:
        checks.append(
            _check(
                "edfa.resource",
                category,
                Status.MISCONFIGURED,
                "Physical EDFA backend requires an explicit Instruments.edfa_gpib_resource_name.",
                None,
                "Set Instruments.edfa_gpib_resource_name (for example, GPIB0::12::INSTR).",
            )
        )

    pyvisa_version = _version("pyvisa")
    if pyvisa_version is None:
        checks.append(
            _check(
                "edfa.pyvisa",
                category,
                Status.MISCONFIGURED,
                "PyVISA package metadata is missing; physical EDFA GPIB backend cannot open VISA sessions.",
                None,
                "Reinstall or rebuild the packaged IOPanel distribution."
                if getattr(sys, "frozen", False)
                else "Run `uv sync --locked`.",
            )
        )
    elif not _has_pyvisa_ctwrapper():
        checks.append(
            _check(
                "edfa.pyvisa",
                category,
                Status.MISCONFIGURED,
                f"PyVISA {pyvisa_version} metadata found, but pyvisa.ctwrapper submodule is unavailable.",
                {"version": pyvisa_version, "ctwrapper_available": False},
                "Verify PyVISA submodules are installed or bundled cleanly.",
            )
        )
    else:
        checks.append(
            _check(
                "edfa.pyvisa",
                category,
                Status.OK,
                f"PyVISA {pyvisa_version} and pyvisa.ctwrapper are available; native VISA runtime and GPIB bus were not probed.",
                {"version": pyvisa_version, "ctwrapper_available": True, "runtime_verified": False},
            )
        )
    return checks


def _config_checks(config_path: Path) -> tuple[list[Check], AppConfig | None]:
    try:
        parser = configparser.ConfigParser()
        with config_path.open(encoding="utf-8") as stream:
            parser.read_file(stream)
        raw = {section: dict(parser.items(section)) for section in parser.sections()}
        app_config = AppConfig.from_ini_dict(raw)
    except FileNotFoundError:
        return [
            _check(
                "config.file",
                "CT400 configuration",
                Status.MISCONFIGURED,
                "Configuration file was not found.",
                str(config_path),
                "Provide a valid file with --config.",
            )
        ], None
    except (OSError, UnicodeError, configparser.Error) as error:
        return [
            _check(
                "config.file",
                "CT400 configuration",
                Status.MISCONFIGURED,
                f"Configuration file could not be read or parsed ({type(error).__name__}).",
                str(config_path),
                "Check file permissions, encoding, and INI syntax.",
            )
        ], None
    except (ConfigSemanticError, ValidationError) as error:
        # Include validation messages (field-level, no config values are emitted).
        return [
            _check(
                "config.validation",
                "CT400 configuration",
                Status.MISCONFIGURED,
                f"Configuration values are invalid ({type(error).__name__}).",
                str(config_path),
                "Correct the indicated section or setting in the configuration file.",
            )
        ], None

    checks = [
        _check(
            "config.validation",
            "CT400 configuration",
            Status.OK,
            "Configuration syntax and settings passed model validation.",
            str(config_path),
        )
    ]
    if app_config.instruments.ct400_backend == "simulation":
        checks.append(
            _check(
                "ct400.dll",
                "CT400 configuration",
                Status.NOT_CHECKED,
                "CT400 backend is simulation; DLL existence was not required.",
                None,
            )
        )
    else:
        checks.append(
            _dll_static_check(
                identifier="ct400.dll",
                category="CT400 configuration",
                label="CT400",
                dll_setting=app_config.instruments.ct400_dll_path,
                setting_name="Instruments.ct400_dll_path",
            )
        )

    checks.extend(_pm5020_config_checks(app_config))
    checks.extend(_piezo_config_checks(app_config))
    checks.extend(_edfa_config_checks(app_config))
    return checks, app_config


def collect_diagnostics(config_path: Path | None = None) -> dict[str, Any]:
    config_path = config_path or default_config_path()
    config_checks, _ = _config_checks(config_path)
    camera_env = [name for name in ("GENICAM_GENTL64_PATH", "VIMBA_X_HOME", "VIMBA_HOME") if name in os.environ]
    matlab_env = [name for name in ("MATLABROOT", "MATLAB_HOME") if name in os.environ]
    checks = (
        _python_checks()
        + _dependency_checks()
        + [
            _optional_check(
                "vmbpy", "VmbPy 1.2.2 preferred or 1.0.5 historical profile", {"1.2.2", "1.0.5"}, "Camera software"
            ),
            _check(
                "camera.runtime",
                "Camera software",
                Status.NOT_CHECKED,
                "Vimba X runtime presence is not established by package metadata; no SDK was initialized.",
                {
                    "relevant_environment_variables_present": camera_env,
                    "runtime_verified": False,
                    "camera_operation_verified": False,
                },
                "Install/configure the documented Vimba X profile if using physical cameras.",
            ),
            _optional_check("matlabengine", "qualified MATLAB R2024b profile (24.2.2)", {"24.2.2"}, "MATLAB Engine"),
            _check(
                "matlab.runtime",
                "MATLAB Engine",
                Status.NOT_CHECKED,
                "MATLAB installation and Engine startup were not inspected or tested.",
                {
                    "engine_started": False,
                    "matlab_installation_verified": False,
                    "installation_environment_variables_present": matlab_env,
                },
            ),
        ]
        + config_checks
    )
    return {"schema_version": 1, "checks": [asdict(check) for check in checks]}


def render_report(report: dict[str, Any]) -> str:
    lines = ["IOPanel environment diagnostics", ""]
    previous = None
    for check in report["checks"]:
        if check["category"] != previous:
            previous = check["category"]
            lines.extend((previous, "-" * len(previous)))
        lines.append(f"[{check['status']}] {check['description']}")
        if check["recommendation"]:
            lines.append(f"  Action: {check['recommendation']}")
    statuses = {check["status"] for check in report["checks"]}
    overall = (
        "MISCONFIGURED"
        if Status.MISCONFIGURED in statuses
        else "REVIEW"
        if Status.NOT_CHECKED in statuses
        else "READY (static checks only)"
    )
    lines.extend(("", f"Overall assessment: {overall}", "Static diagnostics do not qualify physical hardware."))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only IOPanel environment diagnostics")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument("--config", type=Path, default=None, help="configuration file to inspect")
    args = parser.parse_args(argv)
    report = collect_diagnostics(args.config)
    print(json.dumps(report, indent=2) if args.json else render_report(report))
    return 1 if any(check["status"] == Status.MISCONFIGURED for check in report["checks"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())

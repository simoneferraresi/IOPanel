"""Read-only diagnostics for the Python environment and IOPanel configuration.

This Layer 1 module deliberately uses package metadata and static file
inspection. It never imports camera/MATLAB SDKs, hardware adapter modules,
or Qt.
"""

from __future__ import annotations

import configparser
import importlib.util
import os
import platform
import re
import struct
import sys
from dataclasses import asdict
from importlib import metadata
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from config_model import AppConfig, ConfigSemanticError
from logic.app_paths import resolve_config_path
from logic.dll_diagnostics import (
    KNOWN_BROKEN_PM5020_DLL_X64_SHA256,
    VERIFIED_PM5020_DLL_X64_SHA256,
    CheckResult,
    DllStaticCheckSpec,
    Status,
    expected_pe_architecture,
    file_sha256,
    inspect_dll_static,
    inspect_pm5020_wrapper,
    pe_architecture,
)

# Keep synchronized with pyproject.toml [project.dependencies].
# Must remain a literal tuple so frozen PyInstaller distributions can verify
# core requirements without shipping pyproject.toml.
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

Check = CheckResult

__all__ = [
    "CORE_DEPENDENCY_SPECS",
    "KNOWN_BROKEN_PM5020_DLL_X64_SHA256",
    "VERIFIED_PM5020_DLL_X64_SHA256",
    "Check",
    "CheckResult",
    "DllStaticCheckSpec",
    "Status",
    "collect_diagnostics",
    "config_checks",
    "default_config_path",
    "dependency_checks",
    "expected_pe_architecture",
    "file_sha256",
    "inspect_dll_static",
    "inspect_pm5020_wrapper",
    "optional_check",
    "package_version",
    "pe_architecture",
    "python_checks",
    "render_report",
]


def default_config_path() -> Path:
    """Resolve default config.ini beside the frozen executable or in CWD for source runs."""
    return resolve_config_path()


def package_version(package: str) -> str | None:
    """Return installed distribution metadata version for ``package``, or None."""
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = [int(part) for part in re.findall(r"\d+", version)[:4]]
    return tuple(parts + [0] * (3 - len(parts)))


def python_checks() -> list[CheckResult]:
    """Collect static checks describing the active Python interpreter and OS."""
    version = platform.python_version()
    bits = struct.calcsize("P") * 8
    virtual_env = sys.prefix if sys.prefix != sys.base_prefix else None
    supported = sys.version_info >= (3, 12)
    is_win_x64 = platform.system() == "Windows" and platform.machine().lower() in {"amd64", "x86_64"} and bits == 64
    return [
        CheckResult(
            "python.version",
            "Python environment",
            Status.OK if supported else Status.MISCONFIGURED,
            f"Python {version}; IOPanel requires Python 3.12 or newer.",
            version,
            None if supported else "Use Python 3.12 or newer.",
        ),
        CheckResult(
            "python.executable",
            "Python environment",
            Status.OK,
            "Interpreter executable path.",
            sys.executable,
        ),
        CheckResult(
            "python.architecture",
            "Python environment",
            Status.OK,
            f"{platform.machine()} ({bits}-bit interpreter).",
            {"machine": platform.machine(), "bits": bits},
        ),
        CheckResult(
            "python.lab_profile_architecture",
            "Python environment",
            Status.OK if is_win_x64 else Status.NOT_CHECKED,
            "Interpreter matches the documented Windows x64 laboratory architecture."
            if is_win_x64
            else "Interpreter does not match the documented Windows x64 laboratory profile; this is not a general IOPanel failure.",
            {"expected": "Windows x64", "observed": f"{platform.system()} {platform.machine()} {bits}-bit"},
        ),
        CheckResult("python.os", "Python environment", Status.OK, platform.platform(), platform.system()),
        CheckResult(
            "python.venv",
            "Python environment",
            Status.OK if virtual_env else Status.NOT_CHECKED,
            "A virtual environment is active." if virtual_env else "No virtual environment detected.",
            virtual_env,
            None
            if virtual_env or getattr(sys, "frozen", False)
            else "Use an isolated project environment for development.",
        ),
        CheckResult(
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


def dependency_checks() -> list[CheckResult]:
    """Validate installed core distribution versions against ``CORE_DEPENDENCY_SPECS``."""
    frozen = bool(getattr(sys, "frozen", False))
    remediation = "Reinstall or rebuild the packaged IOPanel distribution." if frozen else "Run `uv sync --locked`."
    checks: list[CheckResult] = []
    for name, operator, required in CORE_DEPENDENCY_SPECS:
        version = package_version(name)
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
            CheckResult(
                f"dependency.{name.lower()}",
                "Core dependencies",
                Status.OK if valid else Status.MISCONFIGURED,
                description,
                version,
                None if valid else remediation,
            )
        )
    return checks


def optional_check(name: str, profile: str, compatible: set[str], category: str) -> CheckResult:
    """Check package metadata for an optional lab integration without importing it."""
    version = package_version(name)
    if version is None:
        return CheckResult(
            f"optional.{name}",
            category,
            Status.MISSING_OPTIONAL,
            f"{name} is not installed; its optional feature is unavailable.",
            None,
            f"Install the {name} package only if you need this feature.",
        )
    matches = version in compatible
    return CheckResult(
        f"optional.{name}",
        category,
        Status.OK if matches else Status.NOT_CHECKED,
        f"{name} {version} metadata found; {profile}. Native runtime compatibility and feature operation were not tested.",
        {"version": version, "documented_versions": sorted(compatible), "native_runtime_verified": False},
        None if matches else f"Review the documented {profile} before laboratory use.",
    )


def _pm5020_config_checks(app_config: AppConfig) -> list[CheckResult]:
    instruments = app_config.instruments
    category = "PM5020 configuration"
    if instruments.pm5020_backend == "simulation":
        return [
            CheckResult(
                "pm5020.backend",
                category,
                Status.NOT_CHECKED,
                "PM5020 backend is simulation; physical SDK files and resource were not required.",
                None,
            )
        ]

    checks: list[CheckResult] = []
    resource = instruments.pm5020_resource_name.strip()
    if resource:
        checks.append(
            CheckResult(
                "pm5020.resource",
                category,
                Status.OK,
                "Physical PM5020 VISA resource name is configured; hardware connection was not tested.",
                {"configured": True, "hardware_verified": False},
            )
        )
    else:
        checks.append(
            CheckResult(
                "pm5020.resource",
                category,
                Status.MISCONFIGURED,
                "No physical PM5020 VISA resource name is configured.",
                None,
                "Set Instruments.pm5020_resource_name when using the physical PM5020 backend.",
            )
        )

    checks.append(
        inspect_dll_static(
            instruments.pm5020_dll_path,
            DllStaticCheckSpec(
                identifier="pm5020.dll",
                category=category,
                label="PM5020",
                setting_name="Instruments.pm5020_dll_path",
                expected_sha256=VERIFIED_PM5020_DLL_X64_SHA256,
                known_broken_sha256=KNOWN_BROKEN_PM5020_DLL_X64_SHA256,
            ),
        )
    )
    checks.append(
        inspect_pm5020_wrapper(
            instruments.pm5020_wrapper_path,
            instruments.pm5020_wrapper_sha256,
            category=category,
        )
    )
    return checks


def _piezo_config_checks(app_config: AppConfig) -> list[CheckResult]:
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
            CheckResult(
                "piezo.dll",
                category,
                Status.NOT_CHECKED,
                "No piezo serial/USB bindings or DLL path configured; piezo DLL check skipped.",
                None,
            )
        ]
    return [
        inspect_dll_static(
            instruments.piezo_dll_path,
            DllStaticCheckSpec(
                identifier="piezo.dll",
                category=category,
                label="Piezo",
                setting_name="Instruments.piezo_dll_path",
            ),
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


def _edfa_config_checks(app_config: AppConfig) -> list[CheckResult]:
    instruments = app_config.instruments
    category = "EDFA configuration"
    if instruments.edfa_backend == "simulation":
        return [
            CheckResult(
                "edfa.config",
                category,
                Status.NOT_CHECKED,
                "EDFA backend is simulation; GPIB resource and PyVISA runtime were not required.",
                None,
            )
        ]

    checks: list[CheckResult] = []
    if instruments.edfa_gpib_resource_name:
        checks.append(
            CheckResult(
                "edfa.resource",
                category,
                Status.OK,
                "Explicit physical EDFA GPIB resource address is configured; GPIB bus was not probed.",
                {"resource_name": instruments.edfa_gpib_resource_name, "hardware_verified": False},
            )
        )
    else:
        checks.append(
            CheckResult(
                "edfa.resource",
                category,
                Status.MISCONFIGURED,
                "Physical EDFA backend requires an explicit Instruments.edfa_gpib_resource_name.",
                None,
                "Set Instruments.edfa_gpib_resource_name (for example, GPIB0::12::INSTR).",
            )
        )

    pyvisa_version = package_version("pyvisa")
    if pyvisa_version is None:
        checks.append(
            CheckResult(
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
            CheckResult(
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
            CheckResult(
                "edfa.pyvisa",
                category,
                Status.OK,
                f"PyVISA {pyvisa_version} and pyvisa.ctwrapper are available; native VISA runtime and GPIB bus were not probed.",
                {"version": pyvisa_version, "ctwrapper_available": True, "runtime_verified": False},
            )
        )
    return checks


def config_checks(config_path: Path) -> tuple[list[CheckResult], AppConfig | None]:
    """Validate an INI configuration file and perform static per-instrument preflight checks."""
    try:
        parser = configparser.ConfigParser()
        with config_path.open(encoding="utf-8") as stream:
            parser.read_file(stream)
        raw = {section: dict(parser.items(section)) for section in parser.sections()}
        app_config = AppConfig.from_ini_dict(raw)
    except FileNotFoundError:
        return [
            CheckResult(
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
            CheckResult(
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
            CheckResult(
                "config.validation",
                "CT400 configuration",
                Status.MISCONFIGURED,
                f"Configuration values are invalid ({type(error).__name__}).",
                str(config_path),
                "Correct the indicated section or setting in the configuration file.",
            )
        ], None

    checks = [
        CheckResult(
            "config.validation",
            "CT400 configuration",
            Status.OK,
            "Configuration syntax and settings passed model validation.",
            str(config_path),
        )
    ]
    if app_config.instruments.ct400_backend == "simulation":
        checks.append(
            CheckResult(
                "ct400.dll",
                "CT400 configuration",
                Status.NOT_CHECKED,
                "CT400 backend is simulation; DLL existence was not required.",
                None,
            )
        )
    else:
        checks.append(
            inspect_dll_static(
                app_config.instruments.ct400_dll_path,
                DllStaticCheckSpec(
                    identifier="ct400.dll",
                    category="CT400 configuration",
                    label="CT400",
                    setting_name="Instruments.ct400_dll_path",
                ),
            )
        )

    checks.extend(_pm5020_config_checks(app_config))
    checks.extend(_piezo_config_checks(app_config))
    checks.extend(_edfa_config_checks(app_config))
    return checks, app_config


def collect_diagnostics(config_path: Path | None = None) -> dict[str, Any]:
    """Run all read-only environment and configuration diagnostics and return schema-v1 dict."""
    resolved_config_path = config_path or default_config_path()
    cfg_checks, _ = config_checks(resolved_config_path)
    camera_env = [name for name in ("GENICAM_GENTL64_PATH", "VIMBA_X_HOME", "VIMBA_HOME") if name in os.environ]
    matlab_env = [name for name in ("MATLABROOT", "MATLAB_HOME") if name in os.environ]
    checks = (
        python_checks()
        + dependency_checks()
        + [
            optional_check(
                "vmbpy", "VmbPy 1.2.2 preferred or 1.0.5 historical profile", {"1.2.2", "1.0.5"}, "Camera software"
            ),
            CheckResult(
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
            optional_check("matlabengine", "qualified MATLAB R2024b profile (24.2.2)", {"24.2.2"}, "MATLAB Engine"),
            CheckResult(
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
        + cfg_checks
    )
    return {"schema_version": 1, "checks": [asdict(check) for check in checks]}


def render_report(report: dict[str, Any]) -> str:
    """Render a schema-v1 diagnostics dictionary into a human-readable report."""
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

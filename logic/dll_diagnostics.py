"""Pure static inspection helpers for native vendor DLLs and PM5020 wrapper files.

This Layer 1 module deliberately uses file headers and cryptographic digests
only. It never loads DLLs, imports hardware adapters, or imports Qt.
"""

from __future__ import annotations

import hashlib
import hmac
import platform
import struct
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

# Keep synchronized with hardware/pm5020.py (duplicated intentionally so this
# static diagnostics module never imports hardware adapter modules).
VERIFIED_PM5020_DLL_X64_SHA256 = "0e340f2abab40b15ad692d3b7621d5738ae40a571404fcaa986ae7860d4a08b8"
KNOWN_BROKEN_PM5020_DLL_X64_SHA256 = "fbbe8cc3ebea45a5a42b437413adf862e9becbdf0d4bb132e2b768eafa2a4fef"

__all__ = [
    "KNOWN_BROKEN_PM5020_DLL_X64_SHA256",
    "VERIFIED_PM5020_DLL_X64_SHA256",
    "CheckResult",
    "DllStaticCheckSpec",
    "Status",
    "expected_pe_architecture",
    "file_sha256",
    "inspect_dll_static",
    "inspect_pm5020_wrapper",
    "pe_architecture",
]


class Status(StrEnum):
    OK = "OK"
    MISSING_OPTIONAL = "MISSING_OPTIONAL"
    MISCONFIGURED = "MISCONFIGURED"
    NOT_CHECKED = "NOT_CHECKED"


@dataclass(frozen=True)
class CheckResult:
    id: str
    category: str
    status: Status
    description: str
    observed: Any = None
    recommendation: str | None = None


@dataclass(frozen=True, slots=True)
class DllStaticCheckSpec:
    """Declarative specification for static native DLL inspection."""

    identifier: str
    category: str
    label: str
    setting_name: str
    expected_sha256: str | None = None
    known_broken_sha256: str | None = None


def file_sha256(path: Path) -> str:
    """Compute the lowercase hexadecimal SHA-256 digest of ``path``."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_pe_architecture() -> str:
    """Return the PE architecture matching the active Python interpreter."""
    machine = platform.machine().lower()
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    return "x86_64" if struct.calcsize("P") == 8 else "x86"


def pe_architecture(path: Path) -> str | None:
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


def _verify_dll_sha256(path: Path, architecture: str, spec: DllStaticCheckSpec) -> CheckResult:
    assert spec.expected_sha256 is not None
    actual_sha256 = file_sha256(path)
    if spec.known_broken_sha256 is not None and hmac.compare_digest(actual_sha256, spec.known_broken_sha256):
        return CheckResult(
            spec.identifier,
            spec.category,
            Status.MISCONFIGURED,
            f"Configured {spec.label} DLL matches the known-broken vendor build (SHA-256 {actual_sha256[:12]}…).",
            {"path": str(path), "architecture": architecture, "sha256": actual_sha256},
            f"Replace {spec.setting_name} with the verified vendor DLL build.",
        )
    if not hmac.compare_digest(actual_sha256, spec.expected_sha256):
        return CheckResult(
            spec.identifier,
            spec.category,
            Status.MISCONFIGURED,
            f"Configured {spec.label} DLL SHA-256 ({actual_sha256[:12]}…) does not match the verified build.",
            {
                "path": str(path),
                "architecture": architecture,
                "sha256": actual_sha256,
                "expected_sha256": spec.expected_sha256,
            },
            f"Verify {spec.setting_name} points to the qualified vendor DLL.",
        )
    return CheckResult(
        spec.identifier,
        spec.category,
        Status.OK,
        f"{spec.label} DLL exists, PE architecture matches ({architecture}), and SHA-256 matches the verified build; "
        "hardware operation is unverified.",
        {
            "path": str(path),
            "architecture": architecture,
            "sha256": actual_sha256,
            "hardware_verified": False,
        },
    )


def inspect_dll_static(dll_setting: str, spec: DllStaticCheckSpec) -> CheckResult:
    """Inspect a configured native DLL statically without loading it."""
    if not dll_setting:
        return CheckResult(
            spec.identifier,
            spec.category,
            Status.MISCONFIGURED,
            f"No {spec.label} DLL path is configured.",
            None,
            f"Set {spec.setting_name} when using the physical {spec.label} backend.",
        )
    path = Path(dll_setting).expanduser()
    try:
        if not path.is_file():
            return CheckResult(
                spec.identifier,
                spec.category,
                Status.MISCONFIGURED,
                f"Configured {spec.label} DLL does not exist.",
                str(path),
                f"Correct {spec.setting_name} in the configuration.",
            )
        architecture = pe_architecture(path)
        expected_arch = expected_pe_architecture()
        if architecture is None:
            if spec.expected_sha256 is not None:
                return CheckResult(
                    spec.identifier,
                    spec.category,
                    Status.MISCONFIGURED,
                    f"Configured {spec.label} DLL is not a valid PE binary.",
                    str(path),
                    f"Verify {spec.setting_name} points to the genuine vendor DLL; it was not loaded.",
                )
            return CheckResult(
                spec.identifier,
                spec.category,
                Status.NOT_CHECKED,
                f"{spec.label} DLL file exists, but its PE architecture could not be read.",
                str(path),
                "Verify the vendor DLL file; it was not loaded.",
            )
        if architecture != expected_arch:
            return CheckResult(
                spec.identifier,
                spec.category,
                Status.MISCONFIGURED,
                f"{spec.label} DLL architecture {architecture} does not match interpreter architecture {expected_arch}.",
                {"path": str(path), "architecture": architecture, "expected": expected_arch},
                f"Use the {spec.label} DLL matching this Python interpreter.",
            )
        if spec.expected_sha256 is not None:
            return _verify_dll_sha256(path, architecture, spec)
        return CheckResult(
            spec.identifier,
            spec.category,
            Status.OK,
            f"{spec.label} DLL exists and PE architecture matches ({architecture}); hardware operation is unverified.",
            {"path": str(path), "architecture": architecture, "hardware_verified": False},
        )
    except OSError as error:
        return CheckResult(
            spec.identifier,
            spec.category,
            Status.MISCONFIGURED,
            f"Configured {spec.label} DLL could not be inspected ({type(error).__name__}).",
            str(path),
            "Check file permissions and the configured path.",
        )


def inspect_pm5020_wrapper(
    wrapper_setting: str,
    expected_sha256: str,
    *,
    category: str = "PM5020 configuration",
) -> CheckResult:
    """Inspect a configured Thorlabs PM5020 Python wrapper file without importing it."""
    wrapper = wrapper_setting.strip()
    expected_sha = expected_sha256.strip().lower()
    if not wrapper:
        return CheckResult(
            "pm5020.wrapper",
            category,
            Status.MISCONFIGURED,
            "No PM5020 Python wrapper path is configured.",
            None,
            "Set Instruments.pm5020_wrapper_path when using the physical PM5020 backend.",
        )
    wrapper_path = Path(wrapper).expanduser()
    try:
        if not wrapper_path.is_file():
            return CheckResult(
                "pm5020.wrapper",
                category,
                Status.MISCONFIGURED,
                "Configured PM5020 Python wrapper does not exist.",
                str(wrapper_path),
                "Correct Instruments.pm5020_wrapper_path in the configuration.",
            )
        if not expected_sha:
            return CheckResult(
                "pm5020.wrapper",
                category,
                Status.MISCONFIGURED,
                "PM5020 wrapper exists, but Instruments.pm5020_wrapper_sha256 is not configured.",
                str(wrapper_path),
                "Pin Instruments.pm5020_wrapper_sha256 to the SHA-256 digest of the qualified TLPMX.py wrapper.",
            )
        actual_wrapper_sha = file_sha256(wrapper_path)
        if not hmac.compare_digest(actual_wrapper_sha, expected_sha):
            return CheckResult(
                "pm5020.wrapper",
                category,
                Status.MISCONFIGURED,
                f"Configured PM5020 wrapper SHA-256 ({actual_wrapper_sha[:12]}…) does not match pm5020_wrapper_sha256.",
                {
                    "path": str(wrapper_path),
                    "sha256": actual_wrapper_sha,
                    "expected_sha256": expected_sha,
                },
                "Verify Instruments.pm5020_wrapper_path and Instruments.pm5020_wrapper_sha256 match.",
            )
        return CheckResult(
            "pm5020.wrapper",
            category,
            Status.OK,
            "PM5020 Python wrapper exists and SHA-256 matches pm5020_wrapper_sha256; wrapper was not imported.",
            {"path": str(wrapper_path), "sha256": actual_wrapper_sha, "imported": False},
        )
    except OSError as error:
        return CheckResult(
            "pm5020.wrapper",
            category,
            Status.MISCONFIGURED,
            f"Configured PM5020 wrapper could not be inspected ({type(error).__name__}).",
            str(wrapper_path),
            "Check file permissions and the configured path.",
        )

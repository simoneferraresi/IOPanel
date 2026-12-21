"""Run the packaged GUI in a driver-free profile and verify clean shutdown."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REQUIRED_LOG_MARKERS = (
    "SMOKE_RESOURCES_OK",
    "SMOKE_PYVISA_OK modules=pyvisa.ctwrapper,pyvisa.resources.gpib",
    "SMOKE_DIAGNOSTICS_OK",
    "misconfigured=0",
    "SMOKE_SCIPY_IO_OK formats=mat4,mat5,miUTF32",
    "SMOKE_SIMULATION_READY cameras=1/1",
    "SMOKE_CAMERA_FRAME_OK",
    "Received device: <class 'hardware.dummy_ct400.DummyCT400'>",
    "Camera 'Simulated Camera' is online.",
    "Shutdown complete.",
    "Qt aboutToQuit received",
)
FORBIDDEN_LOG_MARKERS = ("Searching for DLL", "Initializing hardware", "MATLAB Starting")

REQUIRED_BUNDLE_LICENSE_FILES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("LICENSE", ("MIT License",)),
    ("THIRD_PARTY_NOTICES.md", ("PySide6", "LGPL-3.0", "OpenCV", "SciPy", "Geist")),
    ("licenses/OFL.txt", ("SIL OPEN FONT LICENSE",)),
    ("licenses/LGPL-3.0.txt", ("GNU LESSER GENERAL PUBLIC LICENSE",)),
    ("licenses/GPL-3.0.txt", ("GNU GENERAL PUBLIC LICENSE",)),
)


def verify_bundled_licenses(dist_root: Path) -> None:
    """Verify required license and third-party notice files exist and are non-empty."""
    problems: list[str] = []
    for relative_path, expected_tokens in REQUIRED_BUNDLE_LICENSE_FILES:
        target = dist_root / relative_path
        if not target.is_file():
            problems.append(f"missing {relative_path}")
            continue
        content = target.read_text(encoding="utf-8", errors="replace")
        if not content.strip():
            problems.append(f"empty {relative_path}")
            continue
        missing_tokens = [token for token in expected_tokens if token not in content]
        if missing_tokens:
            problems.append(f"{relative_path} missing expected notices: {missing_tokens}")
        if relative_path == "LICENSE" and ("[2025]" in content or "[Simone Ferraresi]" in content):
            problems.append("LICENSE still contains unresolved placeholder brackets")
    if problems:
        raise RuntimeError(f"Bundled license verification failed in {dist_root}: {'; '.join(problems)}")


def run_smoke(executable: Path, timeout_seconds: float) -> None:
    resolved_executable = executable.resolve()
    verify_bundled_licenses(resolved_executable.parent)

    with tempfile.TemporaryDirectory(prefix="iopanel-smoke-") as temp_name:
        root = Path(temp_name)
        cwd = root / "different-working-directory"
        cwd.mkdir()
        local_app_data = root / "local-app-data"
        log_path = root / "logs" / "smoke.log"
        env = os.environ.copy()
        env["LOCALAPPDATA"] = str(local_app_data)
        env["QT_QPA_PLATFORM"] = "offscreen"
        command = [str(resolved_executable), "--log-file", str(log_path), "--smoke-test"]
        try:
            result = subprocess.run(
                command, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout_seconds, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Frozen application exceeded {timeout_seconds}s smoke timeout") from exc
        combined = result.stdout + "\n" + result.stderr
        if result.returncode:
            raise RuntimeError(f"Frozen application exited {result.returncode}:\n{combined}")
        if not log_path.is_file():
            raise RuntimeError(f"Expected per-user log was not created: {log_path}\n{combined}")
        log = log_path.read_text(encoding="utf-8")
        missing = [marker for marker in REQUIRED_LOG_MARKERS if marker not in log]
        forbidden = [marker for marker in FORBIDDEN_LOG_MARKERS if marker in log]
        if missing or forbidden:
            raise RuntimeError(f"Smoke evidence mismatch; missing={missing}, forbidden={forbidden}\n{log}\n{combined}")
        physical_config = root / "physical.ini"
        physical_config.write_text("[Instruments]\nct400_backend = physical\n", encoding="utf-8")
        rejected = subprocess.run(
            [str(resolved_executable), "--config", str(physical_config), "--smoke-test"],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        rejected_output = rejected.stdout + "\n" + rejected.stderr
        if rejected.returncode != 2 or "refusing hardware startup" not in rejected_output:
            raise RuntimeError(
                f"Physical smoke profile was not safely rejected (exit={rejected.returncode}):\n{rejected_output}"
            )
        if "Initializing MainWindow" in rejected_output:
            raise RuntimeError("Physical smoke guard ran after MainWindow construction.")
        print("PACKAGED_SMOKE_OK")
        print(
            "Verified bundled licenses, pyvisa.ctwrapper importability, zero MISCONFIGURED diagnostics, "
            "SciPy MAT-v4/v5/miUTF32 I/O, simulated CT400/camera startup, bundled resources, and graceful Qt shutdown."
        )
        print("The executable ran from a different working directory with per-user logging.")
        print("Verified the packaged executable rejects a physical profile before GUI or hardware startup.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--timeout", type=float, default=45)
    args = parser.parse_args(argv)
    try:
        run_smoke(args.executable, args.timeout)
    except (OSError, RuntimeError) as exc:
        print(f"PACKAGED_SMOKE_FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

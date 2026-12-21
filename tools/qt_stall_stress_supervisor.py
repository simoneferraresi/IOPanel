"""Windows child-process supervisor for Qt stress and normal pytest CI."""

from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import json
import logging
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from tools.ci_pytest_partition import FATAL_QT_STDERR_TOKENS, GROUPS

logger = logging.getLogger(__name__)

_TH32CS_SNAPPROCESS = 0x00000002
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000

PROCESS_QUERY = r"""
$ErrorActionPreference = 'Stop'
$target = [int]$env:IOPANEL_QT_TARGET_PID
$p = Get-CimInstance Win32_Process -Filter "ProcessId = $target"
if ($null -eq $p) { '[]'; exit 0 }
$owner = Invoke-CimMethod -InputObject $p -MethodName GetOwner -ErrorAction SilentlyContinue
[pscustomobject]@{Name=$p.Name; PID=[int]$p.ProcessId; ParentPID=[int]$p.ParentProcessId; CreationDate=$p.CreationDate.ToUniversalTime().ToString('o'); ExecutablePath=$p.ExecutablePath; CommandLine=$p.CommandLine; Owner=if($owner.ReturnValue -eq 0){"$($owner.Domain)\$($owner.User)"}else{"UNVERIFIED"}} | ConvertTo-Json -Compress
"""

CHILDREN_QUERY = r"""
$ErrorActionPreference = 'Stop'
$target = [int]$env:IOPANEL_QT_TARGET_PID
@(Get-CimInstance Win32_Process -Filter "ParentProcessId = $target" | ForEach-Object {
    [pscustomobject]@{PID=[int]$_.ProcessId; ParentPID=[int]$_.ParentProcessId}
}) | ConvertTo-Json -Compress
"""


def _windows_command_arguments(command: str) -> list[str]:
    """Use Windows quoting rules; venv forwarding replaces only argv[0]."""
    if not command:
        return []
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    count = ctypes.c_int()
    argv = shell.CommandLineToArgvW(command, ctypes.byref(count))
    if not argv:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return [argv[index] for index in range(count.value)]
    finally:
        kernel.LocalFree(argv)


def _native_pytest_identity(pid: int, launcher: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Resolve CPython's Windows venv redirector without trusting arbitrary PIDs."""
    if os.name != "nt" or "PID" not in launcher:
        return pid, launcher
    env = os.environ.copy()
    env["IOPANEL_QT_TARGET_PID"] = str(pid)
    result = subprocess.run(
        ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", CHILDREN_QUERY],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=True,
    )
    children = json.loads(result.stdout.strip() or "[]")
    if isinstance(children, dict):
        children = [children]
    candidates = []
    for child in children:
        if child.get("ParentPID") != pid:
            continue
        identity = _process_identity(int(child["PID"]))
        if identity is None:
            continue
        if (
            identity.get("ParentPID") == pid
            and str(identity.get("ExecutablePath", "")).casefold()
            == str(getattr(sys, "_base_executable", sys.executable)).casefold()
            and _windows_command_arguments(str(identity.get("CommandLine") or ""))[1:]
            == _windows_command_arguments(str(launcher.get("CommandLine") or ""))[1:]
            and identity.get("CreationDate", "") >= launcher.get("CreationDate", "")
        ):
            candidates.append((int(child["PID"]), identity))
    if len(candidates) > 1:
        raise RuntimeError("Ambiguous native pytest child; refusing native capture")
    return candidates[0] if candidates else (pid, launcher)


def _windows_process_creation_time(kernel: Any, pid: int) -> int | None:
    """Return a Windows process creation FILETIME as an int, or None if inaccessible."""
    from ctypes import wintypes

    handle = kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        if not kernel.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            return None
        return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def _windows_kernel32() -> Any:
    """Configure kernel32 prototypes for Windows process-tree fallback termination."""
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


def _snapshot_windows_descendants(root_pid: int) -> tuple[list[int], int | None]:
    """Capture descendant PIDs of root_pid via Toolhelp32 while root_pid is still live."""
    if os.name != "nt":
        return [], None
    from ctypes import wintypes

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = _windows_kernel32()
    kernel.Process32FirstW.restype = wintypes.BOOL
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel.Process32NextW.restype = wintypes.BOOL
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]

    invalid_handle = wintypes.HANDLE(-1).value
    snapshot = kernel.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == invalid_handle:
        return [], None

    children_by_parent: dict[int, list[int]] = {}
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        has_entry = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while has_entry:
            children_by_parent.setdefault(int(entry.th32ParentProcessID), []).append(int(entry.th32ProcessID))
            has_entry = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)

    current_pid = os.getpid()
    descendants: list[int] = []
    queue = [root_pid]
    seen = {root_pid, current_pid}
    while queue:
        parent_pid = queue.pop(0)
        for child_pid in children_by_parent.get(parent_pid, ()):
            if child_pid not in seen:
                seen.add(child_pid)
                descendants.append(child_pid)
                queue.append(child_pid)
    root_creation_time = _windows_process_creation_time(kernel, root_pid) if descendants else None
    return descendants, root_creation_time


def _terminate_windows_pids(pids: list[int], root_creation_time: int | None) -> None:
    """Terminate snapshotted Windows descendant PIDs bottom-up with creation-time guarding."""
    if os.name != "nt" or not pids:
        return
    kernel = _windows_kernel32()
    current_pid = os.getpid()
    for pid in reversed(pids):
        if pid == current_pid:
            continue
        if root_creation_time is not None:
            desc_creation = _windows_process_creation_time(kernel, pid)
            if desc_creation is not None and desc_creation < root_creation_time:
                continue
        handle = kernel.OpenProcess(_PROCESS_TERMINATE | _SYNCHRONIZE, False, pid)
        if not handle:
            continue
        try:
            kernel.TerminateProcess(handle, 1)
            kernel.WaitForSingleObject(handle, 5000)
        finally:
            kernel.CloseHandle(handle)


def _terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
    """A venv launcher is not the interpreter: reap its descendants as well."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        descendants: list[int] = []
        root_creation_time: int | None = None
        try:
            descendants, root_creation_time = _snapshot_windows_descendants(process.pid)
        except OSError as exc:
            logger.warning("Failed to snapshot Windows descendants for PID %s: %r", process.pid, exc)

        taskkill_failure: str | None = None
        try:
            result = subprocess.run(
                ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                stderr_text = _decode_tool_output(result.stderr).strip()
                taskkill_failure = f"returncode={result.returncode}" + (f" ({stderr_text})" if stderr_text else "")
        except (OSError, subprocess.SubprocessError) as exc:
            taskkill_failure = repr(exc)

        if taskkill_failure is not None:
            logger.warning(
                "taskkill.exe failed for PID %s (%s); falling back to process.kill() and Win32 descendant cleanup",
                process.pid,
                taskkill_failure,
            )
            if process.poll() is None:
                try:
                    late_descendants, late_creation_time = _snapshot_windows_descendants(process.pid)
                    if root_creation_time is None:
                        root_creation_time = late_creation_time
                    seen = set(descendants)
                    for pid in late_descendants:
                        if pid not in seen:
                            seen.add(pid)
                            descendants.append(pid)
                except OSError as exc:
                    logger.warning("Failed to refresh Windows descendants for PID %s: %r", process.pid, exc)
                try:
                    process.kill()
                except OSError:
                    if process.poll() is None:
                        raise
            try:
                _terminate_windows_pids(descendants, root_creation_time)
            except OSError as exc:
                logger.warning("Failed to terminate Windows descendants for PID %s: %r", process.pid, exc)
    else:
        process.terminate()
        try:
            process.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            process.kill()
    process.wait(timeout=10)


def _process_identity(pid: int) -> dict[str, Any] | None:
    env = os.environ.copy()
    env["IOPANEL_QT_TARGET_PID"] = str(pid)
    completed = subprocess.run(
        ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", PROCESS_QUERY],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
    )
    if completed.returncode:
        raise RuntimeError(f"process identity query failed: {completed.stderr.strip()}")
    return _parse_process_identity(completed.stdout)


def _parse_process_identity(output: str) -> dict[str, Any] | None:
    data = output.strip()
    if not data:
        return None
    parsed = json.loads(data)
    if isinstance(parsed, list):
        if not parsed:
            return None
        if len(parsed) == 1 and isinstance(parsed[0], dict):
            return parsed[0]
        raise RuntimeError(f"process identity query returned an unexpected result: {parsed!r}")
    if not isinstance(parsed, dict):
        raise TypeError(f"process identity query returned an unexpected result: {parsed!r}")
    return parsed


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def _is_progress_event_line(line: str) -> bool:
    if not line.startswith("{"):
        return False
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return False
    return isinstance(event, dict) and event.get("event") in {
        "cycle_started",
        "cycle_completed",
        "cycle_failed",
        "stress_completed",
    }


def _tail(path: Path, offset: int) -> tuple[int, list[str]]:
    with path.open("r", encoding="utf-8", errors="replace") as stream:
        stream.seek(offset)
        lines = stream.readlines()
        return stream.tell(), [line.rstrip("\r\n") for line in lines]


def _decode_tool_output(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    encoding = "utf-16-le" if len(value) > 1 and value[1::2].count(b"\x00") > len(value) // 4 else "utf-8"
    return value.decode(encoding, errors="replace").replace("\x00", "")


def _capture_stack(pid: int, identity: dict[str, Any], output: Path) -> dict[str, Any]:
    tool = os.environ.get("PROCDUMP_PATH")
    if not tool:
        return {"status": "unavailable", "reason": "PROCDUMP_PATH was not configured"}
    executable = Path(tool)
    if not executable.is_file():
        return {"status": "unavailable", "reason": f"configured ProcDump path does not exist: {tool}"}
    current = _process_identity(pid)
    if current is None or current.get("CreationDate") != identity.get("CreationDate"):
        return {"status": "identity_mismatch", "before": identity, "current": current}
    dump_path = output / f"pytest-{pid}-hang.dmp"
    try:
        result = subprocess.run(
            [str(executable), "-accepteula", "-mt", str(pid), str(dump_path)],
            capture_output=True,
            text=False,
            timeout=90,
            check=False,
        )
        current_after = _process_identity(pid)
        if current_after is None or current_after.get("CreationDate") != identity.get("CreationDate"):
            return {"status": "identity_changed_during_capture", "returncode": result.returncode}
        stdout = _decode_tool_output(result.stdout)
        stderr = _decode_tool_output(result.stderr)
        combined = (stdout + "\n" + stderr).strip()
        lower_output = combined.casefold()
        if result.returncode and any(token in lower_output for token in ("access is denied", "denied", "error 5")):
            status = "permission_denied"
        elif dump_path.is_file() and dump_path.stat().st_size > 0 and re.search(r"dump\s+\d+\s+complete", lower_output):
            status = "captured"
        else:
            status = "failed"
        return {
            "status": status,
            "returncode": result.returncode,
            "path": str(dump_path) if dump_path.is_file() else None,
            "bytes": dump_path.stat().st_size if dump_path.is_file() else 0,
            "stdout": stdout[-4000:],
            "stderr": stderr[-4000:],
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "status": "capture_timeout",
            "stdout": _decode_tool_output(exc.stdout)[-2000:],
            "stderr": _decode_tool_output(exc.stderr)[-2000:],
        }
    except OSError as exc:
        return {"status": "tool_error", "error": repr(exc)}


def _pytest_command(suite: bool, *, suite_group: str | None = None) -> list[str]:
    command = [sys.executable, "-u", "-m", "pytest", "-vv", "--tb=short", "-o", "faulthandler_timeout=30"]
    if suite:
        if suite_group is not None:
            from tools.ci_pytest_partition import paths_for_group

            extra = ["-p", "no:pytest-qt"] if suite_group == "pure" else []
            return [*command, *extra, *paths_for_group(suite_group)]
        return [*command, "tests"]
    if suite_group is not None:
        raise ValueError("A pytest partition requires --suite")
    return [sys.executable, "-u", "-X", "faulthandler", "-m", "tools.qt_stall_stress_child"]


def supervise(
    output: Path,
    timeout_s: int,
    cycles: int,
    procdump_path: str | None,
    *,
    suite: bool = False,
    suite_group: str | None = None,
) -> int:
    if not 1 <= timeout_s <= 360:
        raise ValueError("timeout_s must be between 1 and 360 seconds")
    if not 1 <= cycles <= 1000:
        raise ValueError("cycles must be between 1 and 1000")
    if suite and cycles != 1:
        raise ValueError("suite mode must use exactly one run (cycles=1)")
    if suite_group is not None and not suite:
        raise ValueError("A pytest partition requires --suite")
    output.mkdir(parents=True, exist_ok=True)
    config_path = output / "simulation.ini"
    config_path.write_text(
        """[App]\nname = Qt stress diagnostic\n\n[Instruments]\nct400_backend = simulation\nct400_dll_path = unavailable-in-diagnostic.dll\n\n[Camera:Top]\nidentifier = simulated-top\nenabled = true\nname = Top camera\nbackend = simulation\nsimulation_width = 16\nsimulation_height = 12\n\n[Camera:Bottom]\nidentifier = simulated-bottom\nenabled = true\nname = Bottom camera\nbackend = simulation\nsimulation_width = 16\nsimulation_height = 12\n""",
        encoding="utf-8",
    )
    stdout_path = output / "pytest.stdout.log"
    stderr_path = output / "pytest.stderr.log"
    progress_path = output / "progress.jsonl"
    env = os.environ.copy()
    env.update(
        {
            "IOPANEL_QT_STRESS_CONFIG": str(config_path),
            "IOPANEL_QT_STRESS_CYCLES": str(cycles),
            "QT_QPA_PLATFORM": "windows",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(Path.cwd()),
        }
    )
    if suite:
        # The full suite must not accidentally enable manual-only Qt stress.
        env.pop("IOPANEL_QT_STRESS_CONFIG", None)
        env.pop("IOPANEL_QT_STRESS_CYCLES", None)
        if suite_group == "pure":
            env.pop("QT_QPA_PLATFORM", None)
    if procdump_path:
        env["PROCDUMP_PATH"] = procdump_path
    command = _pytest_command(suite, suite_group=suite_group)
    manifest: dict[str, Any] = {
        "started_utc": dt.datetime.now(dt.UTC).isoformat(),
        "command": command,
        "python": sys.version.replace("\n", " "),
        "python_executable": sys.executable,
        "working_directory": str(Path.cwd()),
        "timeout_seconds": timeout_s,
        "cycles": cycles,
        "mode": "suite" if suite else "stress",
        "suite_group": suite_group,
        "qt_qpa_platform": env.get("QT_QPA_PLATFORM", "none"),
        "stack_tool": procdump_path or os.environ.get("PROCDUMP_PATH"),
    }
    capture: dict[str, Any] = {"status": "not_needed"}
    stdout_offset = stderr_offset = 0
    progress_count = 0
    last_progress: str | None = None
    timed_out = False
    process: subprocess.Popen[bytes] | None = None
    returncode = 2
    try:
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            process = subprocess.Popen(command, cwd=Path.cwd(), env=env, stdout=stdout, stderr=stderr)
            # CIM/PowerShell can stall independently of the supervised pytest
            # process. Do not kill healthy tests because optional identity
            # inspection timed out; fail closed for native dump capture instead.
            try:
                identity = _process_identity(process.pid)
            except subprocess.TimeoutExpired as exc:
                identity = None
                manifest["child_identity_probe_error"] = f"timeout after {exc.timeout}s"
            except (OSError, RuntimeError) as exc:
                identity = None
                manifest["child_identity_probe_error"] = str(exc)
            manifest["child_identity"] = identity
            expected_tokens = ("pytest",) if suite else ("qt_stall_stress_child", "pytest")
            command_line_cf = str(identity.get("CommandLine", "")).casefold() if identity is not None else ""
            if identity is not None and (
                identity.get("ExecutablePath", "").casefold() != sys.executable.casefold()
                or not any(token in command_line_cf for token in expected_tokens)
            ):
                raise RuntimeError(f"Supervised child process identity did not match launched command: {identity!r}")
            deadline = time.monotonic() + timeout_s
            while process.poll() is None:
                try:
                    process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
                stdout_offset, lines = _tail(stdout_path, stdout_offset)
                stderr_offset, err_lines = _tail(stderr_path, stderr_offset)
                if err_lines:
                    with progress_path.open("a", encoding="utf-8") as progress:
                        for line in err_lines:
                            progress.write(json.dumps({"stream": "stderr", "line": line}) + "\n")
                if lines:
                    with progress_path.open("a", encoding="utf-8") as progress:
                        for line in lines:
                            progress.write(json.dumps({"stream": "stdout", "line": line}) + "\n")
                            last_progress = line
                            if _is_progress_event_line(line):
                                progress_count += 1
                if process.poll() is None and time.monotonic() >= deadline:
                    timed_out = True
                    if identity is None:
                        capture = {
                            "status": "identity_unverified",
                            "reason": "native capture skipped because child process identity could not be verified",
                        }
                    else:
                        try:
                            native_pid, native_identity = _native_pytest_identity(process.pid, identity)
                            manifest["native_child_identity"] = native_identity
                            capture = _capture_stack(native_pid, native_identity, output)
                        except subprocess.TimeoutExpired as exc:
                            capture = {"status": "identity_probe_timeout", "error": repr(exc)}
                    break
            if timed_out and process.poll() is None:
                _terminate_process_tree(process)
            returncode = process.wait(timeout=10)
    except BaseException:  # noqa: BLE001 - terminate the child even when the supervisor is interrupted.
        manifest["supervisor_error"] = traceback.format_exc()
        returncode = 2
    finally:
        if process is not None and process.poll() is None:
            try:
                _terminate_process_tree(process)
            except BaseException as cleanup_exc:  # noqa: BLE001 - always write manifest even if teardown fails.
                logger.warning("Failed to terminate supervised process %s during cleanup: %r", process.pid, cleanup_exc)
                manifest["cleanup_error"] = repr(cleanup_exc)
                if "supervisor_error" not in manifest:
                    manifest["supervisor_error"] = traceback.format_exc()
                    returncode = 2
        if stdout_path.is_file():
            stdout_offset, lines = _tail(stdout_path, stdout_offset)
        else:
            lines = []
        if stderr_path.is_file():
            stderr_offset, err_lines = _tail(stderr_path, stderr_offset)
        else:
            err_lines = []
        if lines or err_lines:
            with progress_path.open("a", encoding="utf-8") as progress:
                for line in lines:
                    progress.write(json.dumps({"stream": "stdout", "line": line}) + "\n")
                    last_progress = line
                    if _is_progress_event_line(line):
                        progress_count += 1
                for line in err_lines:
                    progress.write(json.dumps({"stream": "stderr", "line": line}) + "\n")
        qt_lifecycle_errors: list[str] = []
        for log_file in (stderr_path, stdout_path):
            if log_file.is_file():
                for raw_line in log_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    if any(token in raw_line for token in FATAL_QT_STDERR_TOKENS):
                        qt_lifecycle_errors.append(raw_line.strip())
        if qt_lifecycle_errors:
            manifest["qt_lifecycle_stderr_errors"] = qt_lifecycle_errors
            if returncode == 0:
                returncode = 1
        manifest.update(
            {
                "finished_utc": dt.datetime.now(dt.UTC).isoformat(),
                "returncode": returncode,
                "timed_out": timed_out,
                "last_progress": last_progress,
                "progress_events": progress_count,
                "stack_capture": capture,
                "stdout_path": str(stdout_path),
                "stderr_path": str(stderr_path),
            }
        )
        _write_json(output / "manifest.json", manifest)
    if suite:
        print(
            f"Supervised pytest suite: returncode={returncode} timed_out={timed_out} "
            f"native_capture={capture.get('status')} last_output={last_progress!r}",
            flush=True,
        )
        print(f"Full stdout/stderr and manifest retained under {output}", flush=True)
    return 124 if timed_out else returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout-seconds", type=int, default=300)
    parser.add_argument("--cycles", type=int, default=20)
    parser.add_argument(
        "--suite", action="store_true", help="supervise the normal pytest suite rather than opt-in stress"
    )
    parser.add_argument("--suite-group", choices=GROUPS)
    parser.add_argument("--procdump", type=str)
    args = parser.parse_args(argv)
    return supervise(
        args.output,
        args.timeout_seconds,
        args.cycles,
        args.procdump,
        suite=args.suite,
        suite_group=args.suite_group,
    )


if __name__ == "__main__":
    raise SystemExit(main())

"""Unified lazy-importing CLI router for maintained IOPanel repository tools.

Usage:
    python -m tools <group> [<subcommand>] [args...]

Groups:
    check     Single-command Ruff, ty, partition verification, and optional parallel pytest
    ci        CI test partitioning, Qt stall stress supervisor, and reliability campaign
    perf      Hardware-free scan/GUI/startup performance benchmarks and baseline comparisons
    frozen    Frozen Windows package smoke, OpenGL smoke, inventory/budget, and startup timing
    camera    Vimba camera streaming, capabilities, characterization, validation, and display tools
    discover  Read-only vendor camera and piezo device discovery helpers
    env       Read-only environment diagnostics
    edfa      Read-only EDFA GPIB commissioning helper
    sync      Offline PM5020 burst / CT400 sync run audit
    matlab    Operator-gated native MATLAB FIG lifecycle acceptance
"""

from __future__ import annotations

import importlib
import inspect
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CommandTarget:
    module: str
    summary: str


GROUP_TARGETS: dict[str, tuple[str, dict[str, CommandTarget]]] = {
    "ci": (
        "CI pytest partitioning, Qt stall stress supervisor, and native Windows reliability campaign.",
        {
            "partition": CommandTarget(
                "tools.ci_pytest_partition",
                "Verify 5-group pytest partitions or run isolated parallel shards.",
            ),
            "reliability": CommandTarget(
                "tools.qt_reliability_campaign",
                "Repeat native Windows Qt partitions and stress cycles without retrying failures.",
            ),
            "stress": CommandTarget(
                "tools.qt_stall_stress_supervisor",
                "Run bounded Qt stall stress or supervised pytest group with stack capture.",
            ),
        },
    ),
    "perf": (
        "Hardware-free performance benchmarks and versioned baseline comparisons.",
        {
            "baseline": CommandTarget(
                "tools.benchmarks.baseline",
                "Capture and compare versioned schema-v1 performance baselines.",
            ),
            "overlays": CommandTarget(
                "tools.benchmarks.scan_overlays",
                "Profile schema-v2 imports and PlotWidget overlay responsiveness.",
            ),
            "io": CommandTarget(
                "tools.benchmarks.scan_io",
                "Profile synthetic schema-v2 CSV/MAT I/O and Qt pending-callback latency.",
            ),
            "gui": CommandTarget(
                "tools.benchmarks.scan_gui",
                "Profile actual MainWindow/PlotWidget scan import and export handlers.",
            ),
            "startup": CommandTarget(
                "tools.benchmarks.startup",
                "Measure fresh-process MainWindow startup milestones without device init.",
            ),
        },
    ),
    "frozen": (
        "Frozen PyInstaller bundle smoke, OpenGL smoke, inventory/budget check, and startup timing.",
        {
            "smoke": CommandTarget(
                "tools.packaging.smoke",
                "Run driver-free packaged EXE smoke verification and license check.",
            ),
            "smoke-opengl": CommandTarget(
                "tools.packaging.smoke_opengl",
                "Exercise packaged 3D alignment OpenGL viewer without MainWindow startup.",
            ),
            "inventory": CommandTarget(
                "tools.packaging.inventory",
                "Build PyInstaller folder inventory JSON and enforce size/compliance budgets.",
            ),
            "startup": CommandTarget(
                "tools.packaging.measure_startup",
                "Measure frozen startup to resource readiness and clean simulation shutdown.",
            ),
        },
    ),
    "camera": (
        "Vimba camera streaming, capabilities, characterization, lab validation, and display diagnostics.",
        {
            "stream": CommandTarget(
                "tools.camera.stream",
                "Bounded read-only streaming check (--camera top|side) or --postrun-check snapshot.",
            ),
            "capabilities": CommandTarget(
                "tools.camera.capabilities",
                "Read-only GenICam capability report for one explicitly selected camera.",
            ),
            "characterize": CommandTarget(
                "tools.camera.characterize",
                "Operator-authorized timing, ROI, and exposure/gain characterization.",
            ),
            "lab-validate": CommandTarget(
                "tools.camera.lab_validate",
                "Staged read-only camera validation baseline and optional authorized stages.",
            ),
            "display": CommandTarget(
                "tools.camera.display",
                "Physical camera conversion and Qt presentation pipeline characterization.",
            ),
            "sim-display": CommandTarget(
                "tools.camera.sim_display",
                "Driver-free simulated camera display pipeline characterization.",
            ),
        },
    ),
    "discover": (
        "Read-only vendor camera and piezo discovery helpers.",
        {
            "cameras": CommandTarget(
                "tools.discover.cameras",
                "List Vimba X cameras without starting IOPanel acquisition.",
            ),
            "piezos": CommandTarget(
                "tools.discover.piezos",
                "List Thorlabs MDT piezo identifiers via vendor DLL without opening stages.",
            ),
        },
    ),
}

LEAF_TARGETS: dict[str, CommandTarget] = {
    "check": CommandTarget(
        "tools.check_repo",
        "Run Ruff lint/format, ty check, partition --verify, and optional --full parallel pytest.",
    ),
    "env": CommandTarget(
        "tools.check_environment",
        "Read-only IOPanel environment and dependency diagnostics.",
    ),
    "edfa": CommandTarget(
        "tools.edfa_readonly_probe",
        "Operator-gated read-only IPG EAD-2K-C EDFA GPIB commissioning helper.",
    ),
    "sync": CommandTarget(
        "tools.audit_pm5020_sync_run",
        "Offline PM5020 burst / CT400 sync run file quality audit.",
    ),
    "matlab": CommandTarget(
        "tools.matlab_fig_acceptance",
        "Operator-gated native MATLAB FIG lifecycle acceptance runner.",
    ),
}


def _print_root_help() -> None:
    print("usage: python -m tools <group> [<subcommand>] [args...]\n")
    print("Unified IOPanel maintenance, verification, packaging, benchmark, and lab CLI.\n")
    print("groups:")
    for name in ("check", "ci", "perf", "frozen", "camera", "discover", "env", "edfa", "sync", "matlab"):
        if name in GROUP_TARGETS:
            summary, _sub = GROUP_TARGETS[name]
        else:
            summary = LEAF_TARGETS[name].summary
        print(f"  {name:<10} {summary}")
    print("\nRun `python -m tools <group> --help` for subcommands and options.")


def _print_group_help(group: str) -> None:
    summary, subcommands = GROUP_TARGETS[group]
    print(f"usage: python -m tools {group} <subcommand> [args...]\n")
    print(f"{summary}\n")
    print("subcommands:")
    for name, target in subcommands.items():
        print(f"  {name:<14} {target.summary}")
    print(f"\nRun `python -m tools {group} <subcommand> --help` for subcommand options.")


def _accepts_positional_arg(entry: Callable[..., Any]) -> bool:
    return any(
        param.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for param in inspect.signature(entry).parameters.values()
    )


def _invoke_target(prog: str, target: CommandTarget, rest: list[str]) -> int:
    module = importlib.import_module(target.module)
    entry = getattr(module, "main", None)
    if not callable(entry):
        raise TypeError(f"Tool module {target.module!r} does not define a callable main()")
    saved_argv = sys.argv[:]
    sys.argv = [prog, *rest]
    try:
        code: object = entry(rest) if _accepts_positional_arg(entry) else entry()
    finally:
        sys.argv = saved_argv
    if code is None:
        return 0
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    raise TypeError(f"Tool entrypoint {target.module}.main() returned non-integer exit code: {code!r}")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        _print_root_help()
        return 0

    group = args[0]
    rest = args[1:]

    if group in LEAF_TARGETS:
        return _invoke_target(f"python -m tools {group}", LEAF_TARGETS[group], rest)

    if group in GROUP_TARGETS:
        _summary, subcommands = GROUP_TARGETS[group]
        if not rest or rest[0] in {"-h", "--help"}:
            _print_group_help(group)
            return 0
        subcommand = rest[0]
        if subcommand not in subcommands:
            choices = ", ".join(subcommands)
            print(
                f"error: unknown subcommand {subcommand!r} for group {group!r} (choose from: {choices})",
                file=sys.stderr,
            )
            return 2
        return _invoke_target(f"python -m tools {group} {subcommand}", subcommands[subcommand], rest[1:])

    all_groups = "check, ci, perf, frozen, camera, discover, env, edfa, sync, matlab"
    print(f"error: unknown tool group {group!r} (choose from: {all_groups})", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

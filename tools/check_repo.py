"""Single-command local repository quality, typecheck, partition, and test runner.

Usage:
    python -m tools check [--fix] [--full]

Runs Ruff lint/format, ty typechecking, and exact 5-partition pytest collection
verification (`tools.ci_pytest_partition --verify`). Pass `--full` to also run
the full hardware-independent parallel pytest suite (`--run-parallel`).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True, slots=True)
class CheckStep:
    label: str
    command: tuple[str, ...]


def build_check_steps(
    *, fix: bool = False, full: bool = False, python_executable: str | None = None
) -> list[CheckStep]:
    """Build the ordered sequence of repository verification steps."""
    py = python_executable or sys.executable
    steps: list[CheckStep] = []
    if fix:
        steps.append(CheckStep("ruff check --fix", (py, "-m", "ruff", "check", "--fix", ".")))
        steps.append(CheckStep("ruff format", (py, "-m", "ruff", "format", ".")))
    else:
        steps.append(CheckStep("ruff check", (py, "-m", "ruff", "check", ".")))
        steps.append(CheckStep("ruff format --check", (py, "-m", "ruff", "format", "--check", ".")))
    steps.append(CheckStep("ty check", (py, "-m", "ty", "check")))
    steps.append(
        CheckStep(
            "pytest partition --verify",
            (py, "-m", "tools.ci_pytest_partition", "--verify"),
        )
    )
    if full:
        steps.append(
            CheckStep(
                "pytest --run-parallel",
                (py, "-m", "tools.ci_pytest_partition", "--run-parallel"),
            )
        )
    return steps


def run_checks(
    steps: Sequence[CheckStep],
    *,
    cwd: Path = REPOSITORY_ROOT,
) -> int:
    """Execute each check step in order, stopping on the first nonzero exit."""
    overall_start = time.perf_counter()
    for index, step in enumerate(steps, start=1):
        print(f"[{index}/{len(steps)}] {step.label}...", flush=True)
        step_start = time.perf_counter()
        completed = subprocess.run(step.command, cwd=cwd, check=False)
        elapsed = time.perf_counter() - step_start
        if completed.returncode != 0:
            print(
                f"[FAIL] {step.label} exited with code {completed.returncode} ({elapsed:.2f}s).",
                file=sys.stderr,
                flush=True,
            )
            return completed.returncode
        print(f"[PASS] {step.label} ({elapsed:.2f}s)", flush=True)
    total_elapsed = time.perf_counter() - overall_start
    print(f"All {len(steps)} repository checks passed in {total_elapsed:.2f}s.", flush=True)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run IOPanel static analysis, partition verification, and optional full hardware-independent tests."
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Auto-fix Ruff lint issues and format Python files before running type and collection checks.",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Also run the full hardware-independent parallel pytest suite (--run-parallel).",
    )
    args = parser.parse_args(argv)
    steps = build_check_steps(fix=args.fix, full=args.full)
    return run_checks(steps)


if __name__ == "__main__":
    raise SystemExit(main())

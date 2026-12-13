"""CI workflow safety guards preventing raw memory dump uploads to GitHub Actions."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPOSITORY_ROOT / ".github" / "workflows"
SAFE_DIAGNOSTIC_EXTENSIONS = frozenset({".json", ".jsonl", ".log", ".txt"})
GLOB_META_CHARS = frozenset({"*", "?", "["})
BLOCK_SCALAR_HEADER_RE = re.compile(r"^[|>](?:[+-]?[1-9]|[1-9]?[+-]?)$")


@dataclass
class WorkflowStep:
    job: str
    name: str
    uses: str = ""
    run: str = ""
    with_paths: list[str] = field(default_factory=list)


def _strip_yaml_comment(raw: str) -> str:
    in_single = False
    in_double = False
    for index, ch in enumerate(raw):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (index == 0 or raw[index - 1].isspace()):
            return raw[:index].rstrip()
    return raw.rstrip()


def _unquote_yaml_scalar(value: str) -> str:
    stripped = _strip_yaml_comment(value).strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {"'", '"'}:
        return stripped[1:-1]
    return stripped


def _is_block_scalar_header(value: str) -> bool:
    return bool(BLOCK_SCALAR_HEADER_RE.fullmatch(value))


def _read_block_scalar(lines: list[str], start_index: int, parent_indent: int) -> tuple[list[str], int]:
    collected: list[str] = []
    index = start_index
    block_indent: int | None = None
    while index < len(lines):
        raw = lines[index]
        if not raw.strip():
            collected.append("")
            index += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent <= parent_indent:
            break
        if block_indent is None:
            block_indent = indent
        collected.append(raw[min(block_indent, indent) :].rstrip())
        index += 1
    return collected, index


def _parse_workflow_steps(text: str) -> list[WorkflowStep]:
    """Parse job names and step fields (name, uses, run, with.path) from GitHub Actions YAML."""
    lines = text.splitlines()
    steps: list[WorkflowStep] = []
    in_jobs = False
    jobs_indent = -1
    current_job: str | None = None
    job_indent = -1
    in_steps = False
    steps_indent = -1
    current_step: WorkflowStep | None = None
    step_indent = -1
    in_with = False
    with_indent = -1

    index = 0
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        cleaned = _strip_yaml_comment(stripped)

        if not in_jobs:
            if cleaned == "jobs:":
                in_jobs = True
                jobs_indent = indent
            index += 1
            continue

        if indent <= jobs_indent:
            break

        if current_job is None or indent <= job_indent:
            match = re.match(r"^([A-Za-z0-9_-]+):\s*$", cleaned)
            if match:
                current_job = match.group(1)
                job_indent = indent
                in_steps = False
                current_step = None
                in_with = False
            index += 1
            continue

        if not in_steps:
            if cleaned == "steps:":
                in_steps = True
                steps_indent = indent
            index += 1
            continue

        if indent <= steps_indent:
            in_steps = False
            current_step = None
            in_with = False
            continue

        if in_with and indent <= with_indent:
            in_with = False

        if cleaned.startswith("- ") or cleaned == "-":
            if current_step is None or indent <= step_indent:
                current_step = WorkflowStep(job=current_job, name="")
                steps.append(current_step)
                step_indent = indent
                in_with = False
                after_dash = cleaned[1:].strip()
                if after_dash:
                    key, sep, rest = after_dash.partition(":")
                    if sep:
                        field_indent = indent + 2
                        index = _assign_step_field(
                            current_step,
                            key.strip(),
                            rest.strip(),
                            lines,
                            index,
                            field_indent,
                        )
                        if key.strip() == "with":
                            in_with = True
                            with_indent = field_indent
                        continue
            index += 1
            continue

        if current_step is None:
            index += 1
            continue

        key, sep, rest = cleaned.partition(":")
        if not sep:
            index += 1
            continue
        key_name = key.strip()
        val = rest.strip()

        if in_with and indent > with_indent:
            if key_name == "path":
                if _is_block_scalar_header(val):
                    block, index = _read_block_scalar(lines, index + 1, indent)
                    current_step.with_paths.extend(line.strip() for line in block if line.strip())
                    continue
                scalar = _unquote_yaml_scalar(val)
                if scalar:
                    current_step.with_paths.append(scalar)
            index += 1
            continue

        if key_name == "with":
            in_with = True
            with_indent = indent
            index += 1
            continue

        index = _assign_step_field(current_step, key_name, val, lines, index, indent)

    return steps


def _assign_step_field(
    step: WorkflowStep,
    key: str,
    val: str,
    lines: list[str],
    index: int,
    indent: int,
) -> int:
    if key == "name":
        step.name = _unquote_yaml_scalar(val)
        return index + 1
    if key == "uses":
        step.uses = _unquote_yaml_scalar(val)
        return index + 1
    if key == "run":
        if _is_block_scalar_header(val):
            block, next_index = _read_block_scalar(lines, index + 1, indent)
            step.run = "\n".join(block)
            return next_index
        step.run = _unquote_yaml_scalar(val)
        return index + 1
    return index + 1


def _extract_supervisor_output_dirs(job_steps: list[WorkflowStep]) -> set[str]:
    dirs: set[str] = set()
    for step in job_steps:
        if "qt_stall_stress_supervisor" not in step.run:
            continue
        for match in re.finditer(r"--output(?:=|\s+)([^\s'\"`]+)", step.run):
            dirs.add(match.group(1).strip().strip("/\\"))
    return dirs


def _matches_dump_pattern(pattern: str, sample_dump_path: str) -> bool:
    normalized = pattern.replace("\\", "/").rstrip("/")
    if not normalized:
        return False
    if sample_dump_path.startswith(normalized + "/") or normalized == sample_dump_path:
        return True
    return fnmatch.fnmatchcase(sample_dump_path.casefold(), pattern.replace("\\", "/").casefold())


def find_unsafe_dump_artifact_uploads(workflow_text: str, workflow_name: str) -> list[str]:
    """Return policy violations for any actions/upload-artifact step that could upload .dmp dumps."""
    steps = _parse_workflow_steps(workflow_text)
    steps_by_job: dict[str, list[WorkflowStep]] = {}
    for step in steps:
        steps_by_job.setdefault(step.job, []).append(step)

    violations: list[str] = []
    for job, job_steps in steps_by_job.items():
        supervisor_dirs = _extract_supervisor_output_dirs(job_steps)
        job_uses_dumps = bool(supervisor_dirs) or any(
            "procdump" in step.run.casefold() or "qt_stall_stress_supervisor" in step.run for step in job_steps
        )
        for step in job_steps:
            if not step.uses.startswith("actions/upload-artifact"):
                continue
            step_label = f"{workflow_name}:{job}:{step.name or step.uses}"
            positive_paths = [p for p in step.with_paths if not p.startswith("!")]
            if not positive_paths:
                violations.append(f"{step_label} has no positive artifact upload paths")
                continue

            for entry in positive_paths:
                lower = entry.casefold()
                if ".dmp" in lower:
                    violations.append(f"{step_label} explicitly includes dump pattern {entry!r}")

            if not job_uses_dumps:
                continue

            sample_dumps = [f"{directory}/pytest-1234-hang.dmp" for directory in sorted(supervisor_dirs)] or [
                "pytest-1234-hang.dmp"
            ]
            for entry in positive_paths:
                normalized = entry.replace("\\", "/")
                suffix = Path(normalized).suffix.casefold()
                if normalized.endswith("/") or normalized.rstrip("/") in supervisor_dirs:
                    violations.append(f"{step_label} uploads unfiltered dump-capable directory {entry!r}")
                elif any(meta in normalized for meta in GLOB_META_CHARS):
                    violations.append(f"{step_label} uses wildcard {entry!r} in a dump-capable job")
                elif suffix not in SAFE_DIAGNOSTIC_EXTENSIONS:
                    violations.append(f"{step_label} uploads non-allowlisted entry {entry!r} in a dump-capable job")
                for sample_dump in sample_dumps:
                    if _matches_dump_pattern(entry, sample_dump):
                        violations.append(f"{step_label} path {entry!r} matches raw dump {sample_dump!r}")

    return violations


def test_all_github_workflows_block_raw_dump_uploads() -> None:
    workflow_files = sorted(list(WORKFLOWS_DIR.glob("*.yml")) + list(WORKFLOWS_DIR.glob("*.yaml")))
    names = {path.name for path in workflow_files}
    assert {"qt-stall-diagnostic.yml", "tests.yml"}.issubset(names)

    total_upload_steps = 0
    all_violations: list[str] = []
    for path in workflow_files:
        text = path.read_text(encoding="utf-8")
        steps = _parse_workflow_steps(text)
        upload_steps = [step for step in steps if step.uses.startswith("actions/upload-artifact")]
        assert upload_steps, f"Expected at least one actions/upload-artifact step in {path.name}"
        total_upload_steps += len(upload_steps)
        all_violations.extend(find_unsafe_dump_artifact_uploads(text, path.name))

    assert total_upload_steps >= 4
    assert not all_violations, "Unsafe GitHub Actions artifact upload(s) detected:\n" + "\n".join(all_violations)


def test_qt_stall_diagnostic_workflow_uses_explicit_allowlist_and_excludes_dmp() -> None:
    workflow_path = WORKFLOWS_DIR / "qt-stall-diagnostic.yml"
    text = workflow_path.read_text(encoding="utf-8")
    steps = _parse_workflow_steps(text)

    assert any("PROCDUMP_PATH" in step.run for step in steps), "Local ProcDump capture setup must remain intact"

    upload_steps = [step for step in steps if step.uses.startswith("actions/upload-artifact")]
    assert len(upload_steps) == 1
    upload_paths = upload_steps[0].with_paths
    positive_paths = [p for p in upload_paths if not p.startswith("!")]
    exclusion_paths = [p for p in upload_paths if p.startswith("!")]

    assert positive_paths == [
        "qt-stall-artifacts/manifest.json",
        "qt-stall-artifacts/progress.jsonl",
        "qt-stall-artifacts/pytest.stdout.log",
        "qt-stall-artifacts/pytest.stderr.log",
    ]
    assert any(pattern.casefold().endswith(".dmp") for pattern in exclusion_paths)


@pytest.mark.parametrize(
    ("bad_path_block", "expected_fragment"),
    [
        ("path: qt-stall-artifacts/", "unfiltered dump-capable directory"),
        ("path: qt-stall-artifacts", "unfiltered dump-capable directory"),
        ("path: qt-stall-artifacts/*", "uses wildcard"),
        ("path: qt-stall-artifacts/pytest-123-hang.dmp", "explicitly includes dump pattern"),
        ("path: |2\n            qt-stall-artifacts/", "unfiltered dump-capable directory"),
        ("path: >2\n            qt-stall-artifacts/", "unfiltered dump-capable directory"),
        ("path: |-2\n            qt-stall-artifacts/*.dmp", "explicitly includes dump pattern"),
    ],
)
def test_workflow_upload_validator_rejects_unfiltered_directories_and_dmp_globs(
    bad_path_block: str,
    expected_fragment: str,
) -> None:
    synthetic_workflow = f"""
name: Synthetic diagnostic
jobs:
  qt-stress:
    runs-on: windows-latest
    steps:
      - name: Run supervised native Qt stress
        run: python tools/qt_stall_stress_supervisor.py --output qt-stall-artifacts --cycles 1
      - name: Upload diagnostic evidence
        uses: actions/upload-artifact@v7.0.2
        with:
          name: diag
          {bad_path_block}
"""
    violations = find_unsafe_dump_artifact_uploads(synthetic_workflow, "synthetic.yml")
    assert violations, f"Validator failed to reject {bad_path_block!r}"
    assert any(expected_fragment in violation for violation in violations), violations

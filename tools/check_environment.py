"""CLI wrapper for read-only IOPanel environment diagnostics.

Delegates all diagnostic logic to ``logic.environment_diagnostics`` so
production UI and startup code never import from ``tools/``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from logic.environment_diagnostics import (
    CORE_DEPENDENCY_SPECS,
    KNOWN_BROKEN_PM5020_DLL_X64_SHA256,
    VERIFIED_PM5020_DLL_X64_SHA256,
    Check,
    CheckResult,
    Status,
    collect_diagnostics,
    default_config_path,
    render_report,
)

__all__ = [
    "CORE_DEPENDENCY_SPECS",
    "KNOWN_BROKEN_PM5020_DLL_X64_SHA256",
    "VERIFIED_PM5020_DLL_X64_SHA256",
    "Check",
    "CheckResult",
    "Status",
    "collect_diagnostics",
    "default_config_path",
    "main",
    "render_report",
]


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

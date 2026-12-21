"""Write a reproducible, machine-readable inventory and budget check for a PyInstaller folder."""

from __future__ import annotations

import argparse
import fnmatch
import io
import json
import math
import platform
import sys
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tools._common.env_meta import git_revision as _common_git_revision
from tools._common.env_meta import uv_lock_sha256
from tools._common.json_io import write_json
from tools._common.vmbpy_runtime import import_optional_module
from tools.packaging.smoke import verify_bundled_licenses

MIB = 1024 * 1024

REQUIRED_RUNTIME_BINARIES: tuple[str, ...] = (
    "opengl32sw.dll",
    "qwindows.dll",
    "qoffscreen.dll",
    "qsvg.dll",
    "Qt6Svg.dll",
    "Qt6OpenGLWidgets.dll",
)
REQUIRED_DYNAMIC_QT6_DLLS: tuple[str, ...] = (
    "Qt6Core.dll",
    "Qt6Gui.dll",
    "Qt6Widgets.dll",
)


def _pyinstaller_version() -> str | None:
    try:
        pyinstaller_mod = import_optional_module("PyInstaller")
    except ImportError:
        return None
    version_value = getattr(pyinstaller_mod, "__version__", None)
    return str(version_value) if version_value is not None else None


def classify(path: Path) -> str:
    parts = path.parts
    name = path.name.lower()

    if parts[0:2] == ("_internal", "PySide6"):
        if len(parts) > 2 and parts[2] == "plugins":
            return "Qt plugins"
        if len(parts) > 2 and parts[2] == "translations":
            return "Qt translations"
        return "Qt/PySide6"
    if name.startswith("python3") and path.suffix.lower() == ".dll":
        return "Python runtime"
    if name == "base_library.zip" or parts[:2] == ("_internal", "encodings"):
        return "Python standard library"
    if parts[:1] == ("_internal",) and parts[1:2] == ("cv2",):
        return "OpenCV"
    if parts[:1] == ("_internal",) and parts[1:2] in (("numpy",), ("numpy.libs",)):
        return "NumPy"
    if parts[:1] == ("_internal",) and parts[1:2] in (("scipy",), ("scipy.libs",)):
        return "SciPy"
    if parts[:1] == ("_internal",) and parts[1:2] == ("shiboken6",):
        return "Qt/PySide6"
    if path.suffix.lower() in (".dll", ".pyd", ".exe"):
        return "Other native binaries"
    return "Other files"


def git_revision(root: Path) -> str | None:
    return _common_git_revision(root)


def compute_deflated_zip_bytes(distribution: Path) -> int:
    """Deterministically measure deflated ZIP archive byte size for ``distribution``."""
    resolved = distribution.resolve()
    files = sorted(path for path in resolved.rglob("*") if path.is_file())
    with tempfile.TemporaryFile(prefix="iopanel-zip-budget-") as handle:
        with zipfile.ZipFile(handle, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
            for source in files:
                arcname = source.relative_to(resolved).as_posix()
                archive.write(source, arcname=arcname)
        handle.seek(0, io.SEEK_END)
        return int(handle.tell())


def build_inventory(distribution: Path, archive: Path | None = None) -> dict[str, object]:
    distribution = distribution.resolve()
    root = distribution.parent.parent
    files: list[dict[str, Any]] = []
    categories: defaultdict[str, int] = defaultdict(int)
    directories: defaultdict[str, int] = defaultdict(int)

    for source in sorted(path for path in distribution.rglob("*") if path.is_file()):
        relative = source.relative_to(distribution)
        size = source.stat().st_size
        files.append({"path": relative.as_posix(), "bytes": size})
        categories[classify(relative)] += size
        parent = relative.parent
        while parent != Path("."):
            directories[parent.as_posix()] += size
            parent = parent.parent

    lock_sha256 = uv_lock_sha256(root)
    archive_bytes = archive.stat().st_size if archive is not None else None
    return {
        "git_revision": git_revision(root),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "pyinstaller": _pyinstaller_version(),
        "uv_lock_sha256": lock_sha256,
        "distribution": distribution.name,
        "extracted_bytes": sum(int(item["bytes"]) for item in files),
        "archive_bytes": archive_bytes,
        "file_count": len(files),
        "categories_bytes": dict(sorted(categories.items())),
        "directories_bytes": dict(sorted(directories.items())),
        "largest_files": sorted(files, key=lambda item: (-int(item["bytes"]), str(item["path"])))[:50],
        "files": files,
    }


def _matches_forbidden_prefix(rel_path: str, prefix: str) -> bool:
    norm_prefix = prefix.replace("\\", "/").strip("/")
    if not norm_prefix:
        return False
    norm_rel = rel_path.replace("\\", "/").lstrip("/")
    if norm_rel == norm_prefix or norm_rel.startswith(f"{norm_prefix}/"):
        return True
    if not norm_prefix.startswith("_internal/") and norm_rel.startswith("_internal/"):
        inner = norm_rel.removeprefix("_internal/")
        return inner == norm_prefix or inner.startswith(f"{norm_prefix}/")
    return False


def _matches_forbidden_glob(rel_path: str, pattern: str) -> bool:
    norm_pattern = pattern.replace("\\", "/").strip()
    if not norm_pattern:
        return False
    norm_rel = rel_path.replace("\\", "/").lstrip("/")
    folded_pat = norm_pattern.casefold()
    if fnmatch.fnmatchcase(norm_rel.casefold(), folded_pat):
        return True
    if "/" not in norm_pattern and fnmatch.fnmatchcase(Path(norm_rel).name.casefold(), folded_pat):
        return True
    if not norm_pattern.startswith("_internal/") and norm_rel.startswith("_internal/"):
        inner = norm_rel.removeprefix("_internal/")
        return fnmatch.fnmatchcase(inner.casefold(), folded_pat)
    return False


def check_budget(
    distribution: Path,
    inventory: dict[str, object],
    *,
    archive: Path | None = None,
    max_extracted_mib: float | None = None,
    max_zip_mib: float | None = None,
    forbid_prefixes: Sequence[str] = (),
    forbid_globs: Sequence[str] = (),
) -> list[str]:
    """Validate size ceilings, forbidden paths/globs, runtime binaries, LGPL dynamic Qt6 DLLs, and licenses."""
    violations: list[str] = []
    raw_extracted = inventory.get("extracted_bytes")
    if not isinstance(raw_extracted, int):
        raise TypeError("Inventory missing integer 'extracted_bytes'")
    extracted_bytes = raw_extracted

    if max_extracted_mib is not None:
        if not math.isfinite(max_extracted_mib) or max_extracted_mib <= 0:
            raise ValueError(f"max_extracted_mib must be finite and positive, got {max_extracted_mib!r}")
        extracted_mib = extracted_bytes / MIB
        if extracted_bytes > max_extracted_mib * MIB:
            violations.append(
                f"Extracted size {extracted_mib:.2f} MiB ({extracted_bytes} B) exceeds "
                f"--max-extracted-mib {max_extracted_mib:g} MiB"
            )

    if max_zip_mib is not None:
        if not math.isfinite(max_zip_mib) or max_zip_mib <= 0:
            raise ValueError(f"max_zip_mib must be finite and positive, got {max_zip_mib!r}")
        if archive is not None:
            zip_bytes = archive.stat().st_size
            source_label = archive.name
        else:
            zip_bytes = compute_deflated_zip_bytes(distribution)
            source_label = "computed ZIP_DEFLATED"
        zip_mib = zip_bytes / MIB
        if zip_bytes > max_zip_mib * MIB:
            violations.append(
                f"ZIP size ({source_label}) {zip_mib:.2f} MiB ({zip_bytes} B) exceeds --max-zip-mib {max_zip_mib:g} MiB"
            )

    raw_files = inventory.get("files")
    if not isinstance(raw_files, list):
        raise TypeError("Inventory missing list 'files'")
    file_entries: list[tuple[str, int]] = [
        (str(entry["path"]), int(entry["bytes"])) for entry in raw_files if isinstance(entry, dict)
    ]

    for prefix in forbid_prefixes:
        hits = [rel for rel, _size in file_entries if _matches_forbidden_prefix(rel, prefix)]
        if hits:
            sample = ", ".join(hits[:5])
            suffix = f" (+{len(hits) - 5} more)" if len(hits) > 5 else ""
            violations.append(f"Forbidden prefix {prefix!r} matched {len(hits)} file(s): {sample}{suffix}")

    for pattern in forbid_globs:
        hits = [rel for rel, _size in file_entries if _matches_forbidden_glob(rel, pattern)]
        if hits:
            sample = ", ".join(hits[:5])
            suffix = f" (+{len(hits) - 5} more)" if len(hits) > 5 else ""
            violations.append(f"Forbidden glob {pattern!r} matched {len(hits)} file(s): {sample}{suffix}")

    present_nonempty_names = {Path(rel).name.casefold() for rel, size in file_entries if size > 0}
    for required_bin in (*REQUIRED_RUNTIME_BINARIES, *REQUIRED_DYNAMIC_QT6_DLLS):
        if required_bin.casefold() not in present_nonempty_names:
            violations.append(f"Missing required runtime/LGPL binary: {required_bin}")

    dynamic_qt6_dlls = [
        rel
        for rel, size in file_entries
        if size > 0 and Path(rel).name.casefold().startswith("qt6") and Path(rel).suffix.casefold() == ".dll"
    ]
    if not dynamic_qt6_dlls:
        violations.append("Missing dynamic Qt6*.dll libraries required for LGPL-3.0 relinkability")

    try:
        verify_bundled_licenses(distribution.resolve())
    except RuntimeError as exc:
        violations.append(str(exc))

    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("distribution", type=Path, help="PyInstaller one-folder output directory")
    parser.add_argument("--archive", type=Path, help="Optional compressed artifact to measure")
    parser.add_argument("--output", type=Path, help="Write JSON to this path instead of stdout")
    parser.add_argument(
        "--check-budget",
        action="store_true",
        help="Enforce size budgets, forbidden prefixes/globs, required runtime binaries, LGPL Qt6 DLLs, and licenses",
    )
    parser.add_argument("--max-extracted-mib", type=float, default=None, help="Maximum extracted folder size in MiB")
    parser.add_argument(
        "--max-zip-mib",
        type=float,
        default=None,
        help="Maximum ZIP archive size in MiB (computed via ZIP_DEFLATED if --archive is omitted)",
    )
    parser.add_argument(
        "--forbid-prefix",
        action="append",
        default=[],
        metavar="PREFIX",
        help="Repeatable relative path prefix that must not appear in the distribution",
    )
    parser.add_argument(
        "--forbid-glob",
        action="append",
        default=[],
        metavar="GLOB",
        help="Repeatable fnmatch glob pattern that must not match any bundled file",
    )
    args = parser.parse_args(argv)

    has_budget_opts = any(
        (
            args.max_extracted_mib is not None,
            args.max_zip_mib is not None,
            bool(args.forbid_prefix),
            bool(args.forbid_glob),
        )
    )
    if has_budget_opts and not args.check_budget:
        parser.error("--max-extracted-mib, --max-zip-mib, --forbid-prefix, and --forbid-glob require --check-budget")
    if args.max_extracted_mib is not None and (
        not math.isfinite(args.max_extracted_mib) or args.max_extracted_mib <= 0
    ):
        parser.error("--max-extracted-mib must be finite and positive")
    if args.max_zip_mib is not None and (not math.isfinite(args.max_zip_mib) or args.max_zip_mib <= 0):
        parser.error("--max-zip-mib must be finite and positive")

    inventory = build_inventory(args.distribution, args.archive)
    if args.output:
        write_json(args.output, inventory, indent=2, sort_keys=True)
    else:
        sys.stdout.write(json.dumps(inventory, indent=2, sort_keys=True) + "\n")

    if args.check_budget:
        violations = check_budget(
            args.distribution,
            inventory,
            archive=args.archive,
            max_extracted_mib=args.max_extracted_mib,
            max_zip_mib=args.max_zip_mib,
            forbid_prefixes=args.forbid_prefix,
            forbid_globs=args.forbid_glob,
        )
        if violations:
            print("PACKAGE_BUDGET_FAILED:", file=sys.stderr)
            for item in violations:
                print(f"  - {item}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

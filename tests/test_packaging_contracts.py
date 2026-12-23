"""Pure zero-Qt packaging, dependency manifest, PyInstaller spec, and frozen tooling contracts."""

from __future__ import annotations

import ast
import json
import re
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_lab_dependency_group_and_locked_pyside6_essentials() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["uv"]["default-groups"] == ["lab"]
    core_deps = [dep.lower() for dep in project["project"]["dependencies"]]
    assert "pyside6-essentials==6.12.0" in core_deps
    assert not any(
        dep.startswith(
            (
                "vmbpy",
                "matlabengine",
                "pyside6==",
                "pyside6-addons",
                "pyside6-pdf",
                "pyside6-webengine",
                "opencv-python-headless",
                "opencv-python",
            )
        )
        for dep in core_deps
    )
    lock_packages = {
        pkg["name"].lower(): pkg["version"]
        for pkg in tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8")).get("package", [])
    }
    assert lock_packages.get("pyside6-essentials") == "6.12.0"
    assert lock_packages.get("shiboken6") == "6.12.0"
    assert not (
        {
            "pyside6",
            "pyside6-addons",
            "pyside6-pdf",
            "pyside6-webengine",
            "opencv-python-headless",
            "opencv-python",
        }
        & set(lock_packages)
    )
    extras = project["project"].get("optional-dependencies", {})
    assert not extras, (
        f"Dev/lab dependencies belong in PEP 735 [dependency-groups], not optional-dependencies: {extras}"
    )
    groups = project["dependency-groups"]
    assert {"lab", "test", "lint", "typecheck", "packaging", "dev"}.issubset(groups)
    assert not any(req.lower().startswith("pytest-cov") for req in groups["test"])
    assert any(req.lower().startswith("pyinstaller") for req in groups["packaging"])
    assert {"include-group": "lint"} in groups["dev"]
    assert any(isinstance(req, str) and req.lower().startswith("prek") for req in groups["dev"])
    lab = groups["lab"]
    assert any(req.lower().startswith("vmbpy") for req in lab)
    assert any(req.lower().startswith("matlabengine") for req in lab)
    assert all("sys_platform == 'win32'" in req and "platform_machine == 'AMD64'" in req for req in lab)


def test_inventory_frozen_classification_and_build_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.packaging import inventory

    for rel_path, expected in (
        ("_internal/encodings/utf_8.pyc", "Python standard library"),
        ("_internal/base_library.zip", "Python standard library"),
        ("_internal/PySide6/Qt6Core.dll", "Qt/PySide6"),
        ("_internal/PySide6/plugins/platforms/qwindows.dll", "Qt plugins"),
        ("_internal/PySide6/translations/qt_en.qm", "Qt translations"),
        ("_internal/shiboken6/shiboken6.pyd", "Qt/PySide6"),
        ("_internal/cv2/cv2.pyd", "OpenCV"),
        ("_internal/numpy/core.pyd", "NumPy"),
        ("_internal/scipy/io.pyd", "SciPy"),
        ("python312.dll", "Python runtime"),
        ("IOPanel.exe", "Other native binaries"),
        ("README.txt", "Other files"),
    ):
        assert inventory.classify(Path(rel_path)) == expected

    monkeypatch.setattr(inventory, "git_revision", lambda _root: None)
    dist = tmp_path / "dist" / "IOPanel"
    for rel, payload in (
        ("_internal/encodings/utf_8.pyc", b"0123456789"),
        ("_internal/PySide6/Qt6Core.dll", b"abcdefghij12345"),
    ):
        target = dist / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    report = inventory.build_inventory(dist)
    assert report["file_count"] == 2 and report["extracted_bytes"] == 25
    assert report["categories_bytes"] == {"Python standard library": 10, "Qt/PySide6": 15}


def _build_compliant_test_bundle(root: Path, *, payload_bytes: bytes = b"") -> Path:
    from tools.packaging import inventory

    dist = root / "dist" / "IOPanel"
    license_payloads = {
        "LICENSE": "MIT License\nCopyright 2026 IOPanel Contributors\n",
        "THIRD_PARTY_NOTICES.md": "PySide6 LGPL-3.0 SciPy Geist\n",
        "licenses/OFL.txt": "SIL OPEN FONT LICENSE Version 1.1\n",
        "licenses/LGPL-3.0.txt": "GNU LESSER GENERAL PUBLIC LICENSE Version 3\n",
        "licenses/GPL-3.0.txt": "GNU GENERAL PUBLIC LICENSE Version 3\n",
    }
    for rel, text in license_payloads.items():
        target = dist / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    runtime_paths = (
        "_internal/PySide6/opengl32sw.dll",
        "_internal/PySide6/Qt6Core.dll",
        "_internal/PySide6/Qt6Gui.dll",
        "_internal/PySide6/Qt6Widgets.dll",
        "_internal/PySide6/Qt6Svg.dll",
        "_internal/PySide6/Qt6OpenGLWidgets.dll",
        "_internal/PySide6/plugins/platforms/qwindows.dll",
        "_internal/PySide6/plugins/platforms/qoffscreen.dll",
        "_internal/PySide6/plugins/imageformats/qsvg.dll",
    )
    assert {Path(p).name for p in runtime_paths} == {
        *inventory.REQUIRED_RUNTIME_BINARIES,
        *inventory.REQUIRED_DYNAMIC_QT6_DLLS,
    }
    for rel in runtime_paths:
        target = dist / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"DLL-STUB")

    if payload_bytes:
        extra = dist / "_internal" / "payload.bin"
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_bytes(payload_bytes)
    return dist


def test_inventory_check_budget_sizes_zip_forbidden_and_compliance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import hashlib
    import zipfile

    from tools.packaging import inventory, smoke

    monkeypatch.setattr(inventory, "git_revision", lambda _root: None)

    # Deterministic incompressible payload (~64 KiB) for reliable deflated ZIP sizing.
    incompressible = b"".join(hashlib.sha256(f"chunk-{i}".encode()).digest() for i in range(2048))
    dist = _build_compliant_test_bundle(tmp_path / "ok", payload_bytes=incompressible)
    out_json = tmp_path / "inventory.json"

    # 1. Compliant bundle within extracted and computed-ZIP budgets exits 0 and writes full schema.
    computed_zip = inventory.compute_deflated_zip_bytes(dist)
    assert computed_zip == inventory.compute_deflated_zip_bytes(dist)
    assert computed_zip > 50_000
    assert (
        inventory.main(
            [
                str(dist),
                "--output",
                str(out_json),
                "--check-budget",
                "--max-extracted-mib",
                "1.0",
                "--max-zip-mib",
                "1.0",
            ]
        )
        == 0
    )
    saved = json.loads(out_json.read_text(encoding="utf-8"))
    for key in (
        "git_revision",
        "python",
        "platform",
        "pyinstaller",
        "uv_lock_sha256",
        "distribution",
        "extracted_bytes",
        "archive_bytes",
        "file_count",
        "categories_bytes",
        "directories_bytes",
        "largest_files",
        "files",
    ):
        assert key in saved
    assert saved["archive_bytes"] is None

    # 2. Extracted size over budget fails with exit 1 and clear stderr summary.
    capsys.readouterr()
    assert (
        inventory.main(
            [
                str(dist),
                "--output",
                str(out_json),
                "--check-budget",
                "--max-extracted-mib",
                "0.01",
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "PACKAGE_BUDGET_FAILED" in err and "--max-extracted-mib" in err

    # 3. Computed deflated ZIP over budget fails when --archive is omitted; explicit --archive also checked.
    assert (
        inventory.main(
            [
                str(dist),
                "--output",
                str(out_json),
                "--check-budget",
                "--max-zip-mib",
                "0.01",
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "PACKAGE_BUDGET_FAILED" in err and "computed ZIP_DEFLATED" in err and "--max-zip-mib" in err

    archive_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(p for p in dist.rglob("*") if p.is_file()):
            zf.write(file_path, arcname=file_path.relative_to(dist).as_posix())
    assert archive_path.stat().st_size == computed_zip
    assert (
        inventory.main(
            [
                str(dist),
                "--archive",
                str(archive_path),
                "--output",
                str(out_json),
                "--check-budget",
                "--max-zip-mib",
                "1.0",
            ]
        )
        == 0
    )
    assert (
        inventory.main(
            [
                str(dist),
                "--archive",
                str(archive_path),
                "--output",
                str(out_json),
                "--check-budget",
                "--max-zip-mib",
                "0.01",
            ]
        )
        == 1
    )
    assert "bundle.zip" in capsys.readouterr().err

    # 4. Forbidden prefixes (both raw and _internal-stripped) and globs fail cleanly.
    bad_blas = dist / "_internal" / "scipy.libs" / "libscipy_openblas.dll"
    bad_blas.parent.mkdir(parents=True, exist_ok=True)
    bad_blas.write_bytes(b"BLAS")
    bad_fmm = dist / "_internal" / "scipy" / "io" / "_fast_matrix_market" / "_fmm_core.cp312-win_amd64.pyd"
    bad_fmm.parent.mkdir(parents=True, exist_ok=True)
    bad_fmm.write_bytes(b"FMM")

    for prefix in ("scipy.libs", "_internal/scipy.libs"):
        assert (
            inventory.main(
                [
                    str(dist),
                    "--output",
                    str(out_json),
                    "--check-budget",
                    "--forbid-prefix",
                    prefix,
                ]
            )
            == 1
        )
        assert prefix in capsys.readouterr().err

    for pattern in ("*_fmm_core*", "scipy/io/*/*.pyd"):
        assert (
            inventory.main(
                [
                    str(dist),
                    "--output",
                    str(out_json),
                    "--check-budget",
                    "--forbid-glob",
                    pattern,
                ]
            )
            == 1
        )
        assert pattern in capsys.readouterr().err

    # 5. Missing required runtime/LGPL binary or any of the 5 compliance license files fails --check-budget.
    clean_dist = _build_compliant_test_bundle(tmp_path / "compliance")
    for rel_to_remove, expected_token in (
        ("_internal/PySide6/opengl32sw.dll", "opengl32sw.dll"),
        ("_internal/PySide6/plugins/platforms/qwindows.dll", "qwindows.dll"),
        ("_internal/PySide6/plugins/platforms/qoffscreen.dll", "qoffscreen.dll"),
        ("_internal/PySide6/plugins/imageformats/qsvg.dll", "qsvg.dll"),
        ("_internal/PySide6/Qt6Svg.dll", "Qt6Svg.dll"),
        ("_internal/PySide6/Qt6OpenGLWidgets.dll", "Qt6OpenGLWidgets.dll"),
        ("_internal/PySide6/Qt6Core.dll", "Qt6Core.dll"),
        *((lic_rel, lic_rel) for lic_rel, _tokens in smoke.REQUIRED_BUNDLE_LICENSE_FILES),
    ):
        target = clean_dist / rel_to_remove
        backup = target.read_bytes()
        target.unlink()
        try:
            assert inventory.main([str(clean_dist), "--output", str(out_json), "--check-budget"]) == 1
            err_msg = capsys.readouterr().err
            assert "PACKAGE_BUDGET_FAILED" in err_msg and expected_token in err_msg
        finally:
            target.write_bytes(backup)

    # 6. Budget flags without --check-budget fail argument parsing (exit 2).
    with pytest.raises(SystemExit) as exc:
        inventory.main([str(clean_dist), "--max-extracted-mib", "155"])
    assert exc.value.code == 2


def test_inventory_check_budget_allows_numpy_openblas_and_rejects_scipy_openblas_and_cv2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools.packaging import inventory

    monkeypatch.setattr(inventory, "git_revision", lambda _root: None)
    forbid_prefixes = ("_internal/cv2/", "_internal/scipy.libs/")
    forbid_globs = ("_internal/scipy.libs/*libscipy_openblas*.dll",)

    dist = _build_compliant_test_bundle(tmp_path / "openblas_scope")
    numpy_blas = dist / "_internal" / "numpy.libs" / "libscipy_openblas64_abc.dll"
    numpy_blas.parent.mkdir(parents=True, exist_ok=True)
    numpy_blas.write_bytes(b"NUMPY-OPENBLAS")

    # 1. NumPy's required OpenBLAS DLL under _internal/numpy.libs/ is allowed.
    allowed_violations = inventory.check_budget(
        dist,
        inventory.build_inventory(dist),
        forbid_prefixes=forbid_prefixes,
        forbid_globs=forbid_globs,
    )
    assert allowed_violations == []

    # 2. Duplicate SciPy OpenBLAS DLL under _internal/scipy.libs/ is rejected by both prefix and glob.
    scipy_blas = dist / "_internal" / "scipy.libs" / "libscipy_openblas64_xyz.dll"
    scipy_blas.parent.mkdir(parents=True, exist_ok=True)
    scipy_blas.write_bytes(b"SCIPY-OPENBLAS")
    try:
        scipy_violations = inventory.check_budget(
            dist,
            inventory.build_inventory(dist),
            forbid_prefixes=forbid_prefixes,
            forbid_globs=forbid_globs,
        )
        assert any(
            "Forbidden prefix '_internal/scipy.libs/'" in v and "libscipy_openblas64_xyz.dll" in v
            for v in scipy_violations
        )
        assert any(
            "Forbidden glob '_internal/scipy.libs/*libscipy_openblas*.dll'" in v and "libscipy_openblas64_xyz.dll" in v
            for v in scipy_violations
        )
        assert not any("numpy.libs" in v for v in scipy_violations)
    finally:
        scipy_blas.unlink()

    # 3. Bundled OpenCV extension under _internal/cv2/ is rejected.
    cv2_pyd = dist / "_internal" / "cv2" / "cv2.pyd"
    cv2_pyd.parent.mkdir(parents=True, exist_ok=True)
    cv2_pyd.write_bytes(b"CV2")
    try:
        cv2_violations = inventory.check_budget(
            dist,
            inventory.build_inventory(dist),
            forbid_prefixes=forbid_prefixes,
            forbid_globs=forbid_globs,
        )
        assert any("Forbidden prefix '_internal/cv2/'" in v and "_internal/cv2/cv2.pyd" in v for v in cv2_violations)
        assert not any("numpy.libs" in v for v in cv2_violations)
    finally:
        cv2_pyd.unlink()


def test_canonical_cli_router_targets_resolve_and_legacy_shims_are_retired() -> None:
    import importlib

    from tools.__main__ import GROUP_TARGETS

    expected_targets = {
        ("perf", "baseline"): ("tools.benchmarks.baseline", ("capture", "compare_reports", "main")),
        ("frozen", "smoke"): ("tools.packaging.smoke", ("run_smoke", "verify_bundled_licenses", "main")),
        ("frozen", "smoke-opengl"): ("tools.packaging.smoke_opengl", ("run_smoke", "main")),
        ("frozen", "inventory"): ("tools.packaging.inventory", ("build_inventory", "check_budget", "main")),
        ("frozen", "startup"): ("tools.packaging.measure_startup", ("measure", "main")),
    }
    for (group, subcommand), (expected_mod, expected_attrs) in expected_targets.items():
        _summary, subcommands = GROUP_TARGETS[group]
        target = subcommands[subcommand]
        assert target.module == expected_mod
        module = importlib.import_module(target.module)
        for attr in expected_attrs:
            assert callable(getattr(module, attr)), f"{expected_mod}.{attr} must be callable"

    for retired_shim in (
        "tools/performance_baseline.py",
        "tools/smoke_frozen.py",
        "tools/smoke_frozen_opengl.py",
        "tools/inventory_frozen.py",
        "tools/measure_frozen_startup.py",
    ):
        assert not (ROOT / retired_shim).exists(), f"Legacy shim should remain retired: {retired_shim}"


def test_measure_frozen_startup_guards_and_timeouts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.packaging import measure_startup as measure_frozen_startup

    fake_exe = tmp_path / "IOPanel.exe"
    fake_exe.write_bytes(b"")
    killed: list[bool] = []
    mode_log = {"mode": "fast"}

    class FakeProcess:
        def __init__(self, args, **_kwargs):
            if mode_log["mode"] == "hang":
                self.returncode = None
                return
            log_file = Path(args[args.index("--log-file") + 1])
            log_file.parent.mkdir(parents=True, exist_ok=True)
            content = (
                f"{measure_frozen_startup.READY_MARKER}\n{measure_frozen_startup.EXIT_MARKER}\n"
                if mode_log["mode"] == "fast"
                else f"{measure_frozen_startup.EXIT_MARKER}\n"
            )
            log_file.write_text(content, encoding="utf-8")
            self.returncode = 0

        def poll(self):
            return self.returncode

        def kill(self):
            if mode_log["mode"] != "hang":
                raise AssertionError("fast-exiting process should not be killed")
            killed.append(True)
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    now = [0.0]
    monkeypatch.setattr(measure_frozen_startup.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(measure_frozen_startup.time, "perf_counter", lambda: now[0])
    monkeypatch.setattr(measure_frozen_startup.time, "sleep", lambda dt: now.__setitem__(0, now[0] + dt))

    fast_report = measure_frozen_startup.measure(fake_exe, runs=2, root=tmp_path, timeout_seconds=5.0)
    runs = fast_report["runs"]
    assert isinstance(runs, list) and len(runs) == 2 and all(item["ready_seconds"] >= 0.0 for item in runs)

    mode_log["mode"] = "hang"
    with pytest.raises(TimeoutError, match="timed out"):
        measure_frozen_startup.measure(fake_exe, runs=1, root=tmp_path, timeout_seconds=0.02)
    assert killed == [True]

    mode_log["mode"] = "missing_ready"
    with pytest.raises(RuntimeError, match="missed startup or shutdown evidence"):
        measure_frozen_startup.measure(fake_exe, runs=1, root=tmp_path, timeout_seconds=5.0)

    for bad_timeout in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="timeout_seconds"):
            measure_frozen_startup.measure(fake_exe, runs=1, root=tmp_path, timeout_seconds=bad_timeout)


def test_license_and_third_party_notices_compliance_files() -> None:
    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text and "[2025]" not in license_text and "[Simone Ferraresi]" not in license_text

    notices_text = (ROOT / "packaging" / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for token in (
        "PySide6",
        "LGPL-3.0",
        "SciPy",
        "OpenBLAS",
        "PyQtGraph",
        "PySerial",
        "PyOpenGL",
        "PyVISA",
        "Geist",
        "SIL Open Font License 1.1",
    ):
        assert token in notices_text, token
    assert "OpenCV" not in notices_text and "opencv-python" not in notices_text.lower()

    ofl_text = (ROOT / "packaging" / "licenses" / "OFL.txt").read_text(encoding="utf-8")
    lgpl_text = (ROOT / "packaging" / "licenses" / "LGPL-3.0.txt").read_text(encoding="utf-8")
    gpl_text = (ROOT / "packaging" / "licenses" / "GPL-3.0.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE Version 1.1" in ofl_text
    assert "GNU LESSER GENERAL PUBLIC LICENSE" in lgpl_text and "Version 3, 29 June 2007" in lgpl_text
    assert "GNU GENERAL PUBLIC LICENSE" in gpl_text and "Version 3, 29 June 2007" in gpl_text
    assert (ROOT / "packaging" / "icons" / "windows" / "optical_burst.ico").is_file()


def test_pyinstaller_spec_contract_tomllib_deps_and_pruning_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec_path = ROOT / "packaging" / "IOPanel.spec"
    spec_source = spec_path.read_text(encoding="utf-8")
    ast.parse(spec_source, filename=str(spec_path))

    manifest = json.loads(
        (ROOT / "docs" / "packaging" / "windows-package-candidate-397e4eb.json").read_text(encoding="utf-8")
    )
    manifest_entries = [
        (entry["path"].removeprefix("_internal/"), entry["path"], "BINARY")
        for entry in manifest["files"]
        if entry["path"].startswith("_internal/")
    ]

    recorded: dict[str, object] = {}
    copied_metadata: list[str] = []
    collected_submodules: list[tuple[str, list[str]]] = []

    class FakeTOC(list):
        pass

    class FakeAnalysis:
        def __init__(self, scripts, **kwargs):
            recorded["scripts"] = scripts
            recorded["analysis_kwargs"] = kwargs
            self.scripts = list(scripts)
            self.pure = []
            self.binaries = FakeTOC(manifest_entries)
            self.datas = FakeTOC([(p, p, "DATA") for p, _, _ in manifest_entries] + list(kwargs["datas"]))

    def fake_collect_submodules(pkg: str, filter=None):
        candidates = [
            "pyvisa",
            "pyvisa.ctwrapper",
            "pyvisa.ctwrapper.highlevel",
            "pyvisa.resources",
            "pyvisa.resources.gpib",
            "pyvisa.testsuite",
            "pyvisa.testsuite.test_highlevel",
        ]
        result = [name for name in candidates if filter is None or filter(name)]
        collected_submodules.append((pkg, result))
        return result

    def fake_copy_metadata(dist_name: str):
        copied_metadata.append(dist_name)
        return [(f"{dist_name}.dist-info", f"{dist_name}.dist-info")]

    fake_pyi = ModuleType("PyInstaller")
    fake_building = ModuleType("PyInstaller.building")
    fake_datastruct = ModuleType("PyInstaller.building.datastruct")
    fake_datastruct.TOC = FakeTOC  # type: ignore[attr-defined]
    fake_utils = ModuleType("PyInstaller.utils")
    fake_hooks = ModuleType("PyInstaller.utils.hooks")
    fake_hooks.collect_submodules = fake_collect_submodules  # type: ignore[attr-defined]
    fake_hooks.copy_metadata = fake_copy_metadata  # type: ignore[attr-defined]
    fake_win32 = ModuleType("PyInstaller.utils.win32")
    fake_versioninfo = ModuleType("PyInstaller.utils.win32.versioninfo")
    fake_versioninfo.FixedFileInfo = lambda **kw: SimpleNamespace(**kw)  # type: ignore[attr-defined]
    fake_versioninfo.StringStruct = lambda k, v: (k, v)  # type: ignore[attr-defined]
    fake_versioninfo.StringTable = lambda lang, structs: SimpleNamespace(lang=lang, structs=dict(structs))  # type: ignore[attr-defined]
    fake_versioninfo.StringFileInfo = lambda tables: SimpleNamespace(tables=tables)  # type: ignore[attr-defined]
    fake_versioninfo.VarStruct = lambda k, v: (k, v)  # type: ignore[attr-defined]
    fake_versioninfo.VarFileInfo = lambda structs: SimpleNamespace(structs=structs)  # type: ignore[attr-defined]
    fake_versioninfo.VSVersionInfo = lambda **kw: SimpleNamespace(**kw)  # type: ignore[attr-defined]
    for mod_name, mod in (
        ("PyInstaller", fake_pyi),
        ("PyInstaller.building", fake_building),
        ("PyInstaller.building.datastruct", fake_datastruct),
        ("PyInstaller.utils", fake_utils),
        ("PyInstaller.utils.hooks", fake_hooks),
        ("PyInstaller.utils.win32", fake_win32),
        ("PyInstaller.utils.win32.versioninfo", fake_versioninfo),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod)

    dist_base = tmp_path / "dist"
    namespace: dict[str, object] = {
        "SPECPATH": str(spec_path.parent),
        "DISTPATH": str(dist_base),
        "Analysis": FakeAnalysis,
        "PYZ": lambda pure: ("PYZ", pure),
        "EXE": lambda *args, **kwargs: (recorded.__setitem__("exe_kwargs", kwargs), ("EXE", args, kwargs))[1],
        "COLLECT": lambda *args, **kwargs: SimpleNamespace(name=str(dist_base / kwargs["name"])),
    }
    exec(compile(spec_source, str(spec_path), "exec"), namespace)  # noqa: S102

    # 1. Hidden imports reference logic.environment_diagnostics (never tools.*), PyVISA without testsuite, no resources_rc.
    analysis_kwargs = recorded["analysis_kwargs"]
    assert isinstance(analysis_kwargs, dict)
    assert "logic.environment_diagnostics" in analysis_kwargs["hiddenimports"]
    assert "tools.check_environment" not in analysis_kwargs["hiddenimports"]
    assert "resources.resources_rc" not in analysis_kwargs["hiddenimports"]
    assert collected_submodules and collected_submodules[0][0] == "pyvisa"
    assert "pyvisa.ctwrapper" in collected_submodules[0][1]
    assert "pyvisa.resources.gpib" in collected_submodules[0][1]
    assert not any(name.startswith("pyvisa.testsuite") for name in collected_submodules[0][1])

    # 1b. All 37 active runtime assets (21 SVGs, 14 app PNGs, 2 Geist TTFs) are bundled under resources/.
    packaged_resources: dict[str, Path] = {}
    for src, dest in analysis_kwargs["datas"]:
        if dest == "resources" or dest.startswith("resources/"):
            src_path = Path(src)
            assert src_path.is_file(), f"Missing packaged resource source: {src_path}"
            packaged_resources[f"{dest}/{src_path.name}"] = src_path

    expected_svgs = {
        f"resources/icons/{path.name}" for path in (ROOT / "resources" / "icons").glob("*.svg") if path.is_file()
    }
    expected_pngs = {
        f"resources/icons/app/{icon_id}/{size}.png"
        for icon_id in ("optical_burst", "prism_spectrum")
        for size in (16, 24, 32, 48, 64, 128, 256)
    }
    expected_fonts = {
        "resources/fonts/Geist-Variable.ttf",
        "resources/fonts/GeistMono-Variable.ttf",
    }
    assert len(expected_svgs) == 21
    assert len(expected_svgs | expected_pngs | expected_fonts) == 37
    assert set(packaged_resources) == expected_svgs | expected_pngs | expected_fonts
    for forbidden_rel in (
        "resources/fonts/OFL.txt",
        "resources/icons/chevron-down.svg",
        "resources/icons/radio-checked.svg",
    ):
        assert forbidden_rel not in packaged_resources, forbidden_rel

    # 1c. Safe SciPy 18-subpackage excludes (never excluding eager scipy.io.* submodules) and 7-.pyd allowlist.
    expected_scipy_excludes = (
        "scipy.stats",
        "scipy.special",
        "scipy.optimize",
        "scipy.linalg",
        "scipy.spatial",
        "scipy.signal",
        "scipy.ndimage",
        "scipy.interpolate",
        "scipy.integrate",
        "scipy.fft",
        "scipy.fftpack",
        "scipy.cluster",
        "scipy.odr",
        "scipy.datasets",
        "scipy.differentiate",
        "scipy.constants",
        "scipy.sparse.linalg",
        "scipy.sparse.csgraph",
    )
    assert len(expected_scipy_excludes) == 18
    assert namespace["SCIPY_SAFE_EXCLUDES"] == expected_scipy_excludes
    spec_excludes = set(analysis_kwargs["excludes"])
    assert "cv2" in spec_excludes
    assert {"tkinter", "_tkinter", "OpenGL.Tk"} <= spec_excludes
    assert set(expected_scipy_excludes) <= spec_excludes
    for eager_scipy_io_mod in (
        "scipy.io",
        "scipy.io.matlab",
        "scipy.io.arff",
        "scipy.io.harwell_boeing",
        "scipy.io.idl",
        "scipy.io.mmio",
        "scipy.io.netcdf",
        "scipy.io.wavfile",
    ):
        assert eager_scipy_io_mod not in spec_excludes, f"Must never exclude {eager_scipy_io_mod}"

    expected_scipy_pyd_prefixes = (
        "_cyutility",
        "_ccallback_c",
        "_mio5_utils",
        "_mio_utils",
        "_streams",
        "_csparsetools",
        "_sparsetools",
    )
    assert namespace["ALLOWED_SCIPY_PYD_PREFIXES"] == expected_scipy_pyd_prefixes

    # 2. tomllib-derived CORE_DISTRIBUTIONS matches pyproject.toml [project.dependencies] exactly.
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected_dist_tuple = tuple(
        re.split(r"[=<>!~\s]", dep, maxsplit=1)[0] for dep in pyproject["project"]["dependencies"]
    )
    assert namespace["CORE_DISTRIBUTIONS"] == expected_dist_tuple
    assert {name.lower() for name in expected_dist_tuple} <= {name.lower() for name in copied_metadata}

    # 3. EXE icon, Windows VSVersionInfo metadata, app.py version parity, and --onedir dynamic linking preserved.
    exe_kwargs = recorded["exe_kwargs"]
    assert isinstance(exe_kwargs, dict)
    assert exe_kwargs["exclude_binaries"] is True
    assert Path(exe_kwargs["icon"]) == ROOT / "packaging" / "icons" / "windows" / "optical_burst.ico"

    expected_version = pyproject["project"]["version"]
    app_tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"), filename="app.py")
    app_version_values = [
        stmt.value.value
        for stmt in app_tree.body
        if isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == "APP_VERSION"
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    ]
    assert app_version_values == [expected_version], (
        f"app.py APP_VERSION {app_version_values!r} drifted from pyproject.toml {expected_version!r}"
    )

    version_info = exe_kwargs["version"]
    major, minor, patch = (int(part) for part in expected_version.split(".")[:3])
    assert version_info.ffi.filevers == (major, minor, patch, 0)
    assert version_info.ffi.prodvers == (major, minor, patch, 0)
    string_table = version_info.kids[0].tables[0].structs
    assert string_table["ProductName"] == "IOPanel"
    assert string_table["OriginalFilename"] == "IOPanel.exe"
    assert string_table["ProductVersion"] == expected_version
    assert string_table["FileVersion"] == f"{major}.{minor}.{patch}.0"

    # 4. Compliance files (including packaging/licenses/OFL.txt) copied to top-level dist/IOPanel/.
    dist_root = dist_base / "IOPanel"
    from tools.packaging import smoke as smoke_frozen

    smoke_frozen.verify_bundled_licenses(dist_root)

    # 5. Pruning removes >= 90 MiB of unused Qt DLLs/imageformats/plugins, non-English .qm,
    #    32-bit OpenGL DLLs, SciPy OpenBLAS + unused .pyd extensions, and pyqtgraph peegee icons
    #    while preserving every required Qt6/OpenGL/SVG binary and the 7 required SciPy extensions.
    keep_binary = namespace["_keep_binary"]
    keep_data = namespace["_keep_data"]
    assert callable(keep_binary) and callable(keep_data)
    pruned_bytes = 0
    kept_paths: set[str] = set()
    pruned_paths: set[str] = set()
    for entry in manifest["files"]:
        rel = entry["path"].removeprefix("_internal/")
        if keep_binary(rel) and keep_data(rel):
            kept_paths.add(rel)
        else:
            pruned_paths.add(rel)
            pruned_bytes += int(entry["bytes"])

    required_scipy_pyds = {
        "scipy/_cyutility.cp312-win_amd64.pyd",
        "scipy/_lib/_ccallback_c.cp312-win_amd64.pyd",
        "scipy/io/matlab/_mio5_utils.cp312-win_amd64.pyd",
        "scipy/io/matlab/_mio_utils.cp312-win_amd64.pyd",
        "scipy/io/matlab/_streams.cp312-win_amd64.pyd",
        "scipy/sparse/_csparsetools.cp312-win_amd64.pyd",
        "scipy/sparse/_sparsetools.cp312-win_amd64.pyd",
    }
    for required_keep in (
        "PySide6/Qt6Core.dll",
        "PySide6/Qt6Gui.dll",
        "PySide6/Qt6Widgets.dll",
        "PySide6/Qt6OpenGL.dll",
        "PySide6/Qt6OpenGLWidgets.dll",
        "PySide6/Qt6Svg.dll",
        "PySide6/opengl32sw.dll",
        "PySide6/plugins/iconengines/qsvgicon.dll",
        "PySide6/plugins/imageformats/qico.dll",
        "PySide6/plugins/imageformats/qjpeg.dll",
        "PySide6/plugins/imageformats/qsvg.dll",
        "PySide6/plugins/platforms/qwindows.dll",
        "PySide6/plugins/platforms/qoffscreen.dll",
        "PySide6/translations/qtbase_en.qm",
        "OpenGL/DLLS/freeglut64.vc14.dll",
        "OpenGL/DLLS/gle64.vc14.dll",
        *sorted(required_scipy_pyds),
    ):
        assert required_keep in kept_paths, f"Required runtime file was pruned: {required_keep}"

    kept_scipy_native = {
        rel
        for rel in kept_paths
        if (rel.lower().startswith("scipy/") or "/scipy/" in rel.lower()) and rel.lower().endswith((".pyd", ".dll"))
    }
    assert kept_scipy_native == required_scipy_pyds
    assert not any(rel.lower().startswith("scipy.libs/") or "/scipy.libs/" in rel.lower() for rel in kept_paths)
    assert not any("pyqtgraph/icons/peegee/" in rel.lower() for rel in kept_paths)

    for expected_pruned in (
        "PySide6/Qt6Quick.dll",
        "PySide6/Qt6Qml.dll",
        "PySide6/Qt6Pdf.dll",
        "PySide6/Qt6Test.dll",
        "PySide6/Qt6Network.dll",
        "PySide6/Qt6VirtualKeyboard.dll",
        "PySide6/plugins/imageformats/qpdf.dll",
        "PySide6/plugins/imageformats/qgif.dll",
        "PySide6/plugins/imageformats/qicns.dll",
        "PySide6/plugins/imageformats/qtga.dll",
        "PySide6/plugins/imageformats/qtiff.dll",
        "PySide6/plugins/imageformats/qwbmp.dll",
        "PySide6/plugins/imageformats/qwebp.dll",
        "PySide6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
        "PySide6/plugins/generic/qtuiotouchplugin.dll",
        "PySide6/translations/qtbase_de.qm",
        "OpenGL/DLLS/freeglut32.vc14.dll",
        "OpenGL/DLLS/gle32.vc14.dll",
        "scipy.libs/libscipy_openblas-197ee2fc9b4d071f7e048078cac74115.dll",
        "scipy/io/_fast_matrix_market/_fmm_core.cp312-win_amd64.pyd",
        "scipy/linalg/_batched_linalg.cp312-win_amd64.pyd",
        "scipy/linalg/_fblas.cp312-win_amd64.pyd",
        "pyqtgraph/icons/peegee/peegee.svg",
        "pyqtgraph/icons/peegee/peegee_512px@2x.png",
    ):
        assert expected_pruned in pruned_paths, f"Expected bloat file was not pruned: {expected_pruned}"

    # 5b. Non-binary SciPy metadata/data files stay intact; nested scipy.libs/ paths are always dropped.
    assert keep_binary("scipy-1.18.1.dist-info/METADATA") is True
    assert keep_binary("scipy/io/matlab/tests/data/sample.mat") is True
    assert keep_binary("_internal/scipy.libs/libscipy_openblas.dll") is False
    assert keep_binary("_internal/scipy/linalg/_fblas.cp312-win_amd64.pyd") is False

    assert pruned_bytes >= 90 * 1024 * 1024, f"Expected >= 90 MiB pruned, got {pruned_bytes}"


def test_smoke_frozen_license_guard_and_opengl_require_rendered_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools.packaging import smoke as smoke_frozen
    from tools.packaging import smoke_opengl as smoke_frozen_opengl

    assert "SMOKE_PYVISA_OK modules=pyvisa.ctwrapper,pyvisa.resources.gpib" in smoke_frozen.REQUIRED_LOG_MARKERS
    assert "SMOKE_DIAGNOSTICS_OK" in smoke_frozen.REQUIRED_LOG_MARKERS
    assert "misconfigured=0" in smoke_frozen.REQUIRED_LOG_MARKERS
    assert "SMOKE_SCIPY_IO_OK formats=mat4,mat5,miUTF32" in smoke_frozen.REQUIRED_LOG_MARKERS

    pkg_workflow = (ROOT / ".github" / "workflows" / "windows-package.yml").read_text(encoding="utf-8")
    assert (
        "uv run --no-sync python -m tools frozen inventory dist/IOPanel --check-budget "
        "--max-extracted-mib 155 --max-zip-mib 62 "
        "--forbid-prefix _internal/cv2/ --forbid-prefix _internal/scipy.libs/ "
        '--forbid-glob "_internal/scipy.libs/*libscipy_openblas*.dll"' in pkg_workflow
    )

    broken_dist = tmp_path / "broken-dist"
    broken_dist.mkdir()
    with pytest.raises(RuntimeError, match="missing LICENSE"):
        smoke_frozen.verify_bundled_licenses(broken_dist)

    fake_exe = tmp_path / "dist" / "IOPanel.exe"
    fake_exe.parent.mkdir()
    fake_exe.write_bytes(b"")
    evidence_dir = tmp_path / "evidence"
    captured_envs: list[dict[str, str]] = []
    mode = {"outcome": "unavailable"}

    def fake_subprocess_run(command, *, cwd, env, capture_output, text, timeout, check):
        captured_envs.append(dict(env))
        if "--config" in command:
            return SimpleNamespace(returncode=2, stdout="", stderr="refusing hardware startup")
        log_path = Path(command[command.index("--log-file") + 1])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if mode["outcome"] == "unavailable":
            log_path.write_text("SMOKE_OPENGL_UNAVAILABLE {'reason': 'no gl'}\n", encoding="utf-8")
        else:
            for png in ("smoke-opengl.png", "smoke-opengl-framebuffer.png", "smoke-opengl-colorbar.png"):
                (log_path.parent / png).write_bytes(b"PNG")
            log_path.write_text(
                "SMOKE_OPENGL_VIEWER_OK screenshot=a framebuffer=b colorbar=c\n",
                encoding="utf-8",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(smoke_frozen_opengl.subprocess, "run", fake_subprocess_run)

    # 1. Unavailable without --require-rendered exits 0 and preserves explicit QT_OPENGL=desktop without mutating it.
    monkeypatch.setenv("QT_OPENGL", "desktop")
    assert smoke_frozen_opengl.main([str(fake_exe), "--platform", "windows", "--evidence-dir", str(evidence_dir)]) == 0
    report = json.loads((evidence_dir / "opengl-smoke.json").read_text(encoding="utf-8"))
    assert (
        report["result"] == "unavailable" and report["qt_opengl"] == "desktop" and report["require_rendered"] is False
    )
    assert captured_envs[-1]["QT_OPENGL"] == "desktop"

    # 2. Unavailable WITH --require-rendered exits 1 (strict CI gate) and still writes evidence.
    monkeypatch.delenv("QT_OPENGL", raising=False)
    assert (
        smoke_frozen_opengl.main(
            [str(fake_exe), "--platform", "windows", "--evidence-dir", str(evidence_dir), "--require-rendered"]
        )
        == 1
    )
    report = json.loads((evidence_dir / "opengl-smoke.json").read_text(encoding="utf-8"))
    assert report["result"] == "unavailable" and report["qt_opengl"] == "default" and report["require_rendered"] is True
    assert "QT_OPENGL" not in captured_envs[-1]

    # 3. Rendered WITH --require-rendered exits 0.
    mode["outcome"] = "rendered"
    assert (
        smoke_frozen_opengl.main(
            [str(fake_exe), "--platform", "windows", "--evidence-dir", str(evidence_dir), "--require-rendered"]
        )
        == 0
    )
    report = json.loads((evidence_dir / "opengl-smoke.json").read_text(encoding="utf-8"))
    assert report["result"] == "rendered" and report["require_rendered"] is True

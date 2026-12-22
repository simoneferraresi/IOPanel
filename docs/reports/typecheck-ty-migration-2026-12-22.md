# Typechecker migration baseline — Pyright to Astral `ty` (2026-12-22)

This note records the diagnostic baseline and explicit go/no-go evaluation for replacing
`pyright[nodejs]==1.1.414` with Astral `ty==1.5.0` across the exact production and maintained-tools
type-checking scope (208 Python modules across root entrypoints, `hardware/`, `logic/`, `ui/`, and
`tools/` excluding `tools/icons/`), collected from Stage 2 commit
`fb2d18e54ea987b00682dbd7841c2d0e0688e4b7` in a driver-free isolated Windows x64 / CPython 3.12.11
environment (`PySide6-Essentials==6.12.0`, `pyqtgraph==0.14.0`, `PyOpenGL==4.0.0`,
`pyvisa==1.16.2`, `numpy==2.5.5`, `scipy==1.18.1`; no `vmbpy` or `matlabengine`).

## Configuration parity findings (`ty 1.5.0`)

Three configuration/rule details differ from Pyright naming and older `ty` pre-releases:

1. **`python-platform = "win32"` (not `"windows"`):** `ty` specializes `sys.platform` directly
   from `[tool.ty.environment] python-platform`. Using `"windows"` caused typeshed's
   `sys.platform == "win32"` branches in `ctypes.pyi` to evaluate false, producing 7 spurious
   missing-member errors (`ctypes.WinDLL`, `ctypes.WinError`, `ctypes.get_last_error`). Setting
   `python-platform = "win32"` eliminated all 7 immediately.
2. **`incompatible-method-override = "error"`:** `ty 1.5.0` emits `warning[renamed-rule]` for
   `invalid-method-override`; the canonical rule name is `incompatible-method-override`. Together
   with `invalid-explicit-override = "error"` and `missing-override-decorator = "error"`, all three
   override checks were verified against a synthetic negative test and pass across all 177
   `@override` decorators in the 208 covered modules (222 repo-wide including `tests/`).
3. **`import-not-found`:** The rule name for absent optional vendor SDK imports (`vmbpy`,
   `matlab.engine`) in `ty 1.5.0` is `import-not-found` (`# ty: ignore[import-not-found]`).

## Diagnostic baseline (`ty 1.5.0`, `python-platform = "win32"`)

Running `ty check` on the unmodified Stage 2 tree against the exact `[tool.pyright]` scope produced
**23 total diagnostics (12 errors, 11 warnings)** in **0.943 s** — with **zero** false positives on
`PySide6-Essentials 6.12.0`, `PyOpenGL 4.0.0`, or override rules:

| Category | Count | Rule(s) | Locations | Classification & resolution |
| --- | ---: | --- | --- | --- |
| Existing optional vendor SDK ignores | 3 errors | `import-not-found` | `cameras_info.py:17`, `hardware/camera.py:21`, `logic/matlab_deferred_start.py:20` | Expected in driver-free CI; migrated `# pyright: ignore[reportMissingImports]` → `# ty: ignore[import-not-found]`. |
| Existing `# type: ignore[...]` lines | 2 errors | `invalid-explicit-return`, `no-matching-overload` | `hardware/camera_frame_utils.py:51`, `ui/plots/scan_overlays_and_cursor.py:408` | Both ignores eliminated cleanly via standard descriptor `@overload` (`CameraSettingAttr.__get__`) and `isinstance(pos, (QPointF, QPoint))` runtime narrowing. |
| Legitimate typing catches (new vs Pyright) | 7 errors | `invalid-explicit-return` (1), `invalid-argument-type` (2), `missing-union-attribute` (3), `invalid-assignment` (1) | `hardware/ipg_ead2kc.py:92`, `logic/io/encoding.py:94`, `logic/log_buffer.py:207`, `tools/benchmarks/scan_overlays.py:212,219,221`, `tools/camera/sim_display.py:239` | All genuine: explicit `cast(VisaResourceManager, ...)` at PyVISA factory boundary; `Literal[...]` `timespec` matching `datetime.isoformat`; `isinstance(max_records, int)` narrowing; `QPen` narrowing on `item.opts["pen"]`; `dict[str, Any]` annotation for `process_info`. |
| Actionable deprecation & cleanup warnings | 11 warnings | `deprecated` (9), `redundant-cast` (2) | `logic/io/csv_bounded.py` (6 × NumPy 2.5 `ndarray.resize`), `logic/io/atomic_io.py:117`, `tools/camera/stream.py:134`, `ui/unsaved_prompts.py:62` (3 × `@contextmanager -> Iterator`), `ui/plots/power_monitor_trace.py:429`, `ui/plots/scan_export.py:263` (2 × redundant `cast`) | Replaced deprecated NumPy 2.5 in-place `ndarray.resize(..., refcheck=False)` with `_reallocate_float64` + `buf[:n]` slice copy; updated `@contextmanager` annotations to `Generator[..., None, None]`; removed the two redundant `cast()` calls. |

## Go/no-go decision: **GO**

- **Zero stub-induced false positives** on `PySide6-Essentials 6.12.0`, `PyOpenGL 4.0.0`, or
  `pyqtgraph 0.14.0` requiring suppressions or disabled rules.
- **Full override-rule parity** enforced via `incompatible-method-override = "error"`,
  `invalid-explicit-override = "error"`, and `missing-override-decorator = "error"`.
- **Net reduction in inline suppressions:** 5 → **3** across all 208 covered production/tools
  modules (retaining only the 3 optional vendor SDK import ignores; 0 `# type: ignore` remaining).
- **Zero errors and zero warnings** post-cutover (`ty check --error-on-warning` exits 0).
- **Active virtual environment resolution:** verified via `ty check -vv` that `ty` resolves
  site-packages from the active `VIRTUAL_ENV` / `UV_PROJECT_ENVIRONMENT` without any hardcoded
  `.venv` path in `[tool.ty.environment]`.
- **Lab-profile advisory warnings:** on a lab PC where the default `lab` group (`vmbpy`,
  `matlabengine`) is installed, `ty`'s default `unused-ignore-comment = "warn"` rule emits 3
  advisory warnings on the 3 optional vendor SDK `# ty: ignore[import-not-found]` lines. Plain
  `ty check` still exits `0` (while `ty check --error-on-warning` exits `1`); keeping
  `unused-ignore-comment` enabled preserves stale-suppression detection in driver-free CI.
- **CSV buffer reallocation verification:** after replacing deprecated NumPy 2.5 in-place
  `ndarray.resize(..., refcheck=False)` in `logic/io/csv_bounded.py` with `_reallocate_float64` +
  `buf[:n]` slice copies, `python -m tools perf baseline capture-io` (100,000 points × 4 detectors,
  3 repetitions + 1 warmup) measured `csv_import` wall median **0.37 s** and peak working set
  **111.68 MiB** (within the 118.7 MiB historical baseline in
  [scan-io-memory-characterization.md](scan-io-memory-characterization.md)).

## Measured footprint and speed comparison

Measured on the same Windows x64 host (CPython 3.12.11) in isolated temporary `UV_PROJECT_ENVIRONMENT`
directories with all hardware-independent groups installed (driver-free, no `lab` group):

| Metric | Before (`pyright[nodejs]==1.1.414`) | After (`ty==1.5.0`) | Delta |
| --- | ---: | ---: | ---: |
| Typechecker disk footprint (packages + executable) | 132.88 MiB (`pyright` + `nodejs_wheel` + `nodeenv`) | 36.33 MiB (`ty` + `ty.exe`) | **-96.55 MiB (-72.7%)** |
| Transitive Node.js runtime packages in `uv.lock` | 2 (`nodejs-wheel-binaries`, `nodeenv`) | 0 | **-2 packages** |
| Cold check wall time | 37.236 s | 0.786 s | **~47× faster** |
| Warm check wall time (2 consecutive runs) | 22.741 s / 23.078 s | 0.630 s / 0.636 s | **~36× faster** |
| Production/tools inline ignores | 5 (3 `# pyright: ignore` + 2 `# type: ignore`) | 3 (`# ty: ignore[import-not-found]` only) | **-2 ignores** |
| Post-cutover diagnostics (`--error-on-warning`) | 0 errors, 0 warnings | 0 errors, 0 warnings | Parity |

See also the historical [Phase D Pyright baseline](typecheck-phase-d-baseline.md) for the earlier
expansion from 32 files to directory-level coverage.

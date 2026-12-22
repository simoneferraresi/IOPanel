# Windows package size baseline and optimization

The one-folder package is built from the locked `uv.lock` with PyInstaller. Its
manifest can be reproduced with `uv run --no-sync python -m tools frozen
inventory dist/IOPanel --archive <artifact.zip> --output <inventory.json>`
(pass `--check-budget --max-extracted-mib ... --max-zip-mib ...` to enforce
size ceilings, forbidden prefixes/globs, required runtime binaries, dynamic
LGPL Qt6 DLLs, and bundled license notices; the legacy `tools/inventory_frozen.py`
shim also forwards to the same entrypoint). The JSON records the revision,
lockfile hash, build versions, per-file sizes, directory totals, dependency
groups, and largest 50 files.

## Historical baseline and candidate (October 2026, `397e4eb`)

Measurements use the same x64 Windows host, CPython 3.12.8, PyInstaller 6.22.3,
and lockfile SHA-256 `6319d9346e57b4e88284670c83a085fba2e114bf61027dbcee68a397a55c395d`.
The baseline is merged `main` at `397e4eb726017a408797bb4ac67a70d49e65990b`.
ZIPs were made with PowerShell `Compress-Archive -CompressionLevel Optimal`;
their sizes are local comparisons and may differ from GitHub artifact ZIPs.
The clean baseline build took about 135 seconds wall time; PyInstaller reported
110.9 seconds for the final candidate build. These are single-run timings.

| Metric | Baseline | Candidate | Change |
| --- | ---: | ---: | ---: |
| Extracted folder | 368,123,186 bytes (350.9 MiB) | 337,247,565 bytes (321.5 MiB) | −30,875,621 bytes (−8.39%) |
| ZIP artifact | 146,871,692 bytes (140.0 MiB) | 133,868,835 bytes (127.7 MiB) | −13,002,857 bytes (−8.85%) |

The candidate excludes only `opencv_videoio_ffmpeg*.dll` from PyInstaller's
collected binaries. That optional OpenCV backend supports video-file capture and
writing. IOPanel receives camera frames from its camera backends and uses
OpenCV for array transforms; it does not use `VideoCapture` or `VideoWriter`.
The OpenCV extension remains bundled at 81.9 MiB, preserving frame conversion
and image processing. This reduces both extracted and compressed sizes.

## Retained components

The baseline's largest files are OpenCV `cv2.pyd` (81.9 MiB), Qt's software GL
renderer `opengl32sw.dll` (19.7 MiB), NumPy and SciPy OpenBLAS DLLs (19.6 MiB and
19.3 MiB), the executable (15.9 MiB), Qt Core/Gui/Widgets libraries, and SciPy's
native modules. The software GL renderer is retained for supported fallback
contexts. Qt plugins and all collected translations are unchanged. NumPy,
SciPy, PySide6, OpenGL, OpenCV itself, and their dynamic imports are unchanged.

The baseline inventory is
[`windows-package-baseline-397e4eb.json`](../packaging/windows-package-baseline-397e4eb.json);
the candidate inventory is
[`windows-package-candidate-397e4eb.json`](../packaging/windows-package-candidate-397e4eb.json).
Five fresh packaged processes per revision measured median time to the
resource-ready marker at **1.753 s baseline / 1.760 s candidate**. Median
process wall time was **2.360 s / 2.414 s**. These differences are smaller than
the observed run-to-run spread and do not show a meaningful startup change. The candidate smoke also waits for
and saves the first simulated frame, so its full process wall time includes
extra work and should not be read as a startup regression. Raw timings are in
[`windows-package-startup-397e4eb.json`](../packaging/windows-package-startup-397e4eb.json).

## Validation

The baseline and candidate were each built from a fresh PyInstaller analysis
with the same locked dependency environment. The baseline packaged simulation
smoke passed. The candidate smoke also passed from an unrelated working
directory, verified bundled resources and simulated CT400/camera startup,
waited for a displayed simulated camera frame and saved its PNG, closed cleanly,
and rejected a physical configuration before constructing the GUI. No
physical hardware or MATLAB Engine was started.

## Current `IOPanel.spec` Wave-4 pruning addendum

The historical `397e4eb` candidate above excluded only `opencv_videoio_ffmpeg*.dll`
(`321.62 MiB` extracted). Subsequent Wave-4 pruning in `packaging/IOPanel.spec`
(verified against the `397e4eb` candidate manifest by `tests/test_packaging_contracts.py`)
removes an additional **`28.61 MiB`** (reducing the effective extracted size to
**`293.02 MiB`**) by pruning:

- Unused Qt6 binaries (`PRUNED_QT_BINARIES`: Network, Pdf, Qml, Quick, Sql,
  Test, VirtualKeyboard, WebChannel, WebEngine): **`20.52 MiB`**
- Unused Qt6 plugins (`PRUNED_QT_PLUGINS`): **`0.88 MiB`**
- Non-English Qt `.qm` translations (retaining `*_en.qm`): **`6.44 MiB`**
- 32-bit OpenGL DLLs (`freeglut32.*`, `gle32.*`): **`0.77 MiB`**

`QtSvg`, `QtOpenGLWidgets`, `opengl32sw.dll`, `qwindows.dll`, `qoffscreen.dll`,
the `--onedir` dynamic Qt6 `.dll` layout (for LGPL-3.0 relinkability), and all
five compliance/license files remain retained.

## Wave R5 / Wave R6 (`R-22` + `R-25`) zero-OpenCV & `PERF-A8` addendum

- **Wave R5 (`R-22` — SciPy/OpenBLAS & Qt asset pruning):** Excludes 18 unused
  `scipy.*` subpackages (`SCIPY_SAFE_EXCLUDES`), retains only the 7 compiled
  extensions required by `scipy.io.matlab` (`ALLOWED_SCIPY_PYD_PREFIXES`),
  prunes duplicate `scipy.libs/` OpenBLAS DLLs and `pyqtgraph/icons/peegee/`
  assets, and verifies MAT-v4/v5/`miUTF32` round-trip I/O in frozen smoke via
  `SMOKE_SCIPY_IO_OK`. Measured post-`R-22` bundle: **`227.80 MiB`** extracted /
  **`87.38 MiB`** `ZIP_DEFLATED`.
- **Wave R6 (`R-24` + `R-25` — Zero-OpenCV pipeline & final `PERF-A8` lock):**
  Following `R-24`'s migration of `VimbaCam` onto `frame.as_numpy_ndarray().copy()`
  and viewport horizontal flipping, `R-25` removes `opencv-python-headless` from
  `pyproject.toml` and `uv.lock`, adds `"cv2"` defensively to `packaging/IOPanel.spec`
  `excludes`, updates notices/diagnostics, and tightens `.github/workflows/windows-package.yml`
  to `uv run --no-sync python -m tools frozen inventory dist/IOPanel --check-budget --max-extracted-mib 155 --max-zip-mib 62 --forbid-prefix _internal/cv2/ --forbid-prefix _internal/scipy.libs/ --forbid-glob "_internal/scipy.libs/*libscipy_openblas*.dll"`
  (scoping the OpenBLAS guard to SciPy's duplicate `_internal/scipy.libs/` so
  NumPy's required `_internal/numpy.libs/libscipy_openblas64_*.dll` remains
  allowed). Measured post-`R-25` zero-`cv2` bundle: **`148.16 MiB`** extracted /
  **`60.53 MiB`** `ZIP_DEFLATED` (down `79.64 MiB` extracted / `26.85 MiB`
  `ZIP_DEFLATED` from post-`R-22`, well under the `155 MiB` / `62 MiB`
  `PERF-A8` ceilings).

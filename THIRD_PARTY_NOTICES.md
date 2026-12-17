# Third-Party Notices

IOPanel itself is licensed under the MIT License (see `LICENSE`).
The packaged Windows distribution (`dist/IOPanel/`) and source runtime include or
depend on the following third-party open-source software and font assets.

---

## PySide6 / Qt for Python, shiboken6, and Qt 6

- **License:** GNU Lesser General Public License v3.0 (LGPL-3.0), incorporating GNU GPL v3.0 (also dual-licensed under GPL / Qt Commercial)
- **Copyright:** Copyright (C) The Qt Company Ltd. and other contributors
- **Source & Project:** <https://code.qt.io/cgit/pyside/pyside-setup.git/>, <https://download.qt.io/official_releases/qt/>
- **License Texts:** `packaging/licenses/LGPL-3.0.txt` and `packaging/licenses/GPL-3.0.txt` (bundled in `licenses/LGPL-3.0.txt` and `licenses/GPL-3.0.txt` in packaged builds)

**LGPL-3.0 Notice (Section 4):** IOPanel uses Qt 6 and PySide6 (`shiboken6`) under
the terms of the GNU Lesser General Public License version 3.0. In the packaged
Windows one-folder distribution (`dist/IOPanel/`), Qt 6 and PySide6 are shipped
as dynamically linked shared libraries under `_internal/PySide6/` and
`_internal/shiboken6/`, allowing users to replace or relink them with an
interface-compatible modified LGPL-3.0 version of the libraries in accordance
with LGPL-3.0 Section 4(d)(1). Full corresponding source code for Qt 6 and
PySide6/shiboken6 is publicly available from the official Qt repositories listed
above.

---

## OpenCV (`opencv-python-headless` / `cv2`)

- **License:** Apache License 2.0 (OpenCV library); MIT License (`opencv-python` packaging wrapper)
- **Copyright:** OpenCV contributors; `opencv-python` Copyright (c) Olli-Pekka Heinisuo
- **Source & Project:** <https://github.com/opencv/opencv>, <https://github.com/opencv/opencv-python>
- **License Texts:** Bundled inside `_internal/opencv_python_headless-*.dist-info/` and `_internal/cv2/LICENSE*.txt`

---

## NumPy and OpenBLAS

- **License:** BSD-3-Clause License (NumPy and OpenBLAS); BSD-3-Clause-Open-MPI (LAPACK); GPL-3.0-or-later with GCC Runtime Library Exception 3.1 (GCC runtime libraries statically linked into OpenBLAS)
- **Copyright:** Copyright (c) 2005-2025 NumPy Developers; Copyright (c) 2011-2014 The OpenBLAS Project
- **Source & Project:** <https://numpy.org/>, <https://github.com/OpenMathLib/OpenBLAS>
- **License Texts:** Bundled inside `_internal/numpy-*.dist-info/licenses/`

---

## SciPy and OpenBLAS

- **License:** BSD-3-Clause License (SciPy and OpenBLAS); BSD-3-Clause-Open-MPI (LAPACK); GPL-3.0-or-later with GCC Runtime Library Exception 3.1 (GCC runtime libraries statically linked into OpenBLAS)
- **Copyright:** Copyright (c) 2001-2002 Enthought, Inc., 2003-present SciPy Developers; Copyright (c) 2011-2014 The OpenBLAS Project
- **Source & Project:** <https://scipy.org/>, <https://github.com/OpenMathLib/OpenBLAS>
- **License Texts:** Bundled inside `_internal/scipy-*.dist-info/LICENSE.txt`

---

## PyQtGraph

- **License:** MIT License (with CC-BY 4.0 / CC0 notices for bundled CET and perceptually uniform colormaps)
- **Copyright:** Copyright (c) 2012 University of North Carolina at Chapel Hill, Luke Campagnola, and PyQtGraph contributors
- **Source & Project:** <https://www.pyqtgraph.org/>, <https://github.com/pyqtgraph/pyqtgraph>
- **License Texts:** Bundled inside `_internal/pyqtgraph-*.dist-info/licenses/` and `_internal/pyqtgraph/colors/maps/`

---

## Pydantic and `pydantic-core`

- **License:** MIT License
- **Copyright:** Copyright (c) 2017 to present Pydantic Services Inc. and individual contributors
- **Source & Project:** <https://github.com/pydantic/pydantic>
- **License Texts:** Bundled inside `_internal/pydantic-*.dist-info/licenses/`

---

## PySerial (`pyserial`)

- **License:** BSD-3-Clause License
- **Copyright:** Copyright (c) 2001-2020 Chris Liechti
- **Source & Project:** <https://github.com/pyserial/pyserial>
- **License Texts:** Distribution metadata bundled inside `_internal/pyserial-*.dist-info/`

---

## PyOpenGL (`PyOpenGL`, FreeGLUT, and GLE)

- **License:** BSD-3-Clause License (PyOpenGL); X-Consortium/MIT License (FreeGLUT); GLE License (GLE)
- **Copyright:** Copyright (c) Mike C. Fletcher and contributors; FreeGLUT & GLE authors
- **Source & Project:** <https://mcfletch.github.io/pyopengl/>
- **License Texts:** Bundled inside `_internal/pyopengl-*.dist-info/` and `_internal/OpenGL/DLLS/freeglut_COPYING.txt`, `_internal/OpenGL/DLLS/gle_COPYING`

---

## PyVISA (`pyvisa`)

- **License:** MIT License
- **Copyright:** Copyright (c) 2005-2024 PyVISA Authors and contributors
- **Source & Project:** <https://github.com/pyvisa/pyvisa>
- **License Texts:** Bundled inside `_internal/pyvisa-*.dist-info/licenses/`

---

## Geist Sans and Geist Mono Variable Fonts

- **License:** SIL Open Font License 1.1 (OFL-1.1)
- **Copyright:** Copyright 2024 The Geist Project Authors
- **Source & Project:** [vercel/geist-font](https://github.com/vercel/geist-font), tag `v1.7.2` (commit `a73329da8fc62afc917f796555202e4997f79b7c`)
- **License Text:** `resources/fonts/OFL.txt` (embedded in Qt resources as `:/fonts/OFL.txt` and bundled as `licenses/OFL.txt` in packaged builds)

IOPanel bundles Geist Sans and Geist Mono variable TrueType fonts in the Qt
resource collection. SHA-256:

- `Geist-Variable.ttf`: `73894e0448cae90a92b6c2f8732b7bb9acb7b94c418bff559dad4a18e1de9659`
- `GeistMono-Variable.ttf`: `87c2aff9723544a9adaea19d92e42a33705c9723624801b6e0224c2206a6af0d`

---

## PyInstaller Bootloader (Packaged Windows Distribution)

- **License:** GNU General Public License v2.0 with the PyInstaller Bootloader Exception (allowing distribution of frozen executables under IOPanel's own license)
- **Source & Project:** <https://pyinstaller.org/>

---

## Optional External Laboratory Integrations (Not Bundled)

The packaged Windows distribution excludes optional vendor SDKs and laboratory
integrations (`vmbpy` [BSD-2-Clause], `matlabengine` [MathWorks Proprietary],
`CT400_lib.dll`, `MDT_COMMAND_LIB_x64.dll`, Thorlabs `TLPMX`, and NI-VISA).
When used in a source laboratory environment, those components remain governed
by their respective upstream licenses.

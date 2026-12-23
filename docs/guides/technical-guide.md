# IOPanel technical guide

This guide preserves the detailed installation, operator, configuration,
and developer reference formerly in the root README. For a feature overview,
screenshots, and the shortest setup route, see the [project homepage](../../README.md).
The linked qualification reports—not this guide or CI alone—define the scope
of physically validated instrument support.

---

## Installation

This project is designed to be run from a local Python environment and uses [`uv`](https://github.com/astral-sh/uv) as its recommended package and project manager. `uv` is an extremely fast, all-in-one tool that replaces `pip` and `venv`.

### 1. Prerequisites

-   **Python 3.12 x64 for the default laboratory setup** (the MATLAB R2024b Engine is not compatible with Python 3.13+; driver-free setups may use newer supported Python versions).
-   **`uv`**: Install a compatible `uv` release (`>=0.14.0,<0.15` locally per `pyproject.toml`; CI pins exact `0.14.0` via `astral-sh/setup-uv`).
    -   On macOS / Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
    -   On Windows: `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`
    -   See the [official `uv` installation guide](https://github.com/astral-sh/uv#installation) for more options.
-   **Git**
-   **Required Hardware Drivers:**
    -   **Allied Vision Vimba X:** For physical camera support. The preferred laboratory profile is Vimba X 2026-2 with VmbPy 1.2.2, VmbC 1.3.1 and VmbImageTransform 2.3 on Windows x64 / Python 3.12 (validated on 3.12.8). See the [VmbPy compatibility profiles](../qualification/vmbpy-compatibility.md).
    -   Camera capability, exposure/gain, ROI, frame-pacing, and GigE validation guidance is in [Camera performance and image quality](../qualification/camera-performance.md).
    -   **Yenista CT400 Drivers:** The `CT400_lib.dll` file is required. This is provided with the instrument. Ensure you have the correct 32-bit or 64-bit version that matches your Python interpreter.
-   **MATLAB R2024b installed and licensed on the Windows lab PC:** The default `uv sync` installs the matching MATLAB Engine Python binding. MATLAB remains necessary for actual `.fig` export. Driver-free setups can skip the lab group.

### 2. Environment Setup

The `uv` workflow simplifies environment creation and dependency installation into two main steps.

```bash
# 1. Clone the repository
git clone https://github.com/simoneferraresi/IOPanel.git
cd IOPanel

# 2. Create/update .venv including the default lab integrations (Windows x64)
uv sync --locked

# 3. Activate the virtual environment
# On Windows (PowerShell):
.venv\Scripts\Activate.ps1
# On macOS/Linux:
source .venv/bin/activate
```

### 3. Default laboratory profile and driver-free override

On **Windows x64 / CPython 3.12**, plain `uv sync --locked` installs the
`lab` dependency group by default:

- `vmbpy==1.2.2`, matched to the validated Vimba X 2026-2 /
  VmbC 1.3.1 laboratory camera profile.
- `matlabengine==24.2.2`, matched to **MATLAB R2024b Update 4** at
  `C:\Program Files\MATLAB\R2024b`.

The lab Python bindings are no longer `camera`/`matlab` optional extras.
Both bindings are installed automatically by the default setup, but **uv does
not install or license MATLAB or install Vimba X device drivers/GenTL layers**.
Install and configure those native applications first. MATLAB Engine 24.2.2 is
release-specific; do not replace it with the current PyPI version unless the
lab's MATLAB release also changes.

On a machine without MATLAB or Vimba X, preserve the hardware-independent
environment by **explicitly disabling the default lab group**:

```powershell
uv sync --locked --no-default-groups
# For tests:
uv sync --locked --no-default-groups --group test
```

This is the CI/driver-free route. To return to the full lab setup, use
`uv sync --locked` again after installing the native prerequisites; uv will
reconcile the virtual environment. Any `uv run` invocation without
`--no-default-groups` also selects the default lab group, so use
`uv run --no-default-groups ...` for driver-free work when synchronization is
enabled.

Without a functioning Engine, CSV and MAT data exports and PNG/JPG plot
images remain available; only MATLAB `.fig` output requires MATLAB.
IOPanel asynchronously prewarms the Engine 350 ms after opening the main
window, reuses it for `.fig` exports, and shuts it down at exit. An Engine
startup failure does not disable the rest of the application.

For setup diagnostics, run these commands on the lab PC after the sync (these
do not acquire data or operate cameras; the second explicitly starts MATLAB).
See [MathWorks' Engine installation guidance](https://www.mathworks.com/help/matlab/matlab_external/install-the-matlab-engine-for-python.html)
if installation fails:

```powershell
.\.venv\Scripts\python.exe -c "import matlab.engine; print('MATLAB Engine import OK')"
.\.venv\Scripts\python.exe -c "import matlab.engine; eng=matlab.engine.start_matlab(); print(eng.version()); print(eng.matlabroot()); eng.quit()"
& "C:\Program Files\MATLAB\R2024b\bin\matlab.exe" -batch "disp(version('-release')); disp(matlabroot)"
```

### Reopen and compare saved wavelength scans

Use **File > Open Scan...** or the folder icon in the wavelength plot toolbar to replace the foreground trace with an IOPanel schema-v2 `.csv` or `.mat` scan. The toolbar dropdown also offers **Add Scan to Plot...** and **Manage Overlays...**; File contains both Open and Add actions. Add keeps the foreground measurement and frozen reference intact. Up to eight additional scans can be shown together. Detector color identifies the channel; line pattern and width distinguish scans. The overlay manager supports show, hide, remove, and clear operations. Its **Inspect** choice selects the saved scan shown in the crosshair alongside the foreground and frozen reference; lookups use each scan's independent wavelength grid.

The snowflake button freezes the foreground trace as one separate A/B reference. **Clear Overlays** removes only added scans; the plot's eraser clears all displayed scan and reference data. Open is disabled while a CT400 scan is running or its worker is completing. Replacing an unsaved acquired scan, including a simulated acquisition, asks for confirmation; adding an overlay does not. Import works without CT400, cameras, piezos, or MATLAB. Imported scans retain their stored provenance and remain read-only/non-reexportable as acquisitions.

Driver-free UI examples: [four-scan comparison](../screenshots/multi-scan-overlays.png), [toolbar actions](../screenshots/multi-scan-toolbar-menu.png), and [overlay manager](../screenshots/multi-scan-manage-overlays.png). The [scan overlay performance report](scan-overlay-performance.md) describes synthetic profiling methodology and results.

The importer retains wavelength samples, active optical detector identities in acquisition order, detector samples, UTC completion time, resolution, speed, entered laser power and unit, laser input, comment, backend, simulation flag, result kind and code, and optional final Pout. Requested wavelength limits, the original result message, and other fields omitted by schema v2 remain unavailable. Imported data cannot be re-exported as a new acquisition because those fields and the original acquisition snapshot are incomplete. Legacy exports and unrelated CSV/MAT files are rejected; only the documented IOPanel schema-v2 layout is supported. Nonfinite detector measurements are preserved on import and filtered by the plot for display.

### Read-only environment diagnostics

Run `python -m tools.check_environment` from the project root for a concise
report, or add `--json` for schema-versioned JSON suitable for bug reports.
Use `--config path\to\config.ini` to inspect a different configuration file.
The command reports Python details, core and lab-integration package metadata,
configuration validation, and static CT400 DLL existence/PE architecture.
Configuration validation reuses `AppConfig` without importing the GUI or
hardware adapters. VmbPy and MATLAB Engine are detected through package
metadata only. Missing lab bindings are expected only when the lab group is
explicitly excluded; metadata presence does not establish native runtime
readiness. Installed metadata does not verify native
SDK loading or runtime compatibility. The command never starts MATLAB, loads a
DLL, initializes Vimba, or contacts hardware. It cannot qualify physical
camera or CT400 operation; follow the [laboratory validation protocol](../qualification/laboratory-hardware-validation.md)
for that. For example, a missing VmbPy package is expected in a driver-free
development environment, while a missing configured CT400 DLL is actionable
when the physical CT400 backend is selected.

### Operator-only device inventory scripts

The standalone `tools/discover/cameras.py` and `tools/discover/piezos.py`
utilities (invoked via `python -m tools discover cameras` and
`python -m tools discover piezos`) are retained for independent camera and
piezo discovery on an authorized laboratory PC.
Their `--help` options are safe in driver-free environments; actually
running discovery enters the vendor SDK or loads a native DLL, so **do not
invoke either during a live experiment**. The piezo tool accepts
`--dll path\\to\\MDT_COMMAND_LIB_x64.dll` instead of requiring a source edit.
See [standalone device discovery](standalone-device-discovery.md) for
usage, limitations, tests, and why these unreferenced scripts were preserved.

### In-app Log Console

Open **View → Log Console** or press **F12** to show the floating Log Console.
It can be resized and moved to another monitor, then docked back into the main
window if preferred. The toolbar uses tab-specific controls. In Logs, the
severity selector uses minimum levels (INFO+, WARNING+, ERROR+, or CRITICAL),
with search, pause/resume, clear, copy, and open-file actions. The Diagnostics
tab has its own run and copy actions. Logs and the diagnostics report use Geist
Sans; timestamps, severity labels, and messages align with font-aware tab stops.
Multiline messages and tracebacks continue under the message column. Logger
names remain available in structured records and search but are omitted from
visible rows. The console visibility, floating or docked layout, floating
geometry and severity selection are saved with the other harmless UI
preferences. Previously saved exact-level selections migrate to their matching
minimum level.

The white-background viewer uses colored severity labels and retains up to
5,000 recent Python logging records in memory. Pausing does not stop logging; if
the buffer fills, older viewer records are discarded and a warning appears only
after records are dropped. There is no permanent status footer. The existing
rotating file log (normally
`lab_app.log` in the working directory, or the path selected with `--log-file`)
continues to follow its configured rotation and retention policy and remains
the source for older history. The console shows IOPanel Python logging records;
it does not necessarily capture arbitrary native DLL stdout/stderr output.

The GUI diagnostics action uses the same read-only `logic.environment_diagnostics`
API as the `python -m tools.check_environment` command-line report. It inspects static environment and configuration
details only; a report does not establish that physical hardware has been
validated. This console supports future terminal-free Windows launches, but
does not itself package or install IOPanel.

---

## Configuration

Before running with physical hardware, configure your site-specific connections in a local INI file (keep machine-specific paths and serial numbers out of git).

1.  **Start from the Sanitized Template:** The checked-in `config.ini` in the project root is a sanitized template that defaults to simulation backends with physical cameras disabled. For a laboratory PC, copy it to a git-ignored `config.local.ini` or `config.lab.ini` and pass `--config config.local.ini`. For driver-free exploration or smoke tests with a simulated camera, use `packaging/config.simulation.ini`.
2.  **Edit Configuration Sections** (schema enforced strictly by `logic/config_model.py` with `extra="forbid"`):
    -   **`[App]` and `[Logging]` Sections:** Application display `name`, log `level`, rotating log `file`, `max_bytes`, and `backup_count`.
    -   **`[Instruments]` Section:**
        -   **CT400 / TUNICS:** `ct400_backend` (`simulation` or `physical`), `ct400_dll_path` (absolute path to `CT400_lib.dll`, using forward slashes `/`), `tunics_gpib_address`, and `tunics_laser_type`.
        -   **Thorlabs PM5020:** `pm5020_backend` (`simulation` or `physical`), `pm5020_resource_name`, `pm5020_wrapper_path`, `pm5020_wrapper_sha256`, and `pm5020_dll_path` (see [PM5020 power-meter backend](../qualification/pm5020-backend.md)).
        -   **IPG EDFA (read-only GPIB):** `edfa_backend` (`simulation` or `physical`), `edfa_gpib_resource_name`, `edfa_gpib_timeout_ms`, `edfa_gpib_write_termination`, and `edfa_gpib_read_termination`.
        -   **Thorlabs Piezo Controllers:** `piezo_dll_path`, legacy `piezo_left_serial` / `piezo_right_serial`, and optional stable `piezo_left_usb_serial` / `piezo_right_usb_serial`.
    -   **`[Camera:*]` Sections:**
        -   For each camera you want to use, create a section like `[Camera:Top]`.
        -   Set `enabled = true` and `backend = vimba` (or `simulation` with optional `simulation_width` / `simulation_height`).
        -   Set `name` to a user-friendly description and `flip_horizontal` as needed.
        -   Find a physical camera's unique `identifier` (e.g., `DEV_...` or a serial number) using the **`Cameras > Discover Cameras...`** menu item within the application, then copy the ID into your local config.
    -   **`[ScanDefaults]` and `[HistogramDefaults]` Sections:** Default wavelength bounds, scan start/end/resolution/speed, default laser power and unit (`mW` or `dBm`), input port (`1`–`4`), `safe_parking_wavelength`, and default Power Monitor detector selections.
    -   **`[UI]` Section:** `initial_width_ratio` and `initial_height_ratio` (`0.1`–`1.0`).

---

## Usage

Once the environment is set up and `config.ini` is configured, run the application from the project's root directory:

```bash
python app.py
```

### Command-Line Arguments

You can override certain settings from the `config.ini` file using command-line arguments:

-   `--log-level`: Set the logging level (e.g., `DEBUG`, `INFO`).
-   `--log-file`: Specify a different path for the log file.
-   `--config`: Specify a different configuration file path.

**Example:**
```bash
python app.py --log-level DEBUG --config config.production.ini
```

---

## Development

### Local development workflow

For driver-free tests (including CI), explicitly exclude the default lab
group. Keep dependencies isolated in the project environment:

```bash
uv sync --locked --no-default-groups --group test
uv run --no-default-groups --no-sync pytest -q
```

The `test` dependency group installs pytest and pytest-qt (for ad-hoc coverage runs, use `uv run --no-default-groups --group test --with pytest-cov pytest --cov=...`). Run a focused test while iterating, for example `uv run pytest tests/test_config_model.py -q` or `uv run pytest tests/test_mainwindow_camera_integration.py -q`. The full suite exercises Qt widgets and currently runs on the standard Windows GitHub Actions runner without proprietary drivers.

The full hardware-independent suite runs without proprietary instrument drivers. CI runs this suite for pull requests targeting `main`.

Development and CI should not require proprietary hardware drivers. `hardware/dummy_ct400.py` provides the existing `DummyCT400` implementation; use it for CT400-independent work and tests. Camera discovery and opening should be exercised with mocks or the driver's unavailable path. Do not treat these tests as evidence that a physical CT400 or camera works.

Camera support has driver-free development, the preferred physical-camera profile, and a historical rollback profile:

- **Driver-free development:** Exclude the default `lab` group with `uv sync --locked --no-default-groups`. Use the simulated camera backend; camera UI work remains available without VmbPy or its runtime.
- **Preferred laboratory camera profile:** Windows x64, Python 3.12 (validated on 3.12.8), Allied Vision Vimba X 2026-2, VmbPy 1.2.2, VmbC 1.3.1, and VmbImageTransform 2.3, using the Vimba/Vimba X physical backend. This isolated project/candidate environment has been physically validated with two Allied Vision Mako G-125B cameras. See the [qualification record](../qualification/laboratory-validation-report.md).
- **Historical rollback profile:** Windows x64, Python 3.12.8, Vimba X 2024.1.0.3916, VmbC 1.0.6, and VmbPy 1.0.5 was previously validated and is retained for rollback/reference.

The completed camera qualification includes both standalone streams; normal IOPanel startup with both cameras and DummyCT400; converted-frame display; clean shutdown and VmbSystem release; manual Exposure and Gamma on both cameras; one-shot Auto Exposure on both; and one-shot Auto Gain on both after the Vimba X update. Continuous dual-camera use succeeded during normal operation, but no timed endurance gate was run. CT400 was intentionally simulated, so physical CT400 operation remains unvalidated and requires separate validation. The VmbPy runtime is still not required for CT400-only and simulated-camera work, although its Python binding is installed in the default lab profile.

For driver-free camera UI development, set `backend = simulation` in an enabled `[Camera:*]` section. The simulator delivers a deterministic mono8 quadrant pattern through the normal camera panel pipeline; its displayed name is marked `[SIMULATED]`. `simulation_width` and `simulation_height` configure frame dimensions. The default backend remains `vimba`, and a missing or failed physical camera is never replaced by the simulator. For operator-supervised CT400 and Allied Vision checks, follow the [laboratory hardware validation protocol](../qualification/laboratory-hardware-validation.md); no driver-free result establishes physical compatibility.

Perform hardware integration checks on the laboratory PC, where the CT400 DLL, its matching architecture/runtime, the Allied Vision SDK, and physical devices are available. Check startup, CT400 connection and scan behavior, camera discovery, opening/streaming, and clean shutdown there. Keep these checks separate from the driver-free automated test job.

For changes, branch from the intended base (`main` for independent work), link the branch to a GitHub issue, and keep each PR scoped to one issue. Use descriptive commit subjects in imperative form, run the focused tests and `git diff --check`, then open a draft PR when review is useful. Add tests for behavior changes and state clearly which hardware checks remain outstanding. CI should run hardware-independent tests on a standard runner with no proprietary drivers installed; hardware integration results must be recorded separately after lab testing.

### Runtime Icons and Font Assets

SVG icons under `resources/icons/`, pre-rendered application icon PNGs under
`resources/icons/app/`, and bundled Geist variable fonts under
`resources/fonts/` are shipped directly as package assets and resolved at
runtime via Qt `QDir` search paths (`icons:` and `fonts:`, registered by
`ui/assets.py`). No `pyside6-rcc` compilation step is required. When adding,
removing, or renaming a runtime asset under `resources/`, update
`tests/test_qt_resources.py`; `packaging/IOPanel.spec` packages all runtime
icons and fonts into the frozen Windows distribution automatically.

### Application icon

Open **View → Application Icon…** to preview Optical Burst and Prism Spectrum
in the Appearance dialog. Select a card and choose **Apply** to switch the
running application icon; **Cancel**, Escape, and closing the dialog discard a
provisional choice. The applied selection is saved in Qt `QSettings` under
`Appearance/application_icon`; Optical Burst is the default. It is independent
of `config.ini`.

Qt updates the running app and window icon, which Windows uses for the running
window, taskbar, and Alt+Tab where supported. This does not change an executable's
embedded icon or existing pinned shortcuts. Executable builds configure their
build-time icon separately (Optical Burst is the default icon asset under
`packaging/icons/windows/optical_burst.ico`, with Prism Spectrum available as an
alternative). Reproducible Windows one-folder packaging is defined in
`packaging/IOPanel.spec` and `.github/workflows/windows-package.yml`; see
[Windows one-folder packaging](windows-packaging.md) and
[Windows package optimization](windows-package-optimization.md).

Runtime icons are pre-rendered transparent PNGs under `resources/icons/app/`
resolved through Qt `icons:` search paths (`ui/assets.py`), so launching or
switching icons needs no external image packages or CWD-relative paths. To
regenerate them from the approved SVG masters using an ephemeral `uv`
environment backed by `tools/icons/requirements-icon-tools.txt`, run:

```powershell
uv run --no-project --with-requirements tools/icons/requirements-icon-tools.txt python tools/icons/build_icons.py
uv run --no-project --with-requirements tools/icons/requirements-icon-tools.txt python tools/icons/export_runtime_resources.py
```

The exporter copies the 16, 24, 32, 48, 64, 128, and 256 px RGBA outputs for
both identifiers from the generator's ignored output directory. To add a future
candidate, first approve its vector master and generated PNGs, then add its
stable identifier and display name in `logic/application_icon_registry.py`, then
update `tests/test_qt_resources.py` and focused tests. The GUI and QSettings
validator use that same shared registry.

### Project Structure

The source tree is divided by responsibility rather than by a monolithic GUI
module:

- `app.py` — application entry point and command-line parsing
- `hardware/` — device adapters, interfaces, and simulators
- `ui/` — Qt widgets, panels, and user interactions
- `logic/` — application coordination and measurement logic
- `resources/` — runtime SVG icons, pre-rendered app icon PNGs, and bundled Geist fonts
- `packaging/` — packaging configuration and simulation profile
- `tests/` — automated tests runnable without laboratory hardware
- `docs/` — guides, qualifications, and experiment-specific evidence

For current files and module names, refer to the repository tree. This overview
deliberately avoids an out-of-date file-by-file snapshot.

---

## Per-user UI preferences

IOPanel stores harmless interface preferences and recent output folders through Qt `QSettings` (managed via `ui/app_settings.py`). This includes:

- Main window geometry, splitter sizes, and active tab (`MainWindow/*`)
- Selected application icon (`Appearance/application_icon`)
- Log Console visibility, docked/floating layout state, geometry, and minimum severity level
- Selected scan detectors (`Scan/detectors`) and per-camera control panel visibility
- PM5020 monitor cadence/history and per-channel display/presentation preferences (enabled state, wavelength, auto-range/manual range, input filter, display/range units)
- Last-used output folders and export format selections for wavelength scans (CSV/MAT/FIG), Power Monitor recordings (CSV/MAT), PM5020 traces (CSV/MAT), plot images, and per-camera screenshots

`config.ini` remains the source for hardware configuration and startup defaults. IOPanel never restores hardware state from saved preferences or sends hardware commands while loading them.

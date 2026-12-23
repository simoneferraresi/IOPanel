# IOPanel documentation

Start with the [project homepage](../README.md) for the application overview,
screenshots, and a short driver-free or laboratory setup route.

Documentation is organized into three tiers alongside shared reference data
directories (`calibration-example/`, `packaging/`, `performance-evidence/`,
`screenshots/`):

- **`guides/`** — Living user, operator, packaging, performance, and developer
  guides (all indexed below).
- **`qualification/`** — Active hardware qualification protocols, instrument
  integration contracts, and laboratory acceptance checklists.
- **`reports/`** — Immutable dated historical audits, Phase D/E validation
  logs, F04/F05/F06 evidence notes, and point-in-time characterizations scoped
  to the commits, software versions, and dates they document.

## Living guides (`guides/`)

### Getting started, workflows, and packaging

- [Technical guide](guides/technical-guide.md) — installation, hardware
  profiles, configuration, data handling, operator workflows, and development
- [Windows one-folder packaging](guides/windows-packaging.md) — frozen
  distribution, simulation-only limitations, and writable data paths
- [Windows package optimization](guides/windows-package-optimization.md) —
  package size baseline, Wave-4 `IOPanel.spec` pruning addendum, and startup
  comparisons
- [Standalone instrument discovery](guides/standalone-device-discovery.md) —
  operator-only `python -m tools discover cameras` and `piezos` utilities
- [IPG EDFA read-only GUI](guides/edfa-m3-gui.md) — EDFA telemetry tab layout
  and safety boundaries

### Measurement, plotting, and performance

- [Saved scan overlay performance](guides/scan-overlay-performance.md) —
  multi-scan comparisons and profiling
- [Power-monitor recordings](guides/power-monitor-recordings.md) — display
  envelope compression and full-resolution export behavior
- [CT400 wavelength-resolved output power](guides/ct400-output-power-export.md) —
  output-power acquisition and export contract
- [CT400 output-power plot overlay](guides/ct400-output-power-plot.md) —
  toolbar toggle and dual-axis trace display
- [CT400 scan time estimate](guides/scan-time-estimate.md) — lab-calibrated
  duration model and panel ETA behavior
- [Performance baselines](guides/performance-baselines.md) — reproducible
  hardware-free capture/compare CLI and informational CI workflow

### Test lifecycle and development standards

- [Qt test lifecycle guidelines](guides/qt-test-lifecycle-guidelines.md) —
  authoritative 5-partition (`pure`/`core`/`instruments`/`camera`/`plot`) and
  PySide6/Qt 6.12.0 lifecycle policy
- [Qt test lifecycle standards (detailed reference)](guides/qt-test-lifecycle-standards.md) —
  supplementary fixture, worker lifetime, and native-campaign reference
- [Contribution guidelines](../.github/CONTRIBUTING.md)

## Hardware and laboratory qualification (`qualification/`)

### General lab validation & camera / piezo / PM5020

- [Supervised hardware validation protocol](qualification/laboratory-hardware-validation.md) —
  what must be checked on the real lab PC
- [Laboratory qualification record](qualification/laboratory-validation-report.md) —
  current bounded physical qualification summary
- [Camera compatibility profiles](qualification/vmbpy-compatibility.md) —
  Vimba X/VmbPy validation and rollback profiles
- [Camera performance and image quality](qualification/camera-performance.md)
- [PM5020 power-meter backend](qualification/pm5020-backend.md)
- [Piezo USB identity binding](qualification/piezo-identity-binding.md)

### CT400, EDFA, and synchronized SHG contracts & checklists

- [CT400 supervised campaign](qualification/ct400-supervised-campaign.md)
- [CT400 calibration lab checklist](qualification/ct400-calibration-lab-checklist.md)
- [CT400 calibration simulation prototype](qualification/ct400-calibration-simulation.md)
- [CT400 connection-state lab acceptance](qualification/ct400-connection-state-lab-acceptance.md)
- [CT400 initialization retry physical acceptance](qualification/ct400_retry_physical_acceptance.md)
- [IPG EAD-2K-C read-only contract (M1)](qualification/edfa-ipg-ead2kc.md)
- [IPG EDFA GPIB read-only transport (M2)](qualification/edfa-gpib-readonly-transport.md)
- [IPG EDFA extended read-only configuration (M3.1)](qualification/edfa-m3-1-readback.md)
- [M4-A trigger synchronization qualification](qualification/m4-trigger-synchronization-qualification.md)
- [M4-E1 simulated synchronized coordinator](qualification/m4-e1-simulated-coordinator.md)
- [M4-E2A logical device ownership leases](qualification/m4-e2-device-ownership.md)
- [M4-E2B synchronized SHG integration gate](qualification/m4-e2b-synchronized-shg-integration.md)

## Historical reports and audits (`reports/`)

Point-in-time engineering investigations, dated reliability qualification
campaigns, Phase D/E validation logs, and F04/F05/F06 performance notes are
archived in `docs/reports/` (for example,
[Qt lifecycle corrections (2026-10-22)](reports/qt-lifecycle-corrections-2026-10-22.md),
[Scan I/O memory characterization](reports/scan-io-memory-characterization.md),
[Phase D Pyright baseline](reports/typecheck-phase-d-baseline.md),
and [Pyright-to-ty migration baseline (2026-12-22)](reports/typecheck-ty-migration-2026-12-22.md)). Their
conclusions remain scoped to the commits, software versions, and dates they
document.

**Important:** driver-free tests, screenshots, and simulated behavior must
never be represented as validation of physical hardware.

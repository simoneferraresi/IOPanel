# Security Policy

## Scope

IOPanel is a scientific desktop application for controlling laboratory photonics
instruments and reading external measurement files (`.csv`, `.mat`, `.ini`).
Security-relevant issues include:

- Unsafe parsing or code execution when loading untrusted `.mat`, `.csv`, or
  `config.ini` files.
- Bypass of vendor-wrapper integrity checks (such as PM5020 `TLPMX.py` SHA-256
  pinning) or unintended execution of physical instrument commands in
  simulation/smoke modes.
- Supply-chain or dependency vulnerabilities affecting locked core or packaging
  dependencies.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities or
issues that expose private laboratory identifiers, credentials, or unsafe
hardware-control bypasses.

Instead, report privately through **GitHub Security Advisories**
(`Security` → `Advisories` → `Report a vulnerability` on this repository) or
contact the maintainer directly at the email listed in `pyproject.toml`.

Include:

- A concise description of the issue and potential impact.
- Minimal reproduction steps using simulation or synthetic inputs (never
  attach private lab configs, serial numbers, or raw process memory dumps).
- The affected IOPanel version or commit SHA.

## Supported Versions

Security fixes target the `main` branch and the latest tagged release on the
validated Windows x64 / Python 3.12 profile.

# Contributing to IOPanel

Thank you for helping improve IOPanel. This is scientific software used with
laboratory instruments, so changes should remain reviewable and should not
silently alter device behavior.

## Before contributing

- Search [existing issues](https://github.com/simoneferraresi/IOPanel/issues)
  and open an issue for significant changes, particularly hardware-related work.
- Use a focused branch and pull request for one issue or cohesive improvement.
  Explain the motivation, scope, validation evidence, and known limitations.
- Avoid committing local secrets, instrument serial numbers, machine-specific
  credentials, measurements, or generated runtime files.
- Do not assume that a simulator or CI result qualifies real devices.

## Driver-free development

Use Python 3.12 and a compatible uv release (`>=0.14.0,<0.15` locally; CI pins `0.14.0`):

~~~powershell
uv sync --locked --no-default-groups --group test --group typecheck --group lint
uv run --no-default-groups --no-sync python -m tools check --full
~~~

You can also invoke individual checks directly (`pytest -q`, `ruff check .`,
`ruff format --check .`, `ty check`) or run `python -m tools check --fix` to
auto-fix lint and formatting before pushing.

For ad-hoc coverage runs without adding `pytest-cov` to `uv.lock`, run
`uv run --no-default-groups --group test --with pytest-cov pytest --cov=...`.
To run the repository git hooks locally via `prek` (`pre-commit` formatting/lint
and `pre-push` type/partition checks), include `--group dev` when
syncing (which also pulls in the locked `lint` group's `ruff`) and run
`uv run --no-default-groups --no-sync prek run --all-files`
(or `uv run --no-default-groups --no-sync prek install --install-hooks`).

Run appropriate focused tests during implementation, and run
`git diff --check` before proposing a PR. The GitHub Actions workflow tests
the hardware-independent suite; any real-device acceptance must be performed
separately and recorded clearly.

## Laboratory hardware and safety

Do not run camera discovery, CT400 scans, piezo motion, or other physical-device
operations as an incidental side effect of tests, scripts, or documentation work.
Physical-device testing must take place under operator supervision on a lab PC
with its compatible drivers, vendor software, and connected instruments.
See the [hardware validation protocol](../docs/qualification/laboratory-hardware-validation.md)
and the [compatibility profiles](../docs/qualification/vmbpy-compatibility.md).

## Documentation contributions

Keep the [root README](../README.md) concise and oriented toward first-time
visitors. Place step-by-step technical material in the
[technical guide](../docs/guides/technical-guide.md) or in dedicated documents, and
link it from the [documentation index](../docs/README.md).
Use real, versioned screenshots, meaningful alt text, and accurate badge
destinations. Do not add release/download claims before an actual published,
supported distribution exists.

## Review and merge

Describe the checks you performed and distinguish automated, simulated, and
physical acceptance. Open a draft PR if the changes are not ready for use.
Maintainers decide when reviews and qualification are sufficient for merging.

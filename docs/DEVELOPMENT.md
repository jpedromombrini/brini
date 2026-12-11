# Development Setup

This guide establishes the Brini local Python development environment. It does not require an AI executor, provider SDK, Maestri, or an orchestration framework. The repository retains Bach-named compatibility modules and historical paths; the canonical source-checkout command is `./brini`.

## Supported environment evidence

The minimum targeted Python is 3.12. Python 3.12, 3.13, and 3.14 are target matrix entries, not automatically verified support. This E0.1 run validates Python 3.14.10 on Linux x86_64. Python 3.12 and 3.13 interpreters and lock files are not available in this environment and remain pending. Native Windows, macOS, network filesystems, and Windows-mounted WSL filesystems are not claimed as supported.

## Diagnose a local checkout

Run `./brini doctor` from the checkout. To inspect a different state directory, run `./brini --state-root /path/to/state doctor`.

Doctor reports the measured Python version against `pyproject.toml` and the lock matrix, and shows installed runtime package versions and development-only pytest separately. It parses `brini.yaml` and `bach.yaml`, validates the local contract registry and schemas, and checks state directory access and permissions without creating state.

Codex discovery uses local version and help probes. Credential reporting uses `auth.json` metadata only. A present file does not verify a login or session. Doctor checks the dedicated Codex home and the approval and sandbox settings in its `config.toml`. The demand workflow performs its own native configuration review before any transfer. Assisted Direct is the CLI's supported mode. Enforced, Focused, and Orchestrated are unavailable.

Each line starts with `PASS`, `WARNING`, `FAIL`, or `NOT AVAILABLE`. Doctor exits with 0 when no check fails, 1 when any check fails, and 2 for invalid command usage. Doctor does not install packages, authenticate, update configuration or state, invoke a model, or transfer context.

## Create the isolated environment

Select an installed target interpreter. The current validated environment uses Python 3.14:

```sh
python3.14 -m venv .venv
```

Do not activate the environment or install into system Python. Use the environment's explicit interpreter for every command. Do not use `sudo pip` or `--break-system-packages`.

## Install the pinned toolchain and development dependencies

The authorized package index for this phase is PyPI only. The bootstrap lock pins pip, pip-tools, and their transitive dependencies. The development lock includes runtime dependencies and the development test dependency group.

```sh
.venv/bin/python -m pip --isolated install --no-cache-dir --index-url https://pypi.org/simple --require-hashes -r requirements/bootstrap/py314.txt
.venv/bin/python -m pip --isolated install --no-cache-dir --index-url https://pypi.org/simple --require-hashes -r requirements/locks/linux/py314/development.txt
```

For a runtime-only environment, install `requirements/locks/linux/py314/runtime.txt` instead of the development lock. Do not add another index, direct URL, VCS, or local dependency source without Product Owner approval. Keep TLS verification enabled.

## Validate the repository

```sh
./brini --help
.venv/bin/python scripts/validation/validate.py
.venv/bin/python -m pytest
.venv/bin/python -m pip check
```

These commands validate the current Python 3.14 Linux x86_64 environment only. Record each interpreter and platform result separately. A missing interpreter or lock set remains Pending; do not copy a Python 3.14 lock and report it as verified for another Python version.

## Regenerate or verify locks

Direct project dependencies are declared only in `pyproject.toml`. The bootstrap toolchain input is `requirements/bootstrap/py314.in`; its locked output and project locks are generated with pip-tools. For example, from the repository root, after installing the pinned toolchain:

```sh
.venv/bin/python -m piptools compile --rebuild --no-config --pip-args=--isolated --cache-dir $TMPDIR/brini-pip-tools-cache --index-url https://pypi.org/simple --strip-extras --allow-unsafe --generate-hashes --output-file requirements/bootstrap/py314.txt requirements/bootstrap/py314.in
.venv/bin/python -m piptools compile --rebuild --no-config --pip-args=--isolated --cache-dir $TMPDIR/brini-pip-tools-cache --index-url https://pypi.org/simple --strip-extras --generate-hashes --output-file requirements/locks/linux/py314/runtime.txt pyproject.toml
.venv/bin/python -m piptools compile --rebuild --no-config --pip-args=--isolated --cache-dir $TMPDIR/brini-pip-tools-cache --index-url https://pypi.org/simple --extra development --strip-extras --generate-hashes --output-file requirements/locks/linux/py314/development.txt pyproject.toml
```

Lock regeneration is an intentional dependency change: inspect the complete transitive diff, verify hashes and package source, install in a clean isolated environment, run consistency checks, and record evidence. Do not run floating upgrades. SHA-256 hashes confirm artifact bytes against a lock; they do not establish publisher authenticity or reproducible builds. The first pip-tools bootstrap was installed at an exact version from PyPI before its hash lock could exist; the resulting bootstrap lock now pins the package set and hashes, but cannot retroactively authenticate that initial bootstrap.

## Troubleshooting

- A hash mismatch is a hard failure. Do not remove `--require-hashes` or edit a production lock to bypass it.
- Index or TLS failures block installation. Do not add an extra index or disable certificate verification.
- If pip-tools no longer supports the active Python version, stop and report the observed versions and failure; do not replace the approved toolchain.
- If a version lock is missing, do not infer compatibility from a different Python interpreter.
- `.gitignore` excludes common local environments, caches, credentials, runtime artifacts, and raw executor data, but is not an access-control or secret-protection boundary.

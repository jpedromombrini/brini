# Dependency Locks

`pyproject.toml` is the only authoritative source for direct project dependencies. Runtime dependencies are declared in `[project].dependencies`; development tools are declared in `[project.optional-dependencies].development`. This directory contains generated, version-specific lock files and their regeneration inputs. Do not edit generated locks by hand.

## Current lock coverage

| Target | Bootstrap | Runtime | Development | Status |
|---|---|---|---|---|
| Linux x86_64, Python 3.12 | Pending | Pending | Pending | Interpreter unavailable in the E0.1 environment |
| Linux x86_64, Python 3.13 | Pending | Pending | Pending | Interpreter unavailable in the E0.1 environment |
| Linux x86_64, Python 3.14 | `bootstrap/py314.txt` | `locks/linux/py314/runtime.txt` | `locks/linux/py314/development.txt` | Generated and validated on Python 3.14.10 |

Bootstrap inputs are version-specific (`bootstrap/py314.in`). The bootstrap lock pins pip, pip-tools, and transitive toolchain dependencies. The first pip-tools installation was obtained from PyPI at exact versions before a hash lock existed; that initial bootstrap is not retroactively hash-authenticated.

## Install

Use an isolated virtual environment and the authorized package source only. `--isolated` ignores user pip configuration and environment variables; `--index-url` selects the approved PyPI endpoint explicitly. Keep TLS verification enabled.

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip --isolated install --no-cache-dir --index-url https://pypi.org/simple --require-hashes -r requirements/bootstrap/py314.txt
.venv/bin/python -m pip --isolated install --no-cache-dir --index-url https://pypi.org/simple --require-hashes -r requirements/locks/linux/py314/development.txt
```

The development lock includes the runtime set. Use the runtime lock alone for a runtime-only environment. The commands are not intended for system Python and do not use `sudo pip` or `--break-system-packages`.

## Regenerate and verify intentionally

Regenerate only for the interpreter/platform named by the lock. Review the entire diff, confirm direct and transitive pins and hashes, install in a clean isolated environment, check dependencies, and record sanitized evidence. Do not silently upgrade dependencies or copy one Python version's lock to another.

```sh
.venv/bin/python -m piptools compile --rebuild --no-config --pip-args=--isolated --cache-dir $TMPDIR/brini-pip-tools-cache --index-url https://pypi.org/simple --strip-extras --allow-unsafe --generate-hashes --output-file requirements/bootstrap/py314.txt requirements/bootstrap/py314.in
.venv/bin/python -m piptools compile --rebuild --no-config --pip-args=--isolated --cache-dir $TMPDIR/brini-pip-tools-cache --index-url https://pypi.org/simple --strip-extras --generate-hashes --output-file requirements/locks/linux/py314/runtime.txt pyproject.toml
.venv/bin/python -m piptools compile --rebuild --no-config --pip-args=--isolated --cache-dir $TMPDIR/brini-pip-tools-cache --index-url https://pypi.org/simple --extra development --strip-extras --generate-hashes --output-file requirements/locks/linux/py314/development.txt pyproject.toml
.venv/bin/python -m pip check
```

SHA-256 hashes establish that an artifact matches the bytes authorized by the lock. They do not establish publisher identity or byte-for-byte build reproducibility. Package source authorization is separate: E0.1 authorizes only `https://pypi.org/simple`; no extra index, direct URL, VCS, or local package source is authorized.

The toolchain is pinned by `bootstrap/py314.txt`; pip 26.2.2 and pip-tools 7.7.0 were used for the verified Python 3.14 locks. Update those pins only through an intentional, reviewed lock regeneration under an authorized source. Python 3.12 and 3.13 lock sets remain pending until corresponding environments are available and tested.

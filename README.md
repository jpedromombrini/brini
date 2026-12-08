# Brini

**Vendor-Agnostic AI Engineering Framework**
**Technical Preview** · Python target 3.12+ (Python 3.14/Linux locally verified)

Brini is an open, provider-independent engineering framework for organizing reusable agent skills, authorized project context, workflow contracts, and supervised AI-assisted work. Its core is designed to remain usable without a provider-specific runtime.

> Bach is Brini's historical development codename. Existing `bach` commands, configuration aliases, and persistent state paths remain supported for compatibility.

## What is implemented

- Versioned, locally resolved JSON Schema contracts and deterministic validation.
- Portable agent profiles, Agent Skills, a local Skill Catalog, and sequential reference workflows.
- Allowlist-first local context resolution with classification, bounded reads, provenance, and integrity checks.
- An append-only state journal with deterministic replay, snapshots, and explicitly selected Assisted lifecycle records.
- A vendor-agnostic Generic Adapter and a Codex Native Adapter with a minimal CLI for supervised Direct execution.
- A synthetic .NET Minimal API fixture and a reviewed, accepted first native Codex pilot.

These capabilities do not make Assisted Mode a technical security boundary. The CLI and records provide procedural supervision; they do not authenticate human authority, isolate a same-user executor, or prove what a provider loaded. Enforced Mode is unavailable. Claude Code and Gemini CLI interoperability is not demonstrated. Some original acceptance procedures remain Partial, Blocked, or Pending; see the roadmap and acceptance matrix.

## Architecture principles

- Keep contracts, state, skills, and workflows independent of providers.
- Prefer the least complex sufficient strategy: skills first, selective delegation only when justified.
- Resolve only explicitly authorized context; skills do not grant access or permissions.
- Keep the journal authoritative and replay deterministic.
- Fail closed when required capabilities or authorization are unavailable.
- Distinguish demonstrated behavior from plans, simulations, and deferred requirements.

See [architecture overview](docs/architecture/PUBLIC-OVERVIEW.md), [development setup](docs/DEVELOPMENT.md), and [security boundaries](SECURITY.md).

## Quick start

On the locally verified Python 3.14/Linux environment, create the isolated project environment and install the pinned development dependencies:

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip --isolated install --index-url https://pypi.org/simple --require-hashes -r requirements/locks/linux/py314/development.txt
./brini --help
.venv/bin/python scripts/validation/validate.py
.venv/bin/python -m pytest -p no:cacheprovider -q
```

Python 3.12 is the minimum declared target, but only Python 3.14 on Linux has been locally verified. Python 3.12/3.13 and other operating systems are not yet verified. See [DEVELOPMENT.md](docs/DEVELOPMENT.md) for the pinned toolchain and platform limitations; do not install into system Python.

The legacy invocations `./bach` and `.venv/bin/python -m scripts.bach --help` remain available. The canonical command is `./brini` (or `python -m scripts.brini` from the checkout).

## Codex Native Adapter

The Codex adapter is an optional thin integration with a locally installed Codex CLI. It discovers the selected executable and its locally exposed capabilities, prepares an authorized work package, and requires an explicit human confirmation bound to the current package and executor identity before a run. It revalidates collected artifacts for human review.

The accepted scope is Assisted Mode and Direct execution. A real provider invocation or transfer always requires separate, exact human authorization. Provider-side context visibility cannot be fully observed by this framework. The adapter does not authenticate the operator or create Enforced Mode. See the [Codex adapter guide](adapters/codex/README.md) before use.

## Roadmap

The project has accepted foundations for contracts, skills, context resolution, state, Assisted Governance, and a bounded Codex increment. Full E0.5 Enforced Governance remains incomplete; E0.7's other executor increments and later phases are not implied by this Technical Preview. See the [public roadmap](docs/ROADMAP.md) for status and deferred work.

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) before proposing changes. Keep changes small, add deterministic tests, preserve historical identifiers and evidence, and document limitations. Do not submit credentials, private state, raw prompts, provider output, or qualification artifacts.

## License

Brini is licensed under the [Apache License 2.0](LICENSE). Project materials are copyright © 2026 João Pedro Marques Mombrini and contributors. Third-party materials retain their stated licenses and notices.

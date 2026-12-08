# DF-01 — Brini Self-Hosting Pilot

Status: DF-01A foundation implemented in the public checkout. The Brini Doctor command (DF-01B) is not implemented or run by this increment. This procedure is self-contained and uses no private Bach evidence.

## DF-01A implementation boundary

The CLI retains the E0.7 synthetic fixture path and adds repository-contained project descriptors to `demand prepare`. Project descriptors are strict JSON using the existing demand v3 and task v2 contracts. They select only Assisted assurance and Direct execution.

A project descriptor has exactly these top-level fields:

```json
{
  "demand_format_version": "1.0.0",
  "demand": {},
  "task": {},
  "workspace_files": [],
  "context": {},
  "validation": {"id": "brini-doctor-v1"}
}
```

- `demand` and `task` are validated against the canonical v3/v2 contracts. Task inputs must appear in the project source allowlist; `expected_artifacts` is the exact writable artifact allowlist.
- Each `workspace_files` item is either `{ "path": "...", "mode": "copy", "sha256": "..." }` or `{ "path": "...", "mode": "empty" }`. Resolver project sources must be a subset of this list; task inputs and expected artifacts must be resolver-authorized project sources. Additional runtime files may be materialized only when individually listed here. `copy` requires the path to exist in the published `HEAD` tree, reads a regular single-link worktree file, and verifies its hash before and after copying. This permits a reviewed local edit to a published file while excluding untracked files. `empty` creates an output placeholder only when the path is absent from both the checkout and its `HEAD` tree.
- `empty` is accepted only for declared output artifacts. Preparation is bounded to 256 workspace files, 8 MiB per copied file, and 32 MiB total copied content; resolver policy sources are capped at 64.
- Paths are canonical POSIX-relative paths. Absolute paths, traversal, symlinks, and private/local areas such as `.git`, `.aws`, `.codex`, `.venv`, `.local`, `.bach`, `private`, `evidence`, `qualification`, `credentials`, `.env`, and `auth.json` are rejected.
- `context.skill_catalog` must be the repository's `skills/catalog.yaml`; project files use the dedicated `project` root and skills use the canonical `skills` root. The existing Context Resolver enforces classifications and source/skill permission intersections. Every workspace file, including native workspace files not selected as resolver text, is included by path and digest in the displayed digest-bound authorization manifest because the executor can access the dedicated workspace.
- `validation.id` selects only a repository-owned fixed validator: `brini-foundation-v1` runs the fixed foundation regression paths, and `brini-doctor-v1` runs only `tests/cli/test_doctor.py`. Descriptors cannot supply commands, arguments, shell snippets, or executable paths.

Preparation writes a new private workspace outside the checkout by staging exactly the authorized project files and atomically renaming the staging directory. Non-artifacts are read-only; only declared artifacts are writable. File and directory modes are bound into private run state and rechecked. The checkout is read-only input. The Generic Adapter prepares the package and later collects exactly the declared artifacts, validates their hashes, and records the result in the existing Assisted StateStore lifecycle.

Nothing is transferred during `prepare`, `context`, validation, collection, or review. `run --executor codex` remains a separate Direct Assisted operation requiring an interactive terminal and exact digest-bound human confirmation. The existing Codex Native Adapter inspects the executor/configuration. An uncertain invocation is not retried automatically; recovery preserves the journal/workspace and blocks another invocation until human reconciliation. Assisted Mode remains procedural and makes no Enforced Mode guarantee. Bach commands and the E0.7 fixture remain supported.

## DF-01B authorized use procedure

Before creating a descriptor, verify the public checkout revision and that its worktree contains only the reviewed DF-01A changes, then capture the current source hashes and exact allowlists. A live GitHub synchronization check remains outstanding until SSH access works. Create a new workspace outside the checkout and use a private dedicated state root. The selected Codex configuration must explicitly trust the exact workspace path and contain only the reviewed native context sources; configure it separately before the run.

```sh
./brini --state-root /tmp/brini-df-001-state demand prepare --descriptor demands/BRINI-DF-001.json \
  --workspace /tmp/brini-df-001-workspace \
  --assurance assisted --strategy direct
./brini --state-root /tmp/brini-df-001-state demand context BRINI-DF-001
./brini --state-root /tmp/brini-df-001-state demand run BRINI-DF-001 --executor codex
./brini --state-root /tmp/brini-df-001-state demand resume BRINI-DF-001
./brini --state-root /tmp/brini-df-001-state demand validate BRINI-DF-001
./brini --state-root /tmp/brini-df-001-state demand review BRINI-DF-001
```

Inspect the displayed source and artifact manifests, Codex profile/configuration, destination, and authorization digest. Enter the exact confirmation only when the reviewed manifest is correct. `context` is display-only. Never retry after interruption, nonzero exit, or uncertain process creation; preserve state and reconcile with a human. Review the artifact diff and validation before collecting the result into the main checkout. This procedure does not authorize commit or push.

## Proposed DF-01B context and artifact manifest

[DF-01B-CONTEXT-MANIFEST.yaml](DF-01B-CONTEXT-MANIFEST.yaml) records the exact proposed local workspace inventory, resolver-selected sources, task inputs, artifact allowlist, and SHA-256 values. It is a review proposal, not an executable demand descriptor and not authorization to transfer context or execute a model. Before DF-01B, verify synchronization with the published remote, refresh every digest against the reviewed checkout, create the strict JSON descriptor required by DF-01A, and require human review of the exact displayed manifest. No globs are used in the proposed inventory.

## Acceptance procedure and measurable criteria

DF-01A acceptance is local and deterministic; no model or Codex process is needed. Use an isolated Python 3.14/Linux environment with the repository's pinned development lock:

```sh
./.venv/bin/python -m pytest -p no:cacheprovider -q tests/cli/test_dogfooding.py tests/cli/test_bach.py
./.venv/bin/python -m pytest -p no:cacheprovider -q
./.venv/bin/python scripts/validation/validate.py
./.venv/bin/python -m pip check
git diff --check
git status --short
```

Acceptance requires: (1) fixture E0.7 and Bach tests pass; (2) project preparation copies only the exact listed files and preserves the source checkout; (3) hash mismatch, external paths, traversal, symlinks, duplicate/invalid descriptor data, private paths, unlisted workspace changes, and unauthorized artifact changes fail closed; (4) only the expected artifacts are writable/collectable and their digests are validated before review; (5) an Assisted Direct run persists and recovers through StateStore; (6) validators are fixed by ID and invoke no descriptor-provided command; (7) no transfer occurs before exact human confirmation, and uncertain external outcomes do not trigger retries; and (8) no schema, contract, or E0.7 acceptance change is introduced.

The public checkout has no separate definition labeled D32; this self-contained procedure uses D32 as the acceptance gate name supplied for the dogfooding pilot. The GitHub remote could not be fetched in the current environment because SSH returned `Permission denied (publickey)`. Confirm remote synchronization separately before any DF-01B transfer. Do not commit or push without explicit authorization.

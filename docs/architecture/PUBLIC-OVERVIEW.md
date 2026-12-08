# Brini Architecture Overview

Brini is a Vendor-Agnostic AI Engineering Framework. Bach is the historical development codename and remains a compatibility identity for selected commands, configuration, and state paths.

## Components

- **Contracts and validator:** versioned JSON Schemas, offline registry resolution, and deterministic semantic validation.
- **Agents and skills:** portable responsibility profiles and reusable `SKILL.md` procedures. Skills provide knowledge, not authority.
- **Context resolver:** local allowlist-first resolution with classification, permission intersection, resource limits, integrity, and provenance.
- **Generic Adapter:** provider-independent preparation and artifact collection.
- **Codex Native Adapter:** optional local CLI integration for explicitly selected Assisted Direct work.
- **StateStore:** append-only JSONL journal, deterministic reducer, rebuildable snapshots, and lifecycle continuity.

## Assurance boundary

Assisted records are procedural facts. They are not authenticated approvals and do not establish a trusted security boundary. The current adapter does not authenticate the human operator or guarantee which context a provider may independently access. Enforced Mode remains unavailable and must not be inferred from local validation or native executor prompts.

## Compatibility and identity

`brini.yaml` is the canonical root manifest. `bach.yaml` remains a legacy alias; version conflicts are rejected. `brini` is the canonical CLI. `bach` and `scripts.bach` remain callable. Existing Bach persistent state and dedicated Codex-home paths are reused in place when the corresponding Brini path does not exist. No automatic data migration or merge occurs. Contract UUIDs and historical acceptance records are independent of the product name. The identity decision is recorded in [ADR-047](../decisions/ADR-047.md).

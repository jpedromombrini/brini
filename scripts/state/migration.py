"""Offline validation of an explicit state-foundation migration plan.

Validation does not convert data, authorize a root, or append migration events.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any

from scripts.validation.contracts import ContractRegistry, ContractValidationError, validate_event_journal

from .engine import StateError, canonical_json, is_valid_status_transition

_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_SOURCE_VERSIONS = {
    "demand": {"1.0.0", "2.0.0", "3.0.0"},
    "event": {"1.0.0", "2.0.0"},
    "execution": {"1.0.0", "2.0.0"},
    "state": {"1.0.0"},
}
def _validate_event_v1_history(events: Sequence[Mapping[str, Any]], demand_id: str) -> None:
    """Validate the journal invariants representable by the flat event@1 format."""
    seen_event_ids: set[str] = set()
    previous_status: str | None = None
    for expected_revision, event in enumerate(events, start=1):
        event_id = event.get("event_id")
        if event_id in seen_event_ids:
            raise StateError("legacy event@1 journal contains a duplicate event identity")
        seen_event_ids.add(event_id)
        if event.get("demand_id") != demand_id:
            raise StateError("legacy event@1 journal contains a cross-demand event")
        if event.get("revision") != expected_revision:
            raise StateError("legacy event@1 revisions are incomplete or out of order")
        if previous_status is not None and event.get("from_status") != previous_status:
            raise StateError("legacy event@1 status history is discontinuous")
        from_status = event.get("from_status")
        to_status = event.get("to_status")
        if not is_valid_status_transition(from_status, to_status):
            raise StateError("legacy event@1 contains an invalid status transition")
        previous_status = to_status


def validate_migration_plan(
    plan: Mapping[str, Any],
    source_documents: Mapping[str, Any],
    *,
    registry: ContractRegistry | None = None,
) -> dict[str, Any]:
    """Validate exact source/target references and explicit root selection.

    `source_documents` maps each logical contract name to a document or to an
    ordered event array. The function is validation-only: it performs no
    conversion, filesystem write, root authentication, or trusted migration.
    """
    registry = registry or ContractRegistry()
    required = {"migration_id", "demand_id", "sources", "targets", "root_execution_id", "root_execution_sha256"}
    if not isinstance(plan, Mapping) or set(plan) != required:
        raise StateError("migration plan fields are incomplete or unsupported")
    if not isinstance(source_documents, Mapping) or any(not isinstance(name, str) for name in source_documents):
        raise StateError("migration source documents must be keyed by logical contract name")
    if not _ID.fullmatch(plan["migration_id"]) or not _ID.fullmatch(plan["demand_id"]):
        raise StateError("migration identity is invalid")
    sources = plan["sources"]
    targets = plan["targets"]
    if not isinstance(sources, list) or not isinstance(targets, list):
        raise StateError("migration source and target references must be arrays")

    source_names: set[str] = set()
    normalized_sources: list[dict[str, str]] = []
    for source in sources:
        expected_keys = {"name", "version", "schema_id", "document_sha256"}
        if not isinstance(source, Mapping) or set(source) != expected_keys:
            raise StateError("migration source reference is incomplete")
        name, version = source["name"], source["version"]
        if not isinstance(name, str) or not isinstance(version, str):
            raise StateError("migration source contract name and version must be strings")
        if name not in _SOURCE_VERSIONS or version not in _SOURCE_VERSIONS[name]:
            raise StateError("migration source contract version is unsupported")
        if name in source_names or name not in source_documents:
            raise StateError("migration source is duplicated or its document is missing")
        source_names.add(name)
        entry, _ = registry.resolve(name, version)
        if (
            not isinstance(source["schema_id"], str)
            or source["schema_id"] != entry["schema_id"]
            or not isinstance(source["document_sha256"], str)
            or not _SHA256.fullmatch(source["document_sha256"])
        ):
            raise StateError("migration source identity or digest is invalid")
        document = source_documents[name]
        if hashlib.sha256(canonical_json(document)).hexdigest() != source["document_sha256"]:
            raise StateError("migration source document digest mismatch")
        documents = document if name in {"event", "execution"} and isinstance(document, list) else [document]
        for item in documents:
            try:
                registry.validate(name, item, version)
            except ContractValidationError as exc:
                raise StateError(f"migration source {name}@{version} failed validation") from exc
        if name == "event":
            if version == "2.0.0":
                try:
                    validate_event_journal(documents)
                except (ContractValidationError, KeyError) as exc:
                    raise StateError("legacy event journal is invalid") from exc
                if any(item.get("event_type") == "delegation_recorded" for item in documents):
                    raise StateError("legacy delegation history lacks complete parent lineage and requires human reconciliation")
            else:
                _validate_event_v1_history(documents, plan["demand_id"])
        if name in {"demand", "state"} and document.get("demand_id") != plan["demand_id"]:
            raise StateError(f"migration {name} identity does not match its source document")
        if name == "execution":
            ids = [item.get("execution_id") for item in documents]
            if len(ids) != len(set(ids)):
                raise StateError("legacy execution identities are ambiguous")
            if version == "2.0.0" and any(item.get("demand_id") != plan["demand_id"] for item in documents):
                raise StateError("legacy execution belongs to another demand")
        normalized_sources.append({key: source[key] for key in sorted(expected_keys)})

    if "demand" not in source_names:
        raise StateError("migration requires one exact demand source")
    if "execution" in source_names and "demand" not in source_names:
        raise StateError("execution migration requires its demand source")
    if set(source_documents) != source_names:
        raise StateError("migration source documents must exactly match the declared source manifest")

    if {"state", "event"}.issubset(source_names):
        snapshot = source_documents["state"]
        journal = source_documents["event"]
        journal = journal if isinstance(journal, list) else [journal]
        expected_revision = journal[-1]["revision"] if journal else 0
        expected_last_event_id = journal[-1]["event_id"] if journal else None
        if snapshot["revision"] != expected_revision or snapshot["last_event_id"] != expected_last_event_id:
            raise StateError("legacy state checkpoint does not match its exact event journal revision and event identity")

    expected_targets = {"demand": "3.0.0", "event": "3.0.0", "state": "2.0.0"}
    target_map: dict[str, str] = {}
    for target in targets:
        if not isinstance(target, Mapping) or set(target) != {"name", "version", "schema_id"}:
            raise StateError("migration target reference is incomplete")
        name, version = target["name"], target["version"]
        if name in target_map or expected_targets.get(name) != version:
            raise StateError("migration target version is unsupported or duplicated")
        entry, _ = registry.resolve(name, version)
        if target["schema_id"] != entry["schema_id"]:
            raise StateError("migration target schema identity is inconsistent")
        target_map[name] = version
    if target_map != expected_targets:
        raise StateError("migration must name exact demand@3, event@3, and state@2 targets")

    # Only documents already bound to exact registry entries and digests may
    # participate in root validation. Undeclared history is rejected above.
    execution_documents = source_documents.get("execution", [])
    execution_documents = execution_documents if isinstance(execution_documents, list) else [execution_documents]
    root_id = plan["root_execution_id"]
    root_digest = plan["root_execution_sha256"]
    source_demand = source_documents["demand"]
    if execution_documents:
        execution_source = next(source for source in sources if source["name"] == "execution")
        if execution_source["version"] != "2.0.0":
            raise StateError(
                "execution@1.0.0 lacks demand ownership and delegation fields and cannot establish a migration root"
            )
        if not isinstance(root_id, str) or not _ID.fullmatch(root_id) or not isinstance(root_digest, str) or not _SHA256.fullmatch(root_digest):
            raise StateError("execution history requires an explicit root identity and digest")
        matches = [item for item in execution_documents if item.get("execution_id") == root_id]
        if len(matches) != 1:
            raise StateError("explicit migration root does not identify exactly one source execution")
        root = matches[0]
        if hashlib.sha256(canonical_json(root)).hexdigest() != root_digest:
            raise StateError("explicit migration root digest does not match the source execution")
        if root["demand_id"] != plan["demand_id"]:
            raise StateError("explicit migration root belongs to another demand")
        if "delegation" in root:
            raise StateError("a delegated source execution cannot be selected as root")
        if source_demand.get("schema_version") == "3.0.0" and source_demand.get("root_execution_id") != root_id:
            raise StateError("explicit migration root differs from the source demand root identity")
    elif root_id is not None or root_digest is not None:
        raise StateError("planning-stage migration without executions must not invent a root identity")
    elif source_demand.get("schema_version") == "3.0.0" and source_demand.get("root_execution_id") is not None:
        raise StateError("planning-stage demand root identity has no matching execution history")

    canonical = {
        "migration_id": plan["migration_id"],
        "demand_id": plan["demand_id"],
        "sources": sorted(normalized_sources, key=lambda item: (item["name"], item["version"])),
        "targets": sorted(
            [{"name": name, "version": version, "schema_id": registry.resolve(name, version)[0]["schema_id"]}
             for name, version in target_map.items()],
            key=lambda item: item["name"],
        ),
        "root_execution_id": root_id,
        "root_execution_sha256": root_digest,
    }
    return {**canonical, "migration_manifest_sha256": hashlib.sha256(canonical_json(canonical)).hexdigest()}

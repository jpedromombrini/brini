from __future__ import annotations

import copy

import pytest

from scripts.state.engine import StateError
from scripts.state.migration import validate_migration_plan
from scripts.validation.contracts import ContractValidationError
from scripts.state.engine import canonical_json
import hashlib


def document_digest(document):
    return hashlib.sha256(canonical_json(document)).hexdigest()


def test_new_canonical_contracts_have_stable_new_ids_and_preserve_old_revisions(registry):
    assert len(registry.entries_by_id) == 24
    assert registry.resolve("event", "4.0.0")[0]["schema_id"] == "urn:uuid:cb9ad1e8-69be-472d-9187-1c80ca1e8329"
    assert registry.resolve("state", "3.0.0")[0]["schema_id"] == "urn:uuid:10e40c84-85ed-4373-89ae-36cc987dd86f"
    assert registry.resolve("event", "3.0.0")[0]["schema_id"] == "urn:uuid:a000cdd2-bddf-4364-9177-c485d8d30ea9"
    assert registry.resolve("state", "2.0.0")[0]["schema_id"] == "urn:uuid:2ecf0d7e-8e53-4999-b3a6-0e69fb98e12f"
    assert registry.resolve("event", "2.0.0")[0]["schema_id"] == "urn:uuid:689eba83-3bb1-4113-92e3-4c25f71b12d5"
    assert registry.resolve("state", "1.0.0")[0]["schema_id"] == "urn:uuid:fe4c552e-5619-473a-9e53-fb9dfe0d80c0"


def _migration(source_demand_v2, source_execution_v2, *, root=True, delegated=False):
    demand = copy.deepcopy(source_demand_v2)
    execution = copy.deepcopy(source_execution_v2)
    if delegated:
        execution["delegation"] = {
            "delegation_id": "DEL-1", "parent_execution_id": "EXEC-PARENT", "parent_delegation_id": None,
            "depth": 1, "justification": "Synthetic", "scope_sha256": "c" * 64,
            "scope_expansion": False,
        }
    documents = {"demand": demand, "execution": [execution]}
    sources = [
        {"name": "demand", "version": "2.0.0", "schema_id": "urn:uuid:2bf02351-03ed-46fb-98fa-8de6029146d4",
         "document_sha256": document_digest(demand)},
        {"name": "execution", "version": "2.0.0", "schema_id": "urn:uuid:cedcf242-78b4-4bb6-a7bd-1ce57d10260e",
         "document_sha256": document_digest([execution])},
    ]
    plan = {
        "migration_id": "MIG-1", "demand_id": demand["demand_id"], "sources": sources,
        "targets": [
            {"name": "demand", "version": "3.0.0", "schema_id": "urn:uuid:e8c5f2b8-b5bb-4974-9110-761690d2edb6"},
            {"name": "event", "version": "3.0.0", "schema_id": "urn:uuid:a000cdd2-bddf-4364-9177-c485d8d30ea9"},
            {"name": "state", "version": "2.0.0", "schema_id": "urn:uuid:2ecf0d7e-8e53-4999-b3a6-0e69fb98e12f"},
        ],
        "root_execution_id": execution["execution_id"] if root else None,
        "root_execution_sha256": document_digest(execution) if root else None,
    }
    return plan, documents


def test_migration_requires_exact_contract_refs_and_explicit_root_for_execution_history(
    registry, source_demand_v2, source_execution_v2
):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    result = validate_migration_plan(plan, documents, registry=registry)
    assert result["root_execution_id"] == "EXEC-ROOT"
    assert len(result["migration_manifest_sha256"]) == 64
    assert {source["name"] for source in result["sources"]} == set(documents)
    execution_source = next(source for source in result["sources"] if source["name"] == "execution")
    assert execution_source["version"] == "2.0.0"
    assert "delegation" not in documents["execution"][0]

    no_root, docs = _migration(source_demand_v2, source_execution_v2, root=False)
    with pytest.raises(StateError, match="explicit root identity"):
        validate_migration_plan(no_root, docs, registry=registry)


def test_migration_rejects_unknown_or_mismatched_source_digest(registry, source_demand_v2, source_execution_v2):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    plan["sources"][0]["document_sha256"] = "f" * 64
    with pytest.raises(StateError, match="digest mismatch"):
        validate_migration_plan(plan, documents, registry=registry)


def test_migration_rejects_undeclared_execution_history_and_missing_manifest_source(
    registry, source_demand_v2, source_execution_v2
):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    plan["sources"] = [source for source in plan["sources"] if source["name"] != "execution"]
    with pytest.raises(StateError, match="exactly match the declared source manifest"):
        validate_migration_plan(plan, documents, registry=registry)

    plan, documents = _migration(source_demand_v2, source_execution_v2)
    documents.pop("execution")
    with pytest.raises(StateError, match="document is missing"):
        validate_migration_plan(plan, documents, registry=registry)


def test_migration_rejects_execution_schema_and_digest_mismatches(registry, source_demand_v2, source_execution_v2):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    plan["sources"][1]["schema_id"] = "urn:uuid:f1c757f2-6c3c-43ec-b698-010a369d617b"
    with pytest.raises(StateError, match="source identity or digest is invalid"):
        validate_migration_plan(plan, documents, registry=registry)

    plan, documents = _migration(source_demand_v2, source_execution_v2)
    plan["sources"][1]["document_sha256"] = "f" * 64
    with pytest.raises(StateError, match="document digest mismatch"):
        validate_migration_plan(plan, documents, registry=registry)

    plan, documents = _migration(source_demand_v2, source_execution_v2)
    documents["execution"][0]["schema_version"] = "1.0.0"
    plan["sources"][1]["document_sha256"] = document_digest(documents["execution"])
    plan["root_execution_sha256"] = document_digest(documents["execution"][0])
    with pytest.raises(StateError, match=r"source execution@2\.0\.0 failed validation"):
        validate_migration_plan(plan, documents, registry=registry)


def test_execution_v1_missing_demand_and_delegation_fields_cannot_establish_root(
    registry, source_demand_v2, source_execution_v2
):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    execution_v1 = {
        "schema_version": "1.0.0", "execution_id": "EXEC-ROOT", "task_id": "TASK-1",
        "adapter_id": "generic", "library_revision": "a" * 40, "context_sha256": "b" * 64,
        "created_at": "2026-12-02T12:00:00Z",
    }
    assert "demand_id" not in execution_v1
    assert "delegation" not in execution_v1
    documents["execution"] = [execution_v1]
    entry, _ = registry.resolve("execution", "1.0.0")
    plan["sources"][1] = {
        "name": "execution", "version": "1.0.0", "schema_id": entry["schema_id"],
        "document_sha256": document_digest(documents["execution"]),
    }
    plan["root_execution_id"] = "EXEC-ROOT"
    plan["root_execution_sha256"] = document_digest(execution_v1)

    with pytest.raises(StateError, match="lacks demand ownership and delegation fields"):
        validate_migration_plan(plan, documents, registry=registry)


def test_migration_rejects_execution_v2_missing_demand_identity(registry, source_demand_v2, source_execution_v2):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    documents["execution"][0].pop("demand_id")
    plan["sources"][1]["document_sha256"] = document_digest(documents["execution"])
    plan["root_execution_sha256"] = document_digest(documents["execution"][0])
    with pytest.raises(StateError, match=r"source execution@2\.0\.0 failed validation"):
        validate_migration_plan(plan, documents, registry=registry)


def test_migration_rejects_cross_demand_execution_root(registry, source_demand_v2, source_execution_v2):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    documents["execution"][0]["demand_id"] = "OTHER-DEMAND"
    plan["sources"][1]["document_sha256"] = document_digest(documents["execution"])
    plan["root_execution_sha256"] = document_digest(documents["execution"][0])
    with pytest.raises(StateError, match="belongs to another demand"):
        validate_migration_plan(plan, documents, registry=registry)


def test_migration_rejects_conflicting_source_entries_and_root_digest(
    registry, source_demand_v2, source_execution_v2
):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    plan["sources"].append(copy.deepcopy(plan["sources"][1]))
    with pytest.raises(StateError, match="duplicated"):
        validate_migration_plan(plan, documents, registry=registry)

    plan, documents = _migration(source_demand_v2, source_execution_v2)
    plan["root_execution_sha256"] = "f" * 64
    with pytest.raises(StateError, match="root digest does not match"):
        validate_migration_plan(plan, documents, registry=registry)


@pytest.mark.parametrize(("field", "value"), [
    ("name", []), ("version", None), ("schema_id", {}), ("document_sha256", None),
])
def test_migration_rejects_malformed_source_reference_types(
    registry, source_demand_v2, source_execution_v2, field, value
):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    plan["sources"][0][field] = value
    with pytest.raises(StateError):
        validate_migration_plan(plan, documents, registry=registry)


def _legacy_event_v1(event_id, demand_id, revision, from_status, to_status):
    return {
        "schema_version": "1.0.0", "event_id": event_id, "demand_id": demand_id,
        "revision": revision, "from_status": from_status, "to_status": to_status,
        "created_at": "2026-12-02T12:00:00Z",
    }


def _declare_event_source(plan, documents, registry, version):
    entry, _ = registry.resolve("event", version)
    plan["sources"].append({
        "name": "event", "version": version, "schema_id": entry["schema_id"],
        "document_sha256": document_digest(documents["event"]),
    })


def test_migration_accepts_explicit_valid_event_v1_history_and_manifests_it(
    registry, source_demand_v2, source_execution_v2
):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    documents["event"] = [
        _legacy_event_v1("EVT-1", "DEM-MIGRATE", 1, "created", "planning"),
        _legacy_event_v1("EVT-2", "DEM-MIGRATE", 2, "planning", "blocked"),
    ]
    _declare_event_source(plan, documents, registry, "1.0.0")

    result = validate_migration_plan(plan, documents, registry=registry)

    event_source = next(source for source in result["sources"] if source["name"] == "event")
    assert event_source["version"] == "1.0.0"
    assert event_source["schema_id"] == registry.resolve("event", "1.0.0")[0]["schema_id"]
    assert event_source["document_sha256"] == document_digest(documents["event"])


@pytest.mark.parametrize("case", ["duplicate_id", "revision_gap", "discontinuous_status"])
def test_migration_rejects_invalid_event_v1_identity_and_ordering(
    registry, source_demand_v2, source_execution_v2, case
):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    events = [
        _legacy_event_v1("EVT-1", "DEM-MIGRATE", 1, "created", "planning"),
        _legacy_event_v1("EVT-2", "DEM-MIGRATE", 2, "planning", "blocked"),
    ]
    if case == "duplicate_id":
        events[1]["event_id"] = events[0]["event_id"]
    elif case == "revision_gap":
        events[1]["revision"] = 3
    else:
        events[1]["from_status"] = "discovery"
    documents["event"] = events
    _declare_event_source(plan, documents, registry, "1.0.0")

    with pytest.raises(StateError, match="legacy event@1"):
        validate_migration_plan(plan, documents, registry=registry)


def test_migration_rejects_ambiguous_or_delegated_root(registry, source_demand_v2, source_execution_v2):
    plan, documents = _migration(source_demand_v2, source_execution_v2, delegated=True)
    with pytest.raises(StateError, match="delegated source execution"):
        validate_migration_plan(plan, documents, registry=registry)

    plan, documents = _migration(source_demand_v2, source_execution_v2)
    documents["execution"].append(copy.deepcopy(documents["execution"][0]))
    plan["sources"][1]["document_sha256"] = document_digest(documents["execution"])
    with pytest.raises(StateError, match="ambiguous"):
        validate_migration_plan(plan, documents, registry=registry)


def test_migration_does_not_fallback_to_wrong_target_version(registry, source_demand_v2, source_execution_v2):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    plan["targets"][1]["version"] = "2.0.0"
    with pytest.raises(StateError, match="target version"):
        validate_migration_plan(plan, documents, registry=registry)


def test_legacy_delegation_history_requires_explicit_lineage_reconciliation(
    registry, source_demand_v2, source_execution_v2
):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    event_entry, _ = registry.resolve("event", "2.0.0")
    events = [{
        "schema_version": "2.0.0", "event_id": "EVT-1", "operation_id": "OP-1",
        "demand_id": source_demand_v2["demand_id"], "revision": 1, "previous_revision": 0,
        "event_type": "delegation_recorded",
        "payload": {"delegation_id": "DEL-1", "parent_execution_id": "EXEC-ROOT", "depth": 1,
                    "justification": "Legacy history requires an explicit lineage map"},
        "created_at": "2026-12-02T12:00:00Z",
    }]
    documents["event"] = events
    plan["sources"].append({
        "name": "event", "version": "2.0.0", "schema_id": event_entry["schema_id"],
        "document_sha256": document_digest(events),
    })
    with pytest.raises(StateError, match="requires human reconciliation"):
        validate_migration_plan(plan, documents, registry=registry)


def test_migration_demand_v3_root_must_match_explicit_execution_history(registry, source_execution_v2):
    demand = {
        "schema_version": "3.0.0", "demand_id": "DEM-MIGRATE", "project_id": "PROJECT-1",
        "objective": "Synthetic migration demand", "workflow_id": "reference", "library_revision": "a" * 40,
        "root_execution_id": "EXEC-ROOT",
    }
    execution = copy.deepcopy(source_execution_v2)
    demand_entry, _ = registry.resolve("demand", "3.0.0")
    plan, documents = _migration(
        {"schema_version": "2.0.0", "demand_id": "DEM-MIGRATE"}, execution
    )
    documents["demand"] = demand
    plan["sources"][0] = {
        "name": "demand", "version": "3.0.0", "schema_id": demand_entry["schema_id"],
        "document_sha256": document_digest(demand),
    }
    assert validate_migration_plan(plan, documents, registry=registry)["root_execution_id"] == "EXEC-ROOT"

    demand["root_execution_id"] = "EXEC-DECOY"
    plan["sources"][0]["document_sha256"] = document_digest(demand)
    with pytest.raises(StateError, match="differs from the source demand"):
        validate_migration_plan(plan, documents, registry=registry)


def test_migration_state_identity_and_checkpoint_must_match_source_journal(
    registry, source_demand_v2, source_execution_v2
):
    plan, documents = _migration(source_demand_v2, source_execution_v2)
    state_entry, _ = registry.resolve("state", "1.0.0")
    event_entry, _ = registry.resolve("event", "1.0.0")
    state = {
        "schema_version": "1.0.0", "demand_id": "DEM-MIGRATE", "revision": 0,
        "status": "created", "correction_cycles": 0, "last_event_id": None,
    }
    events = []
    documents["state"] = state
    documents["event"] = events
    plan["sources"].extend([
        {"name": "state", "version": "1.0.0", "schema_id": state_entry["schema_id"],
         "document_sha256": document_digest(state)},
        {"name": "event", "version": "1.0.0", "schema_id": event_entry["schema_id"],
         "document_sha256": document_digest(events)},
    ])
    validate_migration_plan(plan, documents, registry=registry)

    state["revision"] = 1
    state["last_event_id"] = "EVT-1"
    plan["sources"][2]["document_sha256"] = document_digest(state)
    with pytest.raises(StateError, match="checkpoint does not match"):
        validate_migration_plan(plan, documents, registry=registry)

    state["demand_id"] = "OTHER-DEMAND"
    plan["sources"][2]["document_sha256"] = document_digest(state)
    with pytest.raises(StateError, match="state identity"):
        validate_migration_plan(plan, documents, registry=registry)


def test_event3_rejects_missing_parent_lineage_and_scope_expansion_without_auth_ref(registry, event_factory, demand_created):
    invalid = event_factory("delegation_recorded", {
        "delegation_id": "D1", "execution_id": "CHILD", "attempt_number": 1,
        "root_execution_id": "ROOT", "parent_execution_id": "ROOT", "parent_delegation_id": None, "depth": 1,
        "justification": "Synthetic", "scope_sha256": "a" * 64, "scope_expansion": True,
        "authorization_ref": None,
    }, revision=2)
    with pytest.raises(ContractValidationError, match="scope-expanding delegation"):
        registry.validate("event", invalid, "3.0.0")

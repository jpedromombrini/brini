from __future__ import annotations

import copy
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from contracts import ContractRegistry, ContractValidationError


def _write_synthetic_registry(root, schemas):
    contracts_root = root / "contracts"
    entries = []
    for name, schema_id, schema in schemas:
        schema_path = contracts_root / "v1" / f"{name}.schema.json"
        schema_path.parent.mkdir(parents=True, exist_ok=True)
        schema.update({
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": schema_id,
        })
        content = json.dumps(schema, sort_keys=True, indent=2) + "\n"
        schema_path.write_text(content, encoding="utf-8")
        entries.append({
            "name": name,
            "version": "1.0.0",
            "schema_id": schema_id,
            "schema_file": f"v1/{name}.schema.json",
            "schema_sha256": hashlib.sha256(content.encode()).hexdigest(),
        })
    registry_path = contracts_root / "registry.json"
    registry_path.write_text(json.dumps({
        "registry_format_version": "1.0.0",
        "contracts": entries,
        "legacy_contracts": [],
        "aliases": {},
    }), encoding="utf-8")
    return registry_path


def test_local_registry_identity_and_resolution(registry):
    # E0.5 adds event@3/state@2 and event@4/state@3 while preserving the 20
    # previously published revisions byte-for-byte.
    assert len(registry.entries_by_id) == 24
    assert len(registry.entries_by_id) - 4 == 20
    assert registry.resolve("event", "3.0.0")[0]["schema_id"] == "urn:uuid:a000cdd2-bddf-4364-9177-c485d8d30ea9"
    assert registry.resolve("state", "2.0.0")[0]["schema_id"] == "urn:uuid:2ecf0d7e-8e53-4999-b3a6-0e69fb98e12f"
    assert registry.resolve("event", "4.0.0")[0]["schema_id"] == "urn:uuid:cb9ad1e8-69be-472d-9187-1c80ca1e8329"
    assert registry.resolve("state", "3.0.0")[0]["schema_id"] == "urn:uuid:10e40c84-85ed-4373-89ae-36cc987dd86f"
    for schema_id, entry in registry.entries_by_id.items():
        assert schema_id.startswith("urn:uuid:")
        resolved, schema = registry.resolve(entry["name"], entry["version"])
        assert resolved["schema_id"] == schema_id == schema["$id"]
    assert registry.resolve_alias("task.v1")[0]["version"] == "1.0.0"
    assert registry.resolve_alias("task.v2")[0]["version"] == "2.0.0"
    assert registry.resolve_alias("result.v1")[0]["name"] == "result"
    assert registry.resolve_alias("demand.v3")[0]["version"] == "3.0.0"


def test_demand_v3_identity_is_new_and_previous_revisions_are_preserved(registry):
    demand_v1, _ = registry.resolve("demand", "1.0.0")
    demand_v2, _ = registry.resolve("demand", "2.0.0")
    demand_v3, schema_v3 = registry.resolve("demand", "3.0.0")
    assert demand_v1["schema_id"] == "urn:uuid:8e635dae-8eb3-483d-93a2-0adac430386f"
    assert demand_v1["schema_sha256"] == "e8a5eda8ffec86e07cc81021cd037d99bd2ba33afb0a2d26bad221a341d2d6a9"
    assert demand_v2["schema_id"] == "urn:uuid:2bf02351-03ed-46fb-98fa-8de6029146d4"
    assert demand_v2["schema_sha256"] == "49de74238e0f6111ebde2bc5c187c30f24b17b4dcea58af2dc302c8ab2e1d257"
    assert demand_v3["schema_id"] == "urn:uuid:e8c5f2b8-b5bb-4974-9110-761690d2edb6"
    assert schema_v3["properties"]["root_execution_id"]["type"] == ["string", "null"]
    migration = json.loads((registry.contracts_root / "migrations/demand-v3-migration.json").read_text())
    assert [item["version"] for item in migration["sources"]] == ["1.0.0", "2.0.0"]
    assert migration["target"]["schema_id"] == demand_v3["schema_id"]
    assert migration["compatibility"]["automatic_payload_rewrite"] is False


def test_registry_resolution_does_not_open_network_connections(monkeypatch, registry):
    import socket

    def forbidden(*args, **kwargs):
        raise AssertionError("contract resolution attempted network access")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    for entry in registry.entries_by_name_version.values():
        registry.resolve(entry["name"], entry["version"])
    registry.resolve_alias("task.v2")


def test_unknown_and_legacy_identifiers_never_fall_back(registry):
    with pytest.raises(ContractValidationError, match="unknown canonical"):
        registry.resolve_id("urn:uuid:00000000-0000-4000-8000-000000000000")
    with pytest.raises(ContractValidationError, match="historical only"):
        registry.resolve_id("https://bach.example/contracts/v1/task.schema.json")
    with pytest.raises(ContractValidationError, match="exact contract version"):
        registry.resolve("task")


def test_unknown_alias_is_rejected(registry):
    with pytest.raises(ContractValidationError, match="unknown symbolic"):
        registry.resolve_alias("task.latest")


def test_registry_duplicate_entry_is_rejected(tmp_path, registry):
    source = registry.path
    document = json.loads(source.read_text())
    duplicate = copy.deepcopy(document["contracts"][0])
    document["contracts"] = [document["contracts"][0], duplicate]
    document["legacy_contracts"] = []
    document["aliases"] = {}
    registry_path = tmp_path / "contracts/registry.json"
    registry_path.parent.mkdir(parents=True)
    schema_destination = registry_path.parent / document["contracts"][0]["schema_file"]
    schema_destination.parent.mkdir(parents=True)
    shutil.copy2(source.parent / document["contracts"][0]["schema_file"], schema_destination)
    registry_path.write_text(json.dumps(document))
    with pytest.raises(ContractValidationError, match="duplicate registry contract mapping"):
        ContractRegistry(registry_path)


def test_registry_duplicate_schema_identity_is_rejected(tmp_path, registry):
    document = json.loads(registry.path.read_text())
    original = copy.deepcopy(document["contracts"][0])
    duplicate = copy.deepcopy(original)
    duplicate["name"] = "duplicate-identity"
    document["contracts"] = [original, duplicate]
    document["legacy_contracts"] = []
    document["aliases"] = {}
    registry_path = tmp_path / "contracts/registry.json"
    registry_path.parent.mkdir(parents=True)
    destination = registry_path.parent / original["schema_file"]
    destination.parent.mkdir(parents=True)
    shutil.copy2(registry.path.parent / original["schema_file"], destination)
    registry_path.write_text(json.dumps(document))
    with pytest.raises(ContractValidationError, match="duplicate canonical schema identifier"):
        ContractRegistry(registry_path)


def test_registry_schema_path_cannot_escape_contract_root(tmp_path, registry):
    document = json.loads(registry.path.read_text())
    document["contracts"] = [copy.deepcopy(document["contracts"][0])]
    document["contracts"][0]["schema_file"] = "../README.md"
    document["legacy_contracts"] = []
    document["aliases"] = {}
    registry_path = tmp_path / "contracts/registry.json"
    registry_path.parent.mkdir(parents=True)
    (tmp_path / "README.md").write_text("synthetic registry path target")
    registry_path.write_text(json.dumps(document))
    with pytest.raises(ContractValidationError, match="schema path escapes contracts root"):
        ContractRegistry(registry_path)


@pytest.mark.parametrize("version", ["01.0.0", "1.00.0", "1.0.0-", "1.0.0-alpha..1", "1.0.0+build..1"])
def test_registry_rejects_non_semver_contract_versions(tmp_path, registry, version):
    document = json.loads(registry.path.read_text())
    document["contracts"] = [document["contracts"][0]]
    document["contracts"][0]["version"] = version
    document["legacy_contracts"] = []
    document["aliases"] = {}
    registry_path = tmp_path / "contracts/registry.json"
    registry_path.parent.mkdir(parents=True)
    source = registry.path.parent / document["contracts"][0]["schema_file"]
    destination = registry_path.parent / document["contracts"][0]["schema_file"]
    destination.parent.mkdir(parents=True)
    shutil.copy2(source, destination)
    registry_path.write_text(json.dumps(document))
    with pytest.raises(ContractValidationError, match="invalid semantic contract version"):
        ContractRegistry(registry_path)


def test_registry_digest_mismatch_is_rejected(tmp_path, registry):
    document = json.loads(registry.path.read_text())
    document["contracts"] = [document["contracts"][0]]
    document["legacy_contracts"] = []
    document["aliases"] = {}
    item = document["contracts"][0]
    registry_path = tmp_path / "contracts/registry.json"
    schema_path = registry_path.parent / item["schema_file"]
    schema_path.parent.mkdir(parents=True)
    source = registry.path.parent / item["schema_file"]
    schema_path.write_bytes(source.read_bytes() + b" ")
    registry_path.write_text(json.dumps(document))
    with pytest.raises(ContractValidationError, match="schema digest mismatch"):
        ContractRegistry(registry_path)


def test_unresolved_remote_schema_reference_is_rejected_without_fallback(tmp_path, registry, monkeypatch):
    document = json.loads(registry.path.read_text())
    document["contracts"] = [document["contracts"][0]]
    document["legacy_contracts"] = []
    document["aliases"] = {}
    item = document["contracts"][0]
    registry_path = tmp_path / "contracts/registry.json"
    schema_path = registry_path.parent / item["schema_file"]
    schema_path.parent.mkdir(parents=True)
    schema = json.loads((registry.path.parent / item["schema_file"]).read_text())
    schema["properties"]["external_ref_probe"] = {"$ref": "https://invalid.example/schema.json"}
    schema_path.write_text(json.dumps(schema, indent=2) + "\n")
    item["schema_sha256"] = hashlib.sha256(schema_path.read_bytes()).hexdigest()
    registry_path.write_text(json.dumps(document))

    def forbidden(*args, **kwargs):
        raise AssertionError("schema reference validation attempted network access")

    import socket
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    with pytest.raises(ContractValidationError, match="unresolved or non-canonical schema reference"):
        ContractRegistry(registry_path)


def test_valid_local_json_pointer_and_anchor_references_resolve_offline(tmp_path):
    schema_id = "urn:uuid:11111111-1111-4111-8111-111111111111"
    schema = {
        "$defs": {
            "text": {"$anchor": "text-value", "$dynamicAnchor": "dynamic-text", "type": "string"}
        },
        "properties": {
            "pointer": {"$ref": "#/$defs/text"},
            "anchor": {"$ref": "#text-value"},
            "dynamic": {"$dynamicRef": "#dynamic-text"},
        },
    }
    registry = ContractRegistry(_write_synthetic_registry(tmp_path, [("local", schema_id, schema)]))
    registry.validate("local", {"pointer": "ok", "anchor": "ok", "dynamic": "ok"})
    with pytest.raises(ContractValidationError, match="validation failed"):
        registry.validate("local", {"pointer": 1})


def test_missing_local_json_pointer_fragment_is_rejected(tmp_path):
    schema_id = "urn:uuid:22222222-2222-4222-8222-222222222222"
    schema = {"properties": {"value": {"$ref": "#/$defs/missing"}}}
    with pytest.raises(ContractValidationError, match="unresolved or non-canonical schema reference"):
        ContractRegistry(_write_synthetic_registry(tmp_path, [("local", schema_id, schema)]))


def test_missing_local_anchor_is_rejected(tmp_path):
    schema_id = "urn:uuid:33333333-3333-4333-8333-333333333333"
    schema = {"properties": {"value": {"$ref": "#missing-anchor"}}}
    with pytest.raises(ContractValidationError, match="unresolved or non-canonical schema reference"):
        ContractRegistry(_write_synthetic_registry(tmp_path, [("local", schema_id, schema)]))


def test_missing_local_dynamic_anchor_is_rejected(tmp_path):
    schema_id = "urn:uuid:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    schema = {"properties": {"value": {"$dynamicRef": "#missing-dynamic-anchor"}}}
    with pytest.raises(ContractValidationError, match="unresolved or non-canonical schema reference"):
        ContractRegistry(_write_synthetic_registry(tmp_path, [("local", schema_id, schema)]))


def test_nested_id_scope_accepts_valid_local_and_relative_references(tmp_path):
    schema_id = "urn:uuid:bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    nested_id = "https://schemas.invalid/nested/root.json"
    child_id = "https://schemas.invalid/nested/child.json"
    nested = {
        "$id": nested_id,
        "$defs": {
            "text": {
                "$anchor": "text-anchor",
                "$dynamicAnchor": "dynamic-text",
                "type": "string",
            }
        },
        "properties": {
            "pointer": {"$ref": "#/$defs/text"},
            "anchor": {"$ref": "#text-anchor"},
            "dynamic": {"$dynamicRef": "#dynamic-text"},
            "relative": {"$ref": "child.json#/$defs/count"},
        },
        "required": ["pointer", "anchor", "dynamic", "relative"],
        "additionalProperties": False,
    }
    child = {"$id": child_id, "$defs": {"count": {"type": "integer"}}}
    root = {
        "$defs": {"nested": nested, "child": child},
        "properties": {"payload": {"$ref": "#/$defs/nested"}},
        "required": ["payload"],
        "additionalProperties": False,
    }
    registry = ContractRegistry(_write_synthetic_registry(tmp_path, [("scoped", schema_id, root)]))
    registry.validate("scoped", {
        "payload": {"pointer": "ok", "anchor": "ok", "dynamic": "ok", "relative": 3}
    })


def test_nested_id_scope_rejects_fragment_that_exists_only_at_root(tmp_path):
    schema_id = "urn:uuid:cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    nested = {
        "$id": "https://schemas.invalid/nested/root.json",
        "properties": {"value": {"$ref": "#/$defs/only-at-root"}},
    }
    root = {
        "$defs": {
            "only-at-root": {"type": "string"},
            "nested": nested,
        },
    }
    with pytest.raises(ContractValidationError, match="unresolved or non-canonical schema reference"):
        ContractRegistry(_write_synthetic_registry(tmp_path, [("scoped", schema_id, root)]))


def test_nested_id_scope_accepts_fragment_missing_from_root(tmp_path):
    schema_id = "urn:uuid:dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    nested = {
        "$id": "https://schemas.invalid/nested/root.json",
        "$defs": {"only-nested": {"type": "string"}},
        "properties": {"value": {"$ref": "#/$defs/only-nested"}},
        "required": ["value"],
        "additionalProperties": False,
    }
    root = {"$defs": {"nested": nested}, "properties": {"payload": {"$ref": "#/$defs/nested"}}}
    registry = ContractRegistry(_write_synthetic_registry(tmp_path, [("scoped", schema_id, root)]))
    registry.validate("scoped", {"payload": {"value": "valid in nested resource"}})


def test_nested_dynamic_reference_uses_dynamic_scope_override(tmp_path):
    schema_id = "urn:uuid:eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    nested_id = "https://schemas.invalid/nested/tree.json"
    root = {
        "$defs": {
            "strict-node": {
                "$dynamicAnchor": "node",
                "type": "object",
                "properties": {"root_marker": {"const": True}},
                "required": ["root_marker"],
                "additionalProperties": False,
            },
            "tree": {
                "$id": nested_id,
                "$dynamicAnchor": "node",
                "type": "object",
                "properties": {"child": {"$dynamicRef": "#node"}},
                "required": ["child"],
                "additionalProperties": False,
            },
        },
        "properties": {"tree": {"$ref": "#/$defs/tree"}},
        "required": ["tree"],
        "additionalProperties": False,
    }
    registry = ContractRegistry(_write_synthetic_registry(tmp_path, [("dynamic", schema_id, root)]))
    registry.validate("dynamic", {"tree": {"child": {"root_marker": True}}})
    with pytest.raises(ContractValidationError, match="validation failed"):
        registry.validate("dynamic", {"tree": {"child": {"nested_marker": True}}})


def test_registered_schema_json_pointer_reference_resolves_offline(tmp_path):
    first_id = "urn:uuid:44444444-4444-4444-8444-444444444444"
    second_id = "urn:uuid:55555555-5555-4555-8555-555555555555"
    first = {"properties": {"value": {"$ref": f"{second_id}#/$defs/text"}}}
    second = {"$defs": {"text": {"type": "string"}}}
    registry = ContractRegistry(_write_synthetic_registry(
        tmp_path,
        [("first", first_id, first), ("second", second_id, second)],
    ))
    registry.validate("first", {"value": "ok"})
    with pytest.raises(ContractValidationError, match="validation failed"):
        registry.validate("first", {"value": 3})


def test_missing_registered_schema_fragment_is_rejected(tmp_path):
    first_id = "urn:uuid:66666666-6666-4666-8666-666666666666"
    second_id = "urn:uuid:77777777-7777-4777-8777-777777777777"
    first = {"properties": {"value": {"$ref": f"{second_id}#/$defs/missing"}}}
    second = {"$defs": {"text": {"type": "string"}}}
    with pytest.raises(ContractValidationError, match="unresolved or non-canonical schema reference"):
        ContractRegistry(_write_synthetic_registry(
            tmp_path,
            [("first", first_id, first), ("second", second_id, second)],
        ))


def test_unknown_external_schema_reference_is_rejected(tmp_path):
    schema_id = "urn:uuid:88888888-8888-4888-8888-888888888888"
    schema = {
        "properties": {
            "value": {"$ref": "urn:uuid:99999999-9999-4999-8999-999999999999#/$defs/text"}
        }
    }
    with pytest.raises(ContractValidationError, match="unresolved or non-canonical schema reference"):
        ContractRegistry(_write_synthetic_registry(tmp_path, [("local", schema_id, schema)]))


def test_execution_records_must_resolve_exact_contract_revisions(registry, valid_execution_v2):
    registry.validate("execution", valid_execution_v2, "2.0.0")
    registry.validate_contract_revisions(valid_execution_v2["contract_revisions"])
    invalid = copy.deepcopy(valid_execution_v2)
    invalid["contract_revisions"][0]["schema_id"] = "urn:uuid:00000000-0000-4000-8000-000000000000"
    with pytest.raises(ContractValidationError, match="does not match registry"):
        registry.validate_contract_revisions(invalid["contract_revisions"])

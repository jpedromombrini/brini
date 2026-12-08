from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from contracts import ContractValidationError, load_json, validate_relative_path


def test_all_valid_fixtures(registry, legacy_instances):
    for name, instance in legacy_instances.items():
        registry.validate(name, instance, "1.0.0")


def test_all_invalid_fixtures_rejected(registry, legacy_instances):
    for name, instance in legacy_instances.items():
        invalid = copy.deepcopy(instance)
        entry, schema = registry.resolve(name, "1.0.0")
        del invalid[schema["required"][0]]
        with pytest.raises(ContractValidationError, match="validation failed"):
            registry.validate(name, invalid, "1.0.0")


def test_starter_and_canonical_v1_validation_behavior_matches(registry, legacy_instances):
    fixture_root = Path(__file__).resolve().parents[2] / "contracts/migrations/starter/v1"
    for name, instance in legacy_instances.items():
        legacy_schema = load_json(fixture_root / f"{name}.schema.json")
        Draft202012Validator(legacy_schema, format_checker=FormatChecker()).validate(instance)
        registry.validate(name, instance, "1.0.0")
        invalid = copy.deepcopy(instance)
        del invalid[legacy_schema["required"][0]]
        assert not Draft202012Validator(legacy_schema, format_checker=FormatChecker()).is_valid(invalid)
        with pytest.raises(ContractValidationError):
            registry.validate(name, invalid, "1.0.0")


def test_contract_version_breaking_changes_are_rejected_by_legacy_consumers(registry, legacy_instances):
    for name in ("demand", "event", "execution", "result", "task"):
        old = copy.deepcopy(legacy_instances[name])
        new_entry = next(entry for entry in registry.entries_by_name_version.values() if entry["name"] == name and entry["version"] == "2.0.0")
        _, new_schema = registry.resolve(name, "2.0.0")
        old_schema = load_json(Path(__file__).resolve().parents[2] / f"contracts/migrations/starter/v1/{name}.schema.json")
        if name == "demand":
            new = dict(old, schema_version="2.0.0", delegation_limits={"max_simultaneous_agent_executions": 1})
        elif name == "event":
            new = {
                "schema_version": "2.0.0", "event_id": "EVT-2", "operation_id": "OP-2", "demand_id": "DEM-2",
                "revision": 1, "previous_revision": 0, "event_type": "demand_status_transition",
                "payload": {"from_status": "created", "to_status": "discovery"}, "created_at": "2026-11-01T12:00:00Z",
            }
        elif name == "execution":
            new = dict(old, schema_version="2.0.0", demand_id="DEM-1", execution_strategy="direct", attempt_number=1,
                       contract_revisions=[{"logical_name": "task", "version": "1.0.0", "schema_id": "urn:uuid:0f87bfec-213f-4570-a83d-181bbe29e5c6", "schema_sha256": "a" * 64}])
        elif name == "task":
            new = dict(old, schema_version="2.0.0", depends_on=["TASK-BASE"])
        else:
            new = dict(old, schema_version="2.0.0", metrics=[])
        Draft202012Validator(new_schema, format_checker=FormatChecker()).validate(new)
        assert not Draft202012Validator(old_schema, format_checker=FormatChecker()).is_valid(new)
        assert new_entry["version"] == "2.0.0"


def test_demand_v3_is_explicitly_incompatible_with_v2(registry, valid_demand_v2):
    demand_v3 = dict(valid_demand_v2, schema_version="3.0.0", root_execution_id=None)
    registry.validate("demand", demand_v3, "3.0.0")
    with pytest.raises(ContractValidationError):
        registry.validate("demand", demand_v3, "2.0.0")
    with pytest.raises(ContractValidationError):
        registry.validate("demand", valid_demand_v2, "3.0.0")


def test_invalid_date_time_format_is_rejected(registry, legacy_instances):
    event = dict(legacy_instances["event"], created_at="not-a-date")
    with pytest.raises(ContractValidationError, match="format"):
        registry.validate("event", event, "1.0.0")


def test_schema_validation_errors_are_deterministic_and_do_not_echo_values(registry, legacy_instances):
    invalid = copy.deepcopy(legacy_instances["task"])
    invalid["unexpected_sensitive_fixture_value"] = "synthetic-secret-marker"
    with pytest.raises(ContractValidationError) as first:
        registry.validate("task", invalid, "1.0.0")
    with pytest.raises(ContractValidationError) as second:
        registry.validate("task", invalid, "1.0.0")
    assert str(first.value) == str(second.value)
    assert "synthetic-secret-marker" not in str(first.value)


@pytest.mark.parametrize("value", ["../secret.txt", "/etc/passwd", "C:\\Users\\private", "a//b", "./file"])
def test_invalid_contract_paths_are_rejected(value):
    with pytest.raises(ContractValidationError):
        validate_relative_path(value)


def test_portable_relative_contract_path_is_accepted():
    validate_relative_path("docs/contracts/schema.json")

from __future__ import annotations

import copy

import pytest

from contracts import (
    ContractValidationError,
    effective_delegation_limits,
    validate_capability_references,
    validate_budget_enforcement,
    validate_execution_collection,
    validate_result_semantics,
)


def test_strategy_contract(registry, valid_execution_v2):
    registry.validate("execution", valid_execution_v2, "2.0.0")
    for value in ("direct", "focused", "orchestrated"):
        candidate = dict(valid_execution_v2, execution_strategy=value)
        registry.validate("execution", candidate, "2.0.0")
    for value in ("codex", "parallel", "" ):
        candidate = dict(valid_execution_v2, execution_strategy=value)
        with pytest.raises(ContractValidationError):
            registry.validate("execution", candidate, "2.0.0")


def test_delegation_limits(registry, valid_demand_v2, valid_demand_v3, valid_execution_v2):
    assert effective_delegation_limits({}) == {
        "max_simultaneous_agent_executions": 1,
        "max_delegation_depth": 2,
        "max_delegations_per_demand": 5,
        "justification_required": True,
    }
    registry.validate("demand", valid_demand_v2, "2.0.0")
    registry.validate("demand", valid_demand_v3, "3.0.0")
    invalid_limit = copy.deepcopy(valid_demand_v2)
    invalid_limit["delegation_limits"]["max_delegation_depth"] = 3
    with pytest.raises(ContractValidationError):
        registry.validate("demand", invalid_limit, "2.0.0")

    demand = copy.deepcopy(valid_demand_v3)
    demand["demand_id"] = "DEM-2"
    demand["root_execution_id"] = "root"
    root = dict(valid_execution_v2, execution_id="root", demand_id="DEM-2", attempt_number=1)
    delegations = []
    for index in range(5):
        item = dict(valid_execution_v2, execution_id=f"delegate-{index}", demand_id="DEM-2", attempt_number=1)
        item["delegation"] = {
            "delegation_id": f"delegation-{index}", "parent_execution_id": "root", "parent_delegation_id": None,
            "depth": 1, "justification": "Synthetic specialist requirement", "scope_sha256": "c" * 64,
            "scope_expansion": False,
        }
        delegations.append(item)
    validate_execution_collection([root, *delegations], {"DEM-2": demand})
    overflow = dict(valid_execution_v2, execution_id="delegate-overflow", demand_id="DEM-2", attempt_number=1)
    overflow["delegation"] = dict(delegations[0]["delegation"], delegation_id="delegation-overflow")
    with pytest.raises(ContractValidationError, match="delegation count exceeds"):
        validate_execution_collection([root, *delegations, overflow], {"DEM-2": demand})

    retry = dict(delegations[0], execution_id="delegate-retry", attempt_number=2)
    validate_execution_collection([root, *delegations[:1], retry], {"DEM-2": demand})


def test_scope_expansion_requires_authorization_reference(registry, valid_execution_v2):
    invalid = copy.deepcopy(valid_execution_v2)
    invalid["delegation"] = {
        "delegation_id": "delegation-1", "parent_execution_id": "root", "parent_delegation_id": None,
        "depth": 1, "justification": "Expanded scope", "scope_sha256": "c" * 64, "scope_expansion": True,
    }
    with pytest.raises(ContractValidationError):
        registry.validate("execution", invalid, "2.0.0")


def test_metric_and_budget_contract(registry, valid_demand_v2, valid_result_v2):
    registry.validate("demand", valid_demand_v2, "2.0.0")
    registry.validate("result", valid_result_v2, "2.0.0")
    validate_result_semantics(valid_result_v2)
    mandatory = copy.deepcopy(valid_demand_v2)
    mandatory["budget"]["requirement"] = "mandatory"
    with pytest.raises(ContractValidationError, match="enforcement_evidence_ref"):
        registry.validate("demand", mandatory, "2.0.0")
    mandatory["budget"]["enforcement_evidence_ref"] = "evidence-ref-1"
    mandatory["budget"]["enforcement_capability"] = "budget.enforce"
    registry.validate("demand", mandatory, "2.0.0")
    with pytest.raises(ContractValidationError, match="capability is unavailable"):
        validate_budget_enforcement(mandatory, None)
    with pytest.raises(ContractValidationError, match="capability is unavailable"):
        validate_budget_enforcement(mandatory, {"capabilities": {"budget.enforce": {"support": "conditional", "enforcement": "native"}}})
    with pytest.raises(ContractValidationError, match="capability is unavailable"):
        validate_budget_enforcement(mandatory, {"capabilities": {"budget.enforce": {"support": "available", "enforcement": "none"}}})
    validate_budget_enforcement(mandatory, {"capabilities": {"budget.enforce": {"support": "available", "enforcement": "external"}}})
    missing_evidence = copy.deepcopy(mandatory)
    missing_evidence["budget"].pop("enforcement_evidence_ref")
    with pytest.raises(ContractValidationError, match="evidence reference"):
        validate_budget_enforcement(missing_evidence, {"capabilities": {"budget.enforce": {"support": "available", "enforcement": "external"}}})

    unavailable_with_value = copy.deepcopy(valid_result_v2)
    unavailable_with_value["metrics"][0]["provenance"] = "unavailable"
    with pytest.raises(ContractValidationError):
        registry.validate("result", unavailable_with_value, "2.0.0")
    unavailable_without_value = copy.deepcopy(valid_result_v2)
    unavailable_without_value["metrics"] = [{"metric_id": "cost", "unit": "USD", "provenance": "unavailable"}]
    registry.validate("result", unavailable_without_value, "2.0.0")
    for provenance in ("measured", "estimated"):
        metric = {"metric_id": "duration", "value": 0, "unit": "milliseconds", "provenance": provenance}
        candidate = copy.deepcopy(valid_result_v2)
        candidate["metrics"] = [metric]
        registry.validate("result", candidate, "2.0.0")


def test_benchmark_metadata(registry, valid_result_v2):
    result = copy.deepcopy(valid_result_v2)
    result["benchmark"] = {
        "demand_id": "DEM-2", "initial_repository_revision": "a" * 40,
        "run_kind": "framework_strategy", "execution_strategy": "focused",
        "executor_id": "synthetic-executor", "executor_version": "1.0",
        "model_configuration_sha256": "d" * 64, "metric_refs": ["input_tokens"],
        "acceptance_results": [{"criterion_id": "E0-AC-05", "status": "pending"}],
        "evidence_refs": ["evidence-001"],
    }
    registry.validate("result", result, "2.0.0")
    validate_result_semantics(result)
    result["benchmark"]["metric_refs"] = ["unknown-metric"]
    with pytest.raises(ContractValidationError, match="unknown metrics"):
        validate_result_semantics(result)

    native = copy.deepcopy(result)
    native["benchmark"].update(run_kind="native_without_framework")
    native["benchmark"].pop("execution_strategy", None)
    native["benchmark"]["metric_refs"] = []
    registry.validate("result", native, "2.0.0")
    native["benchmark"]["execution_strategy"] = "direct"
    with pytest.raises(ContractValidationError):
        registry.validate("result", native, "2.0.0")


def test_capability_references(registry):
    task = {"requested_capabilities": ["filesystem.read"]}
    adapter = {"capabilities": {"filesystem.read": {"support": "available", "enforcement": "external"}}}
    validate_capability_references(task, adapter)
    with pytest.raises(ContractValidationError, match="undeclared"):
        validate_capability_references({"requested_capabilities": ["network.send"]}, adapter)
    with pytest.raises(ContractValidationError, match="unavailable"):
        validate_capability_references(task, {"capabilities": {"filesystem.read": {"support": "unavailable", "enforcement": "none"}}})
    assert registry.resolve_alias("task.v1")[0]["name"] == "task"


def test_delegation_lineage_cycles_and_depth_are_rejected(valid_execution_v2, valid_demand_v3):
    demand = copy.deepcopy(valid_demand_v3)
    demand["root_execution_id"] = "root"
    root = dict(valid_execution_v2, execution_id="root", demand_id="DEM-2", attempt_number=1)
    first = dict(valid_execution_v2, execution_id="delegated-1", demand_id="DEM-2", attempt_number=1)
    second = dict(valid_execution_v2, execution_id="delegated-2", demand_id="DEM-2", attempt_number=1)
    first["delegation"] = {
        "delegation_id": "D1", "parent_execution_id": "delegated-2", "parent_delegation_id": "D2", "depth": 1,
        "justification": "Synthetic cycle", "scope_sha256": "c" * 64, "scope_expansion": False,
    }
    second["delegation"] = {
        "delegation_id": "D2", "parent_execution_id": "delegated-1", "parent_delegation_id": "D1", "depth": 2,
        "justification": "Synthetic cycle", "scope_sha256": "d" * 64, "scope_expansion": False,
    }
    with pytest.raises(ContractValidationError, match="Cycle detected"):
        validate_execution_collection([root, first, second], {"DEM-2": demand})


def test_delegation_depth_and_parent_references_are_checked(valid_execution_v2, valid_demand_v3):
    demand = copy.deepcopy(valid_demand_v3)
    demand["root_execution_id"] = "root"
    root = dict(valid_execution_v2, execution_id="root", demand_id="DEM-2", attempt_number=1)
    first = dict(valid_execution_v2, execution_id="delegate-1", demand_id="DEM-2", attempt_number=1)
    first["delegation"] = {
        "delegation_id": "delegation-1", "parent_execution_id": "root", "parent_delegation_id": None,
        "depth": 1, "justification": "Synthetic first-level delegation", "scope_sha256": "c" * 64,
        "scope_expansion": False,
    }
    second = dict(valid_execution_v2, execution_id="delegate-2", demand_id="DEM-2", attempt_number=1)
    second["delegation"] = {
        "delegation_id": "delegation-2", "parent_execution_id": "delegate-1", "parent_delegation_id": "delegation-1",
        "depth": 2, "justification": "Synthetic second-level delegation", "scope_sha256": "d" * 64,
        "scope_expansion": False,
    }
    validate_execution_collection([root, first, second], {"DEM-2": demand})

    missing_parent = copy.deepcopy(first)
    missing_parent["delegation"]["parent_execution_id"] = "missing-parent"
    with pytest.raises(ContractValidationError, match="parent execution is missing"):
        validate_execution_collection([root, missing_parent], {"DEM-2": demand})

    mismatched_parent = copy.deepcopy(second)
    mismatched_parent["delegation"]["parent_execution_id"] = "root"
    with pytest.raises(ContractValidationError, match="does not match parent delegation"):
        validate_execution_collection([root, first, mismatched_parent], {"DEM-2": demand})

    third = dict(valid_execution_v2, execution_id="delegate-3", demand_id="DEM-2", attempt_number=1)
    third["delegation"] = {
        "delegation_id": "delegation-3", "parent_execution_id": "delegate-2", "parent_delegation_id": "delegation-2",
        "depth": 3, "justification": "Synthetic over-limit delegation", "scope_sha256": "e" * 64,
        "scope_expansion": False,
    }
    with pytest.raises(ContractValidationError, match="depth exceeds demand limit"):
        validate_execution_collection([root, first, second, third], {"DEM-2": demand})


def test_delegation_depth_cannot_be_reset_by_omitting_parent_delegation(valid_execution_v2, valid_demand_v3):
    demand = copy.deepcopy(valid_demand_v3)
    demand["root_execution_id"] = "root"
    root = dict(valid_execution_v2, execution_id="root", demand_id="DEM-2", attempt_number=1)
    first = dict(valid_execution_v2, execution_id="delegate-1", demand_id="DEM-2", attempt_number=1)
    first["delegation"] = {
        "delegation_id": "D1", "parent_execution_id": "root", "parent_delegation_id": None,
        "depth": 1, "justification": "First level", "scope_sha256": "c" * 64, "scope_expansion": False,
    }
    second = dict(valid_execution_v2, execution_id="delegate-2", demand_id="DEM-2", attempt_number=1)
    second["delegation"] = {
        "delegation_id": "D2", "parent_execution_id": "delegate-1", "parent_delegation_id": "D1",
        "depth": 2, "justification": "Maximum permitted level", "scope_sha256": "d" * 64,
        "scope_expansion": False,
    }
    validate_execution_collection([root, first, second], {"DEM-2": demand})

    reset = dict(valid_execution_v2, execution_id="delegate-3", demand_id="DEM-2", attempt_number=1)
    reset["delegation"] = {
        "delegation_id": "D3", "parent_execution_id": "delegate-2", "parent_delegation_id": None,
        "depth": 1, "justification": "Synthetic depth reset attempt", "scope_sha256": "e" * 64,
        "scope_expansion": False,
    }
    with pytest.raises(ContractValidationError, match="authoritative root_execution_id"):
        validate_execution_collection([root, first, second, reset], {"DEM-2": demand})


def _lineage_demand(root_execution_id="root", demand_id="DEM-2"):
    return {
        "schema_version": "3.0.0", "demand_id": demand_id, "project_id": "PROJECT-1",
        "objective": "Synthetic objective", "workflow_id": "reference", "library_revision": "a" * 40,
        "root_execution_id": root_execution_id,
        "delegation_limits": {
            "max_simultaneous_agent_executions": 1, "max_delegation_depth": 2,
            "max_delegations_per_demand": 5, "justification_required": True,
        },
    }


def _lineage_execution(template, execution_id, demand_id="DEM-2", delegation=None, attempt=1):
    execution = dict(template, execution_id=execution_id, demand_id=demand_id, attempt_number=attempt)
    if delegation is not None:
        execution["delegation"] = delegation
    else:
        execution.pop("delegation", None)
    return execution


def _delegation(delegation_id, parent_execution_id, depth, parent_delegation_id=None):
    return {
        "delegation_id": delegation_id, "parent_execution_id": parent_execution_id,
        "parent_delegation_id": parent_delegation_id, "depth": depth,
        "justification": "Synthetic lineage validation", "scope_sha256": "c" * 64,
        "scope_expansion": False,
    }


def test_planning_demand_without_established_root_is_valid(registry, valid_demand_v3):
    planning = copy.deepcopy(valid_demand_v3)
    planning["root_execution_id"] = None
    registry.validate("demand", planning, "3.0.0")
    validate_execution_collection([], {planning["demand_id"]: planning})


def test_demand_v3_requires_explicit_root_field_even_when_unestablished(registry, valid_demand_v3):
    missing = copy.deepcopy(valid_demand_v3)
    del missing["root_execution_id"]
    with pytest.raises(ContractValidationError, match="validation failed"):
        registry.validate("demand", missing, "3.0.0")


def test_authoritative_root_and_maximum_depth_are_valid(valid_execution_v2):
    demand = _lineage_demand()
    root = _lineage_execution(valid_execution_v2, "root")
    child = _lineage_execution(valid_execution_v2, "child", delegation=_delegation("D1", "root", 1))
    grandchild = _lineage_execution(
        valid_execution_v2, "grandchild", delegation=_delegation("D2", "child", 2, "D1")
    )
    validate_execution_collection([root, child, grandchild], {"DEM-2": demand})


def test_delegation_requires_established_authoritative_root(valid_execution_v2):
    demand = _lineage_demand(root_execution_id=None)
    child = _lineage_execution(valid_execution_v2, "child", delegation=_delegation("D1", "root", 1))
    with pytest.raises(ContractValidationError, match="root_execution_id"):
        validate_execution_collection([child], {"DEM-2": demand})


def test_established_root_must_exist_in_validation_context(valid_execution_v2):
    demand = _lineage_demand(root_execution_id="missing-root")
    with pytest.raises(ContractValidationError, match="does not exist"):
        validate_execution_collection([], {"DEM-2": demand})


def test_authoritative_root_must_belong_to_same_demand(valid_execution_v2):
    demand = _lineage_demand(root_execution_id="other-root")
    other_root = _lineage_execution(valid_execution_v2, "other-root", demand_id="DEM-OTHER")
    with pytest.raises(ContractValidationError, match="belongs to another demand"):
        validate_execution_collection([other_root], {"DEM-2": demand, "DEM-OTHER": _lineage_demand("other-root", "DEM-OTHER")})


def test_delegated_execution_cannot_be_authoritative_root(valid_execution_v2):
    demand = _lineage_demand(root_execution_id="delegated-root")
    root = _lineage_execution(valid_execution_v2, "root")
    delegated_root = _lineage_execution(
        valid_execution_v2, "delegated-root", delegation=_delegation("D1", "root", 1)
    )
    with pytest.raises(ContractValidationError, match="must not be delegated"):
        validate_execution_collection([root, delegated_root], {"DEM-2": demand})


def test_non_delegated_decoy_cannot_replace_authoritative_root(valid_execution_v2):
    demand = _lineage_demand(root_execution_id="root")
    root = _lineage_execution(valid_execution_v2, "root")
    decoy = _lineage_execution(valid_execution_v2, "decoy")
    with pytest.raises(ContractValidationError, match="uniquely match"):
        validate_execution_collection([root, decoy], {"DEM-2": demand})


def test_duplicate_or_ambiguous_root_execution_references_are_rejected(valid_execution_v2):
    demand = _lineage_demand(root_execution_id="root")
    root = _lineage_execution(valid_execution_v2, "root")
    duplicate = _lineage_execution(valid_execution_v2, "root")
    with pytest.raises(ContractValidationError, match="duplicate execution_id"):
        validate_execution_collection([root, duplicate], {"DEM-2": demand})
    decoy = _lineage_execution(valid_execution_v2, "decoy")
    with pytest.raises(ContractValidationError, match="uniquely match"):
        validate_execution_collection([root, decoy], {"DEM-2": demand})


def test_demand_mapping_identity_must_match_document(valid_execution_v2):
    demand = _lineage_demand(root_execution_id="root")
    root = _lineage_execution(valid_execution_v2, "root")
    with pytest.raises(ContractValidationError, match="mapping key"):
        validate_execution_collection([root], {"WRONG-KEY": demand})


def test_demand_with_unestablished_root_cannot_contain_execution(valid_execution_v2):
    demand = _lineage_demand(root_execution_id=None)
    root = _lineage_execution(valid_execution_v2, "root")
    with pytest.raises(ContractValidationError, match="before root_execution_id is established"):
        validate_execution_collection([root], {"DEM-2": demand})


@pytest.mark.parametrize("legacy_version", ["1.0.0", "2.0.0"])
def test_legacy_demand_lineage_requires_explicit_migration(valid_execution_v2, valid_demand_v2, legacy_version):
    legacy = copy.deepcopy(valid_demand_v2)
    legacy["schema_version"] = legacy_version
    if legacy_version == "1.0.0":
        legacy.pop("delegation_limits")
        legacy.pop("budget")
    root = _lineage_execution(valid_execution_v2, "root")
    child = _lineage_execution(valid_execution_v2, "child", delegation=_delegation("D1", "root", 1))
    with pytest.raises(ContractValidationError, match="explicit migration to demand@3.0.0"):
        validate_execution_collection([root, child], {"DEM-2": legacy})


def test_legacy_demand_without_delegation_remains_usable(valid_execution_v2, valid_demand_v2):
    root = _lineage_execution(valid_execution_v2, "root")
    validate_execution_collection([root], {"DEM-2": valid_demand_v2})


def test_explicit_root_reassignment_cannot_hide_previous_root_in_context(valid_execution_v2):
    demand = _lineage_demand(root_execution_id="replacement-root")
    original_root = _lineage_execution(valid_execution_v2, "root")
    replacement_root = _lineage_execution(valid_execution_v2, "replacement-root")
    reset = _lineage_execution(
        valid_execution_v2, "reset-child", delegation=_delegation("D1", "replacement-root", 1)
    )
    with pytest.raises(ContractValidationError, match="uniquely match"):
        validate_execution_collection([original_root, replacement_root, reset], {"DEM-2": demand})


def test_delegation_retry_preserves_lineage_and_is_a_separate_attempt(valid_execution_v2):
    demand = _lineage_demand()
    root = _lineage_execution(valid_execution_v2, "root")
    first = _lineage_execution(valid_execution_v2, "delegation-attempt-1", delegation=_delegation("D1", "root", 1), attempt=1)
    retry = _lineage_execution(valid_execution_v2, "delegation-attempt-2", delegation=_delegation("D1", "root", 1), attempt=2)
    validate_execution_collection([root, first, retry], {"DEM-2": demand})

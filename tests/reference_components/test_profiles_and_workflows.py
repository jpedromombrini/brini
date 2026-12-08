from __future__ import annotations

import copy
from pathlib import Path

import pytest

from contracts import ContractValidationError, load_yaml
from validate import validate_workflow


ROOT = Path(__file__).resolve().parents[2]


def test_reference_profiles_preserve_business_analyst_and_add_approved_roles(agents):
    assert {"business-analyst", "engineering", "independent-reviewer"} <= set(agents)
    assert agents["business-analyst"]["skills"]["required"] == ["requirements-analysis"]


def test_profiles_remain_provider_neutral(agents):
    forbidden_identity_keys = {"provider", "provider_id", "executor", "executor_id", "adapter", "adapter_id"}
    for agent in agents.values():
        assert forbidden_identity_keys.isdisjoint(agent)


@pytest.mark.parametrize("workflow_file", ["direct-engineering.yaml", "focused-review.yaml"])
def test_reference_workflows_are_valid_and_sequential(registry, agents, workflow_file):
    workflow = load_yaml(ROOT / "workflows" / workflow_file)
    order = validate_workflow(workflow, set(agents))
    assert order[-1] == "human-approval"
    assert len(order) == len(workflow["steps"])
    if workflow_file == "direct-engineering.yaml":
        assert [step.get("agent") for step in workflow["steps"] if "agent" in step] == ["engineering"]
    else:
        assert [step.get("agent") for step in workflow["steps"] if "agent" in step] == [
            "engineering", "independent-reviewer"
        ]


def test_strategy_examples_keep_direct_simple_and_focused_bounded():
    guidance = (ROOT / "workflows/README.md").read_text()
    assert "does not require an extra model call" in guidance
    assert "explicit task-level justification" in guidance
    assert "unrelated repository context is excluded" in guidance
    assert "parent execution/delegation lineage" in guidance
    assert "If no such review or complexity need exists, use Direct." in guidance


def test_focused_workflow_rejects_missing_and_cyclic_dependencies(agents):
    workflow = load_yaml(ROOT / "workflows/focused-review.yaml")
    workflow["steps"][1]["depends_on"] = ["missing-step"]
    with pytest.raises(ContractValidationError, match="missing mandatory dependencies"):
        validate_workflow(workflow, set(agents))

    cyclic = copy.deepcopy(load_yaml(ROOT / "workflows/focused-review.yaml"))
    cyclic["steps"][0]["depends_on"] = ["independent-review"]
    with pytest.raises(ContractValidationError, match="Cycle detected"):
        validate_workflow(cyclic, set(agents))


def test_workflow_rejects_unknown_agent(agents):
    workflow = load_yaml(ROOT / "workflows/direct-engineering.yaml")
    workflow["steps"][0]["agent"] = "missing-agent"
    with pytest.raises(ValueError, match="unknown agent"):
        validate_workflow(workflow, set(agents))

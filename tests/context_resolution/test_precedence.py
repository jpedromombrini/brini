from __future__ import annotations

import pytest

from context_resolution import ContextResolutionError


def test_agent_and_task_permissions_intersect(context_case):
    grants = {"skills": [], "sources": []}
    with pytest.raises(ContextResolutionError, match="permission intersection"):
        context_case["resolve"](task_permissions=grants)


def test_explicit_deny_wins_and_unknown_source_is_not_exposed(context_case):
    context_case["policy"]["denied_sources"].append("project-context")
    with pytest.raises(ContextResolutionError, match="not authorized"):
        context_case["resolve"]()
    with pytest.raises(ContextResolutionError, match="not in the project allowlist"):
        context_case["resolve"](selected_source_ids=["unlisted"])


def test_mandatory_prohibition_is_not_overridable(context_case):
    context_case["policy"]["sources"][0]["classification"] = "restricted"
    context_case["policy"]["exceptions"] = [{
        "project_id": "fixture-project", "policy_revision": "fixture-r1",
        "source_id": "project-context", "demand_id": "D-1", "purpose": "test",
        "authority_reference": "synthetic-human-approval",
    }]
    with pytest.raises(ContextResolutionError, match="mandatory prohibition"):
        context_case["resolve"](demand_id="D-1", purpose="test", exception_authorizer=lambda _: True)


def test_existing_project_contract_allowlists_are_intersected(context_case):
    with pytest.raises(ContextResolutionError, match="project contract allowlist"):
        context_case["resolve"](project_context_paths=[])
    with pytest.raises(ContextResolutionError, match="declared by the project"):
        context_case["resolve"](selected_skills=["base"], project_skill_ids=[])


def test_attempted_policy_override_cannot_weaken_mandatory_prohibition(context_case):
    policy = context_case["policy"]
    policy["sources"][0]["classification"] = "restricted"
    policy["classifications"]["restricted"] = "allow"
    with pytest.raises(ContextResolutionError, match="mandatory prohibition"):
        context_case["resolve"]()


def test_unsupported_override_field_fails_closed(context_case):
    context_case["policy"]["overrides"] = {"mandatory_prohibitions": []}
    with pytest.raises(ContextResolutionError, match="fields are missing or unsupported"):
        context_case["resolve"]()


def test_required_skill_cannot_be_removed_from_project_selection(context_case):
    with pytest.raises(ContextResolutionError, match="not declared by the project"):
        context_case["resolve"](selected_skills=["alpha"], project_skill_ids=[])


def test_conflicting_explicit_deny_and_allow_classification_fails_closed(context_case):
    context_case["policy"]["denied_sources"].append("project-context")
    with pytest.raises(ContextResolutionError, match="not authorized"):
        context_case["resolve"]()


def test_out_of_scope_task_path_is_rejected_before_any_read(context_case, monkeypatch):
    from context_resolution import resolver

    calls = []
    monkeypatch.setattr(resolver, "_safe_read", lambda *args: calls.append(args) or b"Synthetic")
    with pytest.raises(ContextResolutionError, match="project contract allowlist"):
        context_case["resolve"](project_context_paths=["different.md"])
    assert calls == []


def test_effective_task_permission_change_blocks_the_same_selection(context_case):
    result = context_case["resolve"]()
    assert result.manifest["sources"][0]["source_id"] == "project-context"
    narrowed = dict(context_case["grants"], sources=[])
    with pytest.raises(ContextResolutionError, match="permission intersection"):
        context_case["resolve"](task_permissions=narrowed)

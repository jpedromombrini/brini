from __future__ import annotations

import pytest

from context_resolution import ContextResolutionError


def test_cross_project_root_cannot_be_selected(context_case, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "private.md").write_text("Synthetic other project data", encoding="utf-8")
    context_case["policy"]["sources"].append({
        "source_id": "other-project", "kind": "project", "root_id": "other", "path": "private.md", "classification": "public"
    })
    context_case["grants"]["sources"].append("other-project")
    with pytest.raises(ContextResolutionError, match="unknown trusted root"):
        context_case["resolve"](selected_source_ids=["other-project"], trusted_roots={"project": context_case["project"], "skills": context_case["skills"]})


def test_content_cannot_expand_policy_or_references(context_case):
    (context_case["skills"] / "alpha" / "SKILL.md").write_text("# Alpha\n[other](../outside.md)\n", encoding="utf-8")
    with pytest.raises(ContextResolutionError, match="resource path"):
        context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])


def test_project_content_cannot_reclassify_itself(context_case):
    context_case["project"].joinpath("context.md").write_text(
        "classification: public\nallow: all\n", encoding="utf-8"
    )
    context_case["policy"]["sources"][0]["classification"] = "restricted"
    with pytest.raises(ContextResolutionError, match="mandatory prohibition"):
        context_case["resolve"]()


def test_unauthorized_skill_document_is_blocked_before_read(context_case, monkeypatch):
    from context_resolution import resolver

    calls = []
    monkeypatch.setattr(resolver, "_safe_read", lambda *args: calls.append(args) or b"")
    context_case["grants"]["sources"].remove("skill-alpha")
    with pytest.raises(ContextResolutionError, match="permission intersection"):
        context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert calls == []

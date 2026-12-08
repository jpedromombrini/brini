from __future__ import annotations

import pytest

from context_resolution import ContextResolutionError


def test_required_dependency_closure_is_deterministic_and_optional_links_are_not_loaded(context_case):
    results = [context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[]) for _ in range(2)]
    assert results[0].manifest["selected_skills"] == ["base", "alpha"]
    assert results[0].manifest == results[1].manifest
    assert [item[0] for item in results[0].contents] == ["skill-base", "skill-alpha"]


def test_missing_dependency_and_cycles_block_before_read(context_case, monkeypatch):
    import context_resolution.resolver as resolver

    calls = []
    monkeypatch.setattr(resolver, "_safe_read", lambda *args: calls.append(args) or b"")
    context_case["catalog"]["skills"][1]["dependencies"] = ["missing"]
    with pytest.raises(ContextResolutionError, match="graph is invalid|dependency is missing"):
        context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert calls == []

    context_case["catalog"]["skills"][1]["dependencies"] = ["base"]
    context_case["catalog"]["skills"][0]["dependencies"] = ["alpha"]
    with pytest.raises(ContextResolutionError, match="graph is invalid"):
        context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert calls == []


def test_unauthorized_mandatory_dependency_blocks_before_content_open(context_case, monkeypatch):
    import context_resolution.resolver as resolver

    calls = []
    monkeypatch.setattr(resolver, "_safe_read", lambda *args: calls.append(args) or b"")
    context_case["grants"]["skills"].remove("base")
    with pytest.raises(ContextResolutionError, match="permission intersection"):
        context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert calls == []


def test_catalog_and_source_order_do_not_change_resolution(context_case):
    first = context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    context_case["catalog"]["skills"].reverse()
    context_case["grants"]["skills"].reverse()
    context_case["grants"]["sources"].reverse()
    second = context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert first.manifest == second.manifest
    assert first.contents == second.contents


def test_duplicate_catalog_skill_identity_blocks_before_read(context_case, monkeypatch):
    from context_resolution import resolver

    calls = []
    context_case["catalog"]["skills"].append(dict(context_case["catalog"]["skills"][0]))
    monkeypatch.setattr(resolver, "_safe_read", lambda *args: calls.append(args) or b"")
    with pytest.raises(ContextResolutionError, match="graph is invalid"):
        context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert calls == []

from __future__ import annotations

import pytest
import traceback

from context_resolution import ContextResolutionError


def test_policy_defaults_and_allowlist(context_case):
    result = context_case["resolve"]()
    assert [item["source_id"] for item in result.manifest["sources"]] == ["project-context"]
    assert result.manifest["provider_transfer"] == "not_authorized"
    assert len(result.manifest["policy_sha256"]) == 64


def test_policy_digest_is_canonical_and_binds_content_even_when_revision_is_unchanged(context_case):
    import hashlib
    import json
    from context_resolution.resolver import _policy_digest

    policy = context_case["policy"]
    first = context_case["resolve"]().manifest["policy_sha256"]
    expected = hashlib.sha256(json.dumps(
        policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")).hexdigest()
    assert first == expected
    reordered = dict(reversed(list(policy.items())))
    assert _policy_digest(reordered) == first
    policy["classifications"]["public"] = "review"
    assert _policy_digest(policy) != first
    assert policy["revision"] == "fixture-r1"


def test_exception_callback_failure_is_generic_and_has_no_exception_chain(context_case):
    policy = context_case["policy"]
    policy["classifications"]["review"] = "review"
    policy["sources"][0]["classification"] = "review"
    policy["exceptions"] = [{
        "project_id": "fixture-project", "policy_revision": "fixture-r1",
        "source_id": "project-context", "demand_id": "D-1", "purpose": "test",
        "authority_reference": "synthetic",
    }]

    def failing_callback(_):
        raise RuntimeError("SECRET_CALLBACK_DIAGNOSTIC")

    with pytest.raises(ContextResolutionError) as caught:
        context_case["resolve"](demand_id="D-1", purpose="test", exception_authorizer=failing_callback)
    assert str(caught.value) == "source classification is unknown or denied"
    assert "SECRET_CALLBACK_DIAGNOSTIC" not in str(caught.value)
    assert caught.value.args == ("source classification is unknown or denied",)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "SECRET_CALLBACK_DIAGNOSTIC" not in "".join(traceback.format_exception(caught.value))


def test_resolution_uses_the_policy_snapshot_bound_by_its_digest(context_case):
    from context_resolution.resolver import _policy_digest

    policy = context_case["policy"]
    policy["classifications"]["review"] = "review"
    policy["sources"][0]["classification"] = "review"
    policy["exceptions"] = [{
        "project_id": "fixture-project", "policy_revision": "fixture-r1",
        "source_id": "project-context", "demand_id": "D-1", "purpose": "test",
        "authority_reference": "synthetic",
    }]
    expected_digest = _policy_digest(policy)

    def mutate_original_policy(_):
        policy["classifications"]["review"] = "deny"
        return True

    result = context_case["resolve"](
        demand_id="D-1", purpose="test", exception_authorizer=mutate_original_policy
    )
    assert result.manifest["sources"][0]["authorization_basis"] == "scoped_exception"
    assert result.manifest["policy_sha256"] == expected_digest
    assert policy["classifications"]["review"] == "deny"


def test_missing_policy_and_unknown_classification_deny(context_case):
    context_case["policy"]["classifications"].pop("public")
    with pytest.raises(ContextResolutionError, match="classification"):
        context_case["resolve"]()


def test_absent_policy_fails_closed(context_case):
    with pytest.raises(ContextResolutionError, match="policy must be a mapping"):
        context_case["resolve"](policy=None)


def test_exception_requires_external_authorizer_and_cannot_override_prohibition(context_case):
    policy = context_case["policy"]
    policy["classifications"]["exceptional"] = "review"
    source = policy["sources"][0]
    source["classification"] = "exceptional"
    policy["exceptions"] = [{
        "project_id": "fixture-project", "policy_revision": "fixture-r1",
        "source_id": "project-context", "demand_id": "D-1", "purpose": "test",
        "authority_reference": "synthetic-human-approval",
    }]
    with pytest.raises(ContextResolutionError, match="classification"):
        context_case["resolve"]()
    result = context_case["resolve"](
        demand_id="D-1", purpose="test",
        exception_authorizer=lambda record: record["demand_id"] == "D-1",
    )
    assert result.manifest["sources"][0]["source_id"] == "project-context"
    with pytest.raises(ContextResolutionError, match="classification"):
        context_case["resolve"](demand_id="D-2", purpose="test", exception_authorizer=lambda _: True)
    policy["revision"] = "fixture-r2"
    with pytest.raises(ContextResolutionError, match="classification"):
        context_case["resolve"](demand_id="D-1", purpose="test", exception_authorizer=lambda _: True)
    policy["revision"] = "fixture-r1"
    source["classification"] = "restricted"
    with pytest.raises(ContextResolutionError, match="prohibition"):
        context_case["resolve"](demand_id="D-1", purpose="test", exception_authorizer=lambda _: True)

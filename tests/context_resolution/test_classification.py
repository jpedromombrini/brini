from __future__ import annotations

import traceback

import pytest

from context_resolution import ContextResolutionError


@pytest.mark.parametrize("content", [
    b"password=synthetic-secret-value",
    b"Contact test@example.invalid for details",
    b"-----BEGIN PRIVATE KEY-----",
])
def test_bounded_screen_blocks_synthetic_sensitive_markers(context_case, content):
    path = context_case["project"] / "context.md"
    path.write_bytes(content)
    with pytest.raises(ContextResolutionError, match="sensitive-content screen"):
        context_case["resolve"]()


def test_unknown_or_non_utf8_content_fails_closed_without_retaining_resource_bytes(context_case):
    marker = b"PRIVATE-RESOURCE-BYTES\xff"
    context_case["project"].joinpath("context.md").write_bytes(marker)
    with pytest.raises(ContextResolutionError, match="encoding is uncertain") as caught:
        context_case["resolve"]()
    error = caught.value
    formatted = "".join(traceback.format_exception(error))
    assert error.args == ("resource encoding is uncertain",)
    assert error.__cause__ is None
    assert error.__context__ is None
    assert marker.decode("latin-1") not in formatted
    assert repr(marker) not in formatted


def test_screen_error_has_no_sensitive_message_or_exception_chain(context_case, monkeypatch):
    from context_resolution import resolver

    def fail(_):
        raise RuntimeError("SCANNER_PRIVATE_DIAGNOSTIC")

    monkeypatch.setattr(resolver, "_screen", fail)
    with pytest.raises(ContextResolutionError, match="content screening failed") as caught:
        context_case["resolve"]()
    error = caught.value
    formatted = "".join(traceback.format_exception(error))
    assert error.args == ("content screening failed",)
    assert error.__cause__ is None
    assert error.__context__ is None
    assert "SCANNER_PRIVATE_DIAGNOSTIC" not in formatted
    assert "Synthetic context" not in repr(error.args)


def test_clean_scan_is_not_claimed_as_proof(context_case):
    result = context_case["resolve"]()
    assert result.manifest["screening"] == "bounded_best_effort_not_proof_of_absence"


def test_screening_error_fails_closed_without_returning_partial_context(context_case, monkeypatch):
    from context_resolution import resolver

    def timeout(_):
        raise TimeoutError("SENSITIVE_SCANNER_DIAGNOSTIC")

    monkeypatch.setattr(resolver, "_screen", timeout)
    with pytest.raises(ContextResolutionError, match="content screening failed") as caught:
        context_case["resolve"]()
    assert "SENSITIVE_SCANNER_DIAGNOSTIC" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_scan_error_does_not_produce_a_partial_result(context_case, monkeypatch):
    from context_resolution import resolver

    def fail(_):
        raise RuntimeError("synthetic screening error")

    monkeypatch.setattr(resolver, "_screen", fail)
    with pytest.raises(ContextResolutionError, match="content screening failed"):
        context_case["resolve"]()


def test_classification_denial_precedes_sensitive_content_screen(context_case, monkeypatch):
    from context_resolution import resolver

    context_case["policy"]["sources"][0]["classification"] = "restricted"
    context_case["project"].joinpath("context.md").write_bytes(b"password=synthetic-secret-value")
    calls = []
    monkeypatch.setattr(resolver, "_screen", lambda content: calls.append(content))
    with pytest.raises(ContextResolutionError, match="mandatory prohibition"):
        context_case["resolve"]()
    assert calls == []

from __future__ import annotations

import copy

import pytest

from contracts import ContractValidationError, reconcile_operation_retry, validate_event_journal


def test_event_contract_and_journal_revision_links(registry, valid_event_v2):
    registry.validate("event", valid_event_v2, "2.0.0")
    validate_event_journal([valid_event_v2])
    second = copy.deepcopy(valid_event_v2)
    second.update(event_id="EVT-3", operation_id="OP-3", revision=2, previous_revision=1)
    second["payload"] = {"from_status": "discovery", "to_status": "planning"}
    validate_event_journal([valid_event_v2, second])


def test_event_payload_must_match_event_type(registry, valid_event_v2):
    invalid = copy.deepcopy(valid_event_v2)
    invalid["payload"] = {"task_id": "TASK-1", "execution_id": "EXEC-1", "attempt_number": 1}
    with pytest.raises(ContractValidationError, match="payload missing"):
        registry.validate("event", invalid, "2.0.0")

    invalid = copy.deepcopy(valid_event_v2)
    invalid["payload"]["demand_sha256"] = "a" * 64
    with pytest.raises(ContractValidationError, match="unexpected fields"):
        registry.validate("event", invalid, "2.0.0")


def test_event_duplicate_operation_and_revision_conflicts_are_rejected(valid_event_v2):
    duplicate = copy.deepcopy(valid_event_v2)
    duplicate.update(event_id="EVT-3", revision=2, previous_revision=1)
    with pytest.raises(ContractValidationError, match="duplicate journal transition"):
        validate_event_journal([valid_event_v2, duplicate])
    conflict = copy.deepcopy(duplicate)
    conflict["payload"]["to_status"] = "planning"
    with pytest.raises(ContractValidationError, match="conflicting journal content"):
        validate_event_journal([valid_event_v2, conflict])
    gap = copy.deepcopy(valid_event_v2)
    gap["revision"] = 3
    gap["previous_revision"] = 2
    with pytest.raises(ContractValidationError, match="expected journal revision"):
        validate_event_journal([gap])


def test_equivalent_operation_retry_returns_existing_without_second_transition(valid_event_v2):
    retry = copy.deepcopy(valid_event_v2)
    retry["event_id"] = "different-request-event-id"
    retry["revision"] = 99
    retry["previous_revision"] = 98
    assert reconcile_operation_retry(valid_event_v2, retry) is valid_event_v2
    retry["payload"]["to_status"] = "planning"
    with pytest.raises(ContractValidationError, match="conflicting content"):
        reconcile_operation_retry(valid_event_v2, retry)

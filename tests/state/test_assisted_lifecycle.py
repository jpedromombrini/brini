from __future__ import annotations

import copy

import pytest

from scripts.state import AuthorizationUnavailable, JournalCorruptionError, StateError, StateStore


def _append(store, factory, event_type, payload, revision):
    event = factory(event_type, payload, revision=revision)
    return store.append(event, expected_revision=revision - 1)["state"]


def _checkpoint(factory, kind, revision, *, execution_id=None, attempt_number=None, digest="e" * 64):
    payload = {
        "checkpoint_type": kind,
        "action_scope_sha256": "d" * 64,
        "artifact_manifest_sha256": digest,
        "supervisor_ref": "synthetic-supervisor",
    }
    if execution_id is not None:
        payload.update({"execution_id": execution_id, "attempt_number": attempt_number})
    return factory("assisted_checkpoint_recorded", payload, revision=revision)


def _complete_assisted_retry_lifecycle(store, factory, demand_event):
    state = store.append(demand_event, expected_revision=0)["state"]
    revision = state["revision"] + 1
    for event_type, payload in [
        ("demand_status_transition", {"from_status": "created", "to_status": "planning"}),
        ("root_execution_established", {"root_execution_id": "EXEC-ROOT", "execution_sha256": "b" * 64}),
    ]:
        state = _append(store, factory, event_type, payload, revision)
        revision += 1
    checkpoint = _checkpoint(factory, "execution_start", revision, execution_id="EXEC-ROOT", attempt_number=1)
    state = store.append(checkpoint, expected_revision=revision - 1)["state"]
    revision += 1
    state = _append(store, factory, "demand_status_transition", {"from_status": "planning", "to_status": "in_progress"}, revision)
    revision += 1
    state = _append(store, factory, "execution_attempt_recorded", {
        "task_id": "TASK-1", "execution_id": "EXEC-ROOT", "attempt_number": 1, "execution_sha256": "b" * 64,
    }, revision)
    revision += 1
    state = _append(store, factory, "execution_attempt_finished", {
        "execution_id": "EXEC-ROOT", "attempt_number": 1, "execution_outcome": "failed",
    }, revision)
    revision += 1
    state = _append(store, factory, "demand_status_transition", {"from_status": "in_progress", "to_status": "in_review"}, revision)
    revision += 1
    state = _append(store, factory, "demand_status_transition", {"from_status": "in_review", "to_status": "changes_requested"}, revision)
    revision += 1
    checkpoint = _checkpoint(factory, "execution_start", revision, execution_id="EXEC-ROOT", attempt_number=2)
    state = store.append(checkpoint, expected_revision=revision - 1)["state"]
    revision += 1
    state = _append(store, factory, "demand_status_transition", {"from_status": "changes_requested", "to_status": "in_progress"}, revision)
    revision += 1
    state = _append(store, factory, "execution_attempt_recorded", {
        "task_id": "TASK-1", "execution_id": "EXEC-ROOT", "attempt_number": 2, "execution_sha256": "b" * 64,
    }, revision)
    revision += 1
    state = _append(store, factory, "execution_attempt_finished", {
        "execution_id": "EXEC-ROOT", "attempt_number": 2, "execution_outcome": "completed", "result_sha256": "c" * 64,
    }, revision)
    revision += 1
    state = _append(store, factory, "demand_status_transition", {"from_status": "in_progress", "to_status": "in_review"}, revision)
    revision += 1
    state = _append(store, factory, "demand_status_transition", {"from_status": "in_review", "to_status": "awaiting_acceptance"}, revision)
    revision += 1
    checkpoint = _checkpoint(factory, "completion_review", revision, digest="f" * 64)
    state = store.append(checkpoint, expected_revision=revision - 1)["state"]
    revision += 1
    state = _append(store, factory, "demand_status_transition", {"from_status": "awaiting_acceptance", "to_status": "completed"}, revision)
    return state


def test_supervised_assisted_lifecycle_retries_and_replays_identically(state_root, assisted_event_factory, assisted_demand_created):
    first = StateStore(state_root, "DEM-STATE")
    expected = _complete_assisted_retry_lifecycle(first, assisted_event_factory, assisted_demand_created)
    assert expected["assurance_mode"] == "assisted"
    assert expected["root_authorization_kind"] == "assisted_procedural"
    assert expected["root_execution_id"] == "EXEC-ROOT"
    assert [item["status"] for item in expected["execution_attempts"]] == ["failed", "completed"]
    assert [item["attempt_number"] for item in expected["execution_attempts"]] == [1, 2]
    assert [item["checkpoint_type"] for item in expected["procedural_checkpoints"]] == [
        "execution_start", "execution_start", "completion_review",
    ]
    reopened = StateStore(state_root, "DEM-STATE")
    assert reopened.read() == expected
    assert reopened.read_mode_aware()["assurance_mode"] == "assisted"


@pytest.mark.parametrize("mutation, message", [
    ("missing_root", "established root"),
    ("decoy_retry_digest", "digest differs"),
    ("reassign_root", "cannot be reassigned"),
    ("skip_start_checkpoint", "immediate start checkpoint"),
    ("complete_without_review", "immediate human-review checkpoint"),
])
def test_assisted_lifecycle_rejects_root_and_checkpoint_bypasses(
    state_root, assisted_event_factory, assisted_demand_created, mutation, message,
):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    revision = 2

    def add(event_type, payload):
        nonlocal revision
        event = assisted_event_factory(event_type, payload, revision=revision)
        state = store.append(event, expected_revision=revision - 1)["state"]
        revision += 1
        return state

    def root():
        add("root_execution_established", {"root_execution_id": "EXEC-ROOT", "execution_sha256": "b" * 64})

    def start():
        add("assisted_checkpoint_recorded", {
            "checkpoint_type": "execution_start", "execution_id": "EXEC-ROOT", "attempt_number": 1,
            "action_scope_sha256": "d" * 64, "artifact_manifest_sha256": "e" * 64,
        })
        add("demand_status_transition", {"from_status": "planning", "to_status": "in_progress"})

    if mutation == "missing_root":
        add("demand_status_transition", {"from_status": "created", "to_status": "planning"})
        invalid = assisted_event_factory("assisted_checkpoint_recorded", {
            "checkpoint_type": "execution_start", "execution_id": "EXEC-ROOT", "attempt_number": 1,
            "action_scope_sha256": "d" * 64, "artifact_manifest_sha256": "e" * 64,
        }, revision=revision)
    elif mutation == "decoy_retry_digest":
        root()
        add("demand_status_transition", {"from_status": "created", "to_status": "planning"})
        start()
        invalid = assisted_event_factory("execution_attempt_recorded", {
            "task_id": "TASK-1", "execution_id": "EXEC-ROOT", "attempt_number": 1, "execution_sha256": "c" * 64,
        }, revision=revision)
    elif mutation == "reassign_root":
        root()
        invalid = assisted_event_factory("root_execution_established", {
            "root_execution_id": "EXEC-DECOY", "execution_sha256": "b" * 64,
        }, revision=revision)
    elif mutation == "skip_start_checkpoint":
        root()
        add("demand_status_transition", {"from_status": "created", "to_status": "planning"})
        invalid = assisted_event_factory("demand_status_transition", {
            "from_status": "planning", "to_status": "in_progress",
        }, revision=revision)
    else:
        root()
        add("demand_status_transition", {"from_status": "created", "to_status": "planning"})
        start()
        add("execution_attempt_recorded", {
            "task_id": "TASK-1", "execution_id": "EXEC-ROOT", "attempt_number": 1, "execution_sha256": "b" * 64,
        })
        add("execution_attempt_finished", {
            "execution_id": "EXEC-ROOT", "attempt_number": 1, "execution_outcome": "completed", "result_sha256": "c" * 64,
        })
        add("demand_status_transition", {"from_status": "in_progress", "to_status": "in_review"})
        add("demand_status_transition", {"from_status": "in_review", "to_status": "awaiting_acceptance"})
        invalid = assisted_event_factory("demand_status_transition", {
            "from_status": "awaiting_acceptance", "to_status": "completed",
        }, revision=revision)
    with pytest.raises((JournalCorruptionError, AuthorizationUnavailable), match=message):
        store.append(invalid, expected_revision=revision - 1)


def test_assisted_provenance_cannot_be_used_for_approval_or_delegation(state_root, assisted_event_factory, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    for event_type, payload in [
        ("approval_reference_recorded", {
            "approval_id": "APR-1", "approval_sha256": "a" * 64, "action": "approve",
            "action_scope_sha256": "b" * 64, "artifact_manifest_sha256": "c" * 64,
            "repository_revision": "d" * 40, "authority_ref": "claimed", "policy_revision": "p1",
        }),
        ("delegation_recorded", {
            "delegation_id": "DEL-1", "execution_id": "EXEC-CHILD", "attempt_number": 1,
            "root_execution_id": "EXEC-ROOT", "parent_execution_id": "EXEC-ROOT", "parent_delegation_id": None,
            "depth": 1, "justification": "not in phase scope", "scope_sha256": "e" * 64,
            "scope_expansion": False, "authorization_ref": None,
        }),
    ]:
        event = assisted_event_factory(event_type, payload, revision=2)
        with pytest.raises(AuthorizationUnavailable, match="outside the authorized Assisted scope"):
            store.append(event, expected_revision=1)
        assert store.read()["revision"] == 1


def test_assisted_lifecycle_rejects_cross_demand_attempt(state_root, assisted_event_factory, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    event = assisted_event_factory("demand_status_transition", {
        "from_status": "created", "to_status": "planning",
    }, revision=2, demand_id="DEM-OTHER")
    with pytest.raises(StateError, match="event demand does not match state store"):
        store.append(event, expected_revision=1)
    assert store.read()["revision"] == 1


def test_completion_checkpoint_cannot_be_reused_after_intervening_state_change(
    state_root, assisted_event_factory, assisted_demand_created,
):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    revision = 2
    for event_type, payload in [
        ("demand_status_transition", {"from_status": "created", "to_status": "planning"}),
        ("root_execution_established", {"root_execution_id": "EXEC-ROOT", "execution_sha256": "b" * 64}),
        ("assisted_checkpoint_recorded", {
            "checkpoint_type": "execution_start", "execution_id": "EXEC-ROOT", "attempt_number": 1,
            "action_scope_sha256": "d" * 64, "artifact_manifest_sha256": "e" * 64,
        }),
        ("demand_status_transition", {"from_status": "planning", "to_status": "in_progress"}),
        ("execution_attempt_recorded", {
            "task_id": "TASK-1", "execution_id": "EXEC-ROOT", "attempt_number": 1, "execution_sha256": "b" * 64,
        }),
        ("execution_attempt_finished", {
            "execution_id": "EXEC-ROOT", "attempt_number": 1, "execution_outcome": "completed", "result_sha256": "c" * 64,
        }),
        ("demand_status_transition", {"from_status": "in_progress", "to_status": "in_review"}),
        ("demand_status_transition", {"from_status": "in_review", "to_status": "awaiting_acceptance"}),
    ]:
        _append(store, assisted_event_factory, event_type, payload, revision)
        revision += 1
    checkpoint = _checkpoint(assisted_event_factory, "completion_review", revision, digest="f" * 64)
    store.append(checkpoint, expected_revision=revision - 1)
    revision += 1
    invalid = assisted_event_factory("correction_cycle_incremented", {"correction_cycles": 1}, revision=revision)
    with pytest.raises(JournalCorruptionError, match="immediately following lifecycle transition"):
        store.append(invalid, expected_revision=revision - 1)
    assert store.read()["revision"] == revision - 1


def test_assisted_operation_retry_is_idempotent_and_conflict_is_rejected(state_root, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    journal = state_root / "DEM-STATE" / "events.jsonl"
    committed = journal.read_bytes()
    retry = copy.deepcopy(assisted_demand_created)
    retry["event_id"] = "A-EVT-RETRY"
    retry["created_at"] = "2026-12-05T12:01:00Z"
    result = store.append(retry, expected_revision=0)
    assert result["duplicate"] is True
    assert result["event"]["event_id"] == assisted_demand_created["event_id"]
    assert journal.read_bytes() == committed
    conflict = copy.deepcopy(retry)
    conflict["payload"]["demand_sha256"] = "f" * 64
    with pytest.raises(StateError, match="conflicting content"):
        store.append(conflict, expected_revision=0)
    assert journal.read_bytes() == committed


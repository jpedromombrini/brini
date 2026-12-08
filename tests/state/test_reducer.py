from __future__ import annotations

import copy

import pytest

from scripts.state.engine import JournalCorruptionError, StateReducer


def delegation(event_factory, *, revision, delegation_id="DEL-1", execution_id="EXEC-CHILD", parent_execution_id="EXEC-ROOT", parent_delegation_id=None, depth=1, attempt_number=1):
    return event_factory("delegation_recorded", {
        "delegation_id": delegation_id, "execution_id": execution_id, "attempt_number": attempt_number,
        "root_execution_id": "EXEC-ROOT", "parent_execution_id": parent_execution_id,
        "parent_delegation_id": parent_delegation_id, "depth": depth,
        "justification": "Synthetic bounded delegation", "scope_sha256": "d" * 64,
        "scope_expansion": False, "authorization_ref": None,
    }, revision=revision)


def attempt(event_factory, *, revision, execution_id, attempt_number=1, digest="b" * 64):
    return event_factory("execution_attempt_recorded", {
        "task_id": "TASK-1", "execution_id": execution_id, "attempt_number": attempt_number,
        "execution_sha256": digest,
    }, revision=revision)


def finish(event_factory, *, revision, execution_id, attempt_number=1):
    return event_factory("execution_attempt_finished", {
        "execution_id": execution_id, "attempt_number": attempt_number,
        "execution_outcome": "completed", "result_sha256": "c" * 64,
    }, revision=revision)


def established_root(event_factory, *, revision, execution_id="EXEC-ROOT", digest="b" * 64):
    return event_factory("root_execution_established", {
        "root_execution_id": execution_id, "execution_sha256": digest,
    }, revision=revision)


def test_reducer_reconstructs_root_parent_lineage_depth_and_attempts(registry, event_factory, root_history):
    events = copy.deepcopy(root_history)
    events.append(delegation(event_factory, revision=5))
    events.append(attempt(event_factory, revision=6, execution_id="EXEC-CHILD"))
    events.append(finish(event_factory, revision=7, execution_id="EXEC-CHILD"))
    events.append(delegation(event_factory, revision=8, delegation_id="DEL-2", execution_id="EXEC-GRANDCHILD",
                             parent_execution_id="EXEC-CHILD", parent_delegation_id="DEL-1", depth=2))
    events.append(attempt(event_factory, revision=9, execution_id="EXEC-GRANDCHILD"))
    events.append(finish(event_factory, revision=10, execution_id="EXEC-GRANDCHILD"))
    projection = StateReducer(registry).reduce(events, "DEM-STATE")
    assert projection["root_execution_id"] == "EXEC-ROOT"
    assert [item["depth"] for item in projection["delegations"]] == [1, 2]
    assert all(item["status"] == "completed" for item in projection["execution_attempts"])
    assert projection["revision"] == 10


def test_reducer_preserves_legitimate_same_identity_attempts(registry, event_factory, demand_created):
    events = [demand_created, attempt(event_factory, revision=2, execution_id="EXEC-ROOT")]
    events.extend([
        event_factory("execution_attempt_finished", {
            "execution_id": "EXEC-ROOT", "attempt_number": 1, "execution_outcome": "failed",
        }, revision=3),
        attempt(event_factory, revision=4, execution_id="EXEC-ROOT", attempt_number=2),
        established_root(event_factory, revision=5),
    ])
    state = StateReducer(registry).reduce(events)
    assert [item["status"] for item in state["execution_attempts"]] == ["failed", "running"]
    assert state["root_execution_id"] == "EXEC-ROOT"


def test_reducer_rejects_decoy_root_and_root_reassignment(registry, event_factory, demand_created):
    decoy = [demand_created, attempt(event_factory, revision=2, execution_id="EXEC-DECOY"),
             attempt(event_factory, revision=3, execution_id="EXEC-ROOT")]
    with pytest.raises(JournalCorruptionError, match="ambiguous non-delegated"):
        StateReducer(registry).reduce(decoy)
    events = [demand_created, attempt(event_factory, revision=2, execution_id="EXEC-ROOT"),
              established_root(event_factory, revision=3), established_root(event_factory, revision=4, execution_id="EXEC-OTHER")]
    with pytest.raises(JournalCorruptionError, match="cannot be reassigned"):
        StateReducer(registry).reduce(events)


def test_reducer_rejects_root_without_execution_or_wrong_digest(registry, event_factory, demand_created):
    missing = [demand_created, established_root(event_factory, revision=2)]
    with pytest.raises(JournalCorruptionError, match="sole non-delegated"):
        StateReducer(registry).reduce(missing)
    wrong = [demand_created, attempt(event_factory, revision=2, execution_id="EXEC-ROOT"),
             established_root(event_factory, revision=3, digest="e" * 64)]
    with pytest.raises(JournalCorruptionError, match="digest"):
        StateReducer(registry).reduce(wrong)


def test_reducer_rejects_missing_parent_mismatch_cycle_and_depth_reset(registry, event_factory, root_history):
    missing = [*root_history, delegation(event_factory, revision=5, parent_delegation_id="MISSING", depth=2,
                                        parent_execution_id="EXEC-PARENT")]
    with pytest.raises(JournalCorruptionError, match="parent execution and parent delegation"):
        StateReducer(registry).reduce(missing)
    mismatch = [*root_history, delegation(event_factory, revision=5, parent_delegation_id="DEL-1", depth=2,
                                          parent_execution_id="EXEC-WRONG")]
    with pytest.raises(JournalCorruptionError, match="parent execution and parent delegation"):
        StateReducer(registry).reduce(mismatch)
    cycle = [*root_history, delegation(event_factory, revision=5, delegation_id="DEL-1", execution_id="EXEC-ROOT",
                                       parent_execution_id="EXEC-ROOT", parent_delegation_id=None, depth=1)]
    with pytest.raises(JournalCorruptionError, match="cycle"):
        StateReducer(registry).reduce(cycle)
    reset = [*root_history, delegation(event_factory, revision=5),
             attempt(event_factory, revision=6, execution_id="EXEC-CHILD"),
             finish(event_factory, revision=7, execution_id="EXEC-CHILD"),
             delegation(event_factory, revision=8, delegation_id="DEL-2", execution_id="EXEC-GRANDCHILD",
                        parent_execution_id="EXEC-CHILD", parent_delegation_id="DEL-1", depth=1)]
    with pytest.raises(JournalCorruptionError, match="depth"):
        StateReducer(registry).reduce(reset)


def test_reducer_rejects_execution_identity_reused_across_delegation_lineages(registry, event_factory, root_history):
    events = [*root_history, delegation(event_factory, revision=5)]
    events.append(delegation(event_factory, revision=6, delegation_id="DEL-2", execution_id="EXEC-CHILD"))
    with pytest.raises(JournalCorruptionError, match="another delegation lineage"):
        StateReducer(registry).reduce(events)


def test_reducer_requires_reconciliation_before_uncertain_external_operation_changes(registry, event_factory, demand_created):
    events = [demand_created]
    for revision, outcome in ((2, "pending"), (3, "uncertain"), (4, "pending")):
        events.append(event_factory("external_operation_state_changed", {
            "external_operation_id": "EXT-1", "external_operation_type": "synthetic-write", "outcome": outcome,
        }, revision=revision))
    with pytest.raises(JournalCorruptionError, match="requires reconciliation"):
        StateReducer(registry).reduce(events)


def test_reducer_rejects_missing_root_cross_demand_and_conflicting_retries(registry, event_factory, demand_created):
    no_root = [demand_created, delegation(event_factory, revision=2)]
    with pytest.raises(JournalCorruptionError, match="established root"):
        StateReducer(registry).reduce(no_root)
    cross = [demand_created, event_factory("demand_status_transition", {
        "from_status": "created", "to_status": "planning",
    }, revision=2, demand_id="OTHER")]
    with pytest.raises(JournalCorruptionError, match="contract validation"):
        StateReducer(registry).reduce(cross)
    duplicate = [demand_created, event_factory("demand_status_transition", {
        "from_status": "created", "to_status": "planning",
    }, revision=2, operation_id=demand_created["operation_id"])]
    with pytest.raises(JournalCorruptionError, match="contract validation"):
        StateReducer(registry).reduce(duplicate)


def test_reducer_rejects_duplicate_event_identity_and_revision_gap(registry, event_factory, demand_created):
    duplicate_event = [demand_created, event_factory(
        "demand_status_transition", {"from_status": "created", "to_status": "planning"},
        revision=2, event_id=demand_created["event_id"],
    )]
    with pytest.raises(JournalCorruptionError, match="contract validation"):
        StateReducer(registry).reduce(duplicate_event)
    revision_gap = [demand_created, event_factory(
        "demand_status_transition", {"from_status": "created", "to_status": "planning"}, revision=3,
    )]
    with pytest.raises(JournalCorruptionError, match="contract validation"):
        StateReducer(registry).reduce(revision_gap)


def test_reducer_enforces_delegation_count_cycle_and_sequential_execution(registry, event_factory, root_history):
    events = copy.deepcopy(root_history)
    for index in range(1, 6):
        events.append(delegation(event_factory, revision=len(events) + 1,
                                 delegation_id=f"DEL-{index}", execution_id=f"CHILD-{index}"))
    events.append(delegation(event_factory, revision=len(events) + 1, delegation_id="DEL-6", execution_id="CHILD-6"))
    with pytest.raises(JournalCorruptionError, match="count limit"):
        StateReducer(registry).reduce(events)

    concurrent = [*root_history,
                  attempt(event_factory, revision=5, execution_id="EXEC-ROOT", attempt_number=2),
                  attempt(event_factory, revision=6, execution_id="EXEC-ROOT", attempt_number=3)]
    with pytest.raises(JournalCorruptionError, match="sequential execution limit"):
        StateReducer(registry).reduce(concurrent)


def test_reducer_enforces_correction_limit(registry, event_factory, demand_created):
    events = [demand_created]
    for revision in (2, 3):
        events.append(event_factory("correction_cycle_incremented", {"correction_cycles": revision - 1}, revision=revision))
    events.append(event_factory("correction_cycle_incremented", {"correction_cycles": 3}, revision=4))
    with pytest.raises(JournalCorruptionError, match="contract validation"):
        StateReducer(registry).reduce(events)


def test_reducer_applies_declared_transition_matrix_deterministically(registry, event_factory, demand_created):
    allowed = {
        "created": {"discovery", "planning", "blocked", "cancelled"},
        "discovery": {"planning", "blocked", "cancelled"},
        "planning": {"awaiting_approval", "in_progress", "blocked", "cancelled"},
        "awaiting_approval": {"in_progress", "planning", "blocked", "cancelled"},
        "in_progress": {"in_review", "blocked", "cancelled"},
        "in_review": {"changes_requested", "awaiting_acceptance", "blocked", "cancelled"},
        "changes_requested": {"in_progress", "planning", "blocked", "cancelled"},
        "awaiting_acceptance": {"completed", "changes_requested", "blocked", "cancelled"},
        "completed": set(),
        "blocked": {"discovery", "planning", "awaiting_approval", "in_progress", "cancelled"},
        "cancelled": set(),
    }
    prefixes = {
        "created": [],
        "discovery": ["discovery"],
        "planning": ["planning"],
        "awaiting_approval": ["planning", "awaiting_approval"],
        "in_progress": ["planning", "in_progress"],
        "in_review": ["planning", "in_progress", "in_review"],
        "changes_requested": ["planning", "in_progress", "in_review", "changes_requested"],
        "awaiting_acceptance": ["planning", "in_progress", "in_review", "awaiting_acceptance"],
        "completed": ["planning", "in_progress", "in_review", "awaiting_acceptance", "completed"],
        "blocked": ["blocked"],
        "cancelled": ["cancelled"],
    }

    for source, destinations in allowed.items():
        for target in set(allowed) | {"invalid"}:
            events = [demand_created]
            events.extend([
                attempt(event_factory, revision=2, execution_id="EXEC-ROOT"),
                established_root(event_factory, revision=3),
            ])
            current = "created"
            for next_status in prefixes[source]:
                events.append(event_factory("demand_status_transition", {
                    "from_status": current, "to_status": next_status,
                }, revision=len(events) + 1))
                current = next_status
            assert current == source
            candidate = event_factory("demand_status_transition", {
                "from_status": source, "to_status": target,
            }, revision=len(events) + 1)
            events.append(candidate)
            if target in destinations:
                StateReducer(registry).reduce(events)
            else:
                with pytest.raises(JournalCorruptionError):
                    StateReducer(registry).reduce(events)

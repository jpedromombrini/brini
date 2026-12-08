from __future__ import annotations

import copy

import pytest

from scripts.state import AuthorizationUnavailable, StateError, StateStore
from scripts.state.engine import canonical_json
from scripts.state.engine import JournalCorruptionError


def test_initial_mode_and_immutable_mode_are_replayed(state_root, assisted_demand_created, assisted_event_factory):
    store = StateStore(state_root, "DEM-STATE")
    state = store.append(assisted_demand_created, expected_revision=0)["state"]
    assert state["assurance_mode"] == "assisted"
    assert state["root_authorization_kind"] is None
    attempted_mutation = assisted_event_factory(
        "demand_status_transition",
        {"from_status": "created", "to_status": "planning", "assurance_mode": "enforced"},
        revision=2,
    )
    with pytest.raises(StateError, match="event failed event@4"):
        store.append(attempted_mutation, expected_revision=1)
    assert store.read() == state
    assert StateStore(state_root, "DEM-STATE").read_mode_aware()["assurance_mode"] == "assisted"


def test_mode_mismatch_rejects_missing_or_invalid_initial_mode_without_mutation(state_root, assisted_demand_created):
    missing = copy.deepcopy(assisted_demand_created)
    missing["payload"].pop("assurance_mode")
    store = StateStore(state_root, "DEM-STATE")
    with pytest.raises(StateError, match="event failed event@4"):
        store.append(missing, expected_revision=0)
    invalid = copy.deepcopy(assisted_demand_created)
    invalid["payload"]["assurance_mode"] = "automatic"
    with pytest.raises(StateError, match="event failed event@4"):
        store.append(invalid, expected_revision=0)
    assert not (state_root / "DEM-STATE" / "events.jsonl").exists()


def test_enforced_unavailable_has_no_silent_fallback(state_root, assisted_demand_created):
    event = copy.deepcopy(assisted_demand_created)
    event["payload"]["assurance_mode"] = "enforced"
    with pytest.raises(AuthorizationUnavailable, match="Enforced Mode is unavailable"):
        StateStore(state_root, "DEM-STATE").append(event, expected_revision=0)
    assert not (state_root / "DEM-STATE" / "events.jsonl").exists()


def test_no_procedural_elevation_for_approval_records(state_root, assisted_event_factory, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    before = (state_root / "DEM-STATE" / "events.jsonl").read_bytes()
    forged = assisted_event_factory(
        "demand_status_transition",
        {"from_status": "created", "to_status": "planning", "authorization_kind": "enforced_authenticated"},
        revision=2,
    )
    with pytest.raises(AuthorizationUnavailable, match="Enforced Mode is unavailable"):
        store.append(forged, expected_revision=1)
    approval = assisted_event_factory("approval_reference_recorded", {
        "approval_id": "APR-1", "approval_sha256": "a" * 64, "action": "approve",
        "action_scope_sha256": "b" * 64, "artifact_manifest_sha256": "c" * 64,
        "repository_revision": "d" * 40, "authority_ref": "claimed", "policy_revision": "p1",
    }, revision=2)
    with pytest.raises(AuthorizationUnavailable, match="outside the authorized Assisted scope"):
        store.append(approval, expected_revision=1)
    assert (state_root / "DEM-STATE" / "events.jsonl").read_bytes() == before


def test_legacy_unclassified_journal_is_explicit_and_read_only(state_root, event_factory, demand_created, assisted_event_factory):
    directory = state_root / "DEM-STATE"
    directory.mkdir()
    journal = directory / "events.jsonl"
    journal.write_bytes(canonical_json(demand_created) + b"\n")
    before = journal.read_bytes()
    store = StateStore(state_root, "DEM-STATE")
    result = store.read_mode_aware()
    assert result["assurance_mode"] == "legacy_unclassified"
    assert result["read_only"] is True
    assert result["state"]["schema_version"] == "2.0.0"
    assert not (directory / "state.json").exists()
    candidate = assisted_event_factory("demand_status_transition", {
        "from_status": "created", "to_status": "planning",
    }, revision=2)
    with pytest.raises(AuthorizationUnavailable, match="legacy journal is unclassified"):
        store.append(candidate, expected_revision=1)
    assert journal.read_bytes() == before


def test_mode_mismatch_rejects_mixed_event_versions_without_relabeling(state_root, assisted_event_factory, assisted_demand_created, event_factory):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    journal = state_root / "DEM-STATE" / "events.jsonl"
    before = journal.read_bytes()
    legacy_event = event_factory("demand_status_transition", {
        "from_status": "created", "to_status": "planning",
    }, revision=2)
    journal.write_bytes(before + canonical_json(legacy_event) + b"\n")
    mixed = journal.read_bytes()
    with pytest.raises(JournalCorruptionError, match="failed contract validation"):
        store.read_mode_aware()
    assert journal.read_bytes() == mixed


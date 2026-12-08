from __future__ import annotations

import copy
import hashlib
import json
import multiprocessing
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.state import AuthorizationUnavailable, JournalCorruptionError, RevisionConflict, SnapshotConflictError, StateError, StateStore, UncertainJournalTailError
from scripts.state.engine import StateReducer, canonical_json


def _write_events(state_root: Path, demand_id: str, events: list[dict]) -> Path:
    directory = state_root / demand_id
    directory.mkdir(parents=True)
    (directory / "events.jsonl").write_bytes(b"".join(canonical_json(event) + b"\n" for event in events))
    return directory


def _writer_worker(root: str, demand_id: str, to_status: str, output) -> None:
    event = {
        "schema_version": "4.0.0", "event_id": f"EVT-{to_status}", "operation_id": f"OP-{to_status}",
        "demand_id": demand_id, "revision": 2, "previous_revision": 1,
        "event_type": "demand_status_transition",
        "payload": {"from_status": "created", "to_status": to_status, "authorization_kind": "assisted_procedural"},
        "created_at": "2026-12-02T12:00:00Z",
    }
    try:
        StateStore(Path(root), demand_id).append(event, expected_revision=1)
        output.put("committed")
    except RevisionConflict:
        output.put("revision-conflict")
    except Exception as exc:  # pragma: no cover - failure result must be reported to parent
        output.put(type(exc).__name__)


def test_store_append_snapshot_and_equivalent_retry_are_idempotent(state_root, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    first = store.append(assisted_demand_created, expected_revision=0)
    assert first["snapshot_materialized"] is True
    assert first["duplicate"] is False
    assert store.read() == first["state"]

    retry = copy.deepcopy(assisted_demand_created)
    retry["event_id"] = "EVT-RETRY"
    retry["created_at"] = "2026-12-02T12:01:00Z"
    second = store.append(retry, expected_revision=0)
    assert second["duplicate"] is True
    assert second["event"]["event_id"] == assisted_demand_created["event_id"]
    journal = state_root / "DEM-STATE" / "events.jsonl"
    assert len(journal.read_bytes().splitlines()) == 1


def test_store_rejects_conflicting_retries_and_stale_revision(state_root, assisted_event_factory, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    conflict = copy.deepcopy(assisted_demand_created)
    conflict["payload"]["demand_sha256"] = "f" * 64
    with pytest.raises(StateError, match="conflicting content"):
        store.append(conflict, expected_revision=0)
    stale = assisted_event_factory("demand_status_transition", {"from_status": "created", "to_status": "planning"}, revision=2)
    with pytest.raises(RevisionConflict):
        store.append(stale, expected_revision=0)


def test_failure_before_append_creates_no_authoritative_transition(state_root, assisted_demand_created):
    fired = False

    def fail_once(point):
        nonlocal fired
        if point == "before_journal_append" and not fired:
            fired = True
            raise OSError("synthetic pre-append failure")

    store = StateStore(state_root, "DEM-STATE", fault_hook=fail_once)
    with pytest.raises(StateError, match="outcome is uncertain"):
        store.append(assisted_demand_created, expected_revision=0)
    journal = state_root / "DEM-STATE" / "events.jsonl"
    assert not journal.exists()
    assert store.read() is None
    assert store.append(assisted_demand_created, expected_revision=0)["duplicate"] is False


def test_store_fails_closed_when_trusted_authorization_is_unavailable(state_root, assisted_event_factory, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    enforced = copy.deepcopy(assisted_demand_created)
    enforced["payload"]["assurance_mode"] = "enforced"
    with pytest.raises(AuthorizationUnavailable):
        store.append(enforced, expected_revision=0)
    approval_event = assisted_event_factory("approval_reference_recorded", {
        "approval_id": "APR-1", "approval_sha256": "a" * 64, "action": "approve",
        "action_scope_sha256": "b" * 64, "artifact_manifest_sha256": "c" * 64,
        "repository_revision": "a" * 40, "authority_ref": "claimed-human", "policy_revision": "P-1",
    }, revision=1)
    with pytest.raises(AuthorizationUnavailable):
        store.append(approval_event, expected_revision=0)
    store.append(assisted_demand_created, expected_revision=0)
    expanding = assisted_event_factory("delegation_recorded", {
        "delegation_id": "DEL-1", "execution_id": "EXEC-CHILD", "attempt_number": 1,
        "root_execution_id": "EXEC-ROOT", "parent_execution_id": "EXEC-ROOT", "parent_delegation_id": None,
        "depth": 1, "justification": "Synthetic", "scope_sha256": "d" * 64,
        "scope_expansion": True, "authorization_ref": "caller-claimed-approval",
    }, revision=2)
    with pytest.raises(AuthorizationUnavailable):
        store.append(expanding, expected_revision=1)
    reconciled = assisted_event_factory("external_operation_state_changed", {
        "external_operation_id": "EXT-1", "external_operation_type": "synthetic-write",
        "outcome": "reconciled", "result_sha256": "c" * 64,
    }, revision=2)
    with pytest.raises(AuthorizationUnavailable):
        store.append(reconciled, expected_revision=1)
    migration = assisted_event_factory("legacy_migration_recorded", {
        "migration_id": "MIG-1", "source_contract_name": "demand", "source_contract_version": "2.0.0",
        "source_schema_id": "urn:uuid:2bf02351-03ed-46fb-98fa-8de6029146d4", "source_sha256": "a" * 64,
    }, revision=2)
    with pytest.raises(AuthorizationUnavailable):
        store.append(migration, expected_revision=1)


def test_untrusted_partial_append_is_preserved_and_blocks_reads(monkeypatch, state_root, assisted_demand_created):
    import scripts.state.engine as engine

    store = StateStore(state_root, "DEM-STATE")
    real_write = engine.os.write
    call_count = 0

    def partial_then_fail(fd, data):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return real_write(fd, data[: max(1, len(data) // 2)])
        raise OSError("synthetic short append failure")

    monkeypatch.setattr(engine.os, "write", partial_then_fail)
    with pytest.raises(StateError, match="outcome is uncertain"):
        store.append(assisted_demand_created, expected_revision=0)
    journal = state_root / "DEM-STATE" / "events.jsonl"
    original = journal.read_bytes()
    assert original and not original.endswith(b"\n")
    monkeypatch.setattr(engine.os, "write", real_write)
    with pytest.raises(UncertainJournalTailError):
        store.read()
    assert journal.read_bytes() == original
    assert not (state_root / "DEM-STATE" / "state.json").exists()


@pytest.mark.parametrize("failure_point", [
    "after_journal_append_before_sync",
    "before_journal_fsync",
    "before_journal_directory_fsync",
])
def test_uncertain_complete_append_is_reconciled_without_duplicate_transition(state_root, assisted_demand_created, failure_point):
    def fail_at(point):
        if point == failure_point:
            raise OSError("synthetic synchronization interruption")

    store = StateStore(state_root, "DEM-STATE", fault_hook=fail_at)
    with pytest.raises(StateError, match="outcome is uncertain"):
        store.append(assisted_demand_created, expected_revision=0)
    journal = state_root / "DEM-STATE" / "events.jsonl"
    original = journal.read_bytes()
    assert original.endswith(b"\n")

    # The original acknowledgement is uncertain. Replaying the exact operation
    # under the lock reconciles it from journal content instead of appending it.
    assert store.read()["revision"] == 1
    retry = store.append(assisted_demand_created, expected_revision=0)
    assert retry["duplicate"] is True
    assert journal.read_bytes() == original


def test_invalid_complete_tail_and_middle_corruption_are_preserved(state_root, assisted_demand_created, assisted_event_factory):
    directory = _write_events(state_root, "DEM-STATE", [assisted_demand_created])
    journal = directory / "events.jsonl"
    invalid_tail = journal.read_bytes() + b"{invalid}\n"
    journal.write_bytes(invalid_tail)
    with pytest.raises(JournalCorruptionError):
        StateStore(state_root, "DEM-STATE").read()
    assert journal.read_bytes() == invalid_tail

    third = assisted_event_factory("demand_status_transition", {
        "from_status": "planning", "to_status": "awaiting_approval",
    }, revision=3)
    middle = canonical_json(assisted_demand_created) + b"\n{broken}\n" + canonical_json(third) + b"\n"
    journal.write_bytes(middle)
    with pytest.raises(JournalCorruptionError):
        StateStore(state_root, "DEM-STATE").read()
    assert journal.read_bytes() == middle


def test_process_termination_leaves_uncertain_tail_unchanged(state_root, assisted_demand_created):
    directory = _write_events(state_root, "DEM-STATE", [assisted_demand_created])
    journal = directory / "events.jsonl"
    code = 'import os,sys; f=open(sys.argv[1],"ab",buffering=0); f.write(b"{\\\"partial\\\":"); os._exit(73)'
    child = subprocess.run([sys.executable, "-c", code, str(journal)])
    assert child.returncode == 73
    original = journal.read_bytes()
    with pytest.raises(UncertainJournalTailError):
        StateStore(state_root, "DEM-STATE").read()
    assert journal.read_bytes() == original


def test_snapshot_failure_after_commit_is_reported_and_rebuilt(state_root, assisted_demand_created):
    fired = False

    def fail_once(point):
        nonlocal fired
        if point == "before_snapshot_temp_create" and not fired:
            fired = True
            raise OSError("synthetic snapshot failure")

    store = StateStore(state_root, "DEM-STATE", fault_hook=fail_once)
    result = store.append(assisted_demand_created, expected_revision=0)
    assert result["snapshot_materialized"] is False
    assert (state_root / "DEM-STATE" / "events.jsonl").read_bytes().endswith(b"\n")
    assert store.read()["revision"] == 1
    assert json.loads((state_root / "DEM-STATE" / "state.json").read_text())["revision"] == 1


@pytest.mark.parametrize("failure_point", ["before_snapshot_fsync", "before_snapshot_replace"])
def test_snapshot_materialization_fault_keeps_durable_journal_authoritative(state_root, assisted_demand_created, failure_point):
    fired = False

    def fail_at(point):
        nonlocal fired
        if point == failure_point and not fired:
            fired = True
            raise OSError("synthetic snapshot interruption")

    store = StateStore(state_root, "DEM-STATE", fault_hook=fail_at)
    result = store.append(assisted_demand_created, expected_revision=0)
    assert result["snapshot_materialized"] is False
    journal = state_root / "DEM-STATE" / "events.jsonl"
    committed = journal.read_bytes()
    assert committed.endswith(b"\n")
    assert store.read()["revision"] == 1
    assert journal.read_bytes() == committed


def test_corrupt_snapshot_is_preserved_before_rebuild(state_root, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    directory = state_root / "DEM-STATE"
    snapshot = directory / "state.json"
    snapshot.write_bytes(b"not-json\n")
    digest = hashlib.sha256(b"not-json\n").hexdigest()
    state = store.read()
    assert state["revision"] == 1
    assert (directory / f"state.json.corrupt-{digest}").read_bytes() == b"not-json\n"
    assert json.loads(snapshot.read_text())["revision"] == 1


def test_missing_and_stale_snapshots_rebuild_from_authoritative_journal(state_root, assisted_event_factory, assisted_demand_created, registry):
    events = [assisted_demand_created, assisted_event_factory("demand_status_transition", {
        "from_status": "created", "to_status": "planning",
    }, revision=2)]
    directory = _write_events(state_root, "DEM-STATE", events)
    assert StateStore(state_root, "DEM-STATE").read()["revision"] == 2
    old_projection = StateReducer(registry).reduce(events[:1])
    (directory / "state.json").write_bytes(canonical_json(old_projection) + b"\n")
    rebuilt = StateStore(state_root, "DEM-STATE").read()
    assert rebuilt["revision"] == 2 and rebuilt["status"] == "planning"
    assert json.loads((directory / "state.json").read_text()) == rebuilt


def test_ahead_or_contradictory_snapshot_is_rejected_without_overwrite(state_root, assisted_event_factory, assisted_demand_created, registry):
    directory = _write_events(state_root, "DEM-STATE", [assisted_demand_created])
    future = [assisted_demand_created, assisted_event_factory("demand_status_transition", {
        "from_status": "created", "to_status": "planning",
    }, revision=2)]
    ahead = StateReducer(registry).reduce(future)
    snapshot = directory / "state.json"
    snapshot.write_bytes(canonical_json(ahead) + b"\n")
    original = snapshot.read_bytes()
    with pytest.raises(SnapshotConflictError, match="ahead"):
        StateStore(state_root, "DEM-STATE").read()
    assert snapshot.read_bytes() == original


def test_snapshot_same_revision_conflict_is_not_repaired(state_root, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    state = store.append(assisted_demand_created, expected_revision=0)["state"]
    state["demand_sha256"] = "f" * 64
    snapshot = state_root / "DEM-STATE" / "state.json"
    snapshot.write_bytes(canonical_json(state) + b"\n")
    original = snapshot.read_bytes()
    with pytest.raises(SnapshotConflictError, match="contradicts"):
        store.read()
    assert snapshot.read_bytes() == original


def test_snapshot_failure_after_replace_is_reconciled_from_journal(state_root, assisted_demand_created):
    fired = False

    def fail_once(point):
        nonlocal fired
        if point == "after_snapshot_replace_before_directory_fsync" and not fired:
            fired = True
            raise OSError("synthetic directory sync failure")

    store = StateStore(state_root, "DEM-STATE", fault_hook=fail_once)
    result = store.append(assisted_demand_created, expected_revision=0)
    assert result["snapshot_materialized"] is False
    assert json.loads((state_root / "DEM-STATE" / "state.json").read_text())["revision"] == 1
    assert store.read()["revision"] == 1


def test_concurrent_writers_serialize_and_one_stale_revision_is_rejected(state_root, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    context = multiprocessing.get_context("fork")
    output = context.Queue()
    processes = [
        context.Process(target=_writer_worker, args=(str(state_root), "DEM-STATE", status, output))
        for status in ("planning", "discovery")
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=10)
        assert process.exitcode == 0
    results = sorted(output.get(timeout=2) for _ in processes)
    assert results == ["committed", "revision-conflict"]
    final_state = store.read()
    assert final_state["revision"] == 2
    assert final_state["status"] in {"planning", "discovery"}


def test_lock_path_is_stable_and_stale_file_does_not_block_next_writer(state_root, assisted_demand_created):
    store = StateStore(state_root, "DEM-STATE")
    store.append(assisted_demand_created, expected_revision=0)
    lock_path = state_root / "DEM-STATE" / ".demand.lock"
    inode = lock_path.stat().st_ino
    assert store.read()["revision"] == 1
    assert lock_path.exists()
    assert lock_path.stat().st_ino == inode


def test_symlink_and_hardlink_journal_paths_fail_closed(state_root, assisted_demand_created, tmp_path):
    directory = _write_events(state_root, "DEM-STATE", [assisted_demand_created])
    journal = directory / "events.jsonl"
    outside = tmp_path / "external.jsonl"
    outside.write_bytes(journal.read_bytes())
    journal.unlink()
    journal.symlink_to(outside)
    with pytest.raises(JournalCorruptionError):
        StateStore(state_root, "DEM-STATE").read()
    journal.unlink()
    journal.write_bytes(assisted_demand_created["event_id"].encode())
    second_link = directory / "other.jsonl"
    os.link(journal, second_link)
    with pytest.raises(StateError, match="single-link"):
        StateStore(state_root, "DEM-STATE").read()


def test_legacy_migration_append_is_blocked_without_trusted_authority(state_root, assisted_event_factory):
    event = assisted_event_factory("legacy_migration_recorded", {
        "migration_id": "MIG-1", "source_contract_name": "demand", "source_contract_version": "2.0.0",
        "source_schema_id": "urn:uuid:2bf02351-03ed-46fb-98fa-8de6029146d4", "source_sha256": "a" * 64,
    }, revision=1)
    with pytest.raises(AuthorizationUnavailable):
        StateStore(state_root, "DEM-STATE").append(event, expected_revision=0)

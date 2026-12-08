"""Deterministic event reduction and local append-only state persistence.

This module provides state consistency, not authenticated human authority or
trusted operation mediation. Sensitive operations fail closed at the writer.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from scripts.validation.contracts import ContractRegistry, ContractValidationError, validate_event_journal


_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
_STATUS_TRANSITIONS = {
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
_DEFAULT_LIMITS = {
    "max_simultaneous_agent_executions": 1,
    "max_delegation_depth": 2,
    "max_delegations_per_demand": 5,
    "justification_required": True,
}


def is_valid_status_transition(from_status: Any, to_status: Any) -> bool:
    """Return whether a status edge is valid under the managed state machine."""
    return to_status in _STATUS_TRANSITIONS.get(from_status, set())


class StateError(RuntimeError):
    """Base error for state validation and persistence failures."""


class JournalCorruptionError(StateError):
    """The authoritative journal is invalid and must remain untouched."""


class UncertainJournalTailError(JournalCorruptionError):
    """The final journal record is incomplete; mutations are blocked."""


class SnapshotConflictError(StateError):
    """A snapshot contradicts journal state and cannot be overwritten safely."""


class RevisionConflict(StateError):
    """The caller's expected revision is stale."""


class AuthorizationUnavailable(StateError):
    """The operation requires a trusted authorization mechanism not implemented here."""


def canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise StateError("state data is not canonical JSON") from exc


def _strict_json(data: bytes, *, context: str) -> Any:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise JournalCorruptionError(f"{context} contains a duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_value: str) -> None:
        raise JournalCorruptionError(f"{context} contains a non-standard JSON number")

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=reject_duplicates, parse_constant=reject_constant)
    except JournalCorruptionError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JournalCorruptionError(f"{context} contains invalid JSON data") from exc


def _request_digest(event: Mapping[str, Any]) -> str:
    semantic = {
        key: event[key]
        for key in ("schema_version", "operation_id", "demand_id", "event_type", "payload")
    }
    return hashlib.sha256(canonical_json(semantic)).hexdigest()


def _empty_projection(demand_id: str, migration_source: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "schema_version": "2.0.0",
        "demand_id": demand_id,
        "revision": 0,
        "status": "created",
        "correction_cycles": 0,
        "last_event_id": None,
        "demand_sha256": "0" * 64,
        "root_execution_id": None,
        "delegation_limits": dict(_DEFAULT_LIMITS),
        "event_ids": [],
        "operations": [],
        "execution_attempts": [],
        "delegations": [],
        "approval_references": [],
        "external_operations": [],
        "migration_source": migration_source,
    }


def _empty_assisted_projection(demand_id: str, migration_source: dict[str, str] | None = None) -> dict[str, Any]:
    state = _empty_projection(demand_id, migration_source)
    state.update({
        "schema_version": "3.0.0",
        "assurance_mode": "assisted",
        "root_authorization_kind": None,
        "procedural_checkpoints": [],
    })
    return state


class StateReducer:
    """Rebuild the versioned projection from one homogeneous event journal."""

    def __init__(self, registry: ContractRegistry | None = None) -> None:
        self.registry = registry or ContractRegistry()

    def reduce(self, events: Sequence[Mapping[str, Any]], demand_id: str | None = None) -> dict[str, Any] | None:
        if events and events[0].get("schema_version") == "4.0.0":
            return self._reduce_assisted(events, demand_id)
        return self._reduce_legacy(events, demand_id)

    def _reduce_legacy(self, events: Sequence[Mapping[str, Any]], demand_id: str | None = None) -> dict[str, Any] | None:
        if not events:
            return None
        try:
            validate_event_journal(events)
            for event in events:
                self.registry.validate("event", event, "3.0.0")
        except ContractValidationError as exc:
            raise JournalCorruptionError("authoritative journal failed contract validation") from exc

        journal_demand = events[0]["demand_id"]
        if demand_id is not None and journal_demand != demand_id:
            raise JournalCorruptionError("journal demand identity does not match its directory")

        state: dict[str, Any] | None = None
        seen_execution_ids: set[str] = set()
        attempt_number_by_execution: dict[str, int] = {}
        execution_digest_by_id: dict[str, str] = {}
        delegation_by_id: dict[str, dict[str, Any]] = {}
        delegation_id_by_execution: dict[str, str] = {}
        external_by_id: dict[str, dict[str, Any]] = {}
        migration_source: dict[str, str] | None = None

        for event in events:
            event_type = event["event_type"]
            payload = event["payload"]
            event_id = event["event_id"]
            operation = {
                "operation_id": event["operation_id"],
                "event_id": event_id,
                "request_sha256": _request_digest(event),
                "revision": event["revision"],
            }

            if event_type == "demand_created":
                if state is not None or event["revision"] != 1:
                    raise JournalCorruptionError("demand_created must be the first event")
                if payload["demand_schema_id"] != self.registry.resolve("demand", "3.0.0")[0]["schema_id"]:
                    raise JournalCorruptionError("demand_created references an unsupported demand schema")
                state = _empty_projection(journal_demand, migration_source)
                state["status"] = payload["initial_status"]
                state["demand_sha256"] = payload["demand_sha256"]
                state["delegation_limits"] = dict(payload["delegation_limits"])
            elif state is None:
                raise JournalCorruptionError("journal must begin with demand_created")
            elif event_type == "legacy_migration_recorded":
                if state["revision"] != 1 or migration_source is not None:
                    raise JournalCorruptionError("legacy migration metadata must occur once immediately after demand creation")
                migration_source = {
                    "migration_id": payload["migration_id"],
                    "source_contract_name": payload["source_contract_name"],
                    "source_contract_version": payload["source_contract_version"],
                    "source_schema_id": payload["source_schema_id"],
                    "source_sha256": payload["source_sha256"],
                }
                state["migration_source"] = migration_source
            elif event_type == "demand_status_transition":
                if state["status"] != payload["from_status"] or payload["to_status"] not in _STATUS_TRANSITIONS[state["status"]]:
                    raise JournalCorruptionError("demand status transition is invalid")
                if payload["to_status"] == "in_progress" and state["root_execution_id"] is None:
                    raise JournalCorruptionError("execution cannot enter progress before root identity is established")
                state["status"] = payload["to_status"]
            elif event_type == "correction_cycle_incremented":
                if payload["correction_cycles"] != state["correction_cycles"] + 1:
                    raise JournalCorruptionError("correction cycle must increase monotonically by one")
                if payload["correction_cycles"] > 2:
                    raise JournalCorruptionError("correction cycle limit exceeded")
                state["correction_cycles"] = payload["correction_cycles"]
            elif event_type == "execution_attempt_recorded":
                execution_id = payload["execution_id"]
                expected_attempt = attempt_number_by_execution.get(execution_id, 0) + 1
                if payload["attempt_number"] != expected_attempt:
                    raise JournalCorruptionError("execution attempt number is not monotonic")
                delegated = [item for item in state["delegations"] if item["execution_id"] == execution_id]
                if state["root_execution_id"] is None:
                    if not delegated and seen_execution_ids and execution_id not in seen_execution_ids:
                        raise JournalCorruptionError("journal has ambiguous non-delegated root execution candidates")
                elif execution_id != state["root_execution_id"] and not delegated:
                    raise JournalCorruptionError("execution attempt is neither the established root nor a delegated execution")
                prior_digest = execution_digest_by_id.get(execution_id)
                if prior_digest is not None and prior_digest != payload["execution_sha256"]:
                    raise JournalCorruptionError("execution identity was reused with a different execution digest")
                attempt_number_by_execution[execution_id] = expected_attempt
                execution_digest_by_id[execution_id] = payload["execution_sha256"]
                seen_execution_ids.add(execution_id)
                state["execution_attempts"].append({
                    "task_id": payload["task_id"],
                    "execution_id": execution_id,
                    "attempt_number": payload["attempt_number"],
                    "execution_sha256": payload["execution_sha256"],
                    "status": "running",
                    "result_sha256": None,
                })
                if sum(item["status"] == "running" for item in state["execution_attempts"]) > state["delegation_limits"]["max_simultaneous_agent_executions"]:
                    raise JournalCorruptionError("sequential execution limit exceeded")
            elif event_type == "execution_attempt_finished":
                matches = [
                    item for item in state["execution_attempts"]
                    if item["execution_id"] == payload["execution_id"]
                    and item["attempt_number"] == payload["attempt_number"]
                ]
                if len(matches) != 1 or matches[0]["status"] != "running":
                    raise JournalCorruptionError("execution completion does not match one running attempt")
                matches[0]["status"] = payload["execution_outcome"]
                matches[0]["result_sha256"] = payload.get("result_sha256")
            elif event_type == "root_execution_established":
                root_id = payload["root_execution_id"]
                if state["root_execution_id"] is not None:
                    raise JournalCorruptionError("root execution cannot be reassigned or established twice")
                if seen_execution_ids != {root_id}:
                    raise JournalCorruptionError("root execution must be the sole non-delegated execution identity")
                if execution_digest_by_id.get(root_id) != payload["execution_sha256"]:
                    raise JournalCorruptionError("root execution digest does not match its recorded attempt")
                state["root_execution_id"] = root_id
            elif event_type == "delegation_recorded":
                if state["root_execution_id"] is None or payload["root_execution_id"] != state["root_execution_id"]:
                    raise JournalCorruptionError("delegation does not reference the established root execution")
                delegation_id = payload["delegation_id"]
                prior = delegation_by_id.get(delegation_id)
                identity_fields = (
                    "execution_id", "root_execution_id", "parent_execution_id", "parent_delegation_id",
                    "depth", "justification", "scope_sha256", "scope_expansion", "authorization_ref",
                )
                if prior is None:
                    if len(delegation_by_id) >= state["delegation_limits"]["max_delegations_per_demand"]:
                        raise JournalCorruptionError("delegation count limit exceeded")
                    existing_delegation = delegation_id_by_execution.get(payload["execution_id"])
                    if existing_delegation is not None and existing_delegation != delegation_id:
                        raise JournalCorruptionError("execution identity is already bound to another delegation lineage")
                    parent_id = payload["parent_delegation_id"]
                    if parent_id is None:
                        if payload["parent_execution_id"] != state["root_execution_id"]:
                            raise JournalCorruptionError("root delegation must name the authoritative root as parent")
                        if not any(item["execution_id"] == state["root_execution_id"] for item in state["execution_attempts"]):
                            raise JournalCorruptionError("root delegation parent execution has no recorded attempt")
                        expected_depth = 1
                        ancestors = {state["root_execution_id"]}
                    else:
                        parent = delegation_by_id.get(parent_id)
                        if parent is None or parent["execution_id"] != payload["parent_execution_id"]:
                            raise JournalCorruptionError("delegation parent execution and parent delegation are inconsistent")
                        if not any(item["execution_id"] == parent["execution_id"] for item in state["execution_attempts"]):
                            raise JournalCorruptionError("delegation parent execution has no recorded attempt")
                        expected_depth = parent["depth"] + 1
                        ancestors = {state["root_execution_id"], parent["execution_id"]}
                        cursor = parent
                        while cursor["parent_delegation_id"] is not None:
                            cursor = delegation_by_id[cursor["parent_delegation_id"]]
                            ancestors.add(cursor["execution_id"])
                    if payload["execution_id"] in ancestors:
                        raise JournalCorruptionError("delegation lineage contains a cycle")
                    if payload["depth"] != expected_depth or expected_depth > state["delegation_limits"]["max_delegation_depth"]:
                        raise JournalCorruptionError("delegation depth does not match validated lineage or limit")
                    prior = {**{key: payload[key] for key in identity_fields}, "attempt_number": 0}
                    delegation_by_id[delegation_id] = prior
                    delegation_id_by_execution[payload["execution_id"]] = delegation_id
                elif any(prior[key] != payload.get(key) for key in identity_fields):
                    raise JournalCorruptionError("delegation retry changed its validated lineage or scope")
                expected_delegation_attempt = prior["attempt_number"] + 1
                if payload["attempt_number"] != expected_delegation_attempt:
                    raise JournalCorruptionError("delegation attempt number is not monotonic")
                prior["attempt_number"] = payload["attempt_number"]
                state["delegations"].append({key: payload.get(key) for key in (
                    "delegation_id", "execution_id", "attempt_number", "root_execution_id", "parent_execution_id",
                    "parent_delegation_id", "depth", "justification", "scope_sha256", "scope_expansion", "authorization_ref",
                )})
            elif event_type == "approval_reference_recorded":
                state["approval_references"].append({
                    "approval_id": payload["approval_id"], "approval_sha256": payload["approval_sha256"],
                    "action": payload["action"], "action_scope_sha256": payload["action_scope_sha256"],
                    "artifact_manifest_sha256": payload["artifact_manifest_sha256"],
                    "repository_revision": payload["repository_revision"], "authority_ref": payload["authority_ref"],
                    "policy_revision": payload["policy_revision"], "operation_id": event["operation_id"],
                })
            elif event_type == "external_operation_state_changed":
                operation_id = payload["external_operation_id"]
                prior = external_by_id.get(operation_id)
                if prior and prior["outcome"] == "reconciled":
                    raise JournalCorruptionError("reconciled external operation cannot transition again")
                if prior and prior["outcome"] == "uncertain" and payload["outcome"] != "reconciled":
                    raise JournalCorruptionError("uncertain external operation requires reconciliation before another state")
                if prior and prior["external_operation_type"] != payload["external_operation_type"]:
                    raise JournalCorruptionError("external operation identity was reused with a different type")
                value = {
                    "external_operation_id": operation_id,
                    "external_operation_type": payload["external_operation_type"],
                    "outcome": payload["outcome"],
                    "result_sha256": payload.get("result_sha256"),
                }
                if prior is None:
                    state["external_operations"].append(value)
                else:
                    state["external_operations"][state["external_operations"].index(prior)] = value
                external_by_id[operation_id] = value
            else:
                raise JournalCorruptionError("journal contains an unsupported event type")

            state["event_ids"].append(event_id)
            state["operations"].append(operation)
            state["revision"] = event["revision"]
            state["last_event_id"] = event_id

        if state is None:
            return None
        try:
            self.registry.validate("state", state, "2.0.0")
        except ContractValidationError as exc:
            raise JournalCorruptionError("reduced state does not satisfy state@2.0.0") from exc
        return state

    def _reduce_assisted(self, events: Sequence[Mapping[str, Any]], demand_id: str | None = None) -> dict[str, Any] | None:
        """Replay an Assisted event@4 journal; procedural records never grant authority."""
        if not events:
            return None
        try:
            validate_event_journal(events)
            for event in events:
                self.registry.validate("event", event, "4.0.0")
        except ContractValidationError as exc:
            raise JournalCorruptionError("authoritative Assisted journal failed contract validation") from exc
        journal_demand = events[0]["demand_id"]
        if demand_id is not None and journal_demand != demand_id:
            raise JournalCorruptionError("journal demand identity does not match its directory")

        state: dict[str, Any] | None = None
        attempt_number = 0
        attempts: dict[int, dict[str, Any]] = {}
        root_execution_digest: str | None = None
        root_task_id: str | None = None
        pending_checkpoint: str | None = None
        migration_source: dict[str, str] | None = None
        for event in events:
            payload = event["payload"]
            event_type = event["event_type"]
            if payload.get("authorization_kind") != "assisted_procedural":
                raise AuthorizationUnavailable("Assisted journals accept only procedural provenance; authenticated authorization is unavailable")
            if state is not None and pending_checkpoint is not None:
                expected = "in_progress" if pending_checkpoint == "execution_start" else "completed"
                if event_type != "demand_status_transition" or payload.get("to_status") != expected:
                    raise JournalCorruptionError("procedural checkpoint must be consumed by its immediately following lifecycle transition")

            operation = {
                "operation_id": event["operation_id"],
                "event_id": event["event_id"],
                "request_sha256": _request_digest(event),
                "revision": event["revision"],
            }
            if event_type == "demand_created":
                if state is not None or event["revision"] != 1:
                    raise JournalCorruptionError("demand_created must be the first event")
                if payload["assurance_mode"] != "assisted":
                    raise AuthorizationUnavailable("Enforced Mode is unavailable; no assurance-mode fallback is permitted")
                if payload["demand_schema_id"] != self.registry.resolve("demand", "3.0.0")[0]["schema_id"]:
                    raise JournalCorruptionError("demand_created references an unsupported demand schema")
                state = _empty_assisted_projection(journal_demand, migration_source)
                state["status"] = payload["initial_status"]
                state["demand_sha256"] = payload["demand_sha256"]
                state["delegation_limits"] = dict(payload["delegation_limits"])
            elif state is None:
                raise JournalCorruptionError("journal must begin with demand_created")
            elif event_type == "demand_status_transition":
                source, target = payload["from_status"], payload["to_status"]
                if source != state["status"] or not is_valid_status_transition(source, target):
                    raise JournalCorruptionError("demand status transition is invalid")
                if target == "in_progress":
                    if source == "awaiting_approval":
                        raise AuthorizationUnavailable("approval-dependent execution is unavailable in Assisted Mode")
                    if state["root_execution_id"] is None or pending_checkpoint != "execution_start":
                        raise JournalCorruptionError("execution requires an established root and immediate start checkpoint")
                    pending_checkpoint = None
                elif target == "in_review":
                    if not attempts or any(item["status"] == "running" for item in attempts.values()):
                        raise JournalCorruptionError("review requires completed sequential attempts")
                elif target == "completed":
                    if source != "awaiting_acceptance" or pending_checkpoint != "completion_review":
                        raise JournalCorruptionError("completion requires an immediate human-review checkpoint")
                    pending_checkpoint = None
                state["status"] = target
            elif event_type == "root_execution_established":
                if state["root_execution_id"] is not None:
                    raise JournalCorruptionError("root execution cannot be reassigned or established twice")
                if state["status"] not in {"created", "discovery", "planning"}:
                    raise JournalCorruptionError("procedural root must be established during planning")
                if attempts:
                    raise JournalCorruptionError("root identity must be established before execution attempts")
                state["root_execution_id"] = payload["root_execution_id"]
                state["root_authorization_kind"] = "assisted_procedural"
                root_execution_digest = payload["execution_sha256"]
            elif event_type == "assisted_checkpoint_recorded":
                checkpoint_type = payload["checkpoint_type"]
                if checkpoint_type == "execution_start":
                    if state["root_execution_id"] is None or payload["execution_id"] != state["root_execution_id"]:
                        raise JournalCorruptionError("execution checkpoint must identify the established root")
                    expected_attempt = attempt_number + 1
                    if payload["attempt_number"] != expected_attempt:
                        raise JournalCorruptionError("execution checkpoint attempt number is not sequential")
                    if state["status"] not in {"created", "discovery", "planning", "changes_requested", "blocked"}:
                        raise JournalCorruptionError("execution checkpoint is invalid in the current lifecycle state")
                    pending_checkpoint = checkpoint_type
                else:
                    if state["status"] != "awaiting_acceptance" or not attempts:
                        raise JournalCorruptionError("completion review requires an awaiting-acceptance demand with attempts")
                    latest = attempts[max(attempts)]
                    if latest["status"] != "completed" or not latest["result_sha256"]:
                        raise JournalCorruptionError("completion review requires a completed latest attempt")
                    if any(item["status"] == "running" for item in attempts.values()):
                        raise JournalCorruptionError("completion review cannot include a running attempt")
                    pending_checkpoint = checkpoint_type
                state["procedural_checkpoints"].append({
                    "checkpoint_id": event["event_id"],
                    "checkpoint_type": checkpoint_type,
                    "operation_id": event["operation_id"],
                    "action_scope_sha256": payload["action_scope_sha256"],
                    "artifact_manifest_sha256": payload["artifact_manifest_sha256"],
                    "execution_id": payload.get("execution_id"),
                    "attempt_number": payload.get("attempt_number"),
                    "supervisor_ref": payload.get("supervisor_ref"),
                })
            elif event_type == "execution_attempt_recorded":
                execution_id = payload["execution_id"]
                if execution_id != state["root_execution_id"] or state["status"] != "in_progress":
                    raise JournalCorruptionError("Assisted execution attempt must use the established root while in progress")
                expected_attempt = attempt_number + 1
                if payload["attempt_number"] != expected_attempt:
                    raise JournalCorruptionError("execution attempt number is not sequential")
                if payload["execution_sha256"] != root_execution_digest:
                    raise JournalCorruptionError("execution attempt digest differs from the established procedural root")
                if root_task_id is not None and payload["task_id"] != root_task_id:
                    raise JournalCorruptionError("retry changed the task bound to the procedural root")
                root_task_id = payload["task_id"]
                if any(item["status"] == "running" for item in attempts.values()):
                    raise JournalCorruptionError("Assisted Mode permits one simultaneous execution")
                attempt_number = expected_attempt
                attempts[attempt_number] = {
                    "task_id": payload["task_id"], "execution_id": execution_id,
                    "attempt_number": attempt_number, "execution_sha256": payload["execution_sha256"],
                    "status": "running", "result_sha256": None,
                }
                state["execution_attempts"].append(attempts[attempt_number])
            elif event_type == "execution_attempt_finished":
                item = attempts.get(payload["attempt_number"])
                if item is None or item["execution_id"] != payload["execution_id"] or item["status"] != "running":
                    raise JournalCorruptionError("execution completion does not match one running Assisted attempt")
                item["status"] = payload["execution_outcome"]
                item["result_sha256"] = payload.get("result_sha256")
            elif event_type == "correction_cycle_incremented":
                if payload["correction_cycles"] != state["correction_cycles"] + 1 or payload["correction_cycles"] > 2:
                    raise JournalCorruptionError("correction cycle is not a permitted monotonic increment")
                state["correction_cycles"] = payload["correction_cycles"]
            elif event_type in {"approval_reference_recorded", "delegation_recorded", "external_operation_state_changed", "legacy_migration_recorded"}:
                raise AuthorizationUnavailable(f"{event_type} is outside the authorized Assisted scope")
            else:
                raise JournalCorruptionError("journal contains an unsupported event type")

            state["event_ids"].append(event["event_id"])
            state["operations"].append(operation)
            state["revision"] = event["revision"]
            state["last_event_id"] = event["event_id"]

        if state is None:
            return None
        try:
            self.registry.validate("state", state, "3.0.0")
        except ContractValidationError as exc:
            raise JournalCorruptionError("reduced state does not satisfy state@3.0.0") from exc
        return state


class StateStore:
    """Per-demand state store with advisory flock and durable local file ordering."""

    def __init__(
        self,
        state_root: Path,
        demand_id: str,
        *,
        registry: ContractRegistry | None = None,
        fault_hook: Callable[[str], None] | None = None,
    ) -> None:
        if not _ID.fullmatch(demand_id):
            raise StateError("invalid demand identifier")
        self.state_root = Path(state_root).resolve(strict=True)
        self.demand_id = demand_id
        self.registry = registry or ContractRegistry()
        self.reducer = StateReducer(self.registry)
        self.fault_hook = fault_hook

    def _fault(self, point: str) -> None:
        if self.fault_hook is not None:
            self.fault_hook(point)

    @contextmanager
    def _locked(self, *, exclusive: bool = True) -> Iterator[int]:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            root_fd = os.open(self.state_root, flags)
        except OSError as exc:
            raise StateError("state root cannot be opened safely") from exc
        demand_fd = -1
        lock_fd = -1
        try:
            try:
                os.mkdir(self.demand_id, mode=0o700, dir_fd=root_fd)
                os.fsync(root_fd)
            except FileExistsError:
                pass
            demand_fd = os.open(self.demand_id, flags, dir_fd=root_fd)
            before = _stat_at(demand_fd, ".demand.lock")
            lock_fd = os.open(
                ".demand.lock",
                os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=demand_fd,
            )
            lock_stat = os.fstat(lock_fd)
            path_stat = _stat_at(demand_fd, ".demand.lock")
            if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_nlink != 1 or (lock_stat.st_dev, lock_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
                raise StateError("demand lock identity is not a stable regular file")
            if before is None:
                os.fsync(lock_fd)
                os.fsync(demand_fd)
            fcntl.flock(lock_fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            current = _stat_at(demand_fd, ".demand.lock")
            if (current.st_dev, current.st_ino) != (lock_stat.st_dev, lock_stat.st_ino):
                raise StateError("demand lock path changed while acquiring the lock")
            yield demand_fd
        except OSError as exc:
            raise StateError("state filesystem operation failed") from exc
        finally:
            if lock_fd >= 0:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
            if demand_fd >= 0:
                os.close(demand_fd)
            os.close(root_fd)

    def read(self) -> dict[str, Any] | None:
        with self._locked() as dir_fd:
            events, journal_exists = self._read_journal(dir_fd)
            if journal_exists and events:
                self._sync_authoritative_journal(dir_fd)
            state = self.reducer.reduce(events, self.demand_id)
            self._reconcile_snapshot(dir_fd, events, state, journal_exists)
            return state

    def read_mode_aware(self) -> dict[str, Any] | None:
        """Return an explicit mode classification without upgrading legacy history."""
        with self._locked() as dir_fd:
            events, _ = self._read_journal(dir_fd)
            state = self.reducer.reduce(events, self.demand_id)
            if state is None:
                return None
            if state.get("schema_version") == "2.0.0":
                return {"assurance_mode": "legacy_unclassified", "read_only": True, "state": state}
            self._reconcile_snapshot(dir_fd, events, state, True)
            return {"assurance_mode": state["assurance_mode"], "read_only": False, "state": state}

    def append(self, event: Mapping[str, Any], *, expected_revision: int) -> dict[str, Any]:
        candidate = dict(event)
        self._validate_candidate(candidate)
        self._reject_unavailable_authorization(candidate)
        with self._locked() as dir_fd:
            events, journal_exists = self._read_journal(dir_fd)
            if events and events[0].get("schema_version") != "4.0.0":
                raise AuthorizationUnavailable("legacy journal is unclassified and non-appendable through the mode-aware path")
            if journal_exists and events:
                self._sync_authoritative_journal(dir_fd)
            state = self.reducer.reduce(events, self.demand_id)
            self._reconcile_snapshot(dir_fd, events, state, journal_exists)
            prior = next((item for item in events if item["operation_id"] == candidate["operation_id"]), None)
            if prior is not None:
                if _request_digest(prior) != _request_digest(candidate):
                    raise StateError("operation identifier was reused with conflicting content")
                self._sync_authoritative_journal(dir_fd)
                return {"event": prior, "state": state, "snapshot_materialized": True, "duplicate": True}
            current_revision = state["revision"] if state else 0
            if expected_revision != current_revision:
                raise RevisionConflict(f"expected revision {expected_revision}; current revision is {current_revision}")
            if candidate["revision"] != current_revision + 1 or candidate["previous_revision"] != current_revision:
                raise RevisionConflict("event revision does not follow the current journal revision")
            proposed_state = self.reducer.reduce([*events, candidate], self.demand_id)
            if proposed_state is None:
                raise StateError("event did not produce managed state")
            record = canonical_json(candidate) + b"\n"
            created = _stat_at(dir_fd, "events.jsonl") is None
            fd = -1
            try:
                self._fault("before_journal_append")
                fd = os.open(
                    "events.jsonl",
                    os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=dir_fd,
                )
                _require_regular_single_link(fd, dir_fd, "events.jsonl")
                view = memoryview(record)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("journal append made no progress")
                    view = view[written:]
                self._fault("after_journal_append_before_sync")
                self._fault("before_journal_fsync")
                os.fsync(fd)
                if created:
                    self._fault("before_journal_directory_fsync")
                    os.fsync(dir_fd)
            except OSError as exc:
                raise StateError("journal append outcome is uncertain; preserve the journal and reconcile") from exc
            finally:
                if fd >= 0:
                    os.close(fd)
            try:
                self._write_snapshot(dir_fd, proposed_state)
                snapshot_ok = True
            except OSError:
                snapshot_ok = False
            return {"event": candidate, "state": proposed_state, "snapshot_materialized": snapshot_ok, "duplicate": False}

    def _validate_candidate(self, event: dict[str, Any]) -> None:
        if event.get("demand_id") != self.demand_id:
            raise StateError("event demand does not match state store")
        try:
            self.registry.validate("event", event, "4.0.0")
        except ContractValidationError as exc:
            raise StateError("event failed event@4.0.0 validation") from exc

    @staticmethod
    def _reject_unavailable_authorization(event: Mapping[str, Any]) -> None:
        event_type = event["event_type"]
        payload = event["payload"]
        if payload.get("authorization_kind") == "enforced_authenticated":
            raise AuthorizationUnavailable("Enforced Mode is unavailable; no silent fallback is permitted")
        if event_type in {"approval_reference_recorded", "legacy_migration_recorded", "delegation_recorded", "external_operation_state_changed"}:
            raise AuthorizationUnavailable("operation is outside the authorized Assisted scope")

    def _read_journal(self, dir_fd: int) -> tuple[list[dict[str, Any]], bool]:
        try:
            fd = os.open("events.jsonl", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
        except FileNotFoundError:
            return [], False
        except OSError as exc:
            raise JournalCorruptionError("authoritative journal cannot be opened safely") from exc
        try:
            _require_regular_single_link(fd, dir_fd, "events.jsonl")
            chunks: list[bytes] = []
            while True:
                block = os.read(fd, 1024 * 1024)
                if not block:
                    break
                chunks.append(block)
            data = b"".join(chunks)
        finally:
            os.close(fd)
        if not data:
            return [], True
        if not data.endswith(b"\n"):
            raise UncertainJournalTailError("authoritative journal has an incomplete final record; data is preserved")
        lines = data.splitlines()
        events: list[dict[str, Any]] = []
        for index, line in enumerate(lines, 1):
            if not line:
                raise JournalCorruptionError(f"authoritative journal contains an empty record at line {index}")
            item = _strict_json(line, context=f"journal record {index}")
            if not isinstance(item, dict):
                raise JournalCorruptionError(f"journal record {index} is not an object")
            events.append(item)
        return events, True

    def _reconcile_snapshot(
        self,
        dir_fd: int,
        events: Sequence[Mapping[str, Any]],
        state: dict[str, Any] | None,
        journal_exists: bool,
    ) -> None:
        snapshot_bytes = self._read_optional_file(dir_fd, "state.json")
        if state is None:
            if snapshot_bytes is not None:
                raise SnapshotConflictError("snapshot exists without an authoritative journal state")
            return
        if snapshot_bytes is None:
            self._write_snapshot(dir_fd, state)
            return
        try:
            snapshot = _strict_json(snapshot_bytes, context="snapshot")
            if not isinstance(snapshot, dict):
                raise ContractValidationError("snapshot root is not an object")
            snapshot_version = snapshot.get("schema_version")
            if snapshot_version != state.get("schema_version"):
                raise SnapshotConflictError("snapshot schema version conflicts with authoritative journal")
            self.registry.validate("state", snapshot, snapshot_version)
        except (JournalCorruptionError, ContractValidationError):
            self._preserve_snapshot(dir_fd, snapshot_bytes)
            self._write_snapshot(dir_fd, state)
            return
        if snapshot["demand_id"] != self.demand_id:
            raise SnapshotConflictError("snapshot demand identity conflicts with its directory")
        if snapshot["revision"] > state["revision"]:
            raise SnapshotConflictError("snapshot is ahead of the authoritative journal")
        if snapshot["revision"] < state["revision"]:
            prefix = self.reducer.reduce(events[:snapshot["revision"]], self.demand_id)
            if prefix != snapshot:
                raise SnapshotConflictError("snapshot contradicts the journal prefix and was preserved")
            self._write_snapshot(dir_fd, state)
            return
        if snapshot != state:
            raise SnapshotConflictError("snapshot contradicts the authoritative journal and was preserved")

    def _read_optional_file(self, dir_fd: int, name: str) -> bytes | None:
        try:
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SnapshotConflictError("snapshot path is not a safe regular file") from exc
        try:
            _require_regular_single_link(fd, dir_fd, name)
            output = bytearray()
            while True:
                block = os.read(fd, 1024 * 1024)
                if not block:
                    break
                output.extend(block)
            return bytes(output)
        finally:
            os.close(fd)

    def _preserve_snapshot(self, dir_fd: int, data: bytes) -> None:
        digest = hashlib.sha256(data).hexdigest()
        name = f"state.json.corrupt-{digest}"
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dir_fd)
        except FileExistsError:
            if self._read_optional_file(dir_fd, name) != data:
                raise SnapshotConflictError("snapshot preservation path has conflicting bytes")
            return
        try:
            _write_all(fd, data)
            os.fsync(fd)
            os.fsync(dir_fd)
        finally:
            os.close(fd)

    def _write_snapshot(self, dir_fd: int, state: Mapping[str, Any]) -> None:
        data = canonical_json(state) + b"\n"
        name = f".state.json.tmp-{uuid.uuid4().hex}"
        fd = -1
        try:
            self._fault("before_snapshot_temp_create")
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dir_fd)
            _write_all(fd, data)
            self._fault("before_snapshot_fsync")
            os.fsync(fd)
            os.close(fd)
            fd = -1
            self._fault("before_snapshot_replace")
            os.replace(name, "state.json", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            self._fault("after_snapshot_replace_before_directory_fsync")
            os.fsync(dir_fd)
        except OSError:
            if fd >= 0:
                os.close(fd)
            # Deliberately retain any temporary file as evidence after an uncertain failure.
            raise

    def _sync_authoritative_journal(self, dir_fd: int) -> None:
        fd = os.open("events.jsonl", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
        try:
            _require_regular_single_link(fd, dir_fd, "events.jsonl")
            os.fsync(fd)
            os.fsync(dir_fd)
        finally:
            os.close(fd)


def _stat_at(dir_fd: int, name: str):
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _require_regular_single_link(fd: int, dir_fd: int, name: str) -> None:
    descriptor = os.fstat(fd)
    path = _stat_at(dir_fd, name)
    if not stat.S_ISREG(descriptor.st_mode) or descriptor.st_nlink != 1 or path is None:
        raise StateError("state path must be a single-link regular file")
    if (descriptor.st_dev, descriptor.st_ino) != (path.st_dev, path.st_ino):
        raise StateError("state file path changed during access")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("state write made no progress")
        view = view[written:]

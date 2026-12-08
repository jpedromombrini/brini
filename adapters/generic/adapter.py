"""Provider-independent, local-only Generic Adapter for the Assisted pilot.

The adapter prepares authorized work packages and collects local artifacts. It
does not invoke an executor, authorize provider transfer, or authenticate human
decisions. Callers must make the repository's ``scripts/validation`` and
``scripts`` directories importable (see the E0.6 usage documentation).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from context_resolution import ContextResolutionError, ContextResult, resolve_context
from contracts import ContractRegistry, ContractValidationError
from state import AuthorizationUnavailable, StateError, StateStore


_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_DEFAULT_LIMITS = {
    "max_simultaneous_agent_executions": 1,
    "max_delegation_depth": 2,
    "max_delegations_per_demand": 5,
    "justification_required": True,
}


class AdapterError(ValueError):
    """Invalid, unauthorized, or inconsistent adapter input."""


@dataclass(frozen=True)
class ContextConfiguration:
    """Inputs to the existing E0.4 resolver; these inputs are not authenticated."""

    policy: Mapping[str, Any]
    trusted_roots: Mapping[str, str | Path]
    skill_catalog: Mapping[str, Any]
    project_skill_ids: Sequence[str]
    required_skill_ids: Sequence[str]
    project_context_paths: Sequence[str]
    agent_permissions: Mapping[str, Sequence[str]]
    task_permissions: Mapping[str, Sequence[str]]
    additional_context_source_ids: Sequence[str] = ()


@dataclass(frozen=True)
class PreparedWorkPackage:
    """In-memory Direct package; its context remains local until separately approved."""

    demand: Mapping[str, Any]
    task: Mapping[str, Any]
    execution: Mapping[str, Any]
    workspace_root: Path
    context: ContextResult
    context_sha256: str
    root_identity_sha256: str
    policy_sha256: str
    configuration_sha256: str
    demand_sha256: str
    task_sha256: str


@dataclass(frozen=True)
class Collection:
    """Validated result manifest and the journal projection after collection."""

    result: Mapping[str, Any]
    result_sha256: str
    artifact_manifest: tuple[Mapping[str, Any], ...]
    artifacts: tuple[tuple[str, bytes], ...]
    state: Mapping[str, Any]


class GenericAdapter:
    """Prepare and collect one sequential Direct task without executor coupling."""

    adapter_id = "generic"
    adapter_version = "0.1.0"

    def __init__(self, registry: ContractRegistry | None = None) -> None:
        self.registry = registry or ContractRegistry()

    def prepare(
        self,
        *,
        demand: Mapping[str, Any],
        task: Mapping[str, Any],
        execution_id: str,
        library_revision: str,
        workspace_root: str | Path,
        context: ContextConfiguration,
        created_at: str | None = None,
    ) -> PreparedWorkPackage:
        """Validate contracts and resolve only task-declared, authorized inputs."""
        demand_value = dict(demand)
        task_value = dict(task)
        self._validate("demand", demand_value, "3.0.0")
        self._validate("task", task_value, "2.0.0")
        if demand_value["demand_id"] != task_value["demand_id"]:
            raise AdapterError("task demand identity does not match the demand")
        if context.policy.get("project_id") != demand_value["project_id"]:
            raise AdapterError("context policy project identity does not match the demand")
        if demand_value["root_execution_id"] not in (None, execution_id):
            raise AdapterError("demand root execution identity conflicts with the requested execution")
        if not _ID.fullmatch(execution_id) or not isinstance(library_revision, str) or not library_revision:
            raise AdapterError("execution identity or library revision is invalid")
        if not task_value["skills"]:
            raise AdapterError("Direct execution requires at least one explicitly selected skill")
        required_skills = set(context.required_skill_ids)
        if not required_skills <= set(task_value["skills"]):
            raise AdapterError("task skill selection omits a required skill from the agent profile")
        # This pilot is Direct-only. It neither interprets nor starts delegated work.
        if task_value.get("depends_on"):
            raise AdapterError("the Direct pilot accepts one task with no task-graph dependencies")

        workspace = Path(workspace_root).resolve(strict=True)
        project_root_ids = {
            root_id for root_id, root_path in context.trusted_roots.items()
            if Path(root_path).resolve(strict=True) == workspace
        }
        if len(project_root_ids) != 1:
            raise AdapterError("workspace must match exactly one configured trusted project root")
        project_root_id = next(iter(project_root_ids))
        source_by_path: dict[str, list[str]] = {}
        for source in context.policy.get("sources", []):
            if (isinstance(source, Mapping) and source.get("kind") == "project"
                    and source.get("root_id") == project_root_id):
                source_by_path.setdefault(source.get("path", ""), []).append(source.get("source_id", ""))
        input_paths = [item["path"] for item in task_value["inputs"]]
        selected_source_ids = list(context.additional_context_source_ids)
        for path in input_paths:
            matches = source_by_path.get(path, [])
            if len(matches) != 1:
                raise AdapterError("each declared task input must map to exactly one policy source")
            selected_source_ids.append(matches[0])
        if len(selected_source_ids) != len(set(selected_source_ids)):
            raise AdapterError("context source selection contains duplicates")

        resolved = self._resolve(context, task_value["skills"], selected_source_ids)
        content_by_source = dict(resolved.contents)
        for input_item in task_value["inputs"]:
            source_id = source_by_path[input_item["path"]][0]
            if hashlib.sha256(content_by_source[source_id]).hexdigest() != input_item["sha256"]:
                raise AdapterError("resolved task input digest does not match its contract")

        context_sha256 = _digest(_canonical_json(resolved.manifest))
        now = created_at or _utc_now()
        revisions = [self._contract_reference(name, version) for name, version in (
            ("demand", "3.0.0"), ("task", "2.0.0"), ("execution", "2.0.0"),
            ("result", "2.0.0"), ("adapter", "1.0.0"),
        )]
        execution = {
            "schema_version": "2.0.0",
            "execution_id": execution_id,
            "task_id": task_value["task_id"],
            "adapter_id": self.adapter_id,
            "library_revision": library_revision,
            "context_sha256": context_sha256,
            "created_at": now,
            "demand_id": demand_value["demand_id"],
            "execution_strategy": "direct",
            "attempt_number": 1,
            "contract_revisions": revisions,
        }
        self._validate("execution", execution, "2.0.0")
        # State Foundation binds retries to one stable root identity. This digest
        # is the immutable identity projection, not a digest of an attempt record.
        root_projection = {
            key: value for key, value in execution.items()
            if key not in {"attempt_number", "created_at"}
        }
        root_identity_sha256 = _digest(_canonical_json(root_projection))
        return PreparedWorkPackage(
            demand=demand_value,
            task=task_value,
            execution=execution,
            workspace_root=workspace,
            context=resolved,
            context_sha256=context_sha256,
            root_identity_sha256=root_identity_sha256,
            policy_sha256=resolved.manifest["policy_sha256"],
            configuration_sha256=self._configuration_digest(context),
            demand_sha256=_digest(_canonical_json(demand_value)),
            task_sha256=_digest(_canonical_json(task_value)),
        )

    def execution_for_attempt(
        self,
        package: PreparedWorkPackage,
        attempt_number: int,
    ) -> Mapping[str, Any]:
        """Return the immutable provider-neutral execution contract for one attempt."""
        self._validate_prepared(package)
        if type(attempt_number) is not int or attempt_number < 1 or attempt_number > 3:
            raise AdapterError("attempt number must be within the initial attempt and two approved retries")
        execution = {**package.execution, "attempt_number": attempt_number}
        self._validate("execution", execution, "2.0.0")
        return execution

    def start_or_resume(
        self,
        *,
        store: StateStore,
        package: PreparedWorkPackage,
        supervisor_ref: str,
        assurance_mode: str,
        retry: bool = False,
    ) -> Mapping[str, Any]:
        """Create/resume the procedural root and the next Direct attempt."""
        if store.demand_id != package.demand["demand_id"]:
            raise AdapterError("StateStore demand identity does not match the work package")
        if assurance_mode != "assisted":
            raise AuthorizationUnavailable("the Generic Adapter requires explicit Assisted selection; Enforced Mode is unavailable")
        self._validate_prepared(package)
        supervisor = _text(supervisor_ref, "supervisor reference")
        state = self._read_assisted(store)
        demand_hash = _digest(_canonical_json(package.demand))
        if state is None:
            state = self._append(store, package, "demand_created", {
                "assurance_mode": "assisted",
                "authorization_kind": "assisted_procedural",
                "demand_sha256": demand_hash,
                "demand_schema_id": self._contract_reference("demand", "3.0.0")["schema_id"],
                "delegation_limits": _DEFAULT_LIMITS,
                "initial_status": "created",
            })
        else:
            if state.get("assurance_mode") != "assisted":
                raise AuthorizationUnavailable("Generic Adapter requires an explicitly Assisted journal; no mode fallback is permitted")
            if state["demand_sha256"] != demand_hash:
                raise AdapterError("journal demand digest differs from the prepared demand")
        state = self._append_if_missing_transition(store, package, state, "created", "planning")
        if state.get("root_execution_id") is None:
            state = self._append(store, package, "root_execution_established", {
                "authorization_kind": "assisted_procedural",
                "root_execution_id": package.execution["execution_id"],
                "execution_sha256": package.root_identity_sha256,
            })
        elif state.get("root_execution_id") != package.execution["execution_id"]:
            raise AdapterError("journal root execution differs from the prepared work package")

        attempts = state["execution_attempts"]
        if attempts and attempts[-1]["status"] != "running" and state["status"] in {"changes_requested", "blocked"}:
            if retry is not True:
                raise AdapterError("a subsequent attempt requires an explicit supervised retry request")
            if state["correction_cycles"] >= 2:
                raise AdapterError("the approved correction-cycle limit has been reached")
            # A replay after interruption must not increment the same retry twice.
            if state["correction_cycles"] < len(attempts):
                state = self._append(store, package, "correction_cycle_incremented", {
                    "authorization_kind": "assisted_procedural",
                    "correction_cycles": state["correction_cycles"] + 1,
                })

        if state["status"] in {"created", "discovery", "planning", "changes_requested", "blocked"}:
            attempt_number = len(state["execution_attempts"]) + 1
            scope_hash = self._action_scope_sha256(package)
            checkpoint_exists = any(
                item["checkpoint_type"] == "execution_start"
                and item["execution_id"] == package.execution["execution_id"]
                and item["attempt_number"] == attempt_number
                and item["action_scope_sha256"] == scope_hash
                for item in state["procedural_checkpoints"]
            )
            if not checkpoint_exists:
                self._append(store, package, "assisted_checkpoint_recorded", {
                    "authorization_kind": "assisted_procedural",
                    "checkpoint_type": "execution_start",
                    "action_scope_sha256": scope_hash,
                    "artifact_manifest_sha256": _digest(_canonical_json([])),
                    "execution_id": package.execution["execution_id"],
                    "attempt_number": attempt_number,
                    "supervisor_ref": supervisor,
                })
            state = self._append(store, package, "demand_status_transition", {
                "authorization_kind": "assisted_procedural",
                "from_status": state["status"],
                "to_status": "in_progress",
            })
        attempts = state["execution_attempts"]
        if attempts and attempts[-1]["status"] == "running":
            return state
        if state["status"] != "in_progress":
            raise AdapterError("demand is not at a permitted execution start boundary")
        attempt_number = len(attempts) + 1
        state = self._append(store, package, "execution_attempt_recorded", {
            "authorization_kind": "assisted_procedural",
            "task_id": package.task["task_id"],
            "execution_id": package.execution["execution_id"],
            "attempt_number": attempt_number,
            "execution_sha256": package.root_identity_sha256,
        })
        return state

    def collect(
        self,
        *,
        store: StateStore,
        package: PreparedWorkPackage,
        context: ContextConfiguration,
        candidate_artifact_paths: Sequence[str],
        summary: str,
        validation: Mapping[str, Any] | None = None,
        risks: Sequence[str] = (),
        blockers: Sequence[str] = (),
    ) -> Collection:
        """Resolve and validate allowlisted outputs before recording completion."""
        self._require_store_demand(store, package)
        self._validate_prepared(package)
        state = self._read_assisted(store)
        if state is None or state["assurance_mode"] != "assisted":
            raise AuthorizationUnavailable("artifact collection requires an explicitly Assisted journal")
        if not state["execution_attempts"]:
            raise AdapterError("artifact collection requires a recorded sequential attempt")
        last_attempt = state["execution_attempts"][-1]
        if last_attempt["status"] not in {"running", "completed"}:
            raise AdapterError("artifact collection requires a running or already collected attempt")
        self._assert_configuration_unchanged(package, context)
        expected_paths = package.task["expected_artifacts"]
        if (not isinstance(candidate_artifact_paths, Sequence)
                or isinstance(candidate_artifact_paths, (str, bytes))
                or any(not isinstance(path, str) or not path for path in candidate_artifact_paths)
                or len(candidate_artifact_paths) != len(set(candidate_artifact_paths))):
            raise AdapterError("candidate artifact paths must be unique non-empty relative paths")
        if set(candidate_artifact_paths) != set(expected_paths):
            raise AdapterError("reported artifact paths do not exactly match the task allowlist")
        source_map, resolved = self._resolve_expected_artifacts(context, package)
        manifest_by_id = {item["source_id"]: item for item in resolved.manifest["sources"]}
        entries = []
        for path in expected_paths:
            source_id = source_map[path][0]
            item = manifest_by_id[source_id]
            entries.append({"path": path, "sha256": item["sha256"], "type": "application/octet-stream"})
        result = {
            "schema_version": "2.0.0",
            "task_id": package.task["task_id"],
            "execution_id": package.execution["execution_id"],
            "agent_id": package.task["agent_id"],
            "status": "completed",
            "summary": _text(summary, "result summary"),
            "artifacts": entries,
            "validation": dict(validation or {"status": "not_run", "tests_passed": 0, "tests_failed": 0}),
            "risks": list(risks),
            "blockers": list(blockers),
            "metrics": [
                {"metric_id": "attempt_count", "value": len(state["execution_attempts"]),
                 "unit": "attempts", "provenance": "measured", "source": "assisted journal projection"},
                {"metric_id": "delegation_count", "value": 0,
                 "unit": "delegations", "provenance": "measured", "source": "Direct-only adapter scope"},
                {"metric_id": "input_tokens", "unit": "tokens", "provenance": "unavailable",
                 "source": "no provider invocation or token instrumentation"},
                {"metric_id": "output_tokens", "unit": "tokens", "provenance": "unavailable",
                 "source": "no provider invocation or token instrumentation"},
                {"metric_id": "cached_tokens", "unit": "tokens", "provenance": "unavailable",
                 "source": "no provider invocation or token instrumentation"},
                {"metric_id": "execution_duration", "unit": "milliseconds", "provenance": "unavailable",
                 "source": "no executor runtime instrumentation"},
                {"metric_id": "execution_cost", "unit": "currency", "provenance": "unavailable",
                 "source": "no provider invocation or billing data"},
            ],
        }
        self._validate("result", result, "2.0.0")
        if [item["path"] for item in entries] != expected_paths:
            raise AdapterError("collected artifacts do not exactly match declared output paths")
        result_sha256 = _digest(_canonical_json(result))
        attempt = state["execution_attempts"][-1]
        if attempt["status"] == "running":
            self._append(store, package, "execution_attempt_finished", {
                "authorization_kind": "assisted_procedural",
                "execution_id": package.execution["execution_id"],
                "attempt_number": attempt["attempt_number"],
                "execution_outcome": "completed",
                "result_sha256": result_sha256,
            })
        elif attempt["result_sha256"] != result_sha256:
            raise AdapterError("replayed collection conflicts with the already journaled result digest")
        current = self._read_assisted(store)
        assert current is not None
        if current["status"] == "in_progress":
            current = self._append(store, package, "demand_status_transition", {
                "authorization_kind": "assisted_procedural",
                "from_status": "in_progress", "to_status": "in_review",
            })
        if current["status"] == "in_review":
            current = self._append(store, package, "demand_status_transition", {
                "authorization_kind": "assisted_procedural",
                "from_status": "in_review", "to_status": "awaiting_acceptance",
            })
        contents_by_id = dict(resolved.contents)
        artifact_contents = tuple(
            (path, contents_by_id[source_map[path][0]]) for path in expected_paths
        )
        return Collection(result, result_sha256, tuple(entries), artifact_contents, current)

    def record_attempt_failure(
        self,
        *,
        store: StateStore,
        package: PreparedWorkPackage,
        outcome: str,
        result_sha256: str | None = None,
    ) -> Mapping[str, Any]:
        """Record a local attempt outcome; retries still require a later human call."""
        self._require_store_demand(store, package)
        self._validate_prepared(package)
        if outcome not in {"failed", "blocked"}:
            raise AdapterError("only failed or blocked outcomes can enter the supervised retry path")
        if result_sha256 is not None and not _SHA256.fullmatch(result_sha256):
            raise AdapterError("attempt result digest is invalid")
        state = self._read_assisted(store)
        if state is None or state.get("assurance_mode") != "assisted":
            raise AuthorizationUnavailable("attempt outcome requires an explicitly Assisted journal")
        if not state["execution_attempts"]:
            raise AdapterError("attempt outcome requires a recorded execution")
        attempt = state["execution_attempts"][-1]
        if state["status"] == "in_progress" and attempt["status"] == "running":
            state = self._append(store, package, "execution_attempt_finished", {
                "authorization_kind": "assisted_procedural",
                "execution_id": package.execution["execution_id"],
                "attempt_number": attempt["attempt_number"],
                "execution_outcome": outcome,
                **({"result_sha256": result_sha256} if result_sha256 else {}),
            })
            attempt = state["execution_attempts"][-1]
        elif attempt["status"] != outcome:
            raise AdapterError("there is no running attempt to finish")
        if state["status"] == "in_progress":
            state = self._append(store, package, "demand_status_transition", {
                "authorization_kind": "assisted_procedural",
                "from_status": "in_progress", "to_status": "in_review",
            })
        if state["status"] == "in_review":
            state = self._append(store, package, "demand_status_transition", {
                "authorization_kind": "assisted_procedural",
                "from_status": "in_review", "to_status": "changes_requested",
            })
        if state["status"] != "changes_requested":
            raise AdapterError("attempt failure cannot be reconciled from the current lifecycle state")
        return state

    def review_completion(
        self,
        *,
        store: StateStore,
        package: PreparedWorkPackage,
        collection: Collection,
        context: ContextConfiguration,
        supervisor_ref: str,
        accepted: bool,
    ) -> Mapping[str, Any]:
        """Revalidate current output bytes before recording procedural human review.

        The check detects changes observed during review but does not isolate the
        workspace from concurrent same-user mutation after the read.
        """
        self._require_store_demand(store, package)
        self._validate_prepared(package)
        if type(accepted) is not bool:
            raise AdapterError("completion decision must be an explicit boolean")
        state = self._read_assisted(store)
        if state is None or state.get("assurance_mode") != "assisted":
            raise AuthorizationUnavailable("completion review requires an explicitly Assisted journal")
        if not state["execution_attempts"]:
            raise AdapterError("human review requires a recorded execution attempt")
        latest = state["execution_attempts"][-1]
        if latest["result_sha256"] != collection.result_sha256:
            raise AdapterError("reviewed result digest does not match the journal")
        if _digest(_canonical_json(collection.result)) != collection.result_sha256:
            raise AdapterError("reviewed result content does not match its recorded digest")
        try:
            self.registry.validate("result", collection.result, "2.0.0")
        except ContractValidationError as exc:
            raise AdapterError("reviewed result no longer satisfies result@2.0.0") from exc
        if [dict(item) for item in collection.artifact_manifest] != list(collection.result["artifacts"]):
            raise AdapterError("reviewed artifact manifest does not match the result contract")
        if len(collection.artifacts) != len(collection.artifact_manifest):
            raise AdapterError("reviewed artifact contents do not match the manifest count")
        for (path, content), item in zip(collection.artifacts, collection.artifact_manifest, strict=True):
            if path != item["path"] or _digest(content) != item["sha256"]:
                raise AdapterError("reviewed artifact bytes do not match their manifest identity")
        if state["status"] == "completed":
            return state
        if state["status"] == "changes_requested":
            return state
        if state["status"] != "awaiting_acceptance":
            raise AdapterError("human review is permitted only at awaiting_acceptance")
        self._assert_configuration_unchanged(package, context)
        source_map, resolved = self._resolve_expected_artifacts(context, package)
        current_by_id = {item["source_id"]: item for item in resolved.manifest["sources"]}
        current_manifest = [
            {
                "path": path,
                "sha256": current_by_id[source_map[path][0]]["sha256"],
                "type": "application/octet-stream",
            }
            for path in package.task["expected_artifacts"]
        ]
        if current_manifest != [dict(item) for item in collection.artifact_manifest]:
            raise AdapterError("workspace artifacts changed since collection; renewed collection and review are required")
        if not accepted:
            return self._append(store, package, "demand_status_transition", {
                "authorization_kind": "assisted_procedural",
                "from_status": "awaiting_acceptance",
                "to_status": "changes_requested",
            })
        action_scope_sha256 = self._action_scope_sha256(package)
        artifact_manifest_sha256 = _manifest_digest(collection.artifact_manifest)
        reviewed = any(
            item["checkpoint_type"] == "completion_review"
            and item["action_scope_sha256"] == action_scope_sha256
            and item["artifact_manifest_sha256"] == artifact_manifest_sha256
            for item in state["procedural_checkpoints"]
        )
        if not reviewed:
            self._append(store, package, "assisted_checkpoint_recorded", {
                "authorization_kind": "assisted_procedural",
                "checkpoint_type": "completion_review",
                "action_scope_sha256": action_scope_sha256,
                "artifact_manifest_sha256": artifact_manifest_sha256,
                "supervisor_ref": _text(supervisor_ref, "supervisor reference"),
            })
        return self._append(store, package, "demand_status_transition", {
            "authorization_kind": "assisted_procedural",
            "from_status": "awaiting_acceptance",
            "to_status": "completed",
        })

    def _resolve(
        self,
        configuration: ContextConfiguration,
        skills: Sequence[str],
        source_ids: Sequence[str],
    ) -> ContextResult:
        permissions = configuration.agent_permissions
        return resolve_context(
            policy=configuration.policy,
            trusted_roots=configuration.trusted_roots,
            skill_catalog=configuration.skill_catalog,
            project_skill_ids=configuration.project_skill_ids,
            project_context_paths=configuration.project_context_paths,
            selected_skills=skills,
            selected_source_ids=source_ids,
            agent_permissions=permissions,
            task_permissions=configuration.task_permissions,
            purpose="generic_direct_work_package",
        )

    def _resolve_expected_artifacts(
        self,
        configuration: ContextConfiguration,
        package: PreparedWorkPackage,
    ) -> tuple[dict[str, list[str]], ContextResult]:
        """Resolve exactly the task's declared output paths through E0.4."""
        source_map = self._project_source_map(configuration, package.workspace_root)
        selected_ids: list[str] = []
        for path in package.task["expected_artifacts"]:
            matches = source_map.get(path, [])
            if len(matches) != 1:
                raise AdapterError("each expected artifact must map to exactly one policy source")
            selected_ids.append(matches[0])
        if not selected_ids:
            raise AdapterError("task must declare at least one expected artifact")
        if len(selected_ids) != len(set(selected_ids)):
            raise AdapterError("expected artifact paths must map to distinct policy sources")
        return source_map, self._resolve(configuration, (), selected_ids)

    def _append_if_missing_transition(
        self, store: StateStore, package: PreparedWorkPackage,
        state: Mapping[str, Any], source: str, target: str,
    ) -> Mapping[str, Any]:
        if state["status"] == source:
            return self._append(store, package, "demand_status_transition", {
                "authorization_kind": "assisted_procedural",
                "from_status": source, "to_status": target,
            })
        return state

    def _append(
        self, store: StateStore, package: PreparedWorkPackage,
        event_type: str, payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        current = self._read_assisted(store)
        revision = current["revision"] if current else 0
        attempt_scope = (
            current["execution_attempts"][-1]["attempt_number"]
            if current and current["execution_attempts"] else 0
        )
        operation_id = self._operation_id(package, event_type, payload, attempt_scope)
        event = {
            "schema_version": "4.0.0",
            "event_id": _stable_id("E06", package.demand["demand_id"], event_type, operation_id),
            "operation_id": operation_id,
            "demand_id": package.demand["demand_id"],
            "revision": revision + 1,
            "previous_revision": revision,
            "event_type": event_type,
            "payload": dict(payload),
            "created_at": _utc_now(),
        }
        result = store.append(event, expected_revision=revision)
        return result["state"]

    def _read_assisted(self, store: StateStore) -> Mapping[str, Any] | None:
        result = store.read_mode_aware()
        if result is None:
            return None
        if result["assurance_mode"] != "assisted" or result.get("read_only"):
            raise AuthorizationUnavailable("Generic Adapter requires an explicitly Assisted, appendable journal")
        return result["state"]

    @staticmethod
    def _require_store_demand(store: StateStore, package: PreparedWorkPackage) -> None:
        if store.demand_id != package.demand["demand_id"]:
            raise AdapterError("StateStore demand identity does not match the work package")

    def _validate(self, name: str, value: Mapping[str, Any], version: str) -> None:
        try:
            self.registry.validate(name, value, version)
        except ContractValidationError as exc:
            raise AdapterError(f"{name}@{version} contract validation failed") from exc

    def _contract_reference(self, name: str, version: str) -> dict[str, str]:
        entry, _ = self.registry.resolve(name, version)
        return {
            "logical_name": name,
            "version": version,
            "schema_id": entry["schema_id"],
            "schema_sha256": entry["schema_sha256"],
        }

    @staticmethod
    def _project_source_map(configuration: ContextConfiguration, workspace_root: Path) -> dict[str, list[str]]:
        workspace = workspace_root.resolve(strict=True)
        project_root_ids = {
            root_id for root_id, root_path in configuration.trusted_roots.items()
            if Path(root_path).resolve(strict=True) == workspace
        }
        if len(project_root_ids) != 1:
            raise AdapterError("workspace root does not match the configured project root")
        project_root_id = next(iter(project_root_ids))
        source_map: dict[str, list[str]] = {}
        for source in configuration.policy.get("sources", []):
            if (isinstance(source, Mapping) and source.get("kind") == "project"
                    and source.get("root_id") == project_root_id):
                source_map.setdefault(source.get("path", ""), []).append(source.get("source_id", ""))
        return source_map

    @staticmethod
    def _assert_configuration_unchanged(package: PreparedWorkPackage, context: ContextConfiguration) -> None:
        if GenericAdapter._configuration_digest(context) != package.configuration_sha256:
            raise AdapterError("effective context policy or permissions changed after work-package preparation")

    @staticmethod
    def _configuration_digest(context: ContextConfiguration) -> str:
        material = {
            "policy": context.policy,
            "trusted_roots": {
                key: str(Path(value).resolve(strict=True)) for key, value in context.trusted_roots.items()
            },
            "skill_catalog": context.skill_catalog,
            "project_skill_ids": list(context.project_skill_ids),
            "required_skill_ids": list(context.required_skill_ids),
            "project_context_paths": list(context.project_context_paths),
            "agent_permissions": context.agent_permissions,
            "task_permissions": context.task_permissions,
            "additional_context_source_ids": list(context.additional_context_source_ids),
        }
        return _digest(_canonical_json(material))

    def _validate_prepared(self, package: PreparedWorkPackage) -> None:
        self._validate("demand", package.demand, "3.0.0")
        self._validate("task", package.task, "2.0.0")
        self._validate("execution", package.execution, "2.0.0")
        if _digest(_canonical_json(package.demand)) != package.demand_sha256:
            raise AdapterError("prepared demand changed after validation")
        if _digest(_canonical_json(package.task)) != package.task_sha256:
            raise AdapterError("prepared task changed after validation")
        if _digest(_canonical_json(package.context.manifest)) != package.context_sha256:
            raise AdapterError("prepared context manifest changed after resolution")
        if package.context.manifest.get("policy_sha256") != package.policy_sha256:
            raise AdapterError("prepared context policy digest is inconsistent")
        identity = {key: value for key, value in package.execution.items() if key not in {"attempt_number", "created_at"}}
        if _digest(_canonical_json(identity)) != package.root_identity_sha256:
            raise AdapterError("prepared root execution identity changed after validation")
        manifest_by_id = {item["source_id"]: item for item in package.context.manifest["sources"]}
        if len(manifest_by_id) != len(package.context.manifest["sources"]):
            raise AdapterError("prepared context manifest contains duplicate source identities")
        if set(manifest_by_id) != {source_id for source_id, _ in package.context.contents}:
            raise AdapterError("prepared context bytes do not match the resolved source inventory")
        for source_id, content in package.context.contents:
            if _digest(content) != manifest_by_id[source_id]["sha256"]:
                raise AdapterError("prepared context bytes do not match their recorded digest")

    @staticmethod
    def _action_scope_sha256(package: PreparedWorkPackage) -> str:
        scope = {
            "demand_id": package.demand["demand_id"],
            "task_id": package.task["task_id"],
            "execution_id": package.execution["execution_id"],
            "context_sha256": package.context_sha256,
            "expected_artifacts": package.task["expected_artifacts"],
            "execution_strategy": "direct",
        }
        return _digest(_canonical_json(scope))

    @staticmethod
    def _operation_id(
        package: PreparedWorkPackage,
        event_type: str,
        payload: Mapping[str, Any],
        attempt_scope: int,
    ) -> str:
        key = {
            "demand_id": package.demand["demand_id"],
            "event_type": event_type,
            "attempt_scope": attempt_scope,
            "payload": dict(payload),
        }
        return _stable_id("E06OP", package.demand["demand_id"], event_type, _digest(_canonical_json(key)))


def _stable_id(prefix: str, *parts: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "-", "-".join(parts))
    suffix = hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}-{safe[:80]}-{suffix}"


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _manifest_digest(manifest: Sequence[Mapping[str, Any]]) -> str:
    return _digest(_canonical_json(list(manifest)))


def _text(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AdapterError(f"{label} must be non-empty")
    return value.strip()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

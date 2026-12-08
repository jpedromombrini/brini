from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from adapters.generic.adapter import AdapterError, GenericAdapter
from context_resolution import ContextResolutionError
from state import AuthorizationUnavailable, StateError, StateStore


def test_prepare_resolves_skill_first_context_without_authorizing_transfer(adapter_case):
    package = adapter_case["package"]
    assert package.context.manifest["selected_skills"] == ["software-engineering"]
    assert package.context.manifest["provider_transfer"] == "not_authorized"
    assert package.context.manifest["policy_sha256"] == package.policy_sha256
    assert package.context_sha256 == hashlib.sha256(
        __import__("json").dumps(package.context.manifest, ensure_ascii=False, allow_nan=False,
        sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert package.execution["execution_strategy"] == "direct"
    assert package.execution["attempt_number"] == 1


def test_end_to_end_assisted_prepare_collect_review_and_replay(adapter_case):
    case = adapter_case
    adapter, package, store = case["adapter"], case["package"], case["store"]
    started = adapter.start_or_resume(store=store, package=package, supervisor_ref="human-supervisor-1", assurance_mode="assisted")
    assert started["assurance_mode"] == "assisted"
    assert started["root_authorization_kind"] == "assisted_procedural"
    assert started["execution_attempts"][0]["status"] == "running"
    source = "using Microsoft.AspNetCore.Mvc;\n"
    (case["project"] / "src/Program.cs").write_text(source, encoding="utf-8")
    collection = adapter.collect(
        store=store, package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="Synthetic output collected.",
        validation={"status": "not_run", "tests_passed": 0, "tests_failed": 0},
    )
    assert collection.artifacts == (("src/Program.cs", source.encode()),)
    assert collection.state["status"] == "awaiting_acceptance"
    metrics = {item["metric_id"]: item for item in collection.result["metrics"]}
    assert metrics["attempt_count"]["provenance"] == "measured"
    assert metrics["input_tokens"]["provenance"] == "unavailable"
    assert "value" not in metrics["input_tokens"]
    assert metrics["execution_cost"]["provenance"] == "unavailable"
    assert "value" not in metrics["execution_cost"]
    finished = adapter.review_completion(
        store=store, package=package, collection=collection, context=case["context"],
        supervisor_ref="human-review-reference", accepted=True,
    )
    assert finished["status"] == "completed"
    assert finished["root_authorization_kind"] == "assisted_procedural"
    assert StateStore(case["state_root"], "DEM-E06").read() == finished


def test_start_is_idempotent_after_restart_and_attempt_identity_is_preserved(adapter_case):
    case = adapter_case
    first = case["adapter"].start_or_resume(
        store=case["store"], package=case["package"], supervisor_ref="supervisor", assurance_mode="assisted",
    )
    reopened = StateStore(case["state_root"], "DEM-E06")
    resumed = GenericAdapter().start_or_resume(
        store=reopened, package=case["package"], supervisor_ref="supervisor", assurance_mode="assisted",
    )
    assert resumed == first
    assert len(resumed["execution_attempts"]) == 1
    assert resumed["execution_attempts"][0]["execution_id"] == "EXEC-E06"
    assert resumed["execution_attempts"][0]["attempt_number"] == 1
    assert GenericAdapter().execution_for_attempt(case["package"], 2)["attempt_number"] == 2
    assert GenericAdapter().execution_for_attempt(case["package"], 2)["execution_id"] == "EXEC-E06"
    with pytest.raises(AdapterError, match="approved retries"):
        GenericAdapter().execution_for_attempt(case["package"], 4)


def test_explicit_supervised_retry_preserves_root_and_increments_attempt(adapter_case):
    case = adapter_case
    adapter, package, store = case["adapter"], case["package"], case["store"]
    started = adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    failed = adapter.record_attempt_failure(store=store, package=package, outcome="failed")
    assert failed["status"] == "changes_requested"
    with pytest.raises(AdapterError, match="explicit supervised retry"):
        adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    retried = adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted", retry=True)
    assert retried["root_execution_id"] == started["root_execution_id"]
    assert [attempt["attempt_number"] for attempt in retried["execution_attempts"]] == [1, 2]
    assert [attempt["status"] for attempt in retried["execution_attempts"]] == ["failed", "running"]
    assert retried["correction_cycles"] == 1


def test_retry_is_bounded_by_approved_correction_limit(adapter_case):
    case = adapter_case
    adapter, package, store = case["adapter"], case["package"], case["store"]
    adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    for expected_attempt in (1, 2, 3):
        adapter.record_attempt_failure(store=store, package=package, outcome="failed")
        if expected_attempt < 3:
            adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted", retry=True)
    state = store.read()
    assert (state["status"], state["correction_cycles"], state["execution_attempts"][-1]["status"]) == (
        "changes_requested", 2, "failed",
    )
    with pytest.raises(AdapterError, match="correction-cycle limit"):
        adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted", retry=True)


def test_changed_policy_and_unallowlisted_outputs_fail_closed(adapter_case):
    case = adapter_case
    adapter, package = case["adapter"], case["package"]
    adapter.start_or_resume(store=case["store"], package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    (case["project"] / "src/Program.cs").write_text("synthetic", encoding="utf-8")
    case["context"].policy["revision"] = "fixture-r2"
    with pytest.raises(AdapterError, match="policy or permissions changed"):
        adapter.collect(store=case["store"], package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="result")


def test_input_digest_mismatch_is_rejected_before_packaging(adapter_case):
    case = adapter_case
    demand = dict(case["package"].demand)
    task = dict(case["package"].task)
    task["inputs"] = [{**task["inputs"][0], "sha256": "0" * 64}]
    with pytest.raises(AdapterError, match="input digest"):
        GenericAdapter().prepare(
            demand=demand, task=task, execution_id="EXEC-OTHER", library_revision="synthetic-r1",
            workspace_root=case["project"], context=case["context"],
        )


def test_required_engineering_skill_cannot_be_omitted(adapter_case):
    case = adapter_case
    task = dict(case["package"].task)
    task["skills"] = []
    with pytest.raises(AdapterError, match="at least one explicitly selected skill"):
        GenericAdapter().prepare(
            demand=case["package"].demand, task=task, execution_id="EXEC-NOSKILL",
            library_revision="synthetic-r1", workspace_root=case["project"], context=case["context"],
        )


def test_mutating_prepared_task_after_resolution_is_rejected(adapter_case):
    case = adapter_case
    case["package"].task["objective"] = "expanded after preparation"
    with pytest.raises(AdapterError, match="prepared task changed"):
        case["adapter"].start_or_resume(
            store=case["store"], package=case["package"],
            supervisor_ref="supervisor", assurance_mode="assisted",
        )


def test_legacy_and_enforced_journals_do_not_fall_back_to_assisted(adapter_case):
    class NonAssistedStore:
        demand_id = "DEM-E06"

        def read_mode_aware(self):
            return {"assurance_mode": "legacy_unclassified", "read_only": True, "state": {}}

    with pytest.raises(AuthorizationUnavailable, match="appendable"):
        adapter_case["adapter"].start_or_resume(
            store=NonAssistedStore(), package=adapter_case["package"], supervisor_ref="supervisor", assurance_mode="assisted",
        )
    with pytest.raises(AuthorizationUnavailable, match="explicit Assisted selection"):
        adapter_case["adapter"].start_or_resume(
            store=adapter_case["store"], package=adapter_case["package"],
            supervisor_ref="supervisor", assurance_mode="enforced",
        )


def test_collection_replay_is_deterministic_and_conflicting_artifact_is_rejected(adapter_case):
    case = adapter_case
    adapter, package, store = case["adapter"], case["package"], case["store"]
    adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    path = case["project"] / "src/Program.cs"
    path.write_text("approved synthetic result", encoding="utf-8")
    first = adapter.collect(store=store, package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="collected")
    replay = adapter.collect(store=store, package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="collected")
    assert replay.result_sha256 == first.result_sha256
    path.write_text("conflicting result", encoding="utf-8")
    with pytest.raises(AdapterError, match="conflicts with the already journaled"):
        adapter.collect(store=store, package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="collected")


def test_collect_rejects_missing_expected_artifact(adapter_case):
    case = adapter_case
    case["adapter"].start_or_resume(store=case["store"], package=case["package"], supervisor_ref="supervisor", assurance_mode="assisted")
    with pytest.raises(ContextResolutionError, match="safely opened"):
        case["adapter"].collect(
            store=case["store"], package=case["package"], context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="missing",
        )


def test_collect_rejects_reported_unexpected_or_duplicate_artifact_paths(adapter_case):
    case = adapter_case
    case["adapter"].start_or_resume(store=case["store"], package=case["package"], supervisor_ref="supervisor", assurance_mode="assisted")
    with pytest.raises(AdapterError, match="exactly match the task allowlist"):
        case["adapter"].collect(
            store=case["store"], package=case["package"], context=case["context"],
            candidate_artifact_paths=["src/Program.cs", "src/Unexpected.cs"], summary="unexpected",
        )


def test_collect_rejects_malformed_result_and_sensitive_output(adapter_case):
    case = adapter_case
    adapter, package, store = case["adapter"], case["package"], case["store"]
    adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    output = case["project"] / "src/Program.cs"
    output.write_text("synthetic", encoding="utf-8")
    with pytest.raises(AdapterError, match="result@2.0.0 contract validation failed"):
        adapter.collect(
            store=store, package=package, context=case["context"],
            candidate_artifact_paths=["src/Program.cs"], summary="malformed",
            validation={"status": "passed", "tests_passed": 1},
        )
    output.write_text("synthetic api_key=not-a-real-secret-value", encoding="utf-8")
    with pytest.raises(ContextResolutionError):
        adapter.collect(
            store=store, package=package, context=case["context"],
            candidate_artifact_paths=["src/Program.cs"], summary="synthetic",
        )
    assert store.read()["execution_attempts"][-1]["status"] == "running"
    with pytest.raises(AdapterError, match="must be unique"):
        case["adapter"].collect(
            store=case["store"], package=case["package"], context=case["context"],
            candidate_artifact_paths=["src/Program.cs", "src/Program.cs"], summary="duplicate",
        )


def test_collect_uses_resolver_containment_for_symlinked_artifact(adapter_case, tmp_path):
    case = adapter_case
    case["adapter"].start_or_resume(store=case["store"], package=case["package"], supervisor_ref="supervisor", assurance_mode="assisted")
    outside = tmp_path / "outside.cs"
    outside.write_text("synthetic outside data", encoding="utf-8")
    (case["project"] / "src/Program.cs").symlink_to(outside)
    with pytest.raises(ContextResolutionError, match="safely opened"):
        case["adapter"].collect(
            store=case["store"], package=case["package"], context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="symlink",
        )


def test_task_contract_rejects_artifact_path_escape(adapter_case):
    case = adapter_case
    task = dict(case["package"].task)
    task["expected_artifacts"] = ["../outside.txt"]
    with pytest.raises(AdapterError, match="contract validation failed"):
        GenericAdapter().prepare(
            demand=case["package"].demand, task=task, execution_id="EXEC-OTHER",
            library_revision="synthetic-r1", workspace_root=case["project"], context=case["context"],
        )


def test_unallowlisted_artifact_path_is_rejected(adapter_case):
    case = adapter_case
    task = dict(case["package"].task)
    task["expected_artifacts"] = ["src/Unexpected.cs"]
    package = GenericAdapter().prepare(
        demand=case["package"].demand, task=task, execution_id="EXEC-UNEXPECTED",
        library_revision="synthetic-r1", workspace_root=case["project"], context=case["context"],
    )
    GenericAdapter().start_or_resume(store=case["store"], package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    (case["project"] / "src/Unexpected.cs").write_text("synthetic", encoding="utf-8")
    with pytest.raises(AdapterError, match="exactly one policy source"):
        GenericAdapter().collect(
            store=case["store"], package=package, context=case["context"], candidate_artifact_paths=["src/Unexpected.cs"], summary="unallowlisted",
        )


def test_workspace_must_be_the_policy_bound_project_root(adapter_case, tmp_path):
    case = adapter_case
    other_workspace = tmp_path / "other-project"
    other_workspace.mkdir()
    with pytest.raises(AdapterError, match="trusted project root"):
        GenericAdapter().prepare(
            demand=case["package"].demand, task=case["package"].task,
            execution_id="EXEC-OTHER", library_revision="synthetic-r1",
            workspace_root=other_workspace, context=case["context"],
        )


def test_uncertain_collection_append_can_be_replayed_without_blind_executor_retry(adapter_case):
    case = adapter_case
    adapter, package, store = case["adapter"], case["package"], case["store"]
    adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    (case["project"] / "src/Program.cs").write_text("stable synthetic output", encoding="utf-8")
    fired = {"value": False}

    def fail_after_append(point):
        if point == "after_journal_append_before_sync" and not fired["value"]:
            fired["value"] = True
            raise OSError("simulated process interruption after journal write")

    store.fault_hook = fail_after_append
    with pytest.raises(StateError, match="outcome is uncertain"):
        adapter.collect(store=store, package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="synthetic")
    recovered_store = StateStore(case["state_root"], "DEM-E06")
    recovered = adapter.collect(
        store=recovered_store, package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="synthetic",
    )
    assert recovered.state["status"] == "awaiting_acceptance"
    assert recovered.state["execution_attempts"][-1]["status"] == "completed"


def test_interrupted_completion_checkpoint_resumes_without_duplicate_checkpoint(adapter_case):
    case = adapter_case
    adapter, package, store = case["adapter"], case["package"], case["store"]
    adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    (case["project"] / "src/Program.cs").write_text("stable synthetic output", encoding="utf-8")
    collection = adapter.collect(store=store, package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="synthetic")
    fired = {"value": False}

    def fail_after_checkpoint(point):
        if point == "after_journal_append_before_sync" and not fired["value"]:
            fired["value"] = True
            raise OSError("simulated interruption after review checkpoint write")

    store.fault_hook = fail_after_checkpoint
    with pytest.raises(StateError, match="outcome is uncertain"):
        adapter.review_completion(
            store=store, package=package, collection=collection, context=case["context"],
            supervisor_ref="reviewer", accepted=True,
        )
    recovered = adapter.review_completion(
        store=StateStore(case["state_root"], "DEM-E06"), package=package,
        collection=collection, context=case["context"], supervisor_ref="reviewer", accepted=True,
    )
    assert recovered["status"] == "completed"
    assert len(recovered["procedural_checkpoints"]) == 2


def test_rejected_human_review_requests_changes_without_claiming_authority(adapter_case):
    case = adapter_case
    adapter, package, store = case["adapter"], case["package"], case["store"]
    adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    (case["project"] / "src/Program.cs").write_text("synthetic", encoding="utf-8")
    collection = adapter.collect(store=store, package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="collected")
    state = adapter.review_completion(
        store=store, package=package, collection=collection, context=case["context"],
        supervisor_ref="reviewer", accepted=False,
    )
    assert state["status"] == "changes_requested"
    assert state["assurance_mode"] == "assisted"
    assert state["root_authorization_kind"] == "assisted_procedural"


def test_mutated_result_cannot_be_reviewed_as_the_journaled_artifact(adapter_case):
    case = adapter_case
    adapter, package, store = case["adapter"], case["package"], case["store"]
    adapter.start_or_resume(store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted")
    (case["project"] / "src/Program.cs").write_text("reviewed bytes", encoding="utf-8")
    collection = adapter.collect(store=store, package=package, context=case["context"], candidate_artifact_paths=["src/Program.cs"], summary="collected")
    collection.result["summary"] = "mutated after collection"
    with pytest.raises(AdapterError, match="result content does not match"):
        adapter.review_completion(
            store=store, package=package, collection=collection, context=case["context"],
            supervisor_ref="reviewer", accepted=True,
        )


def _collect_for_completion_review(case, content="reviewable synthetic artifact"):
    adapter, package, store = case["adapter"], case["package"], case["store"]
    adapter.start_or_resume(
        store=store, package=package, supervisor_ref="supervisor", assurance_mode="assisted",
    )
    artifact = case["project"] / "src/Program.cs"
    artifact.write_text(content, encoding="utf-8")
    collection = adapter.collect(
        store=store, package=package, context=case["context"],
        candidate_artifact_paths=["src/Program.cs"], summary="collected",
    )
    return artifact, collection


def _assert_review_failure_did_not_record_completion(case):
    state = case["store"].read()
    assert state["status"] == "awaiting_acceptance"
    assert not any(
        item["checkpoint_type"] == "completion_review"
        for item in state["procedural_checkpoints"]
    )


def test_completion_review_rejects_workspace_artifact_modified_after_collection(adapter_case):
    case = adapter_case
    artifact, collection = _collect_for_completion_review(case)
    artifact.write_text("modified after collection", encoding="utf-8")

    with pytest.raises(AdapterError, match="workspace artifacts changed since collection"):
        case["adapter"].review_completion(
            store=case["store"], package=case["package"], collection=collection,
            context=case["context"], supervisor_ref="reviewer", accepted=True,
        )

    _assert_review_failure_did_not_record_completion(case)


def test_completion_review_rejects_workspace_artifact_deleted_after_collection(adapter_case):
    case = adapter_case
    artifact, collection = _collect_for_completion_review(case)
    artifact.unlink()

    with pytest.raises(ContextResolutionError):
        case["adapter"].review_completion(
            store=case["store"], package=case["package"], collection=collection,
            context=case["context"], supervisor_ref="reviewer", accepted=True,
        )

    _assert_review_failure_did_not_record_completion(case)


def test_completion_review_rejects_symlink_substitution_after_collection(adapter_case, tmp_path):
    case = adapter_case
    artifact, collection = _collect_for_completion_review(case)
    outside = tmp_path / "unauthorized-output.cs"
    outside.write_text("synthetic outside content", encoding="utf-8")
    artifact.unlink()
    artifact.symlink_to(outside)

    with pytest.raises(ContextResolutionError):
        case["adapter"].review_completion(
            store=case["store"], package=case["package"], collection=collection,
            context=case["context"], supervisor_ref="reviewer", accepted=True,
        )

    _assert_review_failure_did_not_record_completion(case)


def test_completion_review_rejects_in_memory_artifact_mutation(adapter_case):
    case = adapter_case
    _, collection = _collect_for_completion_review(case)
    mutated = replace(collection, artifacts=(("src/Program.cs", b"changed in memory"),))

    with pytest.raises(AdapterError, match="reviewed artifact bytes do not match"):
        case["adapter"].review_completion(
            store=case["store"], package=case["package"], collection=mutated,
            context=case["context"], supervisor_ref="reviewer", accepted=True,
        )

    _assert_review_failure_did_not_record_completion(case)

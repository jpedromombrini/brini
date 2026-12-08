from __future__ import annotations

import copy
import hashlib
import io
import json
import shutil
import stat
from pathlib import Path

import pytest

import scripts.bach as bach

_PUBLIC_HEAD_SOURCE = bach._is_public_head_source


@pytest.fixture(autouse=True)
def _mock_temp_checkout_git_inventory(monkeypatch):
    monkeypatch.setattr(bach, "_is_public_head_source", lambda path: (Path(bach.ROOT) / path).is_file())


def test_only_files_from_published_head_can_become_project_context():
    assert _PUBLIC_HEAD_SOURCE("scripts/bach.py") is True
    assert _PUBLIC_HEAD_SOURCE("docs/plans/DF-01-BRINI-DOCTOR.md") is False


def test_descriptor_symlink_is_rejected_even_when_target_is_inside_checkout(tmp_path, monkeypatch):
    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    alias = project_root / "demands" / "alias.json"
    alias.symlink_to(descriptor_path.name)
    monkeypatch.setattr(bach, "ROOT", project_root)

    with pytest.raises(bach.CliError, match="cannot traverse symlinks"):
        bach._load_descriptor(alias)


def test_project_source_symlink_is_rejected(tmp_path, monkeypatch):
    project_root = tmp_path / "checkout"
    target_dir = project_root / "real"
    target_dir.mkdir(parents=True)
    (target_dir / "source.txt").write_text("source\n", encoding="utf-8")
    (project_root / "alias").symlink_to(target_dir, target_is_directory=True)
    monkeypatch.setattr(bach, "ROOT", project_root)

    with pytest.raises(bach.CliError, match="cannot traverse symlinks"):
        bach._read_safe_project_bytes("alias/source.txt")


def _project_descriptor(
    root: Path, original_root: Path, artifact_paths: tuple[str, ...] = ("output.txt",),
    support_files: tuple[str, ...] = (),
) -> Path:
    root.mkdir(parents=True)
    (root / "demands").mkdir()
    shutil.copytree(original_root / "skills", root / "skills")
    source = root / "README.md"
    source.write_text("Public project source.\n", encoding="utf-8")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    base = bach._load_descriptor()
    demand = copy.deepcopy(base["demand"])
    task = copy.deepcopy(base["task"])
    demand.update({"demand_id": "BRINI-DF-TEST", "project_id": "brini-public-test", "objective": "Exercise an authorized public project demand."})
    task.update({
        "task_id": "TASK-DF-TEST", "demand_id": "BRINI-DF-TEST",
        "objective": "Change only the declared output after reviewing authorized context.",
        "inputs": [{"path": "README.md", "sha256": digest, "type": "text/markdown"}],
        "skills": ["requirements-analysis"],
        "acceptance_criteria": ["Only output.txt changes."],
        "expected_artifacts": list(artifact_paths),
    })
    workspace_files = [
        {"path": "README.md", "mode": "copy", "sha256": digest},
        *({"path": path, "mode": "empty"} for path in artifact_paths),
    ]
    for path in support_files:
        support = root / path
        support.parent.mkdir(parents=True, exist_ok=True)
        support.write_text("Explicit local workspace support file.\n", encoding="utf-8")
        workspace_files.append({"path": path, "mode": "copy", "sha256": hashlib.sha256(support.read_bytes()).hexdigest()})
    context_sources = [
        {"source_id": "readme", "kind": "project", "root_id": "project", "path": "README.md", "classification": "public"},
        *({"source_id": f"output-{index}", "kind": "project", "root_id": "project", "path": path, "classification": "public"} for index, path in enumerate(artifact_paths)),
        {"source_id": "requirements-skill", "kind": "skill_document", "skill_id": "requirements-analysis", "root_id": "skills", "path": "management/requirements-analysis/SKILL.md", "classification": "public"},
    ]
    descriptor = {
        "demand_format_version": "1.0.0",
        "demand": demand,
        "task": task,
        "workspace_files": workspace_files,
        "context": {
            "policy_revision": "df-test-r1", "skill_catalog": "skills/catalog.yaml",
            "classifications": {"public": "allow", "restricted": "deny"},
            "mandatory_prohibitions": ["restricted"], "allowed_skills": ["requirements-analysis"],
            "project_skill_ids": ["requirements-analysis"], "required_skill_ids": ["requirements-analysis"],
            "denied_sources": [], "exceptions": [],
            "sources": context_sources,
        },
        "validation": {"id": "brini-foundation-v1"},
    }
    path = root / "demands" / "df-test.json"
    path.write_text(json.dumps(descriptor, indent=2) + "\n", encoding="utf-8")
    return path


def _prepare_args(state: Path, workspace: Path, descriptor: Path):
    return bach.build_parser().parse_args([
        "--state-root", str(state), "demand", "prepare", "--descriptor", str(descriptor),
        "--workspace", str(workspace), "--assurance", "assisted", "--strategy", "direct",
    ])


def test_project_demand_materializes_exact_allowlist_and_keeps_checkout_unchanged(tmp_path, monkeypatch):
    original_root = bach.ROOT
    project_root = tmp_path / "public-checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    checkout_before = (project_root / "README.md").read_bytes()
    monkeypatch.setattr(bach, "ROOT", project_root)
    state = tmp_path / "state"
    workspace = tmp_path / "dedicated-workspace"

    assert bach.command_prepare(_prepare_args(state, workspace, descriptor_path), state) == 0

    assert sorted(path.relative_to(workspace).as_posix() for path in workspace.rglob("*") if path.is_file()) == ["README.md", "output.txt"]
    assert (project_root / "README.md").read_bytes() == checkout_before
    assert stat.S_IMODE((workspace / "README.md").stat().st_mode) == 0o400
    assert stat.S_IMODE((workspace / "output.txt").stat().st_mode) == 0o600
    record = json.loads((state / "runs" / "BRINI-DF-TEST.json").read_text(encoding="utf-8"))
    assert record["assurance_mode"] == "assisted"
    assert record["strategy"] == "direct"
    assert record["descriptor_path"] == str(descriptor_path)
    assert record["workspace_baseline"] == bach._workspace_snapshot(workspace)


def test_non_artifact_permission_change_blocks_the_project_workspace(tmp_path, monkeypatch):
    original_root = bach.ROOT
    project_root = tmp_path / "public-checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    monkeypatch.setattr(bach, "ROOT", project_root)
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    assert bach.command_prepare(_prepare_args(state, workspace, descriptor_path), state) == 0
    _, record = bach._load_run(state, "BRINI-DF-TEST")
    (workspace / "README.md").chmod(0o600)

    with pytest.raises(bach.CliError, match="permissions changed"):
        bach._assert_workspace_modes(record, workspace)


@pytest.mark.parametrize("bad_path", ["../outside.txt", "/etc/passwd", "docs/../../outside", "C:/outside.txt", "docs\\outside.txt"])
def test_descriptor_rejects_external_and_traversal_paths(tmp_path, monkeypatch, bad_path):
    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
    descriptor["workspace_files"][0]["path"] = bad_path
    descriptor["context"]["sources"][0]["path"] = bad_path
    descriptor_path.write_text(json.dumps(descriptor), encoding="utf-8")
    monkeypatch.setattr(bach, "ROOT", project_root)

    with pytest.raises(bach.CliError, match="relative|traversal|canonical"):
        bach._load_descriptor(descriptor_path)


@pytest.mark.parametrize("private_path", [".git/config", ".aws/credentials", ".codex/auth.json", ".local/state/brini/state.json", "private/evidence.json", "qualification/report.json"])
def test_descriptor_rejects_private_state_credentials_and_evidence(tmp_path, monkeypatch, private_path):
    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
    descriptor["workspace_files"][0]["path"] = private_path
    descriptor["context"]["sources"][0]["path"] = private_path
    descriptor_path.write_text(json.dumps(descriptor), encoding="utf-8")
    monkeypatch.setattr(bach, "ROOT", project_root)

    with pytest.raises(bach.CliError, match="private state, credentials, or historical evidence"):
        bach._load_descriptor(descriptor_path)


def test_project_descriptor_rejects_arbitrary_validator_and_command_fields(tmp_path, monkeypatch):
    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    descriptor = json.loads(descriptor_path.read_text(encoding="utf-8"))
    descriptor["validation"] = {"id": "shell", "command": "touch /tmp/unapproved"}
    descriptor_path.write_text(json.dumps(descriptor), encoding="utf-8")
    monkeypatch.setattr(bach, "ROOT", project_root)
    with pytest.raises(bach.CliError, match="validator identifier"):
        bach._load_descriptor(descriptor_path)


def test_project_validation_dispatches_only_fixed_repository_owned_test_paths(tmp_path, monkeypatch):
    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    monkeypatch.setattr(bach, "ROOT", project_root)
    descriptor = bach._load_descriptor(descriptor_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "output.txt").write_text("accepted output\n", encoding="utf-8")
    baseline = {"README.md": "a" * 64, "output.txt": hashlib.sha256(b"").hexdigest()}
    current = {"README.md": "a" * 64, "output.txt": hashlib.sha256(b"accepted output\n").hexdigest()}
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return bach.subprocess.CompletedProcess(argv, 0, "2 passed in 0.1s\n", "")

    monkeypatch.setattr(bach.subprocess, "run", run)
    result = bach._validate_deterministic_artifacts(descriptor, workspace, current, baseline)

    assert result == {"status": "passed", "tests_passed": 2, "tests_failed": 0}
    argv, kwargs = calls[0]
    assert argv[1:5] == ["-m", "pytest", "-p", "no:cacheprovider"]
    assert argv[-2:] == ["tests/cli/test_dogfooding.py", "tests/cli/test_bach.py"]
    assert kwargs["shell"] is False
    assert kwargs["cwd"] == workspace


def test_source_hash_mismatch_fails_before_workspace_or_state_creation(tmp_path, monkeypatch):
    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    (project_root / "README.md").write_text("changed after manifest\n", encoding="utf-8")
    monkeypatch.setattr(bach, "ROOT", project_root)
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"

    with pytest.raises(bach.CliError, match="digest changed"):
        bach.command_prepare(_prepare_args(state, workspace, descriptor_path), state)
    assert not workspace.exists()
    assert not state.exists()


def test_descriptor_change_during_workspace_preparation_discards_workspace(tmp_path, monkeypatch):
    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    monkeypatch.setattr(bach, "ROOT", project_root)
    materialize = bach._materialize_project_workspace

    def mutate_descriptor(descriptor, workspace):
        baseline = materialize(descriptor, workspace)
        descriptor_path.write_text(descriptor_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        return baseline

    monkeypatch.setattr(bach, "_materialize_project_workspace", mutate_descriptor)
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"

    with pytest.raises(bach.CliError, match="descriptor changed during preparation"):
        bach.command_prepare(_prepare_args(state, workspace, descriptor_path), state)
    assert not workspace.exists()
    assert not state.exists()


def test_codex_profile_is_not_invoked_by_project_prepare_or_context(tmp_path, monkeypatch, capsys):
    from adapters.codex.adapter import ExecutorProfile

    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root, support_files=("runtime-helper.py",))
    monkeypatch.setattr(bach, "ROOT", project_root)
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    assert bach.command_prepare(_prepare_args(state, workspace, descriptor_path), state) == 0
    monkeypatch.setattr(bach.CodexNativeAdapter, "inspect", lambda self: ExecutorProfile("/tmp/codex", "1.2.3", "a" * 64, "b" * 64, (), True, ()))
    monkeypatch.setattr(bach.CodexNativeAdapter, "effective_configuration_snapshot", lambda *args: {
        "unsupported_native_context": [], "sha256": "c" * 64,
    })
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("context must not invoke an executor"))
    args = bach.build_parser().parse_args(["--state-root", str(state), "demand", "context", "BRINI-DF-TEST"])

    assert bach.command_context(args, state) == 0
    output = capsys.readouterr().out
    assert "BRINI-DF-TEST" in output
    json_start = output.index("{", output.index("ASSISTED DIRECT CONTEXT REVIEW"))
    json_end = output.index("\n--- EXACT HANDOFF TEXT", json_start)
    payload = json.loads(output[json_start:json_end])
    workspace_paths = {item["path"] for item in payload["package"]["workspace_files_available_to_native_executor"]}
    resolver_paths = {item["path"] for item in payload["package"]["resolver_selected_workspace_sources"]}
    assert "runtime-helper.py" in workspace_paths
    assert "runtime-helper.py" not in resolver_paths


def test_project_demand_assisted_state_collection_and_recovery_are_bound_to_allowlist(tmp_path, monkeypatch, capsys):
    from adapters.codex.adapter import ExecutorProfile
    from state import StateStore

    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root)
    monkeypatch.setattr(bach, "ROOT", project_root)
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    assert bach.command_prepare(_prepare_args(state_root, workspace, descriptor_path), state_root) == 0

    profile = ExecutorProfile("/tmp/fake-codex", "1.2.3", "a" * 64, "b" * 64, (), True, ())
    monkeypatch.setattr(bach.CodexNativeAdapter, "inspect", lambda self: profile)
    monkeypatch.setattr(bach.CodexNativeAdapter, "effective_configuration_snapshot", lambda *args: {
        "unsupported_native_context": [], "sha256": "c" * 64,
    })
    monkeypatch.setattr(bach.CodexNativeAdapter, "invocation_argv", lambda self, profile, workspace, prompt: ["/tmp/fake-codex"])

    class Child:
        pid = 1234

        def wait(self):
            return 0

        def poll(self):
            return 0

    def spawn(*args, **kwargs):
        (workspace / "output.txt").write_text("validated output\n", encoding="utf-8")
        return Child()

    monkeypatch.setattr(bach.subprocess, "Popen", spawn)
    monkeypatch.setattr(bach.sys, "stdin", io.StringIO())
    monkeypatch.setattr(bach.sys, "stdout", io.StringIO())
    bach.sys.stdin.isatty = lambda: True
    bach.sys.stdout.isatty = lambda: True
    run_args = bach.build_parser().parse_args([
        "--state-root", str(state_root), "demand", "run", "BRINI-DF-TEST", "--executor", "codex",
    ])

    assert bach.command_run(run_args, state_root, confirm_fn=lambda _digest: True) == 0
    assert StateStore(state_root, "BRINI-DF-TEST").read()["execution_attempts"][-1]["status"] == "running"
    monkeypatch.setattr(bach.subprocess, "run", lambda argv, **kwargs: bach.subprocess.CompletedProcess(argv, 0, "2 passed in 0.1s\n", ""))
    resume_args = bach.build_parser().parse_args([
        "--state-root", str(state_root), "demand", "resume", "BRINI-DF-TEST",
    ])
    assert bach.command_resume(resume_args, state_root) == 0
    state = StateStore(state_root, "BRINI-DF-TEST").read()
    record = json.loads((state_root / "runs" / "BRINI-DF-TEST.json").read_text(encoding="utf-8"))
    assert state["status"] == "awaiting_acceptance"
    assert record["phase"] == "collected"
    assert record["execution_id"] == "EXEC-BRINI-DF-TEST"
    assert [item["path"] for item in record["artifact_manifest"]] == ["output.txt"]

    (workspace / "output.txt").write_text("tampered after collection\n", encoding="utf-8")
    validate_args = bach.build_parser().parse_args([
        "--state-root", str(state_root), "demand", "validate", "BRINI-DF-TEST",
    ])
    with pytest.raises(bach.CliError, match="artifact digest changed"):
        bach.command_validate(validate_args, state_root)


def test_project_review_displays_every_declared_artifact(tmp_path, monkeypatch):
    from adapters.codex.adapter import ExecutorProfile

    original_root = bach.ROOT
    project_root = tmp_path / "checkout"
    descriptor_path = _project_descriptor(project_root, original_root, ("output.txt", "second.txt"))
    monkeypatch.setattr(bach, "ROOT", project_root)
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    assert bach.command_prepare(_prepare_args(state_root, workspace, descriptor_path), state_root) == 0
    profile = ExecutorProfile("/tmp/fake-codex", "1.2.3", "a" * 64, "b" * 64, (), True, ())
    monkeypatch.setattr(bach.CodexNativeAdapter, "inspect", lambda self: profile)
    monkeypatch.setattr(bach.CodexNativeAdapter, "effective_configuration_snapshot", lambda *args: {
        "unsupported_native_context": [], "sha256": "c" * 64,
    })
    monkeypatch.setattr(bach.CodexNativeAdapter, "invocation_argv", lambda self, profile, workspace, prompt: ["/tmp/fake-codex"])

    class Child:
        pid = 5678

        def wait(self):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: (
        (workspace / "output.txt").write_text("first result\n", encoding="utf-8"), Child(),
    )[1])
    monkeypatch.setattr(bach.subprocess, "run", lambda argv, **kwargs: bach.subprocess.CompletedProcess(argv, 0, "2 passed in 0.1s\n", ""))
    monkeypatch.setattr(bach.sys, "stdin", io.StringIO())
    output = io.StringIO()
    output.isatty = lambda: True
    monkeypatch.setattr(bach.sys, "stdout", output)
    bach.sys.stdin.isatty = lambda: True
    run_args = bach.build_parser().parse_args([
        "--state-root", str(state_root), "demand", "run", "BRINI-DF-TEST", "--executor", "codex",
    ])
    assert bach.command_run(run_args, state_root, confirm_fn=lambda _digest: True) == 0
    resume_args = bach.build_parser().parse_args(["--state-root", str(state_root), "demand", "resume", "BRINI-DF-TEST"])
    assert bach.command_resume(resume_args, state_root) == 0

    review_args = bach.build_parser().parse_args(["--state-root", str(state_root), "demand", "review", "BRINI-DF-TEST"])
    assert bach.command_review(review_args, state_root, input_fn=lambda _prompt: "") == 3
    assert "Artifact: output.txt" in output.getvalue()
    assert "Artifact: second.txt" in output.getvalue()

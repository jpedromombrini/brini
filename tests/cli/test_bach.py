from __future__ import annotations

import io
import json
import signal
from pathlib import Path

import pytest

import scripts.bach as bach
import scripts.brini as brini
from adapters.codex.adapter import ExecutorProfile
from state import StateStore


def test_brini_is_canonical_cli_and_bach_module_remains_compatible():
    assert bach.build_parser().prog == "brini"
    assert brini.main is bach.main
    import tomllib
    metadata = tomllib.loads((bach.ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["project"]["name"] == "brini"
    assert metadata["project"]["scripts"]["brini"] == "scripts.brini:main"
    assert metadata["project"]["scripts"]["bach"] == "scripts.brini:main"


def test_source_checkout_brini_launcher_uses_local_environment():
    import subprocess
    result = subprocess.run([str(bach.ROOT / "brini"), "--help"], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout.startswith("usage: brini ")


def test_source_checkout_bach_launcher_remains_compatible():
    import subprocess
    result = subprocess.run([str(bach.ROOT / "bach"), "--help"], capture_output=True, text=True, check=False)
    assert result.returncode == 0
    assert result.stdout.startswith("usage: brini ")


def test_default_state_root_prefers_new_path_and_reuses_legacy(tmp_path, monkeypatch):
    monkeypatch.setattr(bach.Path, "home", lambda: tmp_path)
    canonical = tmp_path / ".local/state/brini/e07"
    legacy = tmp_path / ".local/state/bach/e07"
    assert bach.default_state_root() == canonical
    legacy.mkdir(parents=True)
    assert bach.default_state_root() == legacy
    canonical.mkdir(parents=True)
    assert bach.default_state_root() == canonical


class _Tty(io.StringIO):
    def __init__(self, stream=None):
        super().__init__()
        self.stream = stream

    def isatty(self):
        return True

    def write(self, value):
        if self.stream is not None:
            return self.stream.write(value)
        return super().write(value)

    def flush(self):
        if self.stream is not None:
            return self.stream.flush()
        return super().flush()


class _Child:
    pid = 32123

    def __init__(self, return_code=0, interrupt=False):
        self.return_code = return_code
        self.interrupt = interrupt
        self.signals = []

    def wait(self, timeout=None):
        if self.interrupt:
            self.interrupt = False
            raise KeyboardInterrupt
        return self.return_code

    def poll(self):
        return None if self.interrupt else self.return_code

    def send_signal(self, value):
        self.signals.append(value)
        self.interrupt = False

    def terminate(self):
        self.interrupt = False

    def kill(self):
        self.interrupt = False


def _args(state_root: Path, workspace: Path, *argv):
    return bach.build_parser().parse_args(["--state-root", str(state_root), *argv])


def _prepare(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.parent.mkdir(parents=True, exist_ok=True)
    args = _args(state_root, workspace, "demand", "prepare", "--workspace", str(workspace), "--assurance", "assisted", "--strategy", "direct")
    assert bach.command_prepare(args, state_root) == 0
    return state_root, workspace


def _mock_executor(monkeypatch, *, output_code="0" * 64):
    profile = ExecutorProfile("/tmp/fake-codex", "0.174.0", "a" * 64, "b" * 64,
                              tuple(CodexNativeAdapter_options()), True, ())
    monkeypatch.setattr(bach.CodexNativeAdapter, "inspect", lambda self: profile)
    monkeypatch.setattr(bach.CodexNativeAdapter, "effective_configuration_snapshot", lambda self, workspace, profile: {
        "files": [], "safe_effective_values": {}, "environment_identity_sha256": {},
        "unsupported_native_context": [], "sha256": output_code,
    })
    monkeypatch.setattr(bach.sys, "stdin", _Tty())
    monkeypatch.setattr(bach.sys, "stdout", _Tty(bach.sys.stdout))


def CodexNativeAdapter_options():
    return ["--strict-config", "--config", "--sandbox", "workspace-write", "--ask-for-approval", "on-request", "--cd"]


def test_prepare_is_persistent_assisted_direct_and_has_no_state_or_provider_side_effect(tmp_path, capsys):
    state_root, workspace = _prepare(tmp_path, None)
    assert (workspace / "Program.cs").exists()
    assert (state_root / "runs" / "DEM-E07-CODEX-SYN-001.json").exists()
    metadata = json.loads((state_root / "runs" / "DEM-E07-CODEX-SYN-001.json").read_text())
    assert metadata["metrics"]["executor_invocations"] == {
        "value": 0, "unit": "count", "provenance": "observed-successful-Popen-child-creations", "status": "known",
    }
    assert StateStore(state_root, "DEM-E07-CODEX-SYN-001").read() is None
    assert "No StateStore lifecycle event" in capsys.readouterr().out


def test_enforced_mode_rejected_before_workspace_or_state_creation(tmp_path):
    state_root = tmp_path / "state"
    workspace = tmp_path / "enforced"
    args = _args(state_root, workspace, "demand", "prepare", "--workspace", str(workspace), "--assurance", "enforced", "--strategy", "direct")
    with pytest.raises(bach.CliError, match="only explicit Assisted"):
        bach.command_prepare(args, state_root)
    assert not workspace.exists()
    assert not state_root.exists()


def test_prepare_refuses_existing_workspace_and_repository_paths(tmp_path):
    state_root = tmp_path / "state"
    existing = tmp_path / "existing"
    existing.mkdir()
    args = _args(state_root, existing, "demand", "prepare", "--workspace", str(existing), "--assurance", "assisted", "--strategy", "direct")
    with pytest.raises(bach.CliError, match="already exists"):
        bach.command_prepare(args, state_root)
    repo_path = bach.ROOT / "tmp-e07-test-workspace"
    args.workspace = repo_path
    with pytest.raises(bach.CliError, match="outside the repository"):
        bach.command_prepare(args, state_root)


def test_prepare_rejects_unapproved_fixture_path_before_side_effects(tmp_path):
    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    fixture = tmp_path / "other-demand.json"
    fixture.write_text("{}\n", encoding="utf-8")
    args = _args(state_root, workspace, "demand", "prepare", "--fixture", str(fixture), "--workspace", str(workspace), "--assurance", "assisted", "--strategy", "direct")
    with pytest.raises(bach.CliError, match="only its approved synthetic demand fixture"):
        bach.command_prepare(args, state_root)
    assert not state_root.exists()
    assert not workspace.exists()


def test_context_displays_manifest_content_and_digest_without_invocation(tmp_path, monkeypatch, capsys):
    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("context must not invoke Codex"))
    args = _args(state_root, tmp_path / "workspace", "demand", "context", "DEM-E07-CODEX-SYN-001")
    assert bach.command_context(args, state_root) == 0
    output = capsys.readouterr().out
    assert "ASSISTED DIRECT CONTEXT REVIEW" in output
    assert "Intentional synthetic defect" in output
    assert "MinimalApi.csproj" in output
    assert "authorization_sha256" in output
    assert "Local display only" in output
    metadata = json.loads((state_root / "runs/DEM-E07-CODEX-SYN-001.json").read_text())
    assert metadata["phase"] == "prepared"
    assert metadata["invocation_count"] == 0
    assert StateStore(state_root, "DEM-E07-CODEX-SYN-001").read() is None


def test_declined_or_incorrect_digest_never_starts_codex_or_state_attempt(tmp_path, monkeypatch):
    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    calls = []
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: calls.append((args, kwargs)))
    args = _args(state_root, tmp_path / "workspace", "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    assert bach.command_run(args, state_root, confirm_fn=lambda digest: False) == 3
    assert calls == []
    assert StateStore(state_root, "DEM-E07-CODEX-SYN-001").read() is None
    metadata = json.loads((state_root / "runs/DEM-E07-CODEX-SYN-001.json").read_text())
    assert metadata["phase"] == "prepared"
    assert metadata["invocation_count"] == 0


def test_exact_confirmation_starts_one_mocked_native_process_and_persists_metrics(tmp_path, monkeypatch, capsys):
    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    children = []

    def spawn(argv, **kwargs):
        child = _Child(return_code=0)
        children.append((argv, kwargs, child))
        return child

    monkeypatch.setattr(bach.subprocess, "Popen", spawn)
    args = _args(state_root, tmp_path / "workspace", "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    assert bach.command_run(args, state_root, confirm_fn=lambda digest: len(digest) == 64) == 0
    assert len(children) == 1
    argv, kwargs, _ = children[0]
    assert argv[0] == "/tmp/fake-codex"
    assert "workspace-write" in argv and "on-request" in argv
    assert kwargs["cwd"] == tmp_path / "workspace"
    metadata = json.loads((state_root / "runs" / "DEM-E07-CODEX-SYN-001.json").read_text())
    state = StateStore(state_root, "DEM-E07-CODEX-SYN-001").read()
    assert metadata["phase"] == "process_exited_zero"
    assert metadata["invocation_count"] == 1
    assert metadata["metrics"]["executor_invocations"] == {
        "value": 1, "unit": "count", "provenance": "observed-successful-Popen-child-creations", "status": "known",
    }
    assert metadata["metrics"]["executor_duration_ms"]["provenance"] == "measured-monotonic-process-lifetime"
    assert state["execution_attempts"][-1]["status"] == "running"
    assert "Codex session exited" in capsys.readouterr().out


def test_package_change_during_confirmation_invalidates_digest_before_state_or_process(tmp_path, monkeypatch):
    state_root, workspace = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    calls = []
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: calls.append(args))
    run_args = _args(state_root, workspace, "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")

    def mutate_after_human_sees_digest(_digest):
        path = workspace / "Program.cs"
        path.write_text(path.read_text() + "\n// changed after review\n", encoding="utf-8")
        return True

    with pytest.raises(bach.CliError, match="changed after confirmation"):
        bach.command_run(run_args, state_root, confirm_fn=mutate_after_human_sees_digest)
    assert calls == []
    assert StateStore(state_root, "DEM-E07-CODEX-SYN-001").read() is None


def test_executor_change_during_confirmation_invalidates_authorization(tmp_path, monkeypatch):
    from dataclasses import replace

    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    first = ExecutorProfile("/tmp/fake-codex", "0.174.0", "a" * 64, "b" * 64,
                            tuple(CodexNativeAdapter_options()), True, ())
    second = replace(first, version="0.175.0")
    profiles = iter((first, first, second))
    monkeypatch.setattr(bach.CodexNativeAdapter, "inspect", lambda self: next(profiles))
    calls = []
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: calls.append(args))
    run_args = _args(state_root, tmp_path / "workspace", "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    with pytest.raises(bach.CliError, match="changed before Codex launch"):
        bach.command_run(run_args, state_root, confirm_fn=lambda _: True)
    assert calls == []
    state = StateStore(state_root, "DEM-E07-CODEX-SYN-001").read()
    assert state["status"] == "changes_requested"
    assert state["execution_attempts"][-1]["status"] == "blocked"


def test_configuration_change_immediately_before_launch_blocks_process_and_records_no_process(tmp_path, monkeypatch):
    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    configs = iter(("0" * 64, "0" * 64, "1" * 64))
    monkeypatch.setattr(bach.CodexNativeAdapter, "effective_configuration_snapshot", lambda self, workspace, profile: {
        "files": [], "safe_effective_values": {}, "environment_identity_sha256": {},
        "workspace_trust": "trusted", "unsupported_native_context": [], "sha256": next(configs),
    })
    calls = []
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: calls.append(args))
    run_args = _args(state_root, tmp_path / "workspace", "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    with pytest.raises(bach.CliError, match="changed before Codex launch"):
        bach.command_run(run_args, state_root, confirm_fn=lambda _: True)
    assert calls == []
    state = StateStore(state_root, "DEM-E07-CODEX-SYN-001").read()
    assert state["status"] == "changes_requested"
    record = json.loads((state_root / "runs" / "DEM-E07-CODEX-SYN-001.json").read_text())
    assert record["phase"] == "spawn_failed"
    assert record["external_outcome"].startswith("no_process_created")
    assert record["invocation_count"] == 0
    assert record["metrics"]["executor_invocations"]["value"] == 0
    assert record["metrics"]["executor_invocations"]["status"] == "known"


def test_process_creation_failure_does_not_count_an_executor_invocation(tmp_path, monkeypatch):
    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)

    def fail_to_spawn(*args, **kwargs):
        raise OSError("synthetic process creation failure")

    monkeypatch.setattr(bach.subprocess, "Popen", fail_to_spawn)
    run_args = _args(state_root, tmp_path / "workspace", "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    with pytest.raises(bach.CliError, match="no child process was created"):
        bach.command_run(run_args, state_root, confirm_fn=lambda _: True)
    record = json.loads((state_root / "runs" / "DEM-E07-CODEX-SYN-001.json").read_text())
    assert record["phase"] == "spawn_failed"
    assert record["external_outcome"] == "no_process_created"
    assert record["invocation_count"] == 0
    assert record["metrics"]["executor_invocations"]["value"] == 0
    assert record["metrics"]["executor_invocations"]["status"] == "known"
    assert StateStore(state_root, "DEM-E07-CODEX-SYN-001").read()["execution_attempts"][-1]["status"] == "blocked"


def test_metadata_failure_after_spawn_marks_invocation_metric_pending_and_resume_blocks(tmp_path, monkeypatch):
    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    children = []
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: (children.append(args), _Child(0))[1])
    original_atomic_json = bach._atomic_json
    writes = 0

    def fail_running_record(path, value, *, exclusive=False):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise bach.CliError("synthetic metadata persistence failure")
        original_atomic_json(path, value, exclusive=exclusive)

    monkeypatch.setattr(bach, "_atomic_json", fail_running_record)
    run_args = _args(state_root, tmp_path / "workspace", "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    with pytest.raises(bach.CliError, match="metadata persistence failure"):
        bach.command_run(run_args, state_root, confirm_fn=lambda _: True)
    assert len(children) == 1
    record = json.loads((state_root / "runs" / "DEM-E07-CODEX-SYN-001.json").read_text())
    assert record["phase"] == "invocation_armed"
    assert record["metrics"]["executor_invocations"]["value"] is None
    assert record["metrics"]["executor_invocations"]["status"] == "pending"
    assert StateStore(state_root, "DEM-E07-CODEX-SYN-001").read()["execution_attempts"][-1]["status"] == "running"
    resume_args = _args(state_root, tmp_path / "workspace", "demand", "resume", "DEM-E07-CODEX-SYN-001")
    assert bach.command_resume(resume_args, state_root) == 3
    assert len(children) == 1


def test_uncertain_nonzero_exit_resume_never_reinvokes_codex(tmp_path, monkeypatch):
    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    calls = []
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: (calls.append(args), _Child(7))[1])
    run_args = _args(state_root, tmp_path / "workspace", "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    assert bach.command_run(run_args, state_root, confirm_fn=lambda _: True) == 4
    resume_args = _args(state_root, tmp_path / "workspace", "demand", "resume", "DEM-E07-CODEX-SYN-001")
    assert bach.command_resume(resume_args, state_root) == 3
    assert len(calls) == 1


def test_interrupted_invocation_is_persisted_uncertain_and_not_repeated(tmp_path, monkeypatch):
    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    child = _Child(interrupt=True)
    calls = []
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: (calls.append(args), child)[1])
    run_args = _args(state_root, tmp_path / "workspace", "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    assert bach.command_run(run_args, state_root, confirm_fn=lambda _: True) == 4
    record = json.loads((state_root / "runs" / "DEM-E07-CODEX-SYN-001.json").read_text())
    assert record["phase"] == "interrupted"
    assert record["external_outcome"] == "uncertain"
    resume_args = _args(state_root, tmp_path / "workspace", "demand", "resume", "DEM-E07-CODEX-SYN-001")
    assert bach.command_resume(resume_args, state_root) == 3
    assert len(calls) == 1


def test_sigterm_at_incremental_run_entry_is_bounded_and_records_uncertain_state(tmp_path, monkeypatch):
    state_root, _ = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)

    class TerminatedChild(_Child):
        def __init__(self):
            super().__init__(return_code=0)
            self.first_wait = True

        def wait(self, timeout=None):
            if self.first_wait:
                self.first_wait = False
                self.interrupt = True
                raise bach.ExecutionInterrupted(signal.SIGTERM)
            return self.return_code

    child = TerminatedChild()
    calls = []
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: (calls.append(args), child)[1])
    run_args = _args(state_root, tmp_path / "workspace", "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    assert bach.command_run(run_args, state_root, confirm_fn=lambda _: True) == 4
    record = json.loads((state_root / "runs" / "DEM-E07-CODEX-SYN-001.json").read_text())
    assert record["phase"] == "interrupted"
    assert record["interruption_signal"] == "SIGTERM"
    assert record["external_outcome"] == "uncertain"
    resume_args = _args(state_root, tmp_path / "workspace", "demand", "resume", "DEM-E07-CODEX-SYN-001")
    assert bach.command_resume(resume_args, state_root) == 3
    assert len(calls) == 1


def test_clean_exit_resume_collects_once_validate_and_human_review_replay(tmp_path, monkeypatch, capsys):
    state_root, workspace = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    child_calls = []

    def simulated_executor(argv, **kwargs):
        child_calls.append(argv)
        source = workspace / "Program.cs"
        source.write_text(source.read_text().replace("request.Quantity == 0", "request.Quantity <= 0"))
        return _Child(0)

    monkeypatch.setattr(bach.subprocess, "Popen", simulated_executor)
    run_args = _args(state_root, workspace, "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    assert bach.command_run(run_args, state_root, confirm_fn=lambda _: True) == 0
    resume_args = _args(state_root, workspace, "demand", "resume", "DEM-E07-CODEX-SYN-001")
    assert bach.command_resume(resume_args, state_root) == 0
    assert bach.command_resume(resume_args, state_root) == 0
    validate_args = _args(state_root, workspace, "demand", "validate", "DEM-E07-CODEX-SYN-001")
    assert bach.command_validate(validate_args, state_root) == 0
    review_args = _args(state_root, workspace, "demand", "review", "DEM-E07-CODEX-SYN-001")
    digest_line = json.loads((state_root / "runs" / "DEM-E07-CODEX-SYN-001.json").read_text())["artifact_manifest"]
    from adapters.codex.adapter import canonical_digest
    assert bach.command_review(review_args, state_root, input_fn=lambda prompt: f"ACCEPT {canonical_digest(digest_line)}") == 0
    state = StateStore(state_root, "DEM-E07-CODEX-SYN-001").read()
    assert state["status"] == "completed"
    assert len(state["execution_attempts"]) == 1
    assert len(child_calls) == 1


def test_artifact_tampering_after_collection_blocks_validation_and_review(tmp_path, monkeypatch):
    from adapters.generic.adapter import AdapterError

    state_root, workspace = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)

    def simulated_executor(argv, **kwargs):
        source = workspace / "Program.cs"
        source.write_text(source.read_text().replace("request.Quantity == 0", "request.Quantity <= 0"))
        return _Child(0)

    monkeypatch.setattr(bach.subprocess, "Popen", simulated_executor)
    run_args = _args(state_root, workspace, "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    assert bach.command_run(run_args, state_root, confirm_fn=lambda _: True) == 0
    resume_args = _args(state_root, workspace, "demand", "resume", "DEM-E07-CODEX-SYN-001")
    assert bach.command_resume(resume_args, state_root) == 0
    output = workspace / "Program.cs"
    output.write_text(output.read_text() + "\n// unauthorized post-collection change\n")
    validate_args = _args(state_root, workspace, "demand", "validate", "DEM-E07-CODEX-SYN-001")
    with pytest.raises(bach.CliError, match="artifact digest changed"):
        bach.command_validate(validate_args, state_root)
    review_args = _args(state_root, workspace, "demand", "review", "DEM-E07-CODEX-SYN-001")
    with pytest.raises((AdapterError, bach.CliError)):
        bach.command_review(review_args, state_root, input_fn=lambda _: "")
    assert StateStore(state_root, "DEM-E07-CODEX-SYN-001").read()["status"] == "awaiting_acceptance"


def test_workspace_substitution_and_extra_file_block_collection(tmp_path, monkeypatch):
    state_root, workspace = _prepare(tmp_path, monkeypatch)
    _mock_executor(monkeypatch)
    monkeypatch.setattr(bach.subprocess, "Popen", lambda *args, **kwargs: _Child(0))
    run_args = _args(state_root, workspace, "demand", "run", "DEM-E07-CODEX-SYN-001", "--executor", "codex")
    assert bach.command_run(run_args, state_root, confirm_fn=lambda _: True) == 0
    (workspace / "unexpected.txt").write_text("synthetic extra", encoding="utf-8")
    resume_args = _args(state_root, workspace, "demand", "resume", "DEM-E07-CODEX-SYN-001")
    with pytest.raises(bach.CliError, match="inventory changed"):
        bach.command_resume(resume_args, state_root)


def test_cli_help_and_command_error_are_actionable(capsys):
    with pytest.raises(SystemExit) as help_exit:
        bach.main(["--help"])
    assert help_exit.value.code == 0
    help_output = capsys.readouterr().out
    assert "demand" in help_output and "executor" in help_output
    assert bach.main(["demand", "prepare", "--workspace", "/nonexistent-parent/work", "--assurance", "assisted", "--strategy", "direct"]) == 3
    assert "ERROR:" in capsys.readouterr().err

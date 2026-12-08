"""Minimal local CLI for the Assisted, Direct Codex-first increment.

The CLI composes accepted components. It does not authenticate the operator or
technically enforce provider-side context boundaries.
"""

from __future__ import annotations

import argparse
import difflib
import fcntl
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
for _location in (ROOT, ROOT / "scripts", ROOT / "scripts" / "validation"):
    if str(_location) not in sys.path:
        sys.path.insert(0, str(_location))

from adapters.codex.adapter import (  # noqa: E402
    CodexAdapterError,
    CodexNativeAdapter,
    canonical_digest,
    file_sha256,
)
from adapters.generic.adapter import (  # noqa: E402
    AdapterError,
    ContextConfiguration,
    GenericAdapter,
)
from state import AuthorizationUnavailable, StateError, StateStore  # noqa: E402


FIXTURE_DESCRIPTOR = ROOT / "tests" / "fixtures" / "e0.7" / "codex-demand.json"
def default_state_root() -> Path:
    """Prefer Brini state while continuing to use existing Bach state in place."""
    home = Path.home()
    brini_root = home / ".local" / "state" / "brini" / "e07"
    legacy_root = home / ".local" / "state" / "bach" / "e07"
    if brini_root.exists() or brini_root.is_symlink():
        return brini_root
    if legacy_root.exists():
        return legacy_root
    return brini_root


# Kept for callers that imported the earlier constant. New parser instances
# resolve the default dynamically so a pre-existing Bach store is reused.
DEFAULT_STATE_ROOT = default_state_root()
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_NEGATIVE_GUARD = re.compile(r"request\s*\.\s*Quantity\s*(?:<=\s*0|<\s*1)")


class CliError(RuntimeError):
    """Safe operator-facing CLI error."""


class ExecutionInterrupted(BaseException):
    """Bounded signal handoff while an external Codex process may be active."""

    def __init__(self, signum: int) -> None:
        self.signum = signum


def _private_directory(path: Path, *, create: bool = True) -> Path:
    existed = True
    try:
        if stat.S_ISLNK(path.lstat().st_mode):
            raise CliError("state directory path must not be a symlink")
    except FileNotFoundError:
        existed = False
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not existed:
            os.chmod(path, 0o700)
    resolved = path.resolve(strict=True)
    info = resolved.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise CliError("state directory must be an owner-controlled directory with mode 0700 or stricter")
    return resolved


def _atomic_json(path: Path, value: dict[str, Any], *, exclusive: bool = False) -> None:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    if exclusive:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            raise CliError("demand metadata already exists; choose a new demand identity") from None
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        return
    parent = path.parent.resolve(strict=True)
    if path.parent.resolve(strict=True) != parent:
        raise CliError("state metadata parent changed unexpectedly")
    fd, temporary_name = tempfile.mkstemp(prefix=".bach-e07-", suffix=".tmp", dir=parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        finally:
            raise CliError("state metadata update failed; inspect the journal before continuing") from None


@contextmanager
def _demand_lock(runs_dir: Path, demand_id: str) -> Iterator[None]:
    path = runs_dir / f".{demand_id}.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise CliError("demand coordination lock is not a private regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _load_descriptor(path: Path = FIXTURE_DESCRIPTOR) -> dict[str, Any]:
    resolved = path.resolve(strict=True)
    try:
        resolved.relative_to(ROOT)
    except ValueError:
        raise CliError("only repository-contained synthetic demand descriptors are supported") from None
    try:
        value = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise CliError("synthetic demand descriptor is unreadable or invalid") from None
    if not isinstance(value, dict) or value.get("fixture_version") != "1.0.0":
        raise CliError("synthetic demand descriptor version is unsupported")
    return value


def _load_run(state_root: Path, demand_id: str) -> tuple[Path, dict[str, Any]]:
    if not _ID.fullmatch(demand_id):
        raise CliError("demand identifier is invalid")
    runs_dir = _private_directory(state_root / "runs", create=False)
    path = runs_dir / f"{demand_id}.json"
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CliError("demand metadata is not a private regular file")
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CliError("demand is not prepared; run `demand prepare` first") from None
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise CliError("demand metadata is unreadable; preserve the journal and request human reconciliation") from None
    if record.get("demand_id") != demand_id or record.get("descriptor_sha256") != file_sha256(FIXTURE_DESCRIPTOR):
        raise CliError("demand identity or approved fixture changed; this run is blocked")
    return path, record


def _workspace_snapshot(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for current, directories, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in list(directories):
            item = base / name
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise CliError("workspace contains a symlink or non-directory entry")
        for name in files:
            item = base / name
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise CliError("workspace contains a symlink, hard link, or non-regular file")
            relative = item.relative_to(root).as_posix()
            result[relative] = file_sha256(item)
    return dict(sorted(result.items()))


def _workspace_path(record: dict[str, Any]) -> Path:
    path = Path(record["workspace"])
    try:
        info = path.lstat()
    except OSError:
        raise CliError("prepared workspace is missing; preserve state and request human reconciliation") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise CliError("prepared workspace is not an owner-controlled private directory")
    resolved = path.resolve(strict=True)
    if str(resolved) != record["workspace"]:
        raise CliError("prepared workspace path was substituted; execution is blocked")
    return resolved


def _build_context_config(descriptor: dict[str, Any], workspace: Path) -> ContextConfiguration:
    import yaml

    context_data = descriptor["context"]
    sources = [dict(item) for item in context_data["sources"]]
    policy = {
        "policy_version": "1.0.0",
        "project_id": descriptor["demand"]["project_id"],
        "revision": context_data["policy_revision"],
        "classifications": {"public": "allow", "restricted": "deny"},
        "mandatory_prohibitions": ["restricted"],
        "allowed_skills": ["software-engineering", "requirements-analysis"],
        "denied_sources": [],
        "exceptions": [],
        "sources": sources,
    }
    catalog_path = (ROOT / context_data["skill_catalog"]).resolve(strict=True)
    catalog = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    source_ids = [item["source_id"] for item in sources]
    return ContextConfiguration(
        policy=policy,
        trusted_roots={"project": workspace, "skills": ROOT / "skills"},
        skill_catalog=catalog,
        project_skill_ids=["software-engineering", "requirements-analysis"],
        required_skill_ids=["software-engineering"],
        project_context_paths=[item["path"] for item in sources if item["kind"] == "project"],
        agent_permissions={"skills": ["software-engineering", "requirements-analysis"], "sources": source_ids},
        task_permissions={"skills": ["software-engineering", "requirements-analysis"], "sources": source_ids},
    )


def _make_package(descriptor: dict[str, Any], workspace: Path):
    context = _build_context_config(descriptor, workspace)
    package = GenericAdapter().prepare(
        demand=descriptor["demand"], task=descriptor["task"],
        execution_id="EXEC-E07-CODEX-SYN-001", library_revision=descriptor["demand"]["library_revision"],
        workspace_root=workspace, context=context, created_at="2026-12-06T00:00:00Z",
    )
    return package, context


def _assert_package_binding(record: dict[str, Any], package: Any) -> None:
    if (record.get("package_context_sha256") != package.context_sha256
            or record.get("package_policy_sha256") != package.policy_sha256
            or record.get("package_configuration_sha256") != package.configuration_sha256):
        raise CliError("prepared context, policy, or permissions changed; stop for a new human review")


def _context_payload(
    package: Any,
    context: ContextConfiguration,
    adapter: CodexNativeAdapter,
    workspace_snapshot: dict[str, str],
) -> tuple[str, dict[str, Any]]:
    prompt = adapter.build_prompt(package)
    project_ids = [item["source_id"] for item in context.policy["sources"] if item["kind"] == "project"]
    workspace_context = GenericAdapter()._resolve(context, (), project_ids)
    policy_sources = {item["source_id"]: item for item in context.policy["sources"]}
    workspace_sources = []
    for item in workspace_context.manifest["sources"]:
        policy_item = policy_sources[item["source_id"]]
        if workspace_snapshot.get(policy_item["path"]) != item["sha256"]:
            raise CliError("workspace content changed while the context manifest was being resolved")
        workspace_sources.append({
            "source_id": item["source_id"], "root_id": policy_item["root_id"], "path": policy_item["path"],
            "sha256": item["sha256"], "bytes": item["size_bytes"],
            "role": "expected_artifact" if policy_item["path"] in package.task["expected_artifacts"] else "workspace_context",
        })
    selected_ids = {item["source_id"] for item in package.context.manifest["sources"]}
    workspace_contents = dict(workspace_context.contents)
    additions = []
    for item in workspace_sources:
        if item["source_id"] in selected_ids:
            continue
        try:
            decoded = workspace_contents[item["source_id"]].decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise CliError("authorized workspace context is not UTF-8 and cannot be presented safely") from None
        additions.append(
            f"--- WORKSPACE SOURCE {item['source_id']} ({item['root_id']}:{item['path']}; sha256={item['sha256']}) ---\n{decoded}"
        )
    if additions:
        prompt += "\n\nAdditional resolver-authorized workspace files:\n\n" + "\n\n".join(additions)
    return prompt, {
        "context_sha256": package.context_sha256,
        "policy_sha256": package.policy_sha256,
        "configuration_sha256": package.configuration_sha256,
        "selected_sources": package.context.manifest["sources"],
        "workspace_files_available_to_native_executor": workspace_sources,
        "provider_transfer": "not authorized by implementation phase; each exact transfer requires separate human approval",
    }


def _render_context(package: Any, prompt: str, payload: dict[str, Any], profile: Any, config: dict[str, Any], workspace_snapshot: dict[str, str], digest: str) -> None:
    print("ASSISTED DIRECT CONTEXT REVIEW — LOCAL DISPLAY ONLY")
    print(json.dumps({
        "demand_id": package.demand["demand_id"], "execution_id": package.execution["execution_id"],
        "destination": "OpenAI", "executor_profile": profile.as_dict(), "native_configuration": config,
        "package": payload, "workspace_manifest_sha256": canonical_digest(workspace_snapshot),
        "workspace_files": workspace_snapshot, "authorization_sha256": digest,
        "resolved_source_bytes": sum(len(content) for _, content in package.context.contents),
        "workspace_file_bytes": sum((package.workspace_root / path).stat().st_size for path in workspace_snapshot),
    }, ensure_ascii=False, sort_keys=True, indent=2))
    print("\n--- EXACT HANDOFF TEXT (not persisted by the CLI) ---\n")
    print(prompt)


def _load_state_store(state_root: Path, demand_id: str) -> StateStore:
    root = _private_directory(state_root)
    return StateStore(root, demand_id)


def command_prepare(args: argparse.Namespace, state_root: Path) -> int:
    requested_fixture = Path(args.fixture).expanduser()
    try:
        resolved_fixture = requested_fixture.resolve(strict=True)
        approved_fixture = FIXTURE_DESCRIPTOR.resolve(strict=True)
    except OSError:
        raise CliError("the approved synthetic demand fixture is unavailable") from None
    if resolved_fixture != approved_fixture:
        raise CliError("this reference increment accepts only its approved synthetic demand fixture")
    descriptor = _load_descriptor(resolved_fixture)
    demand_id = args.id or descriptor["demand"]["demand_id"]
    if demand_id != descriptor["demand"]["demand_id"]:
        raise CliError("this reference increment accepts only the declared synthetic demand identity")
    if args.assurance != "assisted" or args.strategy != "direct":
        raise CliError("only explicit Assisted assurance and Direct strategy are supported; Enforced is unavailable")
    workspace = Path(args.workspace).expanduser()
    if workspace.exists() or workspace.is_symlink():
        raise CliError("workspace path already exists; use a new disposable path")
    workspace_parent = workspace.parent.resolve(strict=True)
    workspace = workspace_parent / workspace.name
    try:
        workspace.relative_to(ROOT)
        raise CliError("synthetic workspace must be outside the repository")
    except ValueError:
        pass
    fixture = (ROOT / descriptor["workspace_fixture"]).resolve(strict=True)
    shutil.copytree(fixture, workspace, symlinks=False)
    os.chmod(workspace, 0o700)
    baseline = _workspace_snapshot(workspace)
    _private_directory(state_root)
    runs_dir = _private_directory(state_root / "runs")
    record = {
        "record_version": 1, "demand_id": demand_id, "task_id": descriptor["task"]["task_id"],
        "execution_id": "EXEC-E07-CODEX-SYN-001", "assurance_mode": "assisted", "strategy": "direct",
        "workspace": str(workspace), "fixture_path": str(fixture), "descriptor_sha256": file_sha256(FIXTURE_DESCRIPTOR),
        "workspace_baseline": baseline, "workspace_baseline_sha256": canonical_digest(baseline),
        "phase": "prepared", "invocation_count": 0, "metrics": {
            "executor_invocations": {
                "value": 0, "unit": "count", "provenance": "observed-successful-Popen-child-creations",
                "status": "known",
            },
            "context_bytes": {"provenance": "measured-after-context-resolution"},
            "input_tokens": {"provenance": "unavailable"}, "output_tokens": {"provenance": "unavailable"},
            "cached_tokens": {"provenance": "unavailable"}, "cost": {"provenance": "unavailable"},
            "executor_duration_ms": {"provenance": "unavailable-until-a-supervised-invocation"},
            "human_interventions": {"provenance": "reported-by-operator"},
        },
    }
    metadata_path = runs_dir / f"{demand_id}.json"
    with _demand_lock(runs_dir, demand_id):
        _atomic_json(metadata_path, record, exclusive=True)
    print(f"Prepared synthetic Assisted Direct demand {demand_id}.")
    print(f"Workspace: {workspace}")
    print(f"Persistent state root: {_private_directory(state_root)}")
    print("No StateStore lifecycle event was created, no provider was invoked, and no context was transferred.")
    return 0


def _current_context(args: argparse.Namespace, state_root: Path):
    meta_path, record = _load_run(state_root, args.id)
    workspace = _workspace_path(record)
    descriptor = _load_descriptor()
    package, context = _make_package(descriptor, workspace)
    current_snapshot = _workspace_snapshot(workspace)
    declared_workspace_paths = {
        item["path"] for item in context.policy["sources"] if item["kind"] == "project"
    }
    if set(current_snapshot) != declared_workspace_paths:
        raise CliError("workspace contains files outside the explicit context and artifact allowlist")
    if set(current_snapshot) != set(record["workspace_baseline"]):
        raise CliError("workspace file inventory changed; review the exact manifest before any executor action")
    adapter = CodexNativeAdapter()
    profile = adapter.inspect()
    native_config = adapter.effective_configuration_snapshot(workspace, profile)
    prompt, payload = _context_payload(package, context, adapter, current_snapshot)
    digest = adapter.authorization_digest(package, profile, native_config, prompt + canonical_digest(current_snapshot))
    return meta_path, record, descriptor, workspace, package, context, adapter, profile, native_config, prompt, payload, current_snapshot, digest


def command_context(args: argparse.Namespace, state_root: Path) -> int:
    (_, _, _, _, package, context, _, profile, native_config, prompt, payload, snapshot, digest) = _current_context(args, state_root)
    _render_context(package, prompt, payload, profile, native_config, snapshot, digest)
    if not profile.supported:
        print("BLOCKED: required Codex interactive supervision options were not verified.")
    if native_config["unsupported_native_context"]:
        print("BLOCKED: unsupported or unreviewed native context sources are configured.")
    print("Local display only. This command performs no provider invocation or transfer.")
    return 0


def _confirm_transfer(digest: str, input_fn=input) -> bool:
    print(f"Exact authorization digest: {digest}")
    print("This will transfer the displayed synthetic package to OpenAI through Codex.")
    return input_fn(f"Type TRANSFER TO OPENAI AND RUN CODEX {digest}: ").strip() == f"TRANSFER TO OPENAI AND RUN CODEX {digest}"


def command_run(args: argparse.Namespace, state_root: Path, *, confirm_fn=_confirm_transfer) -> int:
    runs_dir = _private_directory(state_root / "runs", create=False)
    with _demand_lock(runs_dir, args.id):
        _, prior_record = _load_run(state_root, args.id)
        if prior_record["phase"] not in {"prepared", "changes_requested", "spawn_failed"}:
            raise CliError("this demand is not at a safe invocation boundary; use `demand resume` or human reconciliation")
        (meta_path, record, descriptor, workspace, package, context, adapter, profile,
         native_config, prompt, payload, snapshot, digest) = _current_context(args, state_root)
        if not profile.supported or native_config["unsupported_native_context"]:
            raise CliError("Codex supervision or effective context is unsupported; invocation is blocked")
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise CliError("Codex invocation requires an interactive terminal; no process was started")
        _render_context(package, prompt, payload, profile, native_config, snapshot, digest)
        if not confirm_fn(digest):
            print("Transfer declined; no StateStore event or executor process was created.")
            return 3
        # The confirmation prompt can remain open while files or executor
        # configuration change. Recompute every bound input immediately before
        # changing state or starting the native process.
        refreshed = _current_context(args, state_root)
        if refreshed[-1] != digest:
            raise CliError("package, executor, workspace, or configuration changed after confirmation; authorization is invalid")
        (meta_path, record, descriptor, workspace, package, context, adapter, profile,
         native_config, prompt, payload, snapshot, digest) = refreshed
        store = _load_state_store(state_root, args.id)
        state_view = store.read_mode_aware()
        existing_state = state_view.get("state") if state_view else None
        if state_view and state_view.get("read_only"):
            raise CliError("legacy or unclassified journal is read-only; no executor action is permitted")
        if existing_state and existing_state.get("execution_attempts") and existing_state["execution_attempts"][-1]["status"] == "running":
            raise CliError("journal already has a running attempt; external outcome is uncertain and will not be repeated")
        is_retry = bool(existing_state and existing_state.get("status") in {"changes_requested", "blocked"})
        if is_retry and not args.retry:
            raise CliError("retry requires explicit --retry after human review and a fresh digest-bound confirmation")
        if args.retry and not is_retry:
            raise CliError("--retry is accepted only after a known failed or human-rejected attempt")
        if record["phase"] == "prepared" and snapshot != record["workspace_baseline"]:
            raise CliError("workspace changed after preparation; create a new demand or complete an explicitly reviewed retry")
        if record["phase"] not in {"prepared", "changes_requested", "spawn_failed"}:
            raise CliError("this demand is not at a safe invocation boundary; use `demand resume` or human reconciliation")
        if is_retry:
            record["workspace_baseline"] = snapshot
            record["workspace_baseline_sha256"] = canonical_digest(snapshot)
        GenericAdapter().start_or_resume(
            store=store, package=package, supervisor_ref="assisted-cli-confirmation:" + digest,
            assurance_mode="assisted", retry=args.retry,
        )
        record.update({
            "phase": "invocation_armed", "authorization_sha256": digest,
            "package_context_sha256": package.context_sha256,
            "package_policy_sha256": package.policy_sha256,
            "package_configuration_sha256": package.configuration_sha256,
            "executor_profile": profile.as_dict(), "native_configuration_sha256": native_config["sha256"],
            "workspace_manifest_sha256": canonical_digest(snapshot),
            "metrics": {**record["metrics"], "locally_prepared_context_bytes": {
                "value": len(prompt.encode("utf-8")) + sum((workspace / name).stat().st_size for name in snapshot),
                "unit": "bytes", "provenance": "measured-local-package-and-workspace-manifest",
            }},
        })
        record["metrics"] = {
            **record["metrics"],
            "executor_invocations": {
                "value": None, "unit": "count", "provenance": "pending-process-creation; journal phase is authoritative",
                "status": "pending",
            },
        }
        _atomic_json(meta_path, record)
        argv = adapter.invocation_argv(profile, workspace, prompt)
        try:
            immediate = _current_context(args, state_root)
        except (CliError, AdapterError, CodexAdapterError):
            immediate = None
        if immediate is None or immediate[-1] != digest:
            GenericAdapter().record_attempt_failure(store=store, package=package, outcome="blocked")
            record["phase"] = "spawn_failed"
            record["external_outcome"] = "no_process_created; authorization inputs changed before launch"
            record["metrics"] = {**record["metrics"], "executor_invocations": {
                "value": record["invocation_count"], "unit": "count",
                "provenance": "observed-successful-Popen-child-creations", "status": "known",
            }}
            _atomic_json(meta_path, record)
            raise CliError("authorization inputs changed before Codex launch; no process was started")
        child: subprocess.Popen[Any] | None = None
        process_started = time.monotonic()
        previous_handlers: dict[int, Any] = {}

        def interrupt_handler(signum: int, _frame: Any) -> None:
            raise ExecutionInterrupted(signum)

        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, interrupt_handler)
        try:
            child = subprocess.Popen(
                argv, cwd=workspace, env=adapter.sanitized_environment(include_auth=True),
                stdin=None, stdout=None, stderr=None, close_fds=True,
            )
            # Count only a process that Popen actually created. A final
            # authorization mismatch or an OS-level spawn failure is not an
            # executor invocation.
            record["invocation_count"] += 1
            record["metrics"] = {**record["metrics"], "executor_invocations": {
                "value": record["invocation_count"], "unit": "count",
                "provenance": "observed-successful-Popen-child-creations", "status": "known",
            }}
            record["phase"] = "process_running"
            record["child_pid"] = child.pid
            _atomic_json(meta_path, record)
            print("Starting one interactive Codex session. Use native approval prompts; do not delegate.")
            return_code = child.wait()
        except (KeyboardInterrupt, ExecutionInterrupted) as interrupted:
            signum = interrupted.signum if isinstance(interrupted, ExecutionInterrupted) else signal.SIGINT
            record["phase"] = "interrupted"
            record["external_outcome"] = "uncertain"
            record["interruption_signal"] = signal.Signals(signum).name
            _atomic_json(meta_path, record)
            if child is not None and child.poll() is None:
                try:
                    child.send_signal(signum)
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    try:
                        child.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=1)
                except OSError:
                    pass
            print("Interrupted. The journal and workspace are preserved; outcome is uncertain. Do not rerun automatically.")
            return 4
        except OSError:
            record["phase"] = "spawn_failed"
            record["external_outcome"] = "no_process_created"
            record["metrics"] = {**record["metrics"], "executor_invocations": {
                "value": record["invocation_count"], "unit": "count",
                "provenance": "observed-successful-Popen-child-creations", "status": "known",
            }}
            _atomic_json(meta_path, record)
            GenericAdapter().record_attempt_failure(store=store, package=package, outcome="blocked")
            raise CliError("Codex process could not be started; no child process was created; state requires supervised retry") from None
        except CliError:
            # A child exists but its running metadata could not be committed.
            # Terminate it on a bounded best-effort basis and retain the armed
            # journal state so later invocations fail closed.
            if child is not None and child.poll() is None:
                try:
                    child.send_signal(signal.SIGINT)
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    try:
                        child.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=1)
                except OSError:
                    pass
            raise
        finally:
            for signum, previous in previous_handlers.items():
                signal.signal(signum, previous)
        duration = max(0, int((time.monotonic() - process_started) * 1000))
        record.pop("child_pid", None)
        record["process_exit_code"] = return_code
        if return_code == 0:
            record["phase"] = "process_exited_zero"
            record["external_outcome"] = "process-exited; artifact result still requires local validation"
        else:
            record["phase"] = "outcome_uncertain"
            record["external_outcome"] = "uncertain-after-nonzero-exit"
        record["metrics"] = {**record["metrics"], "executor_duration_ms": {"value": duration, "unit": "milliseconds", "provenance": "measured-monotonic-process-lifetime"}}
        _atomic_json(meta_path, record)
        if return_code != 0:
            print("Codex exited nonzero. External outcome is uncertain; no automatic retry or lifecycle completion was recorded.")
            return 4
        print("Codex session exited. Run `demand resume`; this does not declare task success or completion.")
        return 0


def _validate_fixture_artifact(descriptor: dict[str, Any], workspace: Path, current: dict[str, str], baseline: dict[str, str]) -> dict[str, Any]:
    artifact = descriptor["synthetic_validation"]["expected_artifact"]
    allowed_changes = {artifact}
    if set(current) != set(baseline) or any(current[name] != baseline[name] for name in set(baseline) - allowed_changes):
        return {"status": "failed", "tests_passed": 0, "tests_failed": 1}
    try:
        content = (workspace / artifact).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {"status": "failed", "tests_passed": 0, "tests_failed": 1}
    if not _NEGATIVE_GUARD.search(content):
        return {"status": "failed", "tests_passed": 0, "tests_failed": 1}
    return {"status": "passed", "tests_passed": 1, "tests_failed": 0}


def command_resume(args: argparse.Namespace, state_root: Path) -> int:
    runs_dir = _private_directory(state_root / "runs", create=False)
    with _demand_lock(runs_dir, args.id):
        meta_path, record = _load_run(state_root, args.id)
        if record["phase"] in {"invocation_armed", "process_running", "interrupted", "outcome_uncertain"}:
            print("BLOCKED: external outcome is uncertain. Preserve journal/workspace and reconcile with a human; Codex will not be invoked again.")
            return 3
        if record["phase"] != "process_exited_zero":
            if record["phase"] == "collected":
                print("Artifacts are already collected. Use `demand validate` or `demand review`.")
                return 0
            raise CliError("no known successful Codex process is available for local collection")
        descriptor = _load_descriptor()
        workspace = _workspace_path(record)
        current = _workspace_snapshot(workspace)
        baseline = record["workspace_baseline"]
        if set(current) != set(baseline):
            raise CliError("workspace file inventory changed outside the declared output; collection blocked")
        package, context = _make_package(descriptor, workspace)
        _assert_package_binding(record, package)
        validation = _validate_fixture_artifact(descriptor, workspace, current, baseline)
        store = _load_state_store(state_root, args.id)
        if validation["status"] == "passed":
            summary = "Synthetic output collected after a clean Codex process exit; HTTP behavior remains unverified."
        else:
            summary = "Synthetic output collected for human review; deterministic local check failed."
        collection = GenericAdapter().collect(
            store=store, package=package, context=context,
            candidate_artifact_paths=descriptor["task"]["expected_artifacts"], summary=summary,
            validation=validation,
            blockers=("deterministic synthetic output check failed",) if validation["status"] == "failed" else (),
        )
        record["phase"] = "collected"
        record["collected_result_sha256"] = collection.result_sha256
        record["artifact_manifest"] = list(collection.artifact_manifest)
        record["validation"] = validation
        _atomic_json(meta_path, record)
        print(f"Collected declared artifact(s); state is {collection.state['status']}.")
        print(json.dumps({"result_sha256": collection.result_sha256, "artifacts": list(collection.artifact_manifest), "validation": validation}, indent=2, sort_keys=True))
        return 0 if validation["status"] == "passed" else 4


def command_validate(args: argparse.Namespace, state_root: Path) -> int:
    _, record = _load_run(state_root, args.id)
    if record["phase"] != "collected":
        raise CliError("no collected result exists; run `demand resume` after a known clean executor exit")
    descriptor = _load_descriptor()
    workspace = _workspace_path(record)
    current = _workspace_snapshot(workspace)
    baseline = record["workspace_baseline"]
    artifacts = record.get("artifact_manifest", [])
    artifact_hashes = {item["path"]: item["sha256"] for item in artifacts}
    if set(current) != set(baseline) or any(current[name] != baseline[name] for name in set(baseline) - set(artifact_hashes)):
        raise CliError("workspace changed after collection; validation and human review are blocked")
    if any(current.get(path) != digest for path, digest in artifact_hashes.items()):
        raise CliError("collected artifact digest changed; validation and human review are blocked")
    validation = _validate_fixture_artifact(descriptor, workspace, current, baseline)
    if validation != record.get("validation"):
        raise CliError("current deterministic validation differs from the collected result")
    print(json.dumps(validation, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if validation.get("status") == "passed" else 4


def command_review(args: argparse.Namespace, state_root: Path, *, input_fn=input) -> int:
    runs_dir = _private_directory(state_root / "runs", create=False)
    with _demand_lock(runs_dir, args.id):
        meta_path, record = _load_run(state_root, args.id)
        if record["phase"] != "collected":
            raise CliError("human review requires a collected result")
        descriptor = _load_descriptor()
        workspace = _workspace_path(record)
        package, context = _make_package(descriptor, workspace)
        _assert_package_binding(record, package)
        store = _load_state_store(state_root, args.id)
        validation = record["validation"]
        collection = GenericAdapter().collect(
            store=store, package=package, context=context,
            candidate_artifact_paths=descriptor["task"]["expected_artifacts"],
            summary=("Synthetic output collected after a clean Codex process exit; HTTP behavior remains unverified."
                     if validation["status"] == "passed" else "Synthetic output collected for human review; deterministic local check failed."),
            validation=validation,
            blockers=("deterministic synthetic output check failed",) if validation["status"] == "failed" else (),
        )
        fixture_source = Path(record["fixture_path"]) / "Program.cs"
        output = workspace / "Program.cs"
        before = fixture_source.read_text(encoding="utf-8").splitlines(keepends=True)
        after = output.read_text(encoding="utf-8").splitlines(keepends=True)
        print("--- Synthetic artifact review diff ---")
        print("".join(difflib.unified_diff(before, after, fromfile="baseline/Program.cs", tofile="workspace/Program.cs")))
        manifest_digest = canonical_digest(list(collection.artifact_manifest))
        print(json.dumps({"result_sha256": collection.result_sha256, "artifact_manifest_sha256": manifest_digest, "validation": validation, "state": collection.state["status"]}, indent=2, sort_keys=True))
        decision = input_fn(f"Type ACCEPT {manifest_digest} or REJECT {manifest_digest}: ").strip()
        accepted = decision == f"ACCEPT {manifest_digest}" and validation.get("status") == "passed"
        rejected = decision == f"REJECT {manifest_digest}"
        if not accepted and not rejected:
            print("No matching review decision; journal remains awaiting_acceptance.")
            return 3
        state = GenericAdapter().review_completion(
            store=store, package=package, collection=collection, context=context,
            supervisor_ref="assisted-cli-human-review:" + manifest_digest, accepted=accepted,
        )
        record["phase"] = "reviewed" if accepted else "changes_requested"
        record["review_decision"] = "accepted" if accepted else "rejected"
        record["review_manifest_sha256"] = manifest_digest
        _atomic_json(meta_path, record)
        print(f"Procedural human review recorded: {state['status']} (Assisted; not authenticated authority).")
        return 0 if accepted else 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="brini", description="Vendor-agnostic AI engineering framework — supervised local CLI.")
    parser.add_argument("--state-root", type=Path, default=default_state_root(), help="private persistent state directory (prefers ~/.local/state/brini/e07; reuses existing ~/.local/state/bach/e07)")
    commands = parser.add_subparsers(dest="group", required=True)
    executor = commands.add_parser("executor", help="inspect a locally installed executor without invoking a model")
    executor_sub = executor.add_subparsers(dest="executor_action", required=True)
    inspect = executor_sub.add_parser("inspect", help="inspect executable identity and locally exposed capabilities")
    inspect.add_argument("executor", choices=["codex"])
    inspect.add_argument("--json", action="store_true")
    demand = commands.add_parser("demand", help="prepare and supervise one synthetic demand")
    demand_sub = demand.add_subparsers(dest="demand_action", required=True)
    prepare = demand_sub.add_parser("prepare", help="copy the synthetic fixture and persist local demand metadata")
    prepare.add_argument("--id")
    prepare.add_argument("--fixture", type=Path, default=FIXTURE_DESCRIPTOR)
    prepare.add_argument("--workspace", type=Path, required=True)
    prepare.add_argument("--assurance", choices=["assisted", "enforced"], required=True)
    prepare.add_argument("--strategy", choices=["direct", "focused", "orchestrated"], required=True)
    for action, help_text in (("context", "display exact locally selected package and transfer digest"), ("validate", "show deterministic local validation"), ("resume", "continue only known safe local work"), ("review", "present artifacts for human review")):
        item = demand_sub.add_parser(action, help=help_text)
        item.add_argument("id")
    run = demand_sub.add_parser("run", help="request exact digest-bound approval and start one interactive Codex session")
    run.add_argument("id")
    run.add_argument("--executor", choices=["codex"], required=True)
    run.add_argument("--retry", action="store_true", help="explicitly request a supervised retry after known review/failure state")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        state_root = Path(args.state_root).expanduser()
        if args.group == "executor":
            profile = CodexNativeAdapter().inspect()
            if args.json:
                print(json.dumps(profile.as_dict(), ensure_ascii=False, sort_keys=True, indent=2))
            else:
                print(f"Codex: {profile.executable} ({profile.version})")
                print("Capabilities: " + ", ".join(profile.capabilities))
                print("Supervised profile: " + ("available" if profile.supported else "blocked"))
                for limitation in profile.limitations:
                    print(f"Limitation: {limitation}")
            return 0 if profile.supported else 3
        if args.demand_action == "prepare":
            if args.fixture.resolve(strict=True) != FIXTURE_DESCRIPTOR.resolve(strict=True):
                raise CliError("only the approved synthetic E0.7 descriptor is supported")
            return command_prepare(args, state_root)
        if args.demand_action == "context":
            return command_context(args, state_root)
        if args.demand_action == "run":
            return command_run(args, state_root)
        if args.demand_action == "resume":
            return command_resume(args, state_root)
        if args.demand_action == "validate":
            return command_validate(args, state_root)
        if args.demand_action == "review":
            return command_review(args, state_root)
        raise CliError("unsupported command")
    except (CliError, AdapterError, CodexAdapterError, AuthorizationUnavailable, StateError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())

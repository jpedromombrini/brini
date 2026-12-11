"""Minimal local CLI for the Assisted, Direct Codex-first increment.

The CLI composes accepted components. It does not authenticate the operator or
technically enforce provider-side context boundaries.
"""

from __future__ import annotations

import argparse
import difflib
import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack, contextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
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

# Keep the diagnostic available when runtime dependencies are incomplete.
try:
    from adapters.generic.adapter import (  # noqa: E402
        AdapterError, ContextConfiguration, GenericAdapter,
    )
    from state import (  # noqa: E402
        AuthorizationUnavailable, StateError, StateReducer, StateStore,
    )
    from contracts import ContractRegistry, load_yaml_text  # noqa: E402
except ImportError:
    AdapterError = AuthorizationUnavailable = StateError = None
    ContextConfiguration = GenericAdapter = None
    StateReducer = StateStore = ContractRegistry = load_yaml_text = None
    _RUNTIME_ERRORS = ()
else:
    _RUNTIME_ERRORS = (AdapterError, AuthorizationUnavailable, StateError)

FIXTURE_DESCRIPTOR = ROOT / "tests" / "fixtures" / "e0.7" / "codex-demand.json"
def default_state_root() -> Path:
    """Prefer Brini state while continuing to use existing Bach state in place."""
    home = Path.home()
    brini_root = home / ".local" / "state" / "brini" / "e07"
    legacy_root = home / ".local" / "state" / "bach" / "e07"
    for candidate in (brini_root, legacy_root):
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            # Preserve the candidate so the command can report the access problem.
            pass
        return candidate
    return brini_root


# Kept for callers that imported the earlier constant. New parser instances
# resolve the default dynamically so a pre-existing Bach store is reused.
DEFAULT_STATE_ROOT = default_state_root()
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_NEGATIVE_GUARD = re.compile(r"request\s*\.\s*Quantity\s*(?:<=\s*0|<\s*1)")
_PRIVATE_PATH_PARTS = {".git", ".aws", ".codex", ".venv", ".local", ".bach", "private", "evidence", "qualification", "qualifications", "credentials"}
_MAX_PROJECT_WORKSPACE_FILES = 256
_MAX_PROJECT_WORKSPACE_BYTES = 32 * 1024 * 1024
_MAX_PRIVATE_JSON_BYTES = 4 * 1024 * 1024
_MAX_DERIVED_ARTIFACT_BYTES = 8 * 1024 * 1024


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
    return _load_descriptor_snapshot(path)[0]


def _load_descriptor_snapshot(path: Path) -> tuple[dict[str, Any], Path, str]:
    try:
        requested = Path(path).expanduser()
        if ".." in requested.parts:
            raise CliError("demand descriptor path cannot contain traversal components")
        candidate = requested if requested.is_absolute() else Path.cwd() / requested
        lexical_candidate = Path(os.path.abspath(candidate))
    except OSError:
        raise CliError("demand descriptor is unavailable") from None
    try:
        relative = lexical_candidate.relative_to(ROOT).as_posix()
    except ValueError:
        raise CliError("demand descriptor must be contained in the public project checkout") from None
    descriptor_path = _safe_source_file(relative)
    try:
        def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, item in pairs:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = item
            return result
        descriptor_bytes = _read_safe_project_bytes(relative)
        value = json.loads(descriptor_bytes.decode("utf-8", errors="strict"), object_pairs_hook=unique_pairs)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise CliError("demand descriptor is unreadable or invalid") from None
    except ValueError:
        raise CliError("demand descriptor contains duplicate keys") from None
    if not isinstance(value, dict):
        raise CliError("demand descriptor root must be an object")
    if value.get("fixture_version") == "1.0.0":
        return value, descriptor_path, hashlib.sha256(descriptor_bytes).hexdigest()
    if value.get("demand_format_version") != "1.0.0":
        raise CliError("demand descriptor version is unsupported")
    _validate_project_descriptor(value)
    return value, descriptor_path, hashlib.sha256(descriptor_bytes).hexdigest()


def _relative_project_path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise CliError("descriptor paths must be non-empty POSIX-relative paths")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise CliError("descriptor paths cannot be absolute or contain traversal components")
    if any(part.casefold() in _PRIVATE_PATH_PARTS or part.casefold() in {".env", "auth.json"} for part in path.parts):
        raise CliError("descriptor paths cannot select private state, credentials, or historical evidence")
    normalized = path.as_posix()
    if normalized != value:
        raise CliError("descriptor paths must use canonical relative spelling")
    return normalized


def _validate_project_descriptor(descriptor: dict[str, Any]) -> None:
    required = {"demand_format_version", "demand", "task", "workspace_files", "context", "validation"}
    if not required <= set(descriptor) or set(descriptor) - (required | {"baseline"}):
        raise CliError("project demand descriptor has missing or unsupported fields")
    derived_baseline = descriptor.get("baseline")
    if derived_baseline is not None:
        if not isinstance(derived_baseline, dict) or set(derived_baseline) != {"demand_id", "result_sha256", "artifacts"}:
            raise CliError("derived baseline must identify one prior demand result and its artifacts")
        source_id = derived_baseline.get("demand_id")
        result_sha256 = derived_baseline.get("result_sha256")
        artifacts = derived_baseline.get("artifacts")
        if not isinstance(source_id, str) or not _ID.fullmatch(source_id):
            raise CliError("derived baseline demand identifier is invalid")
        if not isinstance(result_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", result_sha256):
            raise CliError("derived baseline result digest is invalid")
        if not isinstance(artifacts, list) or not artifacts:
            raise CliError("derived baseline must list its collected artifacts explicitly")
        seen_baseline_paths: set[str] = set()
        for artifact in artifacts:
            if not isinstance(artifact, dict) or set(artifact) != {"path", "sha256"}:
                raise CliError("derived baseline artifacts require only a path and SHA-256")
            artifact_path = _relative_project_path(artifact["path"])
            if artifact_path in seen_baseline_paths or not isinstance(artifact["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", artifact["sha256"]):
                raise CliError("derived baseline artifact paths and digests must be unique and valid")
            seen_baseline_paths.add(artifact_path)
    if not isinstance(descriptor["demand"], dict) or not isinstance(descriptor["task"], dict):
        raise CliError("project demand and task must be objects")
    registry = ContractRegistry()
    try:
        registry.validate("demand", descriptor["demand"], "3.0.0")
        registry.validate("task", descriptor["task"], "2.0.0")
    except Exception as exc:
        raise CliError(f"project demand or task contract is invalid: {exc}") from None
    if descriptor["demand"].get("demand_id") != descriptor["task"].get("demand_id"):
        raise CliError("project task demand identity does not match its descriptor")
    files = descriptor["workspace_files"]
    if not isinstance(files, list) or not files or len(files) > _MAX_PROJECT_WORKSPACE_FILES:
        raise CliError("workspace_files must be a non-empty explicit allowlist")
    file_paths: list[str] = []
    for item in files:
        if not isinstance(item, dict) or set(item) not in ({"path", "mode", "sha256"}, {"path", "mode"}):
            raise CliError("workspace file entries must declare path, mode, and a source digest when copied")
        item_path = _relative_project_path(item.get("path"))
        if item.get("mode") not in {"copy", "empty", "baseline"}:
            raise CliError("workspace file mode must be copy, empty, or baseline")
        if item["mode"] in {"copy", "baseline"} and (not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])):
            raise CliError("copied and derived workspace files require a lowercase SHA-256 digest")
        if item["mode"] == "empty" and "sha256" in item:
            raise CliError("empty workspace files cannot declare a source digest")
        file_paths.append(item_path)
    if len(file_paths) != len(set(file_paths)):
        raise CliError("workspace file allowlist contains duplicate paths")
    baseline_paths = {item["path"] for item in files if item["mode"] == "baseline"}
    if baseline_paths:
        if derived_baseline is None:
            raise CliError("baseline workspace files require an explicit derived-baseline reference")
        declared_baselines = {item["path"]: item["sha256"] for item in derived_baseline["artifacts"]}
        if baseline_paths != set(declared_baselines):
            raise CliError("derived baseline files must exactly match its referenced artifact manifest")
        if any(next(item for item in files if item["path"] == path)["sha256"] != declared_baselines[path] for path in baseline_paths):
            raise CliError("derived baseline file digests differ from the referenced artifact manifest")
    elif derived_baseline is not None:
        raise CliError("a derived-baseline reference must materialize every referenced artifact")
    context = descriptor["context"]
    context_fields = {
        "policy_revision", "skill_catalog", "sources", "classifications", "mandatory_prohibitions",
        "allowed_skills", "denied_sources", "exceptions", "project_skill_ids", "required_skill_ids",
    }
    if not isinstance(context, dict) or not {"policy_revision", "skill_catalog", "sources"} <= set(context) or set(context) - context_fields:
        raise CliError("project context must declare only supported policy fields")
    if not isinstance(context.get("sources"), list) or len(context["sources"]) > 64:
        raise CliError("resolver source allowlist exceeds the supported resource count")
    if context.get("skill_catalog") != "skills/catalog.yaml":
        raise CliError("project descriptors must use the repository's canonical skill catalog")
    if not isinstance(context.get("policy_revision"), str) or not context["policy_revision"]:
        raise CliError("project context policy revision is required")
    project_paths: list[str] = []
    source_ids: set[str] = set()
    for source in context["sources"]:
        if not isinstance(source, dict) or not isinstance(source.get("source_id"), str):
            raise CliError("context source entries require an identifier")
        if source["source_id"] in source_ids:
            raise CliError("context source identifiers must be unique")
        source_ids.add(source["source_id"])
        _relative_project_path(source.get("path"))
        if source.get("kind") == "project":
            if source.get("root_id") != "project":
                raise CliError("project context sources must use the project root")
            project_paths.append(source["path"])
        elif source.get("kind") == "skill_document":
            if source.get("root_id") != "skills":
                raise CliError("skill sources must use the trusted skills root")
        else:
            raise CliError("project descriptors may select only project files and skill documents")
    if len(project_paths) != len(set(project_paths)) or not set(project_paths) <= set(file_paths):
        raise CliError("every policy-authorized project source must be materialized in the workspace allowlist")
    input_paths = [_relative_project_path(item.get("path")) for item in descriptor["task"].get("inputs", [])]
    if len(input_paths) != len(set(input_paths)) or not set(input_paths) <= set(project_paths):
        raise CliError("task inputs must be unique and included in the resolver source allowlist")
    expected = descriptor["task"].get("expected_artifacts")
    if not isinstance(expected, list) or not expected:
        raise CliError("project task must declare an explicit artifact allowlist")
    expected_paths = {_relative_project_path(path) for path in expected}
    if len(expected_paths) != len(expected) or not expected_paths <= set(file_paths) or not expected_paths <= set(project_paths):
        raise CliError("every expected artifact must be unique and in both the workspace and resolver allowlists")
    empty_paths = {item["path"] for item in files if item["mode"] == "empty"}
    if not empty_paths <= expected_paths:
        raise CliError("empty workspace placeholders may be used only for declared output artifacts")
    validation = descriptor["validation"]
    if not isinstance(validation, dict) or set(validation) != {"id"} or validation.get("id") not in {"brini-foundation-v1", "brini-doctor-v1"}:
        raise CliError("validation must select one supported deterministic validator identifier")


def _safe_source_file(relative: str) -> Path:
    parts = PurePosixPath(_relative_project_path(relative)).parts
    current = ROOT
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            raise CliError("authorized project source is missing") from None
        if stat.S_ISLNK(info.st_mode):
            raise CliError("authorized project sources cannot traverse symlinks")
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise CliError("authorized project source parent is not a directory")
        if index == len(parts) - 1 and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise CliError("authorized project sources must be single-link regular files")
    resolved = current.resolve(strict=True)
    try:
        resolved.relative_to(ROOT)
    except ValueError:
        raise CliError("authorized project source resolves outside the public checkout") from None
    return resolved


def _is_public_head_source(relative: str) -> bool:
    relative = _relative_project_path(relative)
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", relative],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=False, shell=False, env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1"},
        )
    except (OSError, subprocess.TimeoutExpired):
        raise CliError("Git could not verify whether the authorized source belongs to the published checkout") from None
    if result.returncode != 0:
        raise CliError("Git HEAD source inventory failed; project demand preparation is blocked")
    return relative.encode("utf-8") in result.stdout.split(b"\0")


def _require_git_tracked(relative: str) -> None:
    if not _is_public_head_source(relative):
        raise CliError("project context sources must exist in the public checkout HEAD")


def _read_safe_project_file(relative: str) -> tuple[bytes, int]:
    path = _safe_source_file(relative)
    parts = PurePosixPath(_relative_project_path(relative)).parts
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    directory_fd = -1
    file_fd = -1
    try:
        directory_fd = os.open(ROOT, directory_flags)
        for part in parts[:-1]:
            next_fd = os.open(part, directory_flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = next_fd
        file_fd = os.open(parts[-1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory_fd)
    except OSError:
        if file_fd >= 0:
            os.close(file_fd)
        if directory_fd >= 0:
            os.close(directory_fd)
        raise CliError("authorized project file cannot be opened safely") from None
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise CliError("authorized project file changed during safe access")
        chunks: list[bytes] = []
        while True:
            block = os.read(file_fd, 1024 * 1024)
            if not block:
                break
            chunks.append(block)
        return b"".join(chunks), info.st_mode
    finally:
        os.close(file_fd)
        os.close(directory_fd)


def _read_safe_project_bytes(relative: str) -> bytes:
    return _read_safe_project_file(relative)[0]


def _read_private_json(path: Path, label: str) -> dict[str, Any]:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CliError(f"{label} is not an owner-controlled private regular file")
        if info.st_size > _MAX_PRIVATE_JSON_BYTES:
            raise CliError(f"{label} exceeds the bounded metadata size")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise CliError(f"{label} changed while being opened")
            chunks: list[bytes] = []
            total = 0
            while True:
                block = os.read(fd, min(1024 * 1024, _MAX_PRIVATE_JSON_BYTES + 1 - total))
                if not block:
                    break
                chunks.append(block)
                total += len(block)
                if total > _MAX_PRIVATE_JSON_BYTES:
                    raise CliError(f"{label} exceeds the bounded metadata size")
        finally:
            os.close(fd)

        def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = value
            return result

        value = json.loads(b"".join(chunks), object_pairs_hook=unique_pairs)
    except CliError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        raise CliError(f"{label} is unreadable or contains invalid JSON") from None
    if not isinstance(value, dict):
        raise CliError(f"{label} must contain a JSON object")
    return value


@contextmanager
def _existing_shared_lock(path: Path, label: str) -> Iterator[None]:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CliError(f"{label} is not an owner-controlled private lock file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except CliError:
        raise
    except OSError:
        raise CliError(f"{label} is missing or cannot be opened without modification") from None
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise CliError(f"{label} changed while being opened")
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_private_workspace_file(workspace: Path, relative: str) -> bytes:
    parts = PurePosixPath(_relative_project_path(relative)).parts
    current = workspace
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            raise CliError("derived baseline artifact is missing") from None
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise CliError("derived baseline artifact path is not private and regular")
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise CliError("derived baseline artifact parent is not a directory")
        if index == len(parts) - 1:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise CliError("derived baseline artifact is not a single-link regular file")
            if info.st_size > _MAX_DERIVED_ARTIFACT_BYTES:
                raise CliError("derived baseline artifact exceeds the bounded file size")
    try:
        fd = os.open(current, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise CliError("derived baseline artifact changed while being opened")
            chunks: list[bytes] = []
            total = 0
            while True:
                block = os.read(fd, min(1024 * 1024, _MAX_DERIVED_ARTIFACT_BYTES + 1 - total))
                if not block:
                    break
                chunks.append(block)
                total += len(block)
                if total > _MAX_DERIVED_ARTIFACT_BYTES:
                    raise CliError("derived baseline artifact exceeds the bounded file size")
            return b"".join(chunks)
        finally:
            os.close(fd)
    except CliError:
        raise
    except OSError:
        raise CliError("derived baseline artifact cannot be opened safely") from None


def _load_derived_baseline(
    descriptor: dict[str, Any], source_state_root: Path | None,
) -> tuple[dict[str, tuple[bytes, int]], dict[str, Any] | None]:
    reference = descriptor.get("baseline")
    if reference is None or source_state_root is None:
        return _load_derived_baseline_under_locks(descriptor, source_state_root)

    source_id = reference["demand_id"]
    candidate_root = source_state_root.expanduser()
    expected_parent = Path.home() / ".local" / "state" / "brini" / "demands" / source_id
    if candidate_root.parent != expected_parent or not re.fullmatch(r"state-[A-Za-z0-9-]+", candidate_root.name):
        return _load_derived_baseline_under_locks(descriptor, source_state_root)
    try:
        state_root = candidate_root.resolve(strict=True)
        root_info = state_root.lstat()
        if state_root != candidate_root.absolute() or not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.getuid() or root_info.st_mode & 0o077:
            raise CliError("derived baseline state root is not owner-controlled and private")
        demand_dir = state_root / source_id
        demand_info = demand_dir.lstat()
        if not stat.S_ISDIR(demand_info.st_mode) or demand_info.st_uid != os.getuid() or demand_info.st_mode & 0o077 or demand_dir.resolve(strict=True) != demand_dir:
            raise CliError("derived baseline source directory is not owner-controlled and private")
    except CliError:
        raise
    except OSError:
        raise CliError("derived baseline state or workspace is missing") from None

    # Match the writer's lock order and keep the run record, journal, and snapshot
    # stable until every provenance and source-workspace check has completed.
    with ExitStack() as locks:
        locks.enter_context(_existing_shared_lock(state_root / "runs" / f".{source_id}.lock", "derived baseline run lock"))
        locks.enter_context(_existing_shared_lock(demand_dir / ".demand.lock", "derived baseline journal lock"))
        return _load_derived_baseline_under_locks(descriptor, source_state_root)


def _load_derived_baseline_under_locks(
    descriptor: dict[str, Any], source_state_root: Path | None,
) -> tuple[dict[str, tuple[bytes, int]], dict[str, Any] | None]:
    reference = descriptor.get("baseline")
    if reference is None:
        if source_state_root is not None:
            raise CliError("--baseline-state-root is accepted only by a demand that declares a derived baseline")
        return {}, None
    if source_state_root is None:
        raise CliError("this demand requires --baseline-state-root to verify its prior collected result")

    source_id = reference["demand_id"]
    candidate_root = source_state_root.expanduser()
    expected_parent = Path.home() / ".local" / "state" / "brini" / "demands" / source_id
    if (candidate_root.parent != expected_parent or not re.fullmatch(r"state-[A-Za-z0-9-]+", candidate_root.name)):
        raise CliError("derived baseline state root must be the dedicated persistent state of its referenced demand")
    try:
        state_root = candidate_root.resolve(strict=True)
        if state_root != candidate_root.absolute():
            raise CliError("derived baseline state root cannot resolve through symlinks")
        root_info = state_root.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.getuid() or root_info.st_mode & 0o077:
            raise CliError("derived baseline state root is not owner-controlled and private")
        source_demand_dir = state_root / source_id
        source_workspace = expected_parent / ("workspace-" + candidate_root.name.removeprefix("state-"))
        for path in (source_demand_dir, source_workspace):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise CliError("derived baseline source directories must be private real directories")
            if path.resolve(strict=True) != path:
                raise CliError("derived baseline source paths cannot resolve through symlinks")
    except CliError:
        raise
    except OSError:
        raise CliError("derived baseline state or workspace is missing") from None

    source_record_path = state_root / "runs" / f"{source_id}.json"
    state_snapshot_path = source_demand_dir / "state.json"
    journal_path = source_demand_dir / "events.jsonl"
    source_descriptor_path = Path(descriptor.get("baseline_source_descriptor", ""))
    # The source descriptor is located from the existing private run record and
    # must remain a repository-contained, digest-pinned project descriptor.
    with _existing_shared_lock(state_root / "runs" / f".{source_id}.lock", "derived baseline run lock"):
        source_record = _read_private_json(source_record_path, "derived baseline run record")
        source_descriptor_path = Path(source_record.get("descriptor_path", ""))
        source_descriptor, resolved_source_descriptor, source_descriptor_digest = _load_descriptor_snapshot(source_descriptor_path)
        if source_record.get("descriptor_sha256") != source_descriptor_digest:
            raise CliError("derived baseline source descriptor digest changed")
        if source_descriptor.get("demand", {}).get("demand_id") != source_id:
            raise CliError("derived baseline source descriptor identifies another demand")

    if (source_record.get("phase") != "changes_requested" or source_record.get("review_decision") != "rejected"
            or source_record.get("collected_result_sha256") != reference["result_sha256"]):
        raise CliError("derived baseline must reference the exact collected result of a reviewed changes-requested demand")
    if source_descriptor.get("task", {}).get("expected_artifacts") != [item["path"] for item in reference["artifacts"]]:
        raise CliError("derived baseline artifact list is incompatible with the source demand descriptor")

    store = StateStore(state_root, source_id)
    with _existing_shared_lock(source_demand_dir / ".demand.lock", "derived baseline journal lock"):
        try:
            dir_fd = os.open(source_demand_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
            try:
                events, journal_exists = store._read_journal(dir_fd)
            finally:
                os.close(dir_fd)
        except (OSError, StateError) as exc:
            raise CliError(f"derived baseline journal could not be verified: {exc}") from None
        if not journal_exists or not events:
            raise CliError("derived baseline source has no authoritative journal")
        try:
            reduced = StateReducer(store.registry).reduce(events, source_id)
        except Exception as exc:
            raise CliError(f"derived baseline journal failed validation: {exc}") from None
        snapshot = _read_private_json(state_snapshot_path, "derived baseline state snapshot")
        if reduced != snapshot or reduced is None or reduced.get("status") != "changes_requested":
            raise CliError("derived baseline journal and state snapshot do not agree on a reviewed result")
        if not any(item.get("result_sha256") == reference["result_sha256"] for item in reduced.get("execution_attempts", [])):
            raise CliError("derived baseline result is absent from the authoritative source journal")

    source_baseline = source_record.get("workspace_baseline")
    collected = source_record.get("artifact_manifest")
    if not isinstance(source_baseline, dict) or not isinstance(collected, list):
        raise CliError("derived baseline source has no complete workspace and artifact manifests")
    expected_artifacts = {item["path"]: item["sha256"] for item in reference["artifacts"]}
    collected_artifacts = {item.get("path"): item.get("sha256") for item in collected if isinstance(item, dict)}
    if collected_artifacts != expected_artifacts:
        raise CliError("derived baseline collected artifact hashes do not match the new descriptor")
    source_manifest_digest = canonical_digest(collected)
    if source_record.get("review_manifest_sha256") != source_manifest_digest:
        raise CliError("derived baseline artifact manifest differs from its recorded human review")
    actual_snapshot = _workspace_snapshot(source_workspace)
    if set(actual_snapshot) != set(source_baseline):
        raise CliError("derived baseline source workspace inventory changed")
    changed = {path: digest for path, digest in actual_snapshot.items() if source_baseline[path] != digest}
    if changed != expected_artifacts:
        raise CliError("derived baseline source workspace contains changes outside its collected result")
    baseline_files: dict[str, tuple[bytes, int]] = {}
    for relative, expected_digest in expected_artifacts.items():
        data = _read_private_workspace_file(source_workspace, relative)
        if hashlib.sha256(data).hexdigest() != expected_digest:
            raise CliError(f"derived baseline artifact hash mismatch: {relative}")
        baseline_files[relative] = (data, 0o600)
    provenance = {
        "source_demand_id": source_id,
        "source_result_sha256": reference["result_sha256"],
        "source_descriptor_sha256": source_descriptor_digest,
        "source_state_root": str(state_root),
        "source_workspace": str(source_workspace),
        "artifacts": [{"path": path, "sha256": digest, "bytes": len(baseline_files[path][0])} for path, digest in sorted(expected_artifacts.items())],
    }
    return baseline_files, provenance


def _materialize_project_workspace(
    descriptor: dict[str, Any], workspace: Path,
    derived_files: dict[str, tuple[bytes, int]] | None = None,
) -> dict[str, str]:
    derived_files = derived_files or {}
    sources: dict[str, tuple[bytes, int]] = {}
    total_bytes = 0
    for item in descriptor["workspace_files"]:
        relative = _relative_project_path(item["path"])
        if item["mode"] == "copy":
            _require_git_tracked(relative)
            source_data, source_mode = _read_safe_project_file(relative)
            source_size = len(source_data)
            total_bytes += source_size
            if source_size > 8 * 1024 * 1024 or total_bytes > _MAX_PROJECT_WORKSPACE_BYTES:
                raise CliError("authorized workspace exceeds the bounded file or total byte limit")
            if hashlib.sha256(source_data).hexdigest() != item["sha256"]:
                raise CliError(f"authorized source digest changed: {relative}")
            sources[relative] = (source_data, source_mode)
        elif item["mode"] == "baseline":
            if relative not in derived_files:
                raise CliError(f"verified derived baseline artifact is unavailable: {relative}")
            source_data, source_mode = derived_files[relative]
            if len(source_data) > 8 * 1024 * 1024:
                raise CliError("derived baseline artifact exceeds the bounded file size")
            total_bytes += len(source_data)
            if total_bytes > _MAX_PROJECT_WORKSPACE_BYTES or hashlib.sha256(source_data).hexdigest() != item["sha256"]:
                raise CliError(f"derived baseline artifact failed its authorized digest or size check: {relative}")
            sources[relative] = (source_data, source_mode)
        elif _is_public_head_source(relative) or (ROOT / relative).exists() or (ROOT / relative).is_symlink():
            raise CliError(f"empty artifact paths must be new, untracked files absent from the source checkout: {relative}")
    staging = Path(tempfile.mkdtemp(prefix=".brini-workspace-", dir=workspace.parent))
    os.chmod(staging, 0o700)
    baseline: dict[str, str] = {}
    try:
        for item in descriptor["workspace_files"]:
            relative = _relative_project_path(item["path"])
            target = staging.joinpath(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if item["mode"] in {"copy", "baseline"}:
                source_data, source_mode = sources[relative]
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(target, flags, 0o600)
                try:
                    view = memoryview(source_data)
                    while view:
                        written = os.write(fd, view)
                        view = view[written:]
                finally:
                    os.close(fd)
                if item["mode"] == "copy" and hashlib.sha256(_read_safe_project_bytes(relative)).hexdigest() != item["sha256"]:
                    raise CliError(f"authorized source changed while being copied: {relative}")
                if file_sha256(target) != item["sha256"]:
                    raise CliError(f"authorized source changed while being copied: {relative}")
                executable = bool(source_mode & stat.S_IXUSR)
            else:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(target, flags, 0o600)
                os.close(fd)
                executable = False
            mode = 0o600 if relative in descriptor["task"]["expected_artifacts"] else 0o400
            if executable:
                mode |= 0o100
            os.chmod(target, mode)
            baseline[relative] = file_sha256(target)
        os.rename(staging, workspace)
    except (OSError, CliError) as exc:
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(exc, CliError):
            raise
        raise CliError("dedicated workspace materialization failed; no executor was invoked") from None
    return dict(sorted(baseline.items()))


def _descriptor_for_record(record: dict[str, Any]) -> dict[str, Any]:
    path = Path(record.get("descriptor_path", str(FIXTURE_DESCRIPTOR)))
    descriptor, _, digest = _load_descriptor_snapshot(path)
    if record.get("descriptor_sha256") != digest:
        raise CliError("approved demand descriptor changed; this run is blocked")
    return descriptor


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
    if record.get("demand_id") != demand_id:
        raise CliError("demand identity does not match its private state record")
    _descriptor_for_record(record)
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


def _workspace_mode_snapshot(root: Path) -> dict[str, int]:
    modes = {".": stat.S_IMODE(root.lstat().st_mode)}
    for current, directories, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in directories:
            path = base / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise CliError("workspace contains an unsafe directory entry")
            modes[path.relative_to(root).as_posix() + "/"] = stat.S_IMODE(info.st_mode)
        for name in files:
            path = base / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise CliError("workspace contains an unsafe file entry")
            modes[path.relative_to(root).as_posix()] = stat.S_IMODE(info.st_mode)
    return dict(sorted(modes.items()))


def _assert_workspace_modes(record: dict[str, Any], workspace: Path) -> None:
    expected = record.get("workspace_modes")
    if expected is not None and _workspace_mode_snapshot(workspace) != expected:
        raise CliError("workspace permissions changed from the authorized file allowlist")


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
        "classifications": context_data.get("classifications", {"public": "allow", "restricted": "deny"}),
        "mandatory_prohibitions": context_data.get("mandatory_prohibitions", ["restricted"]),
        "allowed_skills": context_data.get("allowed_skills", ["software-engineering", "requirements-analysis"]),
        "denied_sources": context_data.get("denied_sources", []),
        "exceptions": context_data.get("exceptions", []),
        "sources": sources,
    }
    try:
        catalog_text = _read_safe_project_bytes(context_data["skill_catalog"]).decode("utf-8", errors="strict")
    except UnicodeError:
        raise CliError("authorized skill catalog is not valid UTF-8") from None
    catalog = yaml.safe_load(catalog_text)
    source_ids = [item["source_id"] for item in sources]
    skills = context_data.get("project_skill_ids", ["software-engineering", "requirements-analysis"])
    required_skills = context_data.get("required_skill_ids", ["software-engineering"])
    return ContextConfiguration(
        policy=policy,
        trusted_roots={"project": workspace, "skills": ROOT / "skills"},
        skill_catalog=catalog,
        project_skill_ids=skills,
        required_skill_ids=required_skills,
        project_context_paths=[item["path"] for item in sources if item["kind"] == "project"],
        agent_permissions={"skills": skills, "sources": source_ids},
        task_permissions={"skills": skills, "sources": source_ids},
    )


def _make_package(descriptor: dict[str, Any], workspace: Path):
    context = _build_context_config(descriptor, workspace)
    execution_id = _execution_id_for_descriptor(descriptor)
    package = GenericAdapter().prepare(
        demand=descriptor["demand"], task=descriptor["task"],
        execution_id=execution_id, library_revision=descriptor["demand"]["library_revision"],
        workspace_root=workspace, context=context, created_at="2026-12-06T00:00:00Z",
    )
    return package, context


def _execution_id_for_descriptor(descriptor: dict[str, Any]) -> str:
    if descriptor.get("fixture_version") == "1.0.0":
        return "EXEC-E07-CODEX-SYN-001"
    return f"EXEC-{descriptor['demand']['demand_id']}"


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
    executor_workspace_files = [
        {
            "path": path,
            "sha256": digest,
            "bytes": (package.workspace_root / path).stat().st_size,
            "role": "expected_artifact" if path in package.task["expected_artifacts"] else "authorized_workspace_file",
        }
        for path, digest in workspace_snapshot.items()
    ]
    return prompt, {
        "context_sha256": package.context_sha256,
        "policy_sha256": package.policy_sha256,
        "configuration_sha256": package.configuration_sha256,
        "selected_sources": package.context.manifest["sources"],
        "resolver_selected_workspace_sources": workspace_sources,
        "workspace_files_available_to_native_executor": executor_workspace_files,
        "provider_transfer": "no transfer is authorized by the descriptor alone; exact displayed package requires interactive human confirmation",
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
    project_descriptor = getattr(args, "descriptor", None)
    if project_descriptor is not None:
        descriptor, resolved_descriptor, descriptor_digest = _load_descriptor_snapshot(Path(project_descriptor))
        if descriptor.get("fixture_version") == "1.0.0":
            raise CliError("--descriptor requires a project demand descriptor, not the synthetic fixture")
    else:
        requested_fixture = Path(args.fixture).expanduser()
        try:
            resolved_fixture = requested_fixture.resolve(strict=True)
            approved_fixture = FIXTURE_DESCRIPTOR.resolve(strict=True)
        except OSError:
            raise CliError("the approved synthetic demand fixture is unavailable") from None
        if resolved_fixture != approved_fixture:
            raise CliError("this reference increment accepts only its approved synthetic demand fixture")
        descriptor, resolved_descriptor, descriptor_digest = _load_descriptor_snapshot(approved_fixture)
    demand_id = args.id or descriptor["demand"]["demand_id"]
    if demand_id != descriptor["demand"]["demand_id"]:
        raise CliError("requested demand identity must match the descriptor")
    if args.assurance != "assisted" or args.strategy != "direct":
        raise CliError("only explicit Assisted assurance and Direct strategy are supported; Enforced is unavailable")
    derived_files, baseline_provenance = _load_derived_baseline(
        descriptor, getattr(args, "baseline_state_root", None),
    )
    workspace = Path(args.workspace).expanduser()
    if workspace.exists() or workspace.is_symlink():
        raise CliError("workspace path already exists; use a new disposable path")
    workspace_parent = workspace.parent.resolve(strict=True)
    workspace = workspace_parent / workspace.name
    try:
        workspace.relative_to(ROOT)
        raise CliError("dedicated workspace must be outside the repository checkout")
    except ValueError:
        pass
    fixture: Path | None = None
    if descriptor.get("fixture_version") == "1.0.0":
        fixture = (ROOT / descriptor["workspace_fixture"]).resolve(strict=True)
        shutil.copytree(fixture, workspace, symlinks=False)
        os.chmod(workspace, 0o700)
        baseline = _workspace_snapshot(workspace)
    else:
        _require_git_tracked(descriptor["context"]["skill_catalog"])
        for source in descriptor["context"]["sources"]:
            if source["kind"] == "skill_document":
                _require_git_tracked(f"skills/{source['path']}")
        baseline = _materialize_project_workspace(descriptor, workspace, derived_files)
        try:
            _make_package(descriptor, workspace)
        except Exception:
            shutil.rmtree(workspace, ignore_errors=True)
            raise
    try:
        relative_descriptor = resolved_descriptor.relative_to(ROOT).as_posix()
        if hashlib.sha256(_read_safe_project_bytes(relative_descriptor)).hexdigest() != descriptor_digest:
            raise CliError("demand descriptor changed during preparation; workspace discarded")
    except Exception:
        shutil.rmtree(workspace, ignore_errors=True)
        raise
    _private_directory(state_root)
    runs_dir = _private_directory(state_root / "runs")
    record = {
        "record_version": 1, "demand_id": demand_id, "task_id": descriptor["task"]["task_id"],
        "execution_id": _execution_id_for_descriptor(descriptor), "assurance_mode": "assisted", "strategy": "direct",
        "workspace": str(workspace), "descriptor_path": str(resolved_descriptor),
        "descriptor_sha256": descriptor_digest,
        "workspace_baseline": baseline, "workspace_baseline_sha256": canonical_digest(baseline),
        "workspace_modes": _workspace_mode_snapshot(workspace) if descriptor.get("demand_format_version") == "1.0.0" else None,
        "workspace_files": descriptor.get("workspace_files"),
        "baseline_provenance": baseline_provenance,
        "validation_id": descriptor.get("validation", {}).get("id") if descriptor.get("validation") else "synthetic-negative-quantity-v1",
        "fixture_path": str(fixture) if fixture else None,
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
    demand_kind = "synthetic" if descriptor.get("fixture_version") == "1.0.0" else "project"
    print(f"Prepared {demand_kind} Assisted Direct demand {demand_id}.")
    print(f"Workspace: {workspace}")
    print(f"Persistent state root: {_private_directory(state_root)}")
    print("No StateStore lifecycle event was created, no provider was invoked, and no context was transferred.")
    return 0


def _current_context(args: argparse.Namespace, state_root: Path):
    meta_path, record = _load_run(state_root, args.id)
    workspace = _workspace_path(record)
    _assert_workspace_modes(record, workspace)
    descriptor = _descriptor_for_record(record)
    package, context = _make_package(descriptor, workspace)
    current_snapshot = _workspace_snapshot(workspace)
    declared_workspace_paths = (
        set(record["workspace_baseline"])
        if descriptor.get("fixture_version") == "1.0.0"
        else {item["path"] for item in descriptor["workspace_files"]}
    )
    if set(current_snapshot) != declared_workspace_paths:
        raise CliError("workspace contains files outside the explicitly authorized executor workspace")
    if set(current_snapshot) != set(record["workspace_baseline"]):
        raise CliError("workspace file inventory changed; review the exact manifest before any executor action")
    baseline_reference = descriptor.get("baseline")
    provenance = record.get("baseline_provenance")
    if baseline_reference is None:
        if provenance is not None:
            raise CliError("run metadata contains an undeclared derived baseline")
    else:
        if (not isinstance(provenance, dict)
                or provenance.get("source_demand_id") != baseline_reference["demand_id"]
                or provenance.get("source_result_sha256") != baseline_reference["result_sha256"]):
            raise CliError("run metadata derived-baseline provenance differs from its approved descriptor")
        provenance_artifacts = {
            item.get("path"): (item.get("sha256"), item.get("bytes"))
            for item in provenance.get("artifacts", []) if isinstance(item, dict)
        }
        expected_provenance = {
            item["path"]: (item["sha256"], (workspace / item["path"]).stat().st_size)
            for item in baseline_reference["artifacts"]
        }
        if provenance_artifacts != expected_provenance:
            raise CliError("run metadata derived-baseline artifact provenance is incomplete or changed")
    adapter = CodexNativeAdapter()
    profile = adapter.inspect()
    native_config = adapter.effective_configuration_snapshot(workspace, profile)
    prompt, payload = _context_payload(package, context, adapter, current_snapshot)
    authorization_scope = {
        "descriptor_sha256": record["descriptor_sha256"],
        "validation_id": record["validation_id"],
        "expected_artifacts": descriptor["task"]["expected_artifacts"],
        "baseline_provenance": record.get("baseline_provenance"),
    }
    payload.update(authorization_scope)
    digest = adapter.authorization_digest(
        package, profile, native_config,
        prompt + canonical_digest(current_snapshot) + canonical_digest(authorization_scope),
    )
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
    print("This will transfer the displayed authorized package through Codex.")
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


def _validate_deterministic_artifacts(descriptor: dict[str, Any], workspace: Path, current: dict[str, str], baseline: dict[str, str]) -> dict[str, Any]:
    if descriptor.get("demand_format_version") == "1.0.0":
        expected = set(descriptor["task"]["expected_artifacts"])
        if (set(current) != set(baseline)
                or any(current[name] != baseline[name] for name in set(baseline) - expected)):
            return {"status": "failed", "tests_passed": 0, "tests_failed": 1}
        validator_id = descriptor["validation"]["id"]
        fixed_tests = {
            "brini-foundation-v1": ("tests/cli/test_dogfooding.py", "tests/cli/test_bach.py"),
            "brini-doctor-v1": ("tests/cli/test_doctor.py",),
        }
        try:
            completed = subprocess.run(
                [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", *fixed_tests[validator_id]],
                cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, timeout=180, check=False, shell=False,
                env={"PATH": os.defpath, "PYTHONPATH": str(workspace), "PYTHONDONTWRITEBYTECODE": "1"},
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"status": "failed", "tests_passed": 0, "tests_failed": 1}
        match = re.search(r"(\d+) passed(?:, (\d+) failed)?", completed.stdout)
        passed = int(match.group(1)) if match else 0
        failed = int(match.group(2) or 0) if match else (0 if completed.returncode == 0 else 1)
        return {
            "status": "passed" if completed.returncode == 0 and failed == 0 else "failed",
            "tests_passed": passed, "tests_failed": failed,
        }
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
        descriptor = _descriptor_for_record(record)
        workspace = _workspace_path(record)
        _assert_workspace_modes(record, workspace)
        current = _workspace_snapshot(workspace)
        baseline = record["workspace_baseline"]
        if set(current) != set(baseline):
            raise CliError("workspace file inventory changed outside the declared output; collection blocked")
        package, context = _make_package(descriptor, workspace)
        _assert_package_binding(record, package)
        validation = _validate_deterministic_artifacts(descriptor, workspace, current, baseline)
        store = _load_state_store(state_root, args.id)
        is_fixture = descriptor.get("fixture_version") == "1.0.0"
        if validation["status"] == "passed":
            summary = ("Synthetic output collected after a clean Codex process exit; HTTP behavior remains unverified."
                       if is_fixture else "Declared project artifacts collected after a clean Codex process exit and deterministic local validation.")
        else:
            summary = ("Synthetic output collected for human review; deterministic local check failed."
                       if is_fixture else "Declared project artifacts collected for human review; deterministic validation failed.")
        collection = GenericAdapter().collect(
            store=store, package=package, context=context,
            candidate_artifact_paths=descriptor["task"]["expected_artifacts"], summary=summary,
            validation=validation,
            blockers=(("deterministic synthetic output check failed",) if is_fixture else ("deterministic project validation failed",)) if validation["status"] == "failed" else (),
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
    descriptor = _descriptor_for_record(record)
    workspace = _workspace_path(record)
    _assert_workspace_modes(record, workspace)
    current = _workspace_snapshot(workspace)
    baseline = record["workspace_baseline"]
    artifacts = record.get("artifact_manifest", [])
    artifact_hashes = {item["path"]: item["sha256"] for item in artifacts}
    if set(current) != set(baseline) or any(current[name] != baseline[name] for name in set(baseline) - set(artifact_hashes)):
        raise CliError("workspace changed after collection; validation and human review are blocked")
    if any(current.get(path) != digest for path, digest in artifact_hashes.items()):
        raise CliError("collected artifact digest changed; validation and human review are blocked")
    validation = _validate_deterministic_artifacts(descriptor, workspace, current, baseline)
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
        descriptor = _descriptor_for_record(record)
        workspace = _workspace_path(record)
        _assert_workspace_modes(record, workspace)
        package, context = _make_package(descriptor, workspace)
        _assert_package_binding(record, package)
        store = _load_state_store(state_root, args.id)
        validation = record["validation"]
        collection = GenericAdapter().collect(
            store=store, package=package, context=context,
            candidate_artifact_paths=descriptor["task"]["expected_artifacts"],
            summary=("Synthetic output collected after a clean Codex process exit; HTTP behavior remains unverified."
                     if descriptor.get("fixture_version") == "1.0.0" and validation["status"] == "passed"
                     else "Synthetic output collected for human review; deterministic local check failed."
                     if descriptor.get("fixture_version") == "1.0.0"
                     else "Declared project artifacts collected after a clean Codex process exit and deterministic local validation." if validation["status"] == "passed"
                     else "Declared project artifacts collected for human review; deterministic validation failed."),
            validation=validation,
            blockers=(("deterministic synthetic output check failed",) if descriptor.get("fixture_version") == "1.0.0" else ("deterministic project validation failed",)) if validation["status"] == "failed" else (),
        )
        if descriptor.get("fixture_version") == "1.0.0":
            fixture_source = Path(record["fixture_path"]) / "Program.cs"
            review_before = {"Program.cs": fixture_source.read_text(encoding="utf-8").splitlines(keepends=True)}
            label = "Synthetic artifact review diff"
        else:
            review_before = {}
            file_modes = {item["path"]: item for item in descriptor["workspace_files"]}
            for relative in descriptor["task"]["expected_artifacts"]:
                item = file_modes[relative]
                if item["mode"] == "copy":
                    source_bytes = _read_safe_project_bytes(relative)
                    if hashlib.sha256(source_bytes).hexdigest() != item["sha256"]:
                        raise CliError(f"source checkout changed since workspace preparation: {relative}")
                    try:
                        review_before[relative] = source_bytes.decode("utf-8", errors="strict").splitlines(keepends=True)
                    except UnicodeError:
                        raise CliError(f"source artifact is not valid UTF-8: {relative}") from None
                elif item["mode"] == "baseline":
                    provenance = record.get("baseline_provenance")
                    if not isinstance(provenance, dict) or not isinstance(provenance.get("source_workspace"), str):
                        raise CliError("derived baseline provenance is missing from this run")
                    source_bytes = _read_private_workspace_file(Path(provenance["source_workspace"]), relative)
                    if hashlib.sha256(source_bytes).hexdigest() != item["sha256"]:
                        raise CliError(f"derived baseline artifact changed after preparation: {relative}")
                    try:
                        review_before[relative] = source_bytes.decode("utf-8", errors="strict").splitlines(keepends=True)
                    except UnicodeError:
                        raise CliError(f"derived baseline artifact is not valid UTF-8: {relative}") from None
                else:
                    review_before[relative] = []
            label = "Authorized project artifact review diff"
        print(f"--- {label} ---")
        for relative, before in review_before.items():
            print(f"Artifact: {relative}")
            output = workspace / relative
            after = output.read_text(encoding="utf-8").splitlines(keepends=True)
            print("".join(difflib.unified_diff(before, after, fromfile=f"baseline/{relative}", tofile=f"workspace/{relative}")))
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


def _doctor_python(requirement: str) -> tuple[str, str]:
    measured = platform.python_version()
    minimum = re.fullmatch(r">=(\d+)\.(\d+)", requirement)
    if minimum is None:
        return "FAIL", f"Python {measured}. Review requires-python in pyproject.toml."
    if sys.version_info < (*map(int, minimum.groups()), 0, "final", 0):
        return "FAIL", f"Python {measured} is unsupported ({requirement}); select a compatible interpreter."
    # Published lock matrix in requirements/README.md.
    if (measured, platform.python_implementation(), platform.system(), platform.machine()) == (
        "3.14.10", "CPython", "Linux", "x86_64",
    ):
        return "PASS", f"Python {measured} matches the validated Linux x86_64 target."
    return "WARNING", (
        f"Python {measured} meets {requirement}; this interpreter or platform is unvalidated. "
        "Use CPython 3.14.10 on Linux x86_64 to match the published matrix."
    )


def _doctor_packages(requirements: list[str], *, development: bool = False) -> tuple[str, str]:
    lock = "development" if development else "runtime"
    problem_status = "WARNING" if development else "FAIL"
    remediation = f"Use an environment prepared from the {lock} lock."
    try:
        from packaging.requirements import InvalidRequirement, Requirement
        from packaging.version import InvalidVersion, Version
    except ImportError:
        return (
            problem_status,
            "Cannot check dependency versions because packaging cannot be imported. "
            "Use an environment prepared from the runtime lock.",
        )

    installed = []
    missing = []
    problems = []
    for expression in requirements:
        try:
            requirement = Requirement(expression)
        except InvalidRequirement:
            return "FAIL", f"Invalid dependency requirement {expression!r}; correct it in pyproject.toml."
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        package = requirement.name
        try:
            installed_version = version(package)
        except PackageNotFoundError:
            missing.append(package)
            continue
        installed.append(f"{package} {installed_version}")
        try:
            parsed_version = Version(installed_version)
        except InvalidVersion:
            problems.append(f"{package} has invalid installed version {installed_version!r}.")
            continue
        if not requirement.specifier.contains(parsed_version):
            problems.append(f"{package} {installed_version} does not satisfy {requirement.specifier}.")
    measured = "Installed: " + (", ".join(installed) or "none") + "."
    if missing:
        problems.append(f"Missing {', '.join(missing)}.")
    if problems:
        return problem_status, " ".join([measured, *problems, remediation])
    if not development and ContractRegistry is None:
        return "FAIL", f"{measured} Runtime imports failed; check the locked environment and transitive dependencies."
    return "PASS", measured


def _doctor_state(path: Path) -> tuple[str, str]:
    try:
        if path.absolute().resolve(strict=False) != path.absolute():
            return "FAIL", "State path uses a symlink or traversal; select a direct private directory with --state-root."
        _private_directory(path, create=False)
        if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
            return "FAIL", "State directory is inaccessible; check owner read, write, and search permissions."
    except FileNotFoundError:
        return "WARNING", "State directory is missing; prepare an authorized demand to initialize it."
    except CliError:
        return "FAIL", "State path is unsafe; select an owner-controlled directory with mode 0700."
    except (OSError, RuntimeError):
        return "FAIL", "State path is inaccessible or unsafe; check the directory and its parents."
    return "PASS", "State directory is private and accessible."


def _doctor_codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else CodexNativeAdapter.default_config_home()


def _doctor_codex_auth(home: Path) -> tuple[str, str]:
    try:
        info = (home / "auth.json").lstat()
    except FileNotFoundError:
        return "NOT AVAILABLE", "No auth.json metadata found; verify the intended Codex credential store separately."
    except OSError:
        return "WARNING", "Credential metadata is inaccessible; check Codex home access."
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return "WARNING", "auth.json is not a single-link regular file; verify the credential store separately."
    if info.st_uid != os.getuid() or info.st_mode & 0o077 or not info.st_size:
        return "WARNING", "auth.json metadata shows an empty or non-private file; review the credential store separately."
    return "PASS", "auth.json is present (metadata only); verify session validity separately if needed."


def _doctor_codex_config(home: Path) -> tuple[str, str]:
    if not os.environ.get("CODEX_HOME"):
        return "WARNING", "CODEX_HOME is unset; select the dedicated Brini or compatible Bach home for Assisted Direct."
    try:
        _private_directory(home, create=False)
        allowed_homes = (
            Path.home() / CodexNativeAdapter.BRINI_CONFIG_HOME_RELATIVE,
            Path.home() / CodexNativeAdapter.LEGACY_CONFIG_HOME_RELATIVE,
        )
        if home not in allowed_homes or home.resolve(strict=True) != home:
            return "WARNING", "Select the dedicated Brini or compatible Bach CODEX_HOME for Assisted Direct."
        # Open only config.toml and reject aliases to other files, including credentials.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(home / "config.toml", flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return "WARNING", "Use a single-link regular config.toml in the dedicated Codex home."
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                return "WARNING", "Check ownership and private permissions on Codex config.toml."
            config = tomllib.load(stream)
    except FileNotFoundError:
        return "NOT AVAILABLE", "Dedicated Codex home or config.toml is missing; check CODEX_HOME."
    except (CliError, OSError, ValueError):
        return "WARNING", "Check that the Codex home is private and config.toml is readable, regular, and valid TOML."
    if config.get("approval_policy") != "on-request" or config.get("sandbox_mode") != "workspace-write":
        return "WARNING", "Review config.toml for on-request approval and workspace-write sandbox settings."
    return "PASS", "Private config.toml has on-request approval and workspace-write sandbox settings; review the native configuration before running a demand."


def command_doctor(state_root: Path) -> int:
    checks = {}
    try:
        project = tomllib.loads(_read_safe_project_bytes("pyproject.toml").decode("utf-8"))["project"]
        requires_python = project["requires-python"]
        runtime = project["dependencies"]
        development = project["optional-dependencies"]["development"]
        if not isinstance(requires_python, str) or not all(
            isinstance(group, list) and all(isinstance(item, str) for item in group)
            for group in (runtime, development)
        ):
            raise ValueError("invalid project dependency declarations")
    except (CliError, OSError, ValueError, KeyError, TypeError):
        checks["Python"] = ("FAIL", f"Python {platform.python_version()}; restore readable dependency declarations in pyproject.toml.")
        checks["Runtime dependencies"] = checks["Development dependencies"] = (
            "NOT AVAILABLE", "Restore pyproject.toml to check installed dependency versions."
        )
    else:
        checks["Python"] = _doctor_python(requires_python)
        checks["Runtime dependencies"] = _doctor_packages(runtime)
        checks["Development dependencies"] = _doctor_packages(development, development=True)

    for project_id in ("brini", "bach"):
        filename = f"{project_id}.yaml"
        if load_yaml_text is None:
            checks[filename] = ("NOT AVAILABLE", f"Restore runtime dependencies to parse {filename}.")
            continue
        try:
            data = load_yaml_text(_read_safe_project_bytes(filename).decode("utf-8"), source=filename)
            if not isinstance(data, dict) or data.get("id") != project_id:
                raise ValueError("invalid project identity")
        except (CliError, OSError, ValueError):
            checks[filename] = ("FAIL", f"Restore readable {filename} with project id {project_id}.")
        else:
            checks[filename] = ("PASS", f"Parsed {filename} for project {project_id}.")

    if ContractRegistry is None:
        checks["Contract registry"] = ("NOT AVAILABLE", "Restore runtime dependencies to validate the local registry.")
    else:
        try:
            registry = ContractRegistry(_safe_source_file("contracts/registry.json"))
        except (CliError, OSError, ValueError, KeyError, TypeError, RuntimeError):
            checks["Contract registry"] = ("FAIL", "Restore contracts/registry.json and the matching local schemas.")
        else:
            checks["Contract registry"] = ("PASS", f"Validated {len(registry.entries_by_id)} canonical schemas and the local registry.")

    checks["State directory"] = _doctor_state(state_root)
    try:
        profile = CodexNativeAdapter().inspect()
    except (CodexAdapterError, OSError, ValueError):
        checks["Executors"] = ("NOT AVAILABLE", "Codex could not be inspected; check the local executable on PATH.")
        checks["Codex capabilities"] = ("NOT AVAILABLE", "Restore local Codex version and help inspection.")
    else:
        checks["Executors"] = ("PASS" if profile.supported else "WARNING",
                               f"Codex {profile.version} found; use `executor inspect codex` for profile details.")
        capabilities = ", ".join(profile.capabilities) or "none"
        if profile.supported:
            checks["Codex capabilities"] = ("PASS", f"Required interactive options are exposed: {capabilities}.")
        else:
            checks["Codex capabilities"] = ("WARNING", f"Observed: {capabilities}. Review missing options or routing overrides with `executor inspect codex`.")

    try:
        home = _doctor_codex_home()
    except (OSError, RuntimeError):
        checks["Codex authentication"] = ("NOT AVAILABLE", "Check the Codex home path to inspect credential metadata.")
        checks["Codex configuration"] = ("WARNING", "Check CODEX_HOME and the local home directory.")
    else:
        checks["Codex authentication"] = _doctor_codex_auth(home)
        checks["Codex configuration"] = _doctor_codex_config(home)

    checks["Assisted Direct"] = ("PASS", "Supported by the CLI for supervised Codex demands; review local readiness checks before use.")
    checks["Enforced"] = ("NOT AVAILABLE", "Use an environment that provides Enforced assurance if required.")
    checks["Focused and Orchestrated"] = ("NOT AVAILABLE", "Select the Direct strategy for this CLI.")
    for label, (status, message) in checks.items():
        print(f"{status} {label}: {message}")
    return int(any(status == "FAIL" for status, _ in checks.values()))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="brini", description="Vendor-agnostic AI engineering framework — supervised local CLI.")
    parser.add_argument("--state-root", type=Path, default=default_state_root(), help="private persistent state directory (prefers ~/.local/state/brini/e07; reuses existing ~/.local/state/bach/e07)")
    commands = parser.add_subparsers(dest="group", required=True)
    commands.add_parser("doctor", help="report read-only local development diagnostics")
    executor = commands.add_parser("executor", help="inspect a locally installed executor without invoking a model")
    executor_sub = executor.add_subparsers(dest="executor_action", required=True)
    inspect = executor_sub.add_parser("inspect", help="inspect executable identity and locally exposed capabilities")
    inspect.add_argument("executor", choices=["codex"])
    inspect.add_argument("--json", action="store_true")
    demand = commands.add_parser("demand", help="prepare and supervise an explicitly authorized Direct demand")
    demand_sub = demand.add_subparsers(dest="demand_action", required=True)
    prepare = demand_sub.add_parser("prepare", help="materialize an approved fixture or project allowlist in a dedicated workspace")
    prepare.add_argument("--id")
    descriptor_source = prepare.add_mutually_exclusive_group()
    descriptor_source.add_argument("--fixture", type=Path, default=FIXTURE_DESCRIPTOR)
    descriptor_source.add_argument("--descriptor", type=Path, help="repository-contained project demand descriptor")
    prepare.add_argument("--workspace", type=Path, required=True)
    prepare.add_argument("--baseline-state-root", type=Path, help="prior persistent demand state root for an explicitly declared derived baseline")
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
        if args.group == "doctor":
            try:
                state_root = args.state_root.expanduser()
            except RuntimeError:
                # Leave the unresolvable spelling for the state diagnostic.
                state_root = args.state_root
            return command_doctor(state_root)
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
        if not _RUNTIME_ERRORS:
            raise CliError("runtime dependencies could not be imported; run `brini doctor`")
        if args.demand_action == "prepare":
            if args.descriptor is None and args.fixture.resolve(strict=True) != FIXTURE_DESCRIPTOR.resolve(strict=True):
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
    except (CliError, CodexAdapterError, OSError, ValueError, *_RUNTIME_ERRORS) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())

"""Deny-by-default local context resolver for the E0.4 reference implementation.

This module constrains reads made through this resolver. It is not an OS sandbox,
does not authenticate the origin of a policy, and does not authorize provider
transfer.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any

from contracts import ContractValidationError
from reference_components import validate_skill_catalog


DEFAULT_MAX_RESOURCE_BYTES = 256 * 1024
DEFAULT_MAX_PACKAGE_BYTES = 2048 * 1024
DEFAULT_MAX_RESOURCES = 64
_SENSITIVE_PATTERNS = (
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(rb"(?i)(?:password|passwd|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*['\"]?[^\s'\"]{8,}"),
    re.compile(rb"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
)
_HTML_ANCHOR = re.compile(r"<\s*a\b[^>]*\bhref\s*=", re.IGNORECASE)


class ContextResolutionError(ValueError):
    """A fail-closed context selection, authorization, or filesystem error."""


@dataclass(frozen=True)
class ContextResult:
    """In-memory local context result and its sanitized inclusion manifest."""

    contents: tuple[tuple[str, bytes], ...]
    manifest: Mapping[str, Any]


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ContextResolutionError(f"{name} must be a mapping")
    return value


def _strings(value: Any, name: str) -> set[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ContextResolutionError(f"{name} must be an array of strings")
    if any(not isinstance(item, str) or not item for item in value) or len(value) != len(set(value)):
        raise ContextResolutionError(f"{name} must contain unique non-empty strings")
    return set(value)


def _relative_parts(path: str) -> tuple[str, ...]:
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
        raise ContextResolutionError("resource path is invalid")
    raw_parts = path.split("/")
    candidate = PurePosixPath(path)
    if candidate.is_absolute() or any(part in ("", ".", "..") for part in raw_parts):
        raise ContextResolutionError("resource path must be a normalized relative path")
    return candidate.parts


def validate_context_policy(policy: Mapping[str, Any]) -> None:
    """Validate the documentation-only project policy shape without opening sources."""
    policy = _require_mapping(policy, "policy")
    required = {
        "policy_version", "project_id", "revision", "classifications",
        "mandatory_prohibitions", "allowed_skills", "denied_sources", "exceptions", "sources",
    }
    if set(policy) != required:
        raise ContextResolutionError("policy fields are missing or unsupported")
    if policy.get("policy_version") != "1.0.0":
        raise ContextResolutionError("policy version is unsupported")
    if any(not isinstance(policy.get(key), str) or not policy[key] for key in ("project_id", "revision")):
        raise ContextResolutionError("policy identity or revision is invalid")
    classes = _require_mapping(policy.get("classifications"), "classifications")
    if any(not isinstance(key, str) or not key or value not in ("allow", "deny", "review") for key, value in classes.items()):
        raise ContextResolutionError("classification mapping is invalid")
    _strings(policy.get("mandatory_prohibitions"), "mandatory_prohibitions")
    _strings(policy.get("allowed_skills"), "allowed_skills")
    _strings(policy.get("denied_sources"), "denied_sources")
    exceptions = policy.get("exceptions")
    if not isinstance(exceptions, list):
        raise ContextResolutionError("exceptions must be an array")
    for exception in exceptions:
        if not isinstance(exception, Mapping) or set(exception) != {
            "project_id", "policy_revision", "source_id", "demand_id", "purpose", "authority_reference"
        }:
            raise ContextResolutionError("exception record is invalid")
        if any(not isinstance(exception[key], str) or not exception[key] for key in exception):
            raise ContextResolutionError("exception scope is incomplete")
    sources = policy.get("sources")
    if not isinstance(sources, list):
        raise ContextResolutionError("policy sources must be an array")
    seen: set[str] = set()
    identities: dict[tuple[str, str], str] = {}
    for source in sources:
        if not isinstance(source, Mapping):
            raise ContextResolutionError("policy source entry is invalid")
        kind = source.get("kind")
        fields = {"source_id", "kind", "root_id", "path", "classification"}
        if kind in ("skill_document", "skill_resource"):
            fields.add("skill_id")
        if set(source) != fields:
            raise ContextResolutionError("policy source fields are missing or unsupported")
        source_id = source.get("source_id")
        if not isinstance(source_id, str) or not source_id or source_id in seen:
            raise ContextResolutionError("policy source identity is missing or duplicated")
        seen.add(source_id)
        if not isinstance(source.get("root_id"), str) or not source["root_id"]:
            raise ContextResolutionError("policy source root is invalid")
        if not isinstance(source.get("classification"), str) or not source["classification"]:
            raise ContextResolutionError("policy source classification is missing")
        if kind in ("skill_document", "skill_resource") and (not isinstance(source.get("skill_id"), str) or not source["skill_id"]):
            raise ContextResolutionError("policy skill source identity is missing")
        _relative_parts(source.get("path"))
        identity = (source["root_id"], source["path"])
        if identity in identities and identities[identity] != source_id:
            raise ContextResolutionError("ambiguous aliases identify the same root-relative resource")
        identities[identity] = source_id
    exception_scopes: set[tuple[str, str, str, str, str]] = set()
    for exception in exceptions:
        if exception["source_id"] not in seen:
            raise ContextResolutionError("exception references an unknown source")
        scope = tuple(exception[key] for key in ("project_id", "policy_revision", "source_id", "demand_id", "purpose"))
        if scope in exception_scopes:
            raise ContextResolutionError("duplicate scoped exception")
        exception_scopes.add(scope)


def _safe_read(root: str | os.PathLike[str], relative_path: str, max_bytes: int) -> bytes:
    """Open each path component relative to pinned directory descriptors."""
    required = ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK")
    if any(not hasattr(os, flag) for flag in required) or os.open not in os.supports_dir_fd:
        raise ContextResolutionError("required descriptor-relative filesystem primitives unavailable")
    parts = _relative_parts(relative_path)
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    directory_flags = flags | os.O_DIRECTORY
    opened: list[int] = []
    open_failed = False
    try:
        root_fd = os.open(os.fspath(root), directory_flags)
        opened.append(root_fd)
        current_fd = root_fd
        for component in parts[:-1]:
            next_fd = os.open(component, directory_flags, dir_fd=current_fd)
            opened.append(next_fd)
            current_fd = next_fd
        file_fd = os.open(parts[-1], flags, dir_fd=current_fd)
        opened.append(file_fd)
        file_stat = os.fstat(file_fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise ContextResolutionError("resource is not a regular file")
        if file_stat.st_nlink != 1:
            raise ContextResolutionError("multiply linked resources are not supported")
        if file_stat.st_size > max_bytes:
            raise ContextResolutionError("resource exceeds configured size limit")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining:
            chunk = os.read(file_fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        if len(content) > max_bytes:
            raise ContextResolutionError("resource exceeds configured size limit")
        if len(content) != file_stat.st_size:
            raise ContextResolutionError("resource changed during bounded read")
        return content
    except ContextResolutionError:
        raise
    except OSError:
        # Retain no OS exception: it may include absolute paths or resource data.
        open_failed = True
    finally:
        for descriptor in reversed(opened):
            try:
                os.close(descriptor)
            except OSError:
                pass
    if open_failed:
        raise ContextResolutionError("resource could not be safely opened")


def _topological_order(catalog: Mapping[str, Any], selected: set[str]) -> list[str]:
    if not isinstance(catalog, Mapping) or catalog.get("catalog_version") != "1.0.0":
        raise ContextResolutionError("skill catalog version is unsupported")
    entries = catalog.get("skills")
    if not isinstance(entries, list):
        raise ContextResolutionError("skill catalog is invalid")
    discovered: list[str] = []
    for entry in entries:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("id"), str):
            raise ContextResolutionError("skill catalog contains an invalid entry")
        discovered.append(entry["id"])
    graph_invalid = False
    try:
        order = validate_skill_catalog(catalog, set(discovered))
    except ContractValidationError:
        graph_invalid = True
    if graph_invalid:
        raise ContextResolutionError("mandatory skill dependency graph is invalid")
    missing = sorted(selected - set(discovered))
    if missing:
        raise ContextResolutionError("selected skill is absent from the catalog")
    closure: set[str] = set()
    pending = list(sorted(selected))
    while pending:
        node = pending.pop()
        if node in closure:
            continue
        closure.add(node)
        entry = next(item for item in entries if item["id"] == node)
        unknown = set(entry["dependencies"]) - set(discovered)
        if unknown:
            raise ContextResolutionError("mandatory skill dependency is missing")
        pending.extend(entry["dependencies"])
    return [skill_id for skill_id in order if skill_id in closure]


def _screen(content: bytes) -> None:
    invalid_encoding = False
    try:
        content.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        invalid_encoding = True
    if invalid_encoding:
        raise ContextResolutionError("resource encoding is uncertain")
    if any(pattern.search(content) for pattern in _SENSITIVE_PATTERNS):
        raise ContextResolutionError("resource matched a bounded sensitive-content screen")


def _escaped(text: str, index: int) -> bool:
    """Return whether a delimiter is escaped by an odd backslash run."""
    cursor = index - 1
    count = 0
    while cursor >= 0 and text[cursor] == "\\":
        count += 1
        cursor -= 1
    return count % 2 == 1


def _mask_inline_code(text: str) -> str:
    """Mask matched Markdown backtick spans, including spans crossing lines."""
    chars = list(text)
    cursor = 0
    while cursor < len(text):
        if text[cursor] != "`" or _escaped(text, cursor):
            cursor += 1
            continue
        end = cursor + 1
        while end < len(text) and text[end] == "`":
            end += 1
        delimiter = text[cursor:end]
        search = end
        close = -1
        while search < len(text):
            candidate = text.find("`", search)
            if candidate < 0:
                break
            candidate_end = candidate + 1
            while candidate_end < len(text) and text[candidate_end] == "`":
                candidate_end += 1
            if text[candidate:candidate_end] == delimiter and not _escaped(text, candidate):
                close = candidate_end
                break
            search = candidate_end
        if close < 0:
            cursor = end
            continue
        for index in range(cursor, close):
            if chars[index] != "\n":
                chars[index] = " "
        cursor = close
    return "".join(chars)


def _mask_markdown_code(text: str) -> str:
    """Mask fenced blocks and matched inline code for the supported scanner."""
    output: list[str] = []
    fence_char: str | None = None
    fence_size = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        newline = line[len(content):]
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", content)
        if fence_char is not None:
            closing = (
                fence is not None
                and fence.group(1)[0] == fence_char
                and len(fence.group(1)) >= fence_size
                and not fence.group(2).strip()
            )
            output.append(" " * len(content) + newline)
            if closing:
                fence_char = None
                fence_size = 0
            continue
        if fence is not None and (fence.group(1)[0] == "~" or "`" not in fence.group(2)):
            fence_char = fence.group(1)[0]
            fence_size = len(fence.group(1))
            output.append(" " * len(content) + newline)
            continue
        output.append(content + newline)
    return "".join(output)


def _closing_bracket(text: str, start: int) -> int | None:
    depth = 1
    cursor = start + 1
    while cursor < len(text):
        if _escaped(text, cursor):
            cursor += 1
        elif text[cursor] == "[":
            depth += 1
        elif text[cursor] == "]":
            depth -= 1
            if depth == 0:
                return cursor
        cursor += 1
    return None


def _inline_destination_end(text: str, opening: int) -> int:
    """Return the index after a balanced inline destination's closing parenthesis."""
    cursor = opening + 1
    depth = 1
    while cursor < len(text):
        if _escaped(text, cursor):
            cursor += 1
        elif text[cursor] == "(":
            depth += 1
        elif text[cursor] == ")":
            depth -= 1
            if depth == 0:
                return cursor + 1
        cursor += 1
    raise ContextResolutionError("unsupported resource reference syntax")


def _linked_resources(content: bytes) -> list[str]:
    invalid_encoding = False
    try:
        decoded = content.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        invalid_encoding = True
        decoded = ""
    if invalid_encoding:
        raise ContextResolutionError("resource encoding is uncertain")

    text = _mask_inline_code(_mask_markdown_code(decoded))
    # Reference definitions are outside the supported subset. Recognize only
    # actual, unescaped definition-shaped lines, not ordinary bracketed prose.
    for line in text.splitlines():
        candidate = len(line) - len(line.lstrip(" "))
        if candidate <= 3 and candidate < len(line) and line[candidate] == "[" and not _escaped(line, candidate):
            closing = _closing_bracket(line, candidate)
            if closing is not None and closing + 1 < len(line) and line[closing + 1] == ":":
                raise ContextResolutionError("unsupported resource reference syntax")

    paths: list[str] = []
    cursor = 0
    while cursor < len(text):
        char = text[cursor]
        if char == "<" and not _escaped(text, cursor) and _HTML_ANCHOR.match(text, cursor):
            raise ContextResolutionError("unsupported resource reference syntax")

        image_prefix = char == "!" and cursor + 1 < len(text) and text[cursor + 1] == "[" and not _escaped(text, cursor)
        opening = cursor + 1 if image_prefix else cursor
        if text[opening] != "[" or _escaped(text, opening):
            cursor += 1
            continue
        closing = _closing_bracket(text, opening)
        if closing is None:
            cursor += 1
            continue
        nested_cursor = opening + 1
        while nested_cursor < closing:
            if text[nested_cursor] == "[" and not _escaped(text, nested_cursor):
                nested_close = _closing_bracket(text, nested_cursor)
                if nested_close is not None and nested_close < closing and nested_close + 1 < closing and text[nested_close + 1] == "(":
                    raise ContextResolutionError("unsupported resource reference syntax")
            nested_cursor += 1
        after = closing + 1
        if after < len(text) and text[after] == "(":
            end = _inline_destination_end(text, after)
            raw_destination = text[after + 1:end - 1].strip()
            if not raw_destination:
                raise ContextResolutionError("unsupported resource reference syntax")
            # The supported subset intentionally has one unquoted destination and
            # no optional title. Backslash-escaped destination punctuation is not
            # interpreted as a path; callers must use a normalized literal path.
            if raw_destination.startswith("<"):
                closing_angle = raw_destination.find(">")
                if closing_angle != len(raw_destination) - 1:
                    raise ContextResolutionError("unsupported resource reference syntax")
                target = raw_destination[1:-1]
            else:
                if any(character.isspace() for character in raw_destination):
                    raise ContextResolutionError("unsupported resource reference syntax")
                target = raw_destination
            if not target or "\\" in target:
                raise ContextResolutionError("unsupported resource reference syntax")
            if "://" not in target and not target.startswith(("/", "#")):
                local_path = target.split("#", 1)[0]
                _relative_parts(local_path)
                paths.append(local_path)
            cursor = end
            continue

        # Only the unambiguous compact reference form is classified here;
        # spaced bracketed prose remains inert unless a definition is present
        # (definitions are rejected above).
        if after < len(text) and text[after] == "[" and not _escaped(text, after):
            raise ContextResolutionError("unsupported or malformed resource reference syntax")
        cursor = closing + 1
    return paths


def _canonical_policy_snapshot(policy: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    """Snapshot and hash canonical UTF-8 JSON policy content, not its authority."""
    invalid_policy = False
    try:
        canonical = json.dumps(
            policy,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        invalid_policy = True
        canonical = ""
    if invalid_policy:
        raise ContextResolutionError("policy cannot be represented canonically")
    snapshot = json.loads(canonical)
    return snapshot, hashlib.sha256(canonical).hexdigest()


def _policy_digest(policy: Mapping[str, Any]) -> str:
    return _canonical_policy_snapshot(policy)[1]


def resolve_context(
    *,
    policy: Mapping[str, Any],
    trusted_roots: Mapping[str, str | os.PathLike[str]],
    skill_catalog: Mapping[str, Any],
    project_skill_ids: Sequence[str] = (),
    project_context_paths: Sequence[str] = (),
    selected_skills: Sequence[str] = (),
    selected_source_ids: Sequence[str] = (),
    agent_permissions: Mapping[str, Sequence[str]],
    task_permissions: Mapping[str, Sequence[str]],
    demand_id: str | None = None,
    purpose: str | None = None,
    max_resource_bytes: int = DEFAULT_MAX_RESOURCE_BYTES,
    max_package_bytes: int = DEFAULT_MAX_PACKAGE_BYTES,
    max_resources: int = DEFAULT_MAX_RESOURCES,
    exception_authorizer: Callable[[Mapping[str, Any]], bool] | None = None,
) -> ContextResult:
    """Resolve only explicitly allowed local context; never transfers it externally.

    `trusted_roots` and `policy` must be supplied by the caller from a trusted
    configuration channel. This function does not authenticate either input.
    """
    policy = _require_mapping(policy, "policy")
    validate_context_policy(policy)
    policy, policy_sha256 = _canonical_policy_snapshot(policy)
    # This snapshot is the exact content represented by the digest and used below.
    validate_context_policy(policy)
    if policy.get("policy_version") != "1.0.0" or not policy.get("project_id") or not policy.get("revision"):
        raise ContextResolutionError("policy identity or version is invalid")
    if any(type(limit) is not int or limit <= 0 for limit in (max_resource_bytes, max_package_bytes, max_resources)):
        raise ContextResolutionError("resource limits must be positive")
    classifications = _require_mapping(policy.get("classifications"), "classifications")
    mandatory_denials = _strings(policy.get("mandatory_prohibitions", []), "mandatory_prohibitions")
    allowed_skills = _strings(policy.get("allowed_skills", []), "allowed_skills")
    deny_sources = _strings(policy.get("denied_sources", []), "denied_sources")
    sources = policy.get("sources")
    if not isinstance(sources, list):
        raise ContextResolutionError("policy sources must be an array")
    source_map: dict[str, Mapping[str, Any]] = {}
    for source in sources:
        if not isinstance(source, Mapping):
            raise ContextResolutionError("policy source entry is invalid")
        source_id = source.get("source_id")
        if not isinstance(source_id, str) or not source_id or source_id in source_map:
            raise ContextResolutionError("policy source identity is missing or duplicated")
        if source.get("kind") not in ("project", "skill_document", "skill_resource"):
            raise ContextResolutionError("policy source kind is unsupported")
        if source.get("root_id") not in trusted_roots:
            raise ContextResolutionError("policy source references an unknown trusted root")
        _relative_parts(source.get("path"))
        source_map[source_id] = source

    requested_skills = _strings(selected_skills, "selected_skills")
    requested_sources = _strings(selected_source_ids, "selected_source_ids")
    project_skill_allowlist = _strings(project_skill_ids, "project skills")
    project_context_allowlist = _strings(project_context_paths, "project context files")
    for path in project_context_allowlist:
        _relative_parts(path)
    if not requested_skills <= project_skill_allowlist:
        raise ContextResolutionError("selected skill is not declared by the project")
    closure_order = _topological_order(skill_catalog, requested_skills) if requested_skills else []
    closure = set(closure_order)
    if not closure <= allowed_skills:
        raise ContextResolutionError("selected or mandatory skill is not project-allowlisted")
    agent_permissions = _require_mapping(agent_permissions, "agent_permissions")
    task_permissions = _require_mapping(task_permissions, "task_permissions")
    agent_skill_grants = _strings(agent_permissions.get("skills", []), "agent skill permissions")
    task_skill_grants = _strings(task_permissions.get("skills", []), "task skill permissions")
    if not closure <= agent_skill_grants or not closure <= task_skill_grants:
        raise ContextResolutionError("selected or mandatory skill is outside the permission intersection")
    agent_source_grants = _strings(agent_permissions.get("sources", []), "agent source permissions")
    task_source_grants = _strings(task_permissions.get("sources", []), "task source permissions")

    # Resolve all applicable source identities and policy decisions before opening
    # any file. A skill document must be explicitly allowlisted for every skill.
    selected_ids = set(requested_sources)
    if any(source_id in source_map and source_map[source_id].get("kind") != "project" for source_id in requested_sources):
        raise ContextResolutionError("skill documents and resources are selected only through an authorized skill")
    for skill_id in closure_order:
        docs = [
            source_id for source_id, source in source_map.items()
            if source.get("kind") == "skill_document" and source.get("skill_id") == skill_id
        ]
        if len(docs) != 1:
            raise ContextResolutionError("selected skill must have exactly one allowlisted skill document")
        selected_ids.add(docs[0])
    if not requested_sources <= set(source_map):
        raise ContextResolutionError("requested source is not in the project allowlist")
    if len(selected_ids) > max_resources:
        raise ContextResolutionError("context package exceeds configured resource count")

    authorization_basis: dict[str, str] = {}

    def authorize(source_id: str) -> Mapping[str, Any]:
        source = source_map.get(source_id)
        if source is None or source_id in deny_sources:
            raise ContextResolutionError("source is not authorized")
        if source.get("kind") == "project" and source["path"] not in project_context_allowlist:
            raise ContextResolutionError("project source is absent from the project contract allowlist")
        if source_id not in agent_source_grants or source_id not in task_source_grants:
            raise ContextResolutionError("source is outside the permission intersection")
        label = source.get("classification")
        outcome = classifications.get(label) if isinstance(label, str) else None
        if label in mandatory_denials or outcome == "deny":
            raise ContextResolutionError("source is covered by a mandatory prohibition")
        if outcome != "allow":
            exception = next((
                item for item in policy["exceptions"]
                if item["project_id"] == policy["project_id"]
                and item["policy_revision"] == policy["revision"]
                and item["source_id"] == source_id
                and item["demand_id"] == demand_id
                and item["purpose"] == purpose
            ), None)
            authorized_exception = False
            if exception is not None and exception_authorizer is not None:
                try:
                    authorized_exception = exception_authorizer(MappingProxyType(dict(exception))) is True
                except Exception:
                    # Do not expose trusted callback diagnostics or exception chains.
                    authorized_exception = False
            if not authorized_exception:
                raise ContextResolutionError("source classification is unknown or denied")
            if label in mandatory_denials:
                raise ContextResolutionError("exception cannot override a mandatory prohibition")
            authorization_basis[source_id] = "scoped_exception"
        else:
            authorization_basis[source_id] = "allowlist_and_permission_intersection"
        return source

    authorized: dict[str, Mapping[str, Any]] = {}
    for source_id in sorted(selected_ids):
        authorized[source_id] = authorize(source_id)

    resolved: dict[str, tuple[str, bytes]] = {}
    pending = list(sorted(selected_ids))
    while pending:
        source_id = pending.pop(0)
        if source_id in resolved:
            continue
        if len(resolved) >= max_resources:
            raise ContextResolutionError("context package exceeds configured resource count")
        source = authorized[source_id]
        remaining_package = max_package_bytes - sum(len(item[1]) for item in resolved.values())
        content = _safe_read(
            trusted_roots[source["root_id"]],
            source["path"],
            min(max_resource_bytes, remaining_package),
        )
        screening_failed = False
        try:
            _screen(content)
        except ContextResolutionError:
            raise
        except Exception:
            screening_failed = True
        if screening_failed:
            raise ContextResolutionError("content screening failed")
        resolved[source_id] = (source_id, content)
        if source.get("kind") in ("skill_document", "skill_resource"):
            skill_id = source["skill_id"]
            skill_root = source["root_id"]
            base_parts = PurePosixPath(source["path"]).parent
            for relative in _linked_resources(content):
                target_path = (base_parts / relative).as_posix()
                _relative_parts(target_path)
                candidates = [
                    candidate_id for candidate_id, candidate in source_map.items()
                    if candidate.get("kind") == "skill_resource"
                    and candidate.get("skill_id") == skill_id
                    and candidate.get("root_id") == skill_root
                    and candidate.get("path") == target_path
                ]
                if len(candidates) != 1:
                    raise ContextResolutionError("referenced skill resource is not explicitly allowlisted")
                target_id = candidates[0]
                if target_id not in authorized:
                    authorized[target_id] = authorize(target_id)
                if target_id not in resolved and target_id not in pending:
                    pending.append(target_id)
            pending.sort()

    if len(resolved) > max_resources:
        raise ContextResolutionError("context package exceeds configured resource count")
    total_bytes = sum(len(content) for _, content in resolved.values())
    if total_bytes > max_package_bytes:
        raise ContextResolutionError("context package exceeds configured size limit")
    ordered_ids = [item for item in sorted(resolved) if item in requested_sources]
    for skill_id in closure_order:
        skill_sources = sorted(
            (source_id for source_id, source in authorized.items()
             if source.get("skill_id") == skill_id and source_id in resolved),
            key=lambda source_id: (
                0 if authorized[source_id].get("kind") == "skill_document" else 1,
                source_id,
            ),
        )
        ordered_ids.extend(source_id for source_id in skill_sources if source_id not in ordered_ids)
    ordered_ids.extend(source_id for source_id in sorted(resolved) if source_id not in ordered_ids)
    contents = tuple((source_id, resolved[source_id][1]) for source_id in ordered_ids)
    manifest_items = []
    for source_id in ordered_ids:
        source = authorized[source_id]
        content = resolved[source_id][1]
        manifest_items.append({
            "source_id": source_id,
            "kind": source["kind"],
            "classification": source.get("classification"),
            "authorization_basis": authorization_basis[source_id],
            "sha256": hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
        })
    manifest = {
        "manifest_version": "1.0.0",
        "project_id": policy["project_id"],
        "policy_revision": policy["revision"],
        "policy_sha256": policy_sha256,
        "selected_skills": closure_order,
        "sources": manifest_items,
        "total_size_bytes": total_bytes,
        "provider_transfer": "not_authorized",
        "screening": "bounded_best_effort_not_proof_of_absence",
    }
    return ContextResult(contents=contents, manifest=manifest)

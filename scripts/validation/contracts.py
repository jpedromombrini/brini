"""Deterministic, offline contract loading and semantic validation."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource, Unresolvable, Unretrievable
from referencing.jsonschema import DRAFT202012


ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_ROOT = ROOT / "contracts"
REGISTRY_PATH = CONTRACTS_ROOT / "registry.json"
DEFAULT_CONTRACT_VERSION = "1.0.0"
DEFAULT_DELEGATION_LIMITS = {
    "max_simultaneous_agent_executions": 1,
    "max_delegation_depth": 2,
    "max_delegations_per_demand": 5,
    "justification_required": True,
}
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_SEMVER_IDENTIFIER = r"(?:0|[1-9]\d*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER = re.compile(
    rf"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    rf"(?:-{_SEMVER_IDENTIFIER}(?:\.{_SEMVER_IDENTIFIER})*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


class ContractValidationError(ValueError):
    """Raised when a contract or its semantic relationships are invalid."""


class DuplicateKeyError(ContractValidationError):
    """Raised before parsing can discard a repeated JSON or YAML mapping key."""


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError("duplicate JSON object key")
        result[key] = value
    return result


def load_json(path: Path) -> Any:
    def reject_constant(value: str) -> None:
        raise ContractValidationError(f"invalid JSON numeric constant: {value}")

    try:
        return json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=reject_constant,
        )
    except ContractValidationError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise ContractValidationError(f"invalid JSON at {path.name}: {exc}") from exc


class _UniqueSafeLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(loader: _UniqueSafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    result: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in result
        except TypeError as exc:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark,
                "found an unhashable mapping key", key_node.start_mark,
            ) from exc
        if duplicate:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark,
                "found duplicate mapping key", key_node.start_mark,
            )
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_UniqueSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def load_yaml_text(content: str, *, source: str = "<memory>") -> Any:
    try:
        value = yaml.load(content, Loader=_UniqueSafeLoader)
        _reject_non_finite_numbers(value)
        return value
    except ContractValidationError:
        raise
    except yaml.YAMLError as exc:
        problem = str(exc)
        if "duplicate mapping key" in problem:
            raise DuplicateKeyError(f"duplicate key in YAML mapping in {source}") from exc
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ContractValidationError(f"invalid YAML in {source}{location}") from exc


def _reject_non_finite_numbers(value: Any, path: str = "$", active: set[int] | None = None) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ContractValidationError(f"non-finite numeric value in structured input at {path}")
    if isinstance(value, (dict, list)):
        active = active if active is not None else set()
        identity = id(value)
        if identity in active:
            raise ContractValidationError(f"cyclic YAML alias structure at {path}")
        active.add(identity)
        try:
            if isinstance(value, dict):
                for key, child in value.items():
                    _reject_non_finite_numbers(child, f"{path}.{key}", active)
            else:
                for index, child in enumerate(value):
                    _reject_non_finite_numbers(child, f"{path}[{index}]", active)
        finally:
            active.remove(identity)


def load_yaml(path: Path) -> Any:
    try:
        return load_yaml_text(path.read_text(encoding="utf-8"), source=path.name)
    except OSError as exc:
        raise ContractValidationError(f"cannot read YAML file {path.name}: {exc}") from exc


def _strict_keys(value: Mapping[str, Any], required: set[str], optional: set[str], context: str) -> None:
    missing = sorted(required - value.keys())
    unknown = sorted(value.keys() - required - optional)
    if missing or unknown:
        parts = []
        if missing:
            parts.append(f"missing keys: {', '.join(missing)}")
        if unknown:
            parts.append(f"unknown keys: {', '.join(unknown)}")
        raise ContractValidationError(f"{context}: {'; '.join(parts)}")


def _schema_refs(schema: Any, resolver: Any):
    """Yield references with the resolver scope of their containing schema resource."""
    if not isinstance(schema, dict):
        return
    for keyword in ("$ref", "$dynamicRef"):
        ref = schema.get(keyword)
        if isinstance(ref, str):
            yield resolver, ref
    for subresource in DRAFT202012.subresources_of(schema):
        resource = Resource.from_contents(subresource, default_specification=DRAFT202012)
        yield from _schema_refs(subresource, resolver.in_subresource(resource))


def _error_path(path: Sequence[Any]) -> str:
    result = "$"
    for item in path:
        result += f"[{item}]" if isinstance(item, int) else f".{item}"
    return result


def _safe_schema_error(error: Any) -> str:
    keyword = error.validator or "schema"
    if keyword == "required" and isinstance(error.instance, dict):
        missing = sorted(set(error.validator_value) - error.instance.keys())
        return f"missing required property: {', '.join(missing)}"
    if keyword == "additionalProperties":
        return "unexpected property is not allowed"
    if keyword == "format":
        return "invalid declared format"
    return f"failed {keyword} constraint"


def _explicit_format_errors(schema: Any, instance: Any, path: tuple[Any, ...] = ()) -> list[tuple[str, str]]:
    errors: list[tuple[str, str]] = []
    if not isinstance(schema, dict):
        return errors
    format_name = schema.get("format")
    if isinstance(instance, str) and format_name in {"date-time", "uuid", "uri"}:
        valid = True
        if format_name == "date-time":
            try:
                parsed = datetime.fromisoformat(instance.replace("Z", "+00:00"))
                valid = parsed.tzinfo is not None and "T" in instance
            except ValueError:
                valid = False
        elif format_name == "uuid":
            try:
                UUID(instance)
            except ValueError:
                valid = False
        elif format_name == "uri":
            parsed_uri = urlsplit(instance)
            valid = bool(parsed_uri.scheme)
        if not valid:
            errors.append((_error_path(path), f"invalid {format_name} format"))
    if isinstance(instance, dict):
        for key, child_schema in schema.get("properties", {}).items():
            if key in instance:
                errors.extend(_explicit_format_errors(child_schema, instance[key], (*path, key)))
    elif isinstance(instance, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(instance):
                errors.extend(_explicit_format_errors(item_schema, item, (*path, index)))
    return errors


class ContractRegistry:
    """Loads exact schema revisions from a local registry; never performs I/O over the network."""

    def __init__(self, path: Path = REGISTRY_PATH) -> None:
        self.path = path.resolve(strict=True)
        self.contracts_root = self.path.parent.resolve(strict=True)
        document = load_json(self.path)
        if not isinstance(document, dict):
            raise ContractValidationError("registry root must be an object")
        _strict_keys(
            document,
            {"registry_format_version", "contracts", "legacy_contracts", "aliases"},
            set(),
            "registry",
        )
        if document["registry_format_version"] != "1.0.0":
            raise ContractValidationError("unsupported registry_format_version")
        if not isinstance(document["contracts"], list) or not isinstance(document["legacy_contracts"], list):
            raise ContractValidationError("registry contracts and legacy_contracts must be arrays")
        if not isinstance(document["aliases"], dict):
            raise ContractValidationError("registry aliases must be an object")

        self.entries_by_name_version: dict[tuple[str, str], dict[str, Any]] = {}
        self.entries_by_id: dict[str, dict[str, Any]] = {}
        self.schemas_by_id: dict[str, dict[str, Any]] = {}
        self.aliases: dict[str, dict[str, str]] = {}
        seen_paths: set[Path] = set()

        for index, entry in enumerate(document["contracts"]):
            if not isinstance(entry, dict):
                raise ContractValidationError(f"registry contracts[{index}] must be an object")
            _strict_keys(
                entry,
                {"name", "version", "schema_id", "schema_file", "schema_sha256"},
                set(),
                f"registry contracts[{index}]",
            )
            name, version, schema_id = entry["name"], entry["version"], entry["schema_id"]
            if not all(isinstance(value, str) and value for value in (name, version, schema_id)):
                raise ContractValidationError(f"registry contracts[{index}] has an empty/non-string identity")
            if not _SEMVER.fullmatch(version):
                raise ContractValidationError(f"{name}: invalid semantic contract version {version!r}")
            _validate_uuid_urn(schema_id, f"{name}@{version}")
            key = (name, version)
            if key in self.entries_by_name_version:
                raise ContractValidationError(f"duplicate registry contract mapping: {name}@{version}")
            if schema_id in self.entries_by_id:
                raise ContractValidationError(f"duplicate canonical schema identifier: {schema_id}")
            if not isinstance(entry["schema_file"], str) or not isinstance(entry["schema_sha256"], str):
                raise ContractValidationError(f"{name}@{version}: schema_file and schema_sha256 must be strings")
            if not _SHA256.fullmatch(entry["schema_sha256"]):
                raise ContractValidationError(f"{name}@{version}: invalid schema SHA-256")

            schema_path = (self.contracts_root / entry["schema_file"]).resolve(strict=True)
            if not schema_path.is_relative_to(self.contracts_root):
                raise ContractValidationError(f"{name}@{version}: schema path escapes contracts root")
            if schema_path in seen_paths:
                raise ContractValidationError(f"duplicate registry schema file: {entry['schema_file']}")
            seen_paths.add(schema_path)
            actual_digest = hashlib.sha256(schema_path.read_bytes()).hexdigest()
            if actual_digest != entry["schema_sha256"]:
                raise ContractValidationError(f"{name}@{version}: schema digest mismatch")
            schema = load_json(schema_path)
            if not isinstance(schema, dict) or schema.get("$id") != schema_id:
                raise ContractValidationError(f"{name}@{version}: schema $id does not match registry")
            if schema.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
                raise ContractValidationError(f"{name}@{version}: unsupported JSON Schema dialect")
            try:
                Draft202012Validator.check_schema(schema)
            except Exception as exc:
                raise ContractValidationError(f"{name}@{version}: invalid JSON Schema: {exc}") from exc

            self.entries_by_name_version[key] = entry
            self.entries_by_id[schema_id] = entry
            self.schemas_by_id[schema_id] = schema

        canonical_paths = {path.resolve() for path in self.contracts_root.glob("v*/*.schema.json")}
        if canonical_paths != seen_paths:
            missing = sorted(str(path.relative_to(self.contracts_root)) for path in canonical_paths - seen_paths)
            absent = sorted(str(path.relative_to(self.contracts_root)) for path in seen_paths - canonical_paths)
            raise ContractValidationError(f"registry coverage mismatch; unregistered={missing}; invalid paths={absent}")

        legacy_ids: set[str] = set()
        self.legacy_by_id: dict[str, dict[str, Any]] = {}
        for index, legacy in enumerate(document["legacy_contracts"]):
            if not isinstance(legacy, dict):
                raise ContractValidationError(f"registry legacy_contracts[{index}] must be an object")
            _strict_keys(
                legacy,
                {"legacy_schema_id", "legacy_schema_file", "name", "legacy_schema_version", "legacy_sha256", "canonical_version", "canonical_schema_id"},
                set(),
                f"registry legacy_contracts[{index}]",
            )
            legacy_id = legacy["legacy_schema_id"]
            if not isinstance(legacy_id, str) or legacy_id in legacy_ids:
                raise ContractValidationError(f"duplicate or invalid legacy schema identifier: {legacy_id!r}")
            if legacy_id in self.entries_by_id:
                raise ContractValidationError(f"legacy ID cannot also be canonical: {legacy_id}")
            if legacy["legacy_schema_version"] is not None and not isinstance(legacy["legacy_schema_version"], str):
                raise ContractValidationError(f"{legacy_id}: legacy schema version must be a string or null")
            if not _SHA256.fullmatch(legacy["legacy_sha256"]):
                raise ContractValidationError(f"{legacy_id}: invalid legacy SHA-256")
            if not isinstance(legacy["legacy_schema_file"], str):
                raise ContractValidationError(f"{legacy_id}: legacy_schema_file must be a string")
            legacy_path = (self.contracts_root / legacy["legacy_schema_file"]).resolve(strict=True)
            if not legacy_path.is_relative_to(self.contracts_root):
                raise ContractValidationError(f"{legacy_id}: legacy schema path escapes contracts root")
            legacy_bytes = legacy_path.read_bytes()
            if hashlib.sha256(legacy_bytes).hexdigest() != legacy["legacy_sha256"]:
                raise ContractValidationError(f"{legacy_id}: preserved legacy schema digest mismatch")
            legacy_schema = load_json(legacy_path)
            if legacy_schema.get("$id") != legacy_id:
                raise ContractValidationError(f"{legacy_id}: preserved legacy schema identity mismatch")
            legacy_marker = legacy_schema.get("properties", {}).get("schema_version", {}).get("const")
            if legacy_marker != legacy["legacy_schema_version"]:
                raise ContractValidationError(f"{legacy_id}: legacy schema_version marker mismatch")
            target_key = (legacy["name"], legacy["canonical_version"])
            target = self.entries_by_name_version.get(target_key)
            if target is None or target["schema_id"] != legacy["canonical_schema_id"]:
                raise ContractValidationError(f"{legacy_id}: legacy mapping target is unresolved or inconsistent")
            legacy_ids.add(legacy_id)
            self.legacy_by_id[legacy_id] = legacy

        preserved_legacy_paths = {
            path.resolve() for path in (self.contracts_root / "migrations/starter/v1").glob("*.schema.json")
        }
        referenced_legacy_paths = {
            (self.contracts_root / entry["legacy_schema_file"]).resolve()
            for entry in document["legacy_contracts"]
        }
        if preserved_legacy_paths != referenced_legacy_paths:
            raise ContractValidationError("legacy schema snapshot coverage does not match registry")

        for alias, target in document["aliases"].items():
            if not isinstance(alias, str) or not alias or not isinstance(target, dict):
                raise ContractValidationError("each symbolic alias must map to an exact contract object")
            _strict_keys(target, {"name", "version", "schema_id"}, set(), f"alias {alias}")
            exact = self.entries_by_name_version.get((target["name"], target["version"]))
            if exact is None or exact["schema_id"] != target["schema_id"]:
                raise ContractValidationError(f"alias {alias!r} does not resolve to one exact registry entry")
            if alias in self.entries_by_id or alias in self.legacy_by_id:
                raise ContractValidationError(f"alias {alias!r} collides with a schema identifier")
            self.aliases[alias] = target

        self.reference_registry = Registry().with_resources(
            (schema_id, Resource.from_contents(schema))
            for schema_id, schema in sorted(self.schemas_by_id.items())
        ).crawl()
        self._validate_refs()

    def _validate_refs(self) -> None:
        for schema_id, schema in self.schemas_by_id.items():
            resolver = self.reference_registry.resolver(schema_id)
            for scoped_resolver, ref in _schema_refs(schema, resolver):
                try:
                    scoped_resolver.lookup(ref)
                except (NoSuchResource, Unresolvable, Unretrievable, ValueError) as exc:
                    raise ContractValidationError(
                        f"{schema_id}: unresolved or non-canonical schema reference"
                    ) from exc

    def resolve(self, name: str, version: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        if version is None:
            raise ContractValidationError(f"exact contract version is required for {name!r}")
        entry = self.entries_by_name_version.get((name, version))
        if entry is None:
            raise ContractValidationError(f"unknown contract revision: {name}@{version}")
        return entry, self.schemas_by_id[entry["schema_id"]]

    def resolve_id(self, schema_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        entry = self.entries_by_id.get(schema_id)
        if entry is None:
            if schema_id in self.legacy_by_id:
                raise ContractValidationError(
                    f"legacy schema identifier is historical only; explicitly select canonical "
                    f"{self.legacy_by_id[schema_id]['name']}@{self.legacy_by_id[schema_id]['canonical_version']}"
                )
            raise ContractValidationError(f"unknown canonical schema identifier: {schema_id}")
        return entry, self.schemas_by_id[schema_id]

    def resolve_alias(self, alias: str) -> tuple[dict[str, Any], dict[str, Any]]:
        target = self.aliases.get(alias)
        if target is None:
            raise ContractValidationError(f"unknown symbolic contract alias: {alias}")
        return self.resolve(target["name"], target["version"])

    def validate_contract_revisions(self, references: Sequence[Mapping[str, Any]]) -> None:
        names: set[str] = set()
        for reference in references:
            name = reference["logical_name"]
            version = reference["version"]
            if name in names:
                raise ContractValidationError(f"duplicate resolved contract reference: {name}")
            names.add(name)
            entry, _ = self.resolve(name, version)
            if reference["schema_id"] != entry["schema_id"]:
                raise ContractValidationError(f"{name}@{version}: schema identifier does not match registry")
            if reference["schema_sha256"] != entry["schema_sha256"]:
                raise ContractValidationError(f"{name}@{version}: schema digest does not match registry")

    def validate(self, name: str, instance: Any, version: str = DEFAULT_CONTRACT_VERSION) -> dict[str, Any]:
        entry, schema = self.resolve(name, version)
        validator = Draft202012Validator(
            schema,
            registry=self.reference_registry,
            format_checker=FormatChecker(),
        )
        errors = [
            (_error_path(list(error.absolute_path)), error.validator or "schema", _safe_schema_error(error))
            for error in validator.iter_errors(instance)
        ]
        errors.extend((path, "format", message) for path, message in _explicit_format_errors(schema, instance))
        errors.sort(key=lambda error: (error[0], error[1], error[2]))
        if errors:
            details = "\n".join(
                f"{path}: {message} ({validator_name})"
                for path, validator_name, message in errors
            )
            raise ContractValidationError(f"{name}@{version} validation failed:\n{details}")
        validate_contract_paths(instance)
        if name == "demand" and version in {"2.0.0", "3.0.0"}:
            effective_delegation_limits(instance)
        elif name == "execution" and version == "2.0.0":
            self.validate_contract_revisions(instance["contract_revisions"])
        elif name == "result" and version == "2.0.0":
            validate_result_semantics(instance)
        elif name == "event" and version == "2.0.0":
            _validate_event_payload(instance)
        elif name == "event" and version == "3.0.0":
            _validate_event_payload_v3(instance)
        elif name == "event" and version == "4.0.0":
            _validate_event_payload_v4(instance)
        return entry


def _validate_uuid_urn(value: str, context: str) -> None:
    if not value.startswith("urn:uuid:"):
        raise ContractValidationError(f"{context}: canonical schema ID must use urn:uuid")
    try:
        parsed = UUID(value.removeprefix("urn:uuid:"))
    except (ValueError, AttributeError) as exc:
        raise ContractValidationError(f"{context}: malformed UUID schema ID") from exc
    if value != f"urn:uuid:{parsed}":
        raise ContractValidationError(f"{context}: UUID URN must use canonical lowercase form")


def validate_relative_path(value: str, context: str = "path") -> None:
    from pathlib import PureWindowsPath

    if not isinstance(value, str) or not value or "\\" in value:
        raise ContractValidationError(f"{context}: expected a non-empty portable relative path")
    if value.startswith("/") or PureWindowsPath(value).is_absolute() or PureWindowsPath(value).drive:
        raise ContractValidationError(f"{context}: absolute paths are forbidden")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ContractValidationError(f"{context}: empty, dot, and traversal path components are forbidden")


def validate_contract_paths(instance: Any, path: tuple[Any, ...] = ()) -> None:
    if isinstance(instance, dict):
        for key, value in instance.items():
            if key in {"path", "expected_artifacts", "context_files"}:
                values = value if isinstance(value, list) else [value]
                for index, item in enumerate(values):
                    validate_relative_path(item, _error_path((*path, key, index) if isinstance(value, list) else (*path, key)))
            else:
                validate_contract_paths(value, (*path, key))
    elif isinstance(instance, list):
        for index, value in enumerate(instance):
            validate_contract_paths(value, (*path, index))


def _deterministic_topological_order(
    dependencies: Mapping[str, Sequence[str]], *, context: str
) -> list[str]:
    node_ids = set(dependencies)
    normalized: dict[str, tuple[str, ...]] = {}
    for node_id in sorted(dependencies):
        raw = dependencies[node_id]
        if not isinstance(node_id, str) or not node_id:
            raise ContractValidationError(f"{context} contains an empty or invalid node identifier")
        if not isinstance(raw, Sequence) or isinstance(raw, str) or any(not isinstance(dep, str) for dep in raw):
            raise ContractValidationError(f"{context} node {node_id}: dependencies must be a string array")
        missing = sorted(set(raw) - node_ids)
        if missing:
            raise ContractValidationError(f"{context} node {node_id}: missing mandatory dependencies: {', '.join(missing)}")
        if node_id in raw:
            raise ContractValidationError(f"{context} node {node_id}: self-dependency is forbidden")
        normalized[node_id] = tuple(sorted(set(raw)))

    # Validate all targets first: TopologicalSorter otherwise treats unknown
    # predecessors as implicit nodes, hiding malformed contract references.
    sorter = TopologicalSorter({node: normalized[node] for node in sorted(normalized)})
    try:
        return list(sorter.static_order())
    except CycleError as exc:
        cycle = exc.args[1] if len(exc.args) > 1 else ()
        raise ContractValidationError(f"{context}: Cycle detected in mandatory dependencies: {cycle}") from exc


def validate_workflow_graph(workflow: Mapping[str, Any]) -> list[str]:
    steps = workflow.get("steps", [])
    ids = [step.get("id") for step in steps]
    if any(not isinstance(step_id, str) or not step_id for step_id in ids):
        raise ContractValidationError("workflow contains an empty or invalid step identifier")
    if len(ids) != len(set(ids)):
        duplicates = sorted({step_id for step_id in ids if ids.count(step_id) > 1})
        raise ContractValidationError(f"duplicate workflow node identifiers: {', '.join(duplicates)}")
    return _deterministic_topological_order(
        {step["id"]: step.get("depends_on", []) for step in steps}, context="workflow"
    )


def validate_task_graph(tasks: Sequence[Mapping[str, Any]]) -> list[str]:
    ids = [task.get("task_id") for task in tasks]
    if any(not isinstance(task_id, str) or not task_id for task_id in ids):
        raise ContractValidationError("task graph contains an empty or invalid task identifier")
    if len(ids) != len(set(ids)):
        duplicates = sorted({task_id for task_id in ids if ids.count(task_id) > 1})
        raise ContractValidationError(f"duplicate task node identifiers: {', '.join(duplicates)}")
    return _deterministic_topological_order(
        {task["task_id"]: task.get("depends_on", []) for task in tasks}, context="task graph"
    )


def validate_capability_references(task: Mapping[str, Any], adapter: Mapping[str, Any]) -> None:
    declarations = adapter.get("capabilities", {})
    requested = task.get("requested_capabilities", [])
    for capability in sorted(set(requested)):
        declaration = declarations.get(capability)
        if declaration is None:
            raise ContractValidationError(f"task requests undeclared adapter capability: {capability}")
        if declaration.get("support") == "unavailable":
            raise ContractValidationError(f"task requires unavailable adapter capability: {capability}")


def validate_budget_enforcement(demand: Mapping[str, Any], adapter: Mapping[str, Any] | None) -> None:
    """Fail closed on a mandatory budget unless its enforcement capability is declared available."""
    budget = demand.get("budget")
    if not isinstance(budget, Mapping) or budget.get("requirement") != "mandatory":
        return
    capability_name = budget.get("enforcement_capability")
    if not isinstance(capability_name, str) or not capability_name:
        raise ContractValidationError("mandatory budget requires an enforcement capability")
    if not isinstance(budget.get("enforcement_evidence_ref"), str) or not budget["enforcement_evidence_ref"]:
        raise ContractValidationError("mandatory budget requires enforcement evidence reference")
    if adapter is None:
        raise ContractValidationError("mandatory budget enforcement capability is unavailable")
    declaration = adapter.get("capabilities", {}).get(capability_name)
    if (
        declaration is None
        or declaration.get("support") != "available"
        or declaration.get("enforcement") not in {"native", "external"}
    ):
        raise ContractValidationError("mandatory budget enforcement capability is unavailable")


def validate_agent_contract_references(agent: Mapping[str, Any], registry: ContractRegistry) -> None:
    for field in ("input_contract", "output_contract"):
        alias = agent.get(field)
        if not isinstance(alias, str):
            raise ContractValidationError(f"agent {field} must name a registered symbolic alias")
        registry.resolve_alias(alias)


def validate_result_semantics(result: Mapping[str, Any]) -> None:
    metric_ids = [metric["metric_id"] for metric in result.get("metrics", [])]
    if len(metric_ids) != len(set(metric_ids)):
        raise ContractValidationError("result contains duplicate metric_id values")
    benchmark = result.get("benchmark")
    if benchmark is not None:
        missing = sorted(set(benchmark["metric_refs"]) - set(metric_ids))
        if missing:
            raise ContractValidationError(f"benchmark references unknown metrics: {', '.join(missing)}")


def effective_delegation_limits(demand: Mapping[str, Any]) -> dict[str, Any]:
    limits = dict(DEFAULT_DELEGATION_LIMITS)
    requested = demand.get("delegation_limits", {})
    if not isinstance(requested, Mapping):
        raise ContractValidationError("delegation_limits must be an object")
    limits.update(requested)
    if limits["max_simultaneous_agent_executions"] != 1:
        raise ContractValidationError("sequential MVP permits at most one simultaneous agent execution")
    if not 0 <= limits["max_delegation_depth"] <= DEFAULT_DELEGATION_LIMITS["max_delegation_depth"]:
        raise ContractValidationError("max_delegation_depth exceeds the approved limit")
    if not 0 <= limits["max_delegations_per_demand"] <= DEFAULT_DELEGATION_LIMITS["max_delegations_per_demand"]:
        raise ContractValidationError("max_delegations_per_demand exceeds the approved limit")
    if limits["justification_required"] is not True:
        raise ContractValidationError("delegation justification is mandatory")
    return limits


def validate_execution_collection(
    executions: Sequence[Mapping[str, Any]],
    demands: Mapping[str, Mapping[str, Any]],
) -> None:
    """Validate semantic relationships in a structurally validated execution collection.

    Planning-stage demand documents may be checked standalone with a null root ID,
    but a supplied execution collection for that demand requires an established
    root. This function does not authenticate who selected that identity or prove
    that it was unchanged in an earlier persisted revision.
    """
    execution_ids: dict[str, Mapping[str, Any]] = {}
    delegations: dict[str, Mapping[str, Any]] = {}
    delegation_demands: dict[str, str] = {}
    attempt_signatures: dict[tuple[str, int], tuple[Any, ...]] = {}
    per_demand: dict[str, set[str]] = {}
    executions_by_demand: dict[str, list[Mapping[str, Any]]] = {}

    for demand_id, demand in demands.items():
        declared_demand_id = demand.get("demand_id")
        if declared_demand_id is not None and declared_demand_id != demand_id:
            raise ContractValidationError(
                f"demand mapping key {demand_id} does not match document demand_id {declared_demand_id}"
            )
        effective_delegation_limits(demand)

    for execution in executions:
        execution_id = execution["execution_id"]
        if execution_id in execution_ids:
            raise ContractValidationError(f"duplicate execution_id: {execution_id}")
        execution_ids[execution_id] = execution
        demand_id = execution["demand_id"]
        if demand_id not in demands:
            raise ContractValidationError(f"execution {execution_id}: unknown demand {demand_id}")
        executions_by_demand.setdefault(demand_id, []).append(execution)
        delegation = execution.get("delegation")
        if delegation is None:
            continue

        delegation_id = delegation["delegation_id"]
        depth = delegation["depth"]
        limits = effective_delegation_limits(demands[demand_id])
        if depth > limits["max_delegation_depth"]:
            raise ContractValidationError(f"delegation {delegation_id}: depth exceeds demand limit")
        if not delegation.get("justification", "").strip():
            raise ContractValidationError(f"delegation {delegation_id}: justification is required")
        if delegation.get("scope_expansion") and not delegation.get("authorization_ref"):
            raise ContractValidationError(f"delegation {delegation_id}: scope expansion requires human authorization reference")
        if delegation_id not in delegations:
            delegations[delegation_id] = delegation
            delegation_demands[delegation_id] = demand_id
            per_demand.setdefault(demand_id, set()).add(delegation_id)
        else:
            previous = delegations[delegation_id]
            stable_fields = ("parent_execution_id", "parent_delegation_id", "depth", "justification", "scope_sha256", "scope_expansion", "authorization_ref")
            if any(previous.get(field) != delegation.get(field) for field in stable_fields):
                raise ContractValidationError(f"delegation {delegation_id}: retry has conflicting lineage or content")
            if delegation_demands[delegation_id] != demand_id:
                raise ContractValidationError(f"delegation {delegation_id}: reused across demands")
        attempt_key = (delegation_id, execution["attempt_number"])
        signature = tuple(delegation.get(field) for field in (
            "parent_execution_id", "parent_delegation_id", "depth", "justification", "scope_sha256", "scope_expansion", "authorization_ref"
        ))
        if attempt_key in attempt_signatures:
            raise ContractValidationError(f"delegation {delegation_id}: duplicate attempt number")
        attempt_signatures[attempt_key] = signature

    for demand_id, demand in demands.items():
        demand_executions = executions_by_demand.get(demand_id, [])
        demand_delegations = [execution for execution in demand_executions if execution.get("delegation") is not None]
        schema_version = demand.get("schema_version")
        if schema_version == "3.0.0":
            root_execution_id = demand.get("root_execution_id")
            if root_execution_id is None:
                if demand_executions:
                    raise ContractValidationError(
                        f"demand {demand_id}: executions cannot be validated before root_execution_id is established"
                    )
                continue
            root = execution_ids.get(root_execution_id)
            if root is None:
                raise ContractValidationError(
                    f"demand {demand_id}: authoritative root execution {root_execution_id} does not exist"
                )
            if root.get("demand_id") != demand_id:
                raise ContractValidationError(
                    f"demand {demand_id}: authoritative root execution belongs to another demand"
                )
            if root.get("delegation") is not None:
                raise ContractValidationError(
                    f"demand {demand_id}: authoritative root execution must not be delegated"
                )
            non_delegated = [item for item in demand_executions if item.get("delegation") is None]
            if len(non_delegated) != 1 or non_delegated[0].get("execution_id") != root_execution_id:
                raise ContractValidationError(
                    f"demand {demand_id}: non-delegated executions must uniquely match root_execution_id"
                )
        elif demand_delegations:
            raise ContractValidationError(
                f"demand {demand_id}: authoritative delegation lineage requires explicit migration to demand@3.0.0"
            )

        if demand_id not in per_demand:
            continue
        limits = effective_delegation_limits(demand)
        if schema_version != "3.0.0":
            raise ContractValidationError(
                f"demand {demand_id}: authoritative delegation lineage requires explicit migration to demand@3.0.0"
            )
        if demand.get("root_execution_id") is None:
            raise ContractValidationError(
                f"demand {demand_id}: delegation lineage requires an established root_execution_id"
            )
        delegation_ids = per_demand[demand_id]
        if len(delegation_ids) > limits["max_delegations_per_demand"]:
            raise ContractValidationError(f"demand {demand_id}: delegation count exceeds approved limit")

    lineage_dependencies: dict[str, tuple[str, ...]] = {}
    for delegation_id, delegation in delegations.items():
        parent_execution = delegation["parent_execution_id"]
        parent = execution_ids.get(parent_execution)
        if parent is None or parent["demand_id"] != delegation_demands[delegation_id]:
            raise ContractValidationError(f"delegation {delegation_id}: parent execution is missing or belongs to another demand")
        parent_delegation_id = delegation.get("parent_delegation_id")
        if parent_delegation_id is None:
            if parent_execution != demands[delegation_demands[delegation_id]].get("root_execution_id"):
                raise ContractValidationError(
                    f"delegation {delegation_id}: root delegation must reference the authoritative root_execution_id"
                )
            if parent.get("delegation") is not None:
                raise ContractValidationError(
                    f"delegation {delegation_id}: root delegation must reference a non-delegated root execution"
                )
            lineage_dependencies[delegation_id] = ()
        else:
            parent_delegation = delegations.get(parent_delegation_id)
            if parent_delegation is None:
                raise ContractValidationError(f"delegation {delegation_id}: parent delegation does not exist")
            if (
                parent.get("delegation") is None
                or parent["delegation"].get("delegation_id") != parent_delegation_id
            ):
                raise ContractValidationError(f"delegation {delegation_id}: parent execution does not match parent delegation")
            lineage_dependencies[delegation_id] = (parent_delegation_id,)

    lineage_order = _deterministic_topological_order(
        lineage_dependencies, context="delegation lineage"
    )
    derived_depths: dict[str, int] = {}
    for delegation_id in lineage_order:
        parents = lineage_dependencies[delegation_id]
        derived_depth = 1 if not parents else derived_depths[parents[0]] + 1
        if delegations[delegation_id]["depth"] != derived_depth:
            raise ContractValidationError(
                f"delegation {delegation_id}: declared depth does not follow validated lineage"
            )
        derived_depths[delegation_id] = derived_depth

def validate_event_journal(events: Sequence[Mapping[str, Any]]) -> None:
    """Validate journal identity/revision invariants; does not persist or repair state."""
    event_ids: set[str] = set()
    operation_ids: dict[str, Mapping[str, Any]] = {}
    expected_revision = 1
    demand_id: str | None = None
    journal_version: str | None = None
    for event in events:
        event_version = event.get("schema_version")
        if event_version not in {"2.0.0", "3.0.0", "4.0.0"}:
            raise ContractValidationError("journal contains an unsupported event schema version")
        if journal_version is None:
            journal_version = event_version
        elif event_version != journal_version:
            raise ContractValidationError("a journal cannot mix event schema versions")
        if event["event_id"] in event_ids:
            raise ContractValidationError(f"duplicate event_id: {event['event_id']}")
        event_ids.add(event["event_id"])
        operation_id = event["operation_id"]
        if operation_id in operation_ids:
            prior = operation_ids[operation_id]
            if all(prior.get(field) == event.get(field) for field in ("demand_id", "event_type", "payload")):
                raise ContractValidationError(f"duplicate journal transition for operation_id: {operation_id}")
            raise ContractValidationError(f"conflicting journal content for operation_id: {operation_id}")
        operation_ids[operation_id] = event
        if demand_id is None:
            demand_id = event["demand_id"]
        elif event["demand_id"] != demand_id:
            raise ContractValidationError("a demand journal cannot contain events for multiple demands")
        if event["revision"] != expected_revision:
            raise ContractValidationError(f"expected journal revision {expected_revision}; got {event['revision']}")
        if event["previous_revision"] != expected_revision - 1:
            raise ContractValidationError(f"event {event['event_id']}: previous_revision linkage is invalid")
        expected_revision += 1
        if event_version == "2.0.0":
            _validate_event_payload(event)
        elif event_version == "3.0.0":
            _validate_event_payload_v3(event)
        else:
            _validate_event_payload_v4(event)


def _validate_event_payload_v4(event: Mapping[str, Any]) -> None:
    """Validate event@4 payload shape and procedural provenance fields."""
    common = {"authorization_kind"}
    required_by_type = {
        "demand_created": {"demand_sha256", "demand_schema_id", "delegation_limits", "initial_status", "assurance_mode"},
        "demand_status_transition": {"from_status", "to_status"},
        "correction_cycle_incremented": {"correction_cycles"},
        "execution_attempt_recorded": {"task_id", "execution_id", "attempt_number", "execution_sha256"},
        "execution_attempt_finished": {"execution_id", "attempt_number", "execution_outcome"},
        "root_execution_established": {"root_execution_id", "execution_sha256"},
        "assisted_checkpoint_recorded": {"checkpoint_type", "action_scope_sha256", "artifact_manifest_sha256"},
        "delegation_recorded": {"delegation_id", "execution_id", "attempt_number", "root_execution_id", "parent_execution_id", "parent_delegation_id", "depth", "justification", "scope_sha256", "scope_expansion"},
        "approval_reference_recorded": {"approval_id", "approval_sha256", "action", "action_scope_sha256", "artifact_manifest_sha256", "repository_revision", "authority_ref", "policy_revision"},
        "external_operation_state_changed": {"external_operation_id", "external_operation_type", "outcome"},
        "legacy_migration_recorded": {"migration_id", "source_contract_name", "source_contract_version", "source_schema_id", "source_sha256"},
    }
    optional_by_type = {
        "execution_attempt_finished": {"result_sha256"},
        "assisted_checkpoint_recorded": {"execution_id", "attempt_number", "supervisor_ref"},
        "delegation_recorded": {"authorization_ref"},
        "external_operation_state_changed": {"result_sha256"},
    }
    event_type = event.get("event_type")
    payload = event.get("payload")
    if event_type not in required_by_type or not isinstance(payload, Mapping):
        raise ContractValidationError("event@4.0.0 has an unsupported type or payload")
    if payload.get("authorization_kind") not in {"assisted_procedural", "enforced_authenticated"}:
        raise ContractValidationError("event@4.0.0 requires a recognized authorization kind")
    required = required_by_type[event_type] | common
    missing = sorted(required - payload.keys())
    allowed = required | optional_by_type.get(event_type, set())
    if event_type == "demand_created":
        allowed |= {"assurance_mode"}
    unexpected = sorted(payload.keys() - allowed)
    if missing:
        raise ContractValidationError(f"event {event.get('event_id')}: {event_type} payload missing {', '.join(missing)}")
    if unexpected:
        raise ContractValidationError(f"event {event.get('event_id')}: {event_type} payload has unexpected fields")
    if event_type == "demand_created" and payload.get("assurance_mode") not in {"assisted", "enforced"}:
        raise ContractValidationError("demand_created requires an explicit assurance mode")
    if event_type == "assisted_checkpoint_recorded":
        checkpoint_type = payload.get("checkpoint_type")
        if checkpoint_type not in {"execution_start", "completion_review"}:
            raise ContractValidationError("checkpoint type is unsupported")
        if checkpoint_type == "execution_start" and not {"execution_id", "attempt_number"} <= payload.keys():
            raise ContractValidationError("execution_start checkpoint requires an execution and attempt")
        if checkpoint_type == "completion_review" and ({"execution_id", "attempt_number"} & payload.keys()):
            raise ContractValidationError("completion_review checkpoint cannot name an execution attempt")
    if event_type == "execution_attempt_finished":
        if payload["execution_outcome"] == "completed" and not payload.get("result_sha256"):
            raise ContractValidationError("completed execution attempt requires a result digest")
        if payload["execution_outcome"] != "completed" and payload.get("result_sha256") is not None:
            raise ContractValidationError("non-completed execution attempt cannot carry a result digest")


def _validate_event_payload_v3(event: Mapping[str, Any]) -> None:
    required = {
        "demand_created": {"demand_sha256", "demand_schema_id", "delegation_limits", "initial_status"},
        "demand_status_transition": {"from_status", "to_status"},
        "correction_cycle_incremented": {"correction_cycles"},
        "execution_attempt_recorded": {"task_id", "execution_id", "attempt_number", "execution_sha256"},
        "execution_attempt_finished": {"execution_id", "attempt_number", "execution_outcome"},
        "root_execution_established": {"root_execution_id", "execution_sha256"},
        "delegation_recorded": {
            "delegation_id", "execution_id", "attempt_number", "root_execution_id",
            "parent_execution_id", "parent_delegation_id", "depth", "justification",
            "scope_sha256", "scope_expansion",
        },
        "approval_reference_recorded": {
            "approval_id", "approval_sha256", "action", "action_scope_sha256",
            "artifact_manifest_sha256", "repository_revision", "authority_ref", "policy_revision",
        },
        "external_operation_state_changed": {"external_operation_id", "external_operation_type", "outcome"},
        "legacy_migration_recorded": {
            "migration_id", "source_contract_name", "source_contract_version", "source_schema_id", "source_sha256",
        },
    }
    allowed = {
        "demand_created": required["demand_created"],
        "demand_status_transition": required["demand_status_transition"],
        "correction_cycle_incremented": required["correction_cycle_incremented"],
        "execution_attempt_recorded": required["execution_attempt_recorded"],
        "execution_attempt_finished": required["execution_attempt_finished"] | {"result_sha256"},
        "root_execution_established": required["root_execution_established"],
        "delegation_recorded": required["delegation_recorded"] | {"authorization_ref"},
        "approval_reference_recorded": required["approval_reference_recorded"],
        "external_operation_state_changed": required["external_operation_state_changed"] | {"result_sha256"},
        "legacy_migration_recorded": required["legacy_migration_recorded"],
    }
    event_type = event.get("event_type")
    payload = event.get("payload")
    if event_type not in required or not isinstance(payload, Mapping):
        raise ContractValidationError("event@3.0.0 has an unsupported type or payload")
    missing = sorted(required[event_type] - payload.keys())
    unexpected = sorted(payload.keys() - allowed[event_type])
    if missing:
        raise ContractValidationError(f"event {event.get('event_id')}: {event_type} payload missing {', '.join(missing)}")
    if unexpected:
        raise ContractValidationError(f"event {event.get('event_id')}: {event_type} payload has unexpected fields")
    if event_type == "delegation_recorded":
        if payload["scope_expansion"] and not payload.get("authorization_ref"):
            raise ContractValidationError("scope-expanding delegation requires an authorization reference")
        if not payload["scope_expansion"] and payload.get("authorization_ref") is not None:
            raise ContractValidationError("non-expanding delegation must not carry an authorization reference")
    if event_type == "external_operation_state_changed":
        if payload["outcome"] == "reconciled" and not payload.get("result_sha256"):
            raise ContractValidationError("reconciled external operation requires a result digest")
        if payload["outcome"] != "reconciled" and payload.get("result_sha256") is not None:
            raise ContractValidationError("unreconciled external operation cannot carry a result digest")
    if event_type == "execution_attempt_finished":
        if payload["execution_outcome"] == "completed" and not payload.get("result_sha256"):
            raise ContractValidationError("completed execution attempt requires a result digest")
        if payload["execution_outcome"] != "completed" and payload.get("result_sha256") is not None:
            raise ContractValidationError("non-completed execution attempt cannot carry a result digest")


def _validate_event_payload(event: Mapping[str, Any]) -> None:
    required = {
        "demand_created": {"demand_sha256"},
        "demand_status_transition": {"from_status", "to_status"},
        "correction_cycle_incremented": {"correction_cycles"},
        "execution_attempt_recorded": {"task_id", "execution_id", "attempt_number"},
        "delegation_recorded": {"delegation_id", "parent_execution_id", "depth", "justification"},
        "approval_reference_recorded": {"approval_id", "artifact_sha256", "repository_revision", "authority_ref"},
        "external_operation_state_changed": {"external_operation_id", "external_operation_type", "outcome"},
    }
    event_type = event["event_type"]
    missing = sorted(required[event_type] - event["payload"].keys())
    if missing:
        raise ContractValidationError(f"event {event['event_id']}: {event_type} payload missing {', '.join(missing)}")
    allowed = {
        "demand_created": {"demand_sha256"},
        "demand_status_transition": {"from_status", "to_status"},
        "correction_cycle_incremented": {"correction_cycles"},
        "execution_attempt_recorded": {"task_id", "execution_id", "attempt_number"},
        "delegation_recorded": {"delegation_id", "parent_execution_id", "depth", "justification"},
        "approval_reference_recorded": {"approval_id", "artifact_sha256", "repository_revision", "authority_ref"},
        "external_operation_state_changed": {"external_operation_id", "external_operation_type", "outcome"},
    }
    unexpected = sorted(event["payload"].keys() - allowed[event_type])
    if unexpected:
        raise ContractValidationError(f"event {event['event_id']}: {event_type} payload has unexpected fields")


def reconcile_operation_retry(existing: Mapping[str, Any], proposed: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the already committed event for an equivalent retry; reject conflicting reuse."""
    if existing.get("operation_id") != proposed.get("operation_id"):
        raise ContractValidationError("operation retry identity does not match")
    stable = ("demand_id", "event_type", "payload")
    if any(existing.get(field) != proposed.get(field) for field in stable):
        raise ContractValidationError("operation_id was retried with conflicting content")
    return existing

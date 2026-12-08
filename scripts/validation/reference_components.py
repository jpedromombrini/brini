"""Validation for portable reference profiles, Agent Skills, and local metadata."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from contracts import ContractValidationError, _deterministic_topological_order


_SKILL_IDENTIFIER = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_CAPABILITY_LABEL = re.compile(r"^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*$")
_SKILL_FIELDS = {
    "name",
    "description",
    "license",
    "compatibility",
    "metadata",
    "allowed-tools",
}


def validate_agent_skills_document(document: Mapping[str, Any], skill_directory: Path) -> None:
    """Validate the pinned Agent Skills frontmatter requirements for one skill."""
    unknown = sorted(set(document) - _SKILL_FIELDS)
    if unknown:
        raise ContractValidationError(
            f"{skill_directory}: unsupported Agent Skills frontmatter fields: {', '.join(unknown)}"
        )

    name = document.get("name")
    valid_name = (
        isinstance(name, str)
        and bool(name)
        and all(char == "-" or (char.isalnum() and (not char.isalpha() or char.islower())) for char in name)
        and not name.startswith("-")
        and not name.endswith("-")
        and "--" not in name
    )
    if not valid_name:
        raise ContractValidationError(f"{skill_directory}: skill name must use lowercase alphanumerics and single hyphens")
    if len(name) > 64 or name != skill_directory.name:
        raise ContractValidationError(f"{skill_directory}: skill name must match its directory and be at most 64 characters")

    description = document.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ContractValidationError(f"{skill_directory}: description must contain 1 to 1024 characters")
    for field, maximum in (("license", None), ("compatibility", 500), ("allowed-tools", None)):
        value = document.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip() or (maximum and len(value) > maximum)):
            limit = f"1 to {maximum}" if maximum else "a non-empty string"
            raise ContractValidationError(f"{skill_directory}: {field} must be {limit}")

    metadata = document.get("metadata")
    if metadata is not None and (
        not isinstance(metadata, Mapping)
        or any(not isinstance(key, str) or not isinstance(value, str) for key, value in metadata.items())
    ):
        raise ContractValidationError(f"{skill_directory}: metadata must map strings to strings")


def validate_agent_skill_references(agent: Mapping[str, Any], skill_ids: set[str]) -> None:
    skills = agent.get("skills", {})
    referenced: list[str] = []
    for relation in ("required", "optional", "dynamic"):
        values = skills.get(relation, [])
        if not isinstance(values, Sequence) or isinstance(values, str):
            raise ContractValidationError(f"agent {agent.get('id')}: {relation} skills must be an array")
        missing = sorted(set(values) - skill_ids)
        if missing:
            raise ContractValidationError(
                f"agent {agent.get('id')}: {relation} skills are not in the local catalog: {', '.join(missing)}"
            )
        referenced.extend(values)
    if len(referenced) != len(set(referenced)):
        raise ContractValidationError(f"agent {agent.get('id')}: a skill cannot appear in multiple selection classes")


def validate_task_skill_references(task: Mapping[str, Any], skill_ids: set[str]) -> None:
    skills = task.get("skills", [])
    if not isinstance(skills, Sequence) or isinstance(skills, str):
        raise ContractValidationError(f"task {task.get('task_id')}: skills must be an array")
    unknown = sorted(set(skills) - skill_ids)
    if unknown:
        raise ContractValidationError(
            f"task {task.get('task_id')}: unknown skill references: {', '.join(unknown)}"
        )


def validate_skill_catalog(catalog: Any, discovered_skill_ids: set[str]) -> list[str]:
    """Validate declarative local skill relationships without making them authority."""
    if not isinstance(catalog, Mapping) or set(catalog) != {"catalog_version", "skills"}:
        raise ContractValidationError("skill catalog must contain only catalog_version and skills")
    if catalog["catalog_version"] != "1.0.0" or not isinstance(catalog["skills"], list):
        raise ContractValidationError("skill catalog requires version 1.0.0 and a skills array")

    entries: dict[str, Mapping[str, Any]] = {}
    for index, entry in enumerate(catalog["skills"]):
        context = f"skill catalog entry {index}"
        if not isinstance(entry, Mapping) or set(entry) != {
            "id", "dependencies", "related_knowledge", "capability_labels"
        }:
            raise ContractValidationError(f"{context}: invalid fields")
        skill_id = entry["id"]
        if not isinstance(skill_id, str) or not _SKILL_IDENTIFIER.fullmatch(skill_id):
            raise ContractValidationError(f"{context}: invalid skill identifier")
        if skill_id in entries:
            raise ContractValidationError(f"duplicate skill catalog identifier: {skill_id}")
        entries[skill_id] = entry

        for relation in ("dependencies", "related_knowledge", "capability_labels"):
            values = entry[relation]
            if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
                raise ContractValidationError(f"skill {skill_id}: {relation} must be an array of non-empty strings")
            if len(values) != len(set(values)):
                raise ContractValidationError(f"skill {skill_id}: duplicate values in {relation}")
        invalid_labels = sorted(
            label for label in entry["capability_labels"] if not _CAPABILITY_LABEL.fullmatch(label)
        )
        if invalid_labels:
            raise ContractValidationError(f"skill {skill_id}: invalid descriptive capability labels")

    catalog_ids = set(entries)
    if catalog_ids != discovered_skill_ids:
        missing = sorted(discovered_skill_ids - catalog_ids)
        stale = sorted(catalog_ids - discovered_skill_ids)
        raise ContractValidationError(
            f"skill catalog and SKILL.md inventory differ; missing={missing}; stale={stale}"
        )

    dependencies = {skill_id: entry["dependencies"] for skill_id, entry in entries.items()}
    order = _deterministic_topological_order(dependencies, context="mandatory skill dependencies")
    for skill_id, entry in entries.items():
        related = set(entry["related_knowledge"])
        unknown = sorted(related - catalog_ids)
        if unknown:
            raise ContractValidationError(
                f"skill {skill_id}: unknown related-knowledge references: {', '.join(unknown)}"
            )
        if skill_id in related:
            raise ContractValidationError(f"skill {skill_id}: self-reference is invalid")

    return order

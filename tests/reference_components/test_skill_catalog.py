from __future__ import annotations

from pathlib import Path

import pytest

from contracts import ContractValidationError
from reference_components import (
    validate_agent_skill_references,
    validate_skill_catalog,
    validate_task_skill_references,
)


ROOT = Path(__file__).resolve().parents[2]


def test_catalog_is_deterministic_and_matches_skill_inventory(catalog, skills):
    skill_ids = set(skills)
    order = validate_skill_catalog(catalog, skill_ids)
    assert order == validate_skill_catalog(catalog, skill_ids)
    assert set(order) == skill_ids
    # Optional related-knowledge edges intentionally contain a cycle and are not
    # treated as mandatory dependencies or as an instruction to disclose context.
    entries = {entry["id"]: entry for entry in catalog["skills"]}
    assert "quality-engineering" in entries["software-engineering"]["related_knowledge"]
    assert "software-engineering" in entries["quality-engineering"]["related_knowledge"]


def test_catalog_rejects_duplicate_skill_identifiers(mutable_catalog, skills):
    mutable_catalog["skills"].append(dict(mutable_catalog["skills"][0]))
    with pytest.raises(ContractValidationError, match="duplicate skill catalog identifier"):
        validate_skill_catalog(mutable_catalog, set(skills))


def test_catalog_rejects_missing_mandatory_dependency(mutable_catalog, skills):
    mutable_catalog["skills"][1]["dependencies"] = ["unlisted-skill"]
    with pytest.raises(ContractValidationError, match="missing mandatory dependencies"):
        validate_skill_catalog(mutable_catalog, set(skills))


def test_catalog_rejects_mandatory_dependency_cycle(mutable_catalog, skills):
    requirements = next(item for item in mutable_catalog["skills"] if item["id"] == "requirements-analysis")
    requirements["dependencies"] = ["software-engineering"]
    with pytest.raises(ContractValidationError, match="Cycle detected"):
        validate_skill_catalog(mutable_catalog, set(skills))


def test_catalog_rejects_unknown_optional_related_knowledge(mutable_catalog, skills):
    mutable_catalog["skills"][0]["related_knowledge"] = ["missing-skill"]
    with pytest.raises(ContractValidationError, match="unknown related-knowledge references"):
        validate_skill_catalog(mutable_catalog, set(skills))


def test_catalog_rejects_duplicate_relationships_and_labels(mutable_catalog, skills):
    mutable_catalog["skills"][0]["related_knowledge"] = ["quality-engineering"] * 2
    with pytest.raises(ContractValidationError, match="duplicate values"):
        validate_skill_catalog(mutable_catalog, set(skills))


def test_catalog_rejects_inventory_mismatch(catalog, skills):
    with pytest.raises(ContractValidationError, match="inventory differ"):
        validate_skill_catalog(catalog, set(skills) | {"unlisted-skill"})


def test_catalog_rejects_permission_metadata(catalog, skills):
    catalog_with_permission = {**catalog, "permissions": {"source.write": True}}
    with pytest.raises(ContractValidationError, match="only catalog_version and skills"):
        validate_skill_catalog(catalog_with_permission, set(skills))


def test_agent_and_task_skill_references_must_resolve(agents, skills):
    valid_ids = set(skills)
    for agent in agents.values():
        validate_agent_skill_references(agent, valid_ids)
    task = {"task_id": "TASK-REFERENCE", "skills": ["requirements-analysis"]}
    validate_task_skill_references(task, valid_ids)
    invalid_agent = {"id": "agent-invalid", "skills": {"required": ["missing-skill"]}}
    with pytest.raises(ContractValidationError, match="not in the local catalog"):
        validate_agent_skill_references(invalid_agent, valid_ids)
    with pytest.raises(ContractValidationError, match="unknown skill references"):
        validate_task_skill_references({"task_id": "TASK-INVALID", "skills": ["missing-skill"]}, valid_ids)

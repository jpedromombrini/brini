from __future__ import annotations

from pathlib import Path

import pytest

from contracts import ContractValidationError
from reference_components import validate_agent_skills_document


def test_all_reference_skills_match_pinned_standard_frontmatter(skills):
    root = Path(__file__).resolve().parents[2] / "skills"
    for skill_id, document in skills.items():
        validate_agent_skills_document(document, root / skill_id)
        assert document["name"] == skill_id
        assert 0 < len(document["description"]) <= 1024


@pytest.mark.parametrize(
    ("name", "directory", "description"),
    [
        ("valid-lowercase-12", "valid-lowercase-12", "A valid skill description."),
        ("café-analysis", "café-analysis", "Unicode lowercase names follow the pinned standard."),
    ],
)
def test_standard_valid_names_are_accepted(name, directory, description):
    validate_agent_skills_document({"name": name, "description": description}, Path(directory))


@pytest.mark.parametrize(
    "document,directory",
    [
        ({"name": "Uppercase", "description": "Invalid case."}, "Uppercase"),
        ({"name": "-leading", "description": "Invalid prefix."}, "-leading"),
        ({"name": "trailing-", "description": "Invalid suffix."}, "trailing-"),
        ({"name": "double--hyphen", "description": "Invalid repeated hyphen."}, "double--hyphen"),
        ({"name": "a" * 65, "description": "Too long."}, "a" * 65),
        ({"name": "valid-name", "description": ""}, "valid-name"),
        ({"name": "valid-name", "description": "d" * 1025}, "valid-name"),
        ({"name": "valid-name", "description": "Valid description.", "unknown": "field"}, "valid-name"),
        ({"name": "valid-name", "description": "Valid description.", "metadata": {"key": 1}}, "valid-name"),
        ({"name": "valid-name", "description": "Valid description.", "compatibility": "c" * 501}, "valid-name"),
    ],
)
def test_invalid_standard_frontmatter_is_rejected(document, directory):
    with pytest.raises(ContractValidationError):
        validate_agent_skills_document(document, Path(directory))


def test_skill_name_must_match_directory():
    with pytest.raises(ContractValidationError, match="match its directory"):
        validate_agent_skills_document(
            {"name": "skill-one", "description": "Valid description."}, Path("skill-two")
        )


def test_skill_authority_is_not_encoded_in_catalog_or_profiles(agents, catalog, skills):
    assert "allowed-tools" not in skills["requirements-analysis"]
    assert "allowed-tools" not in skills["software-engineering"]
    assert "allowed-tools" not in skills["quality-engineering"]
    assert all("permissions" not in item for item in catalog["skills"])
    assert all("approval.self" in agent["restrictions"] for agent in agents.values())


def test_progressive_disclosure_remains_non_authoritative():
    guidance = (Path(__file__).resolve().parents[2] / "workflows/README.md").read_text()
    assert "do not trigger disclosure" in guidance
    assert "grant context access" in guidance
    assert "D31 allowlisting" in guidance or "allowlist" in guidance
    assert "E0.4" in guidance

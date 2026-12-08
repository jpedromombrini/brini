from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/validation"))
sys.path.insert(0, str(ROOT / "scripts"))

from context_resolution import resolve_context  # noqa: E402


@pytest.fixture
def context_case(tmp_path):
    project = tmp_path / "project"
    skills = tmp_path / "skills"
    project.mkdir()
    (project / "context.md").write_text("Synthetic project context.", encoding="utf-8")
    skill_dir = skills / "alpha"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Alpha\n", encoding="utf-8")
    base_dir = skills / "base"
    base_dir.mkdir()
    (base_dir / "SKILL.md").write_text("# Base\n", encoding="utf-8")
    policy = {
        "policy_version": "1.0.0",
        "project_id": "fixture-project",
        "revision": "fixture-r1",
        "classifications": {"public": "allow", "restricted": "deny"},
        "mandatory_prohibitions": ["restricted"],
        "allowed_skills": ["alpha", "base"],
        "denied_sources": [],
        "exceptions": [],
        "sources": [
            {"source_id": "project-context", "kind": "project", "root_id": "project", "path": "context.md", "classification": "public"},
            {"source_id": "skill-alpha", "kind": "skill_document", "skill_id": "alpha", "root_id": "skills", "path": "alpha/SKILL.md", "classification": "public"},
            {"source_id": "skill-base", "kind": "skill_document", "skill_id": "base", "root_id": "skills", "path": "base/SKILL.md", "classification": "public"},
        ],
    }
    catalog = {"catalog_version": "1.0.0", "skills": [
        {"id": "base", "dependencies": [], "related_knowledge": ["optional"], "capability_labels": []},
        {"id": "alpha", "dependencies": ["base"], "related_knowledge": [], "capability_labels": []},
        {"id": "optional", "dependencies": [], "related_knowledge": [], "capability_labels": []},
    ]}
    grants = {"skills": ["alpha", "base"], "sources": ["project-context", "skill-alpha", "skill-base"]}

    def resolve(**overrides):
        args = {
            "policy": policy,
            "trusted_roots": {"project": project, "skills": skills},
            "skill_catalog": catalog,
            "project_skill_ids": ["alpha"],
            "project_context_paths": ["context.md"],
            "selected_skills": [],
            "selected_source_ids": ["project-context"],
            "agent_permissions": grants,
            "task_permissions": grants,
        }
        args.update(overrides)
        return resolve_context(**args)

    return {"project": project, "skills": skills, "policy": policy, "catalog": catalog, "grants": grants, "resolve": resolve}

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for location in (ROOT, ROOT / "scripts", ROOT / "scripts/validation"):
    if str(location) not in sys.path:
        sys.path.insert(0, str(location))

from adapters.generic.adapter import ContextConfiguration, GenericAdapter  # noqa: E402
from state import StateStore  # noqa: E402


@pytest.fixture
def adapter_case(tmp_path):
    project = tmp_path / "project"
    skill_root = tmp_path / "skills"
    state_root = tmp_path / "state"
    project.mkdir()
    skill_root.mkdir()
    state_root.mkdir()
    (project / "spec.md").write_text("Synthetic bug: reject negative item quantities.", encoding="utf-8")
    (project / "src").mkdir()
    (skill_root / "software-engineering").mkdir()
    (skill_root / "software-engineering" / "SKILL.md").write_text(
        "# Synthetic Engineering Skill\nUse the authorized task inputs and validate the result.\n",
        encoding="utf-8",
    )
    spec_hash = hashlib.sha256((project / "spec.md").read_bytes()).hexdigest()
    policy = {
        "policy_version": "1.0.0",
        "project_id": "fixture-project",
        "revision": "fixture-r1",
        "classifications": {"public": "allow", "restricted": "deny"},
        "mandatory_prohibitions": ["restricted"],
        "allowed_skills": ["software-engineering"],
        "denied_sources": [],
        "exceptions": [],
        "sources": [
            {"source_id": "input-spec", "kind": "project", "root_id": "project", "path": "spec.md", "classification": "public"},
            {"source_id": "output-program", "kind": "project", "root_id": "project", "path": "src/Program.cs", "classification": "public"},
            {"source_id": "skill-engineering", "kind": "skill_document", "skill_id": "software-engineering", "root_id": "skills", "path": "software-engineering/SKILL.md", "classification": "public"},
        ],
    }
    grants = {"skills": ["software-engineering"], "sources": ["input-spec", "output-program", "skill-engineering"]}
    context_config = ContextConfiguration(
        policy=policy,
        trusted_roots={"project": project, "skills": skill_root},
        skill_catalog={"catalog_version": "1.0.0", "skills": [{
            "id": "software-engineering", "dependencies": [], "related_knowledge": [], "capability_labels": [],
        }]},
        project_skill_ids=["software-engineering"],
        required_skill_ids=["software-engineering"],
        project_context_paths=["spec.md", "src/Program.cs"],
        agent_permissions=grants,
        task_permissions=dict(grants),
    )
    demand = {
        "schema_version": "3.0.0", "demand_id": "DEM-E06", "project_id": "fixture-project",
        "objective": "Fix negative quantity validation in a synthetic API.",
        "workflow_id": "direct-engineering", "library_revision": "synthetic-r1",
        "root_execution_id": None,
    }
    task = {
        "schema_version": "2.0.0", "task_id": "TASK-E06", "demand_id": "DEM-E06",
        "agent_id": "engineering", "objective": demand["objective"],
        "inputs": [{"path": "spec.md", "sha256": spec_hash, "type": "text/markdown"}],
        "skills": ["software-engineering"], "acceptance_criteria": ["Negative quantities are rejected."],
        "requested_capabilities": ["engineering.implementation"], "expected_artifacts": ["src/Program.cs"],
    }
    package = GenericAdapter().prepare(
        demand=demand, task=task, execution_id="EXEC-E06", library_revision="synthetic-r1",
        workspace_root=project, context=context_config, created_at="2026-12-05T12:00:00Z",
    )
    return {
        "adapter": GenericAdapter(), "package": package, "context": context_config,
        "project": project, "state_root": state_root,
        "store": StateStore(state_root, "DEM-E06"),
    }

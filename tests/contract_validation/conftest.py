from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/validation"))

from contracts import ContractRegistry, load_json, load_yaml, load_yaml_text  # noqa: E402
from validate import frontmatter  # noqa: E402


@pytest.fixture(scope="session")
def registry():
    return ContractRegistry()


@pytest.fixture(scope="session")
def legacy_instances():
    valid_task = load_json(ROOT / "tests/fixtures/task.valid.json")
    approval = {
        "schema_version": "1.0.0", "approval_id": "APR-1", "demand_id": "DEM-1",
        "scope": "Validate synthetic demand", "artifacts": [{"path": "result.md", "sha256": "a" * 64, "type": "text/markdown"}],
        "approved_by": "human-reference", "decision": "approved", "created_at": "2026-11-01T12:00:00Z",
    }
    demand = {
        "schema_version": "1.0.0", "demand_id": "DEM-1", "project_id": "PROJECT-1",
        "objective": "Synthetic objective", "workflow_id": "reference", "library_revision": "a" * 40,
    }
    event = {
        "schema_version": "1.0.0", "event_id": "EVT-1", "demand_id": "DEM-1", "revision": 1,
        "from_status": "created", "to_status": "discovery", "created_at": "2026-11-01T12:00:00Z",
    }
    execution = {
        "schema_version": "1.0.0", "execution_id": "EXEC-1", "task_id": "TASK-001", "adapter_id": "generic",
        "library_revision": "a" * 40, "context_sha256": "b" * 64, "created_at": "2026-11-01T12:00:00Z",
    }
    lock = {"schema_version": "1.0.0", "library_version": "0.1.0", "revision": "a" * 40, "contract_version": "1.0.0"}
    override = {"agent": "business-analyst", "skills": {"add": [], "remove": []}, "instructions_append": "", "deny": []}
    result = {
        "schema_version": "1.0.0", "task_id": "TASK-001", "execution_id": "EXEC-1", "agent_id": "business-analyst",
        "status": "completed", "summary": "Synthetic result", "artifacts": [],
        "validation": {"status": "passed", "tests_passed": 0, "tests_failed": 0}, "risks": [], "blockers": [],
    }
    state = {
        "schema_version": "1.0.0", "demand_id": "DEM-1", "revision": 1,
        "status": "discovery", "correction_cycles": 0, "last_event_id": "EVT-1",
    }
    samples = {
        "adapter": load_yaml(ROOT / "adapters/generic/adapter.yaml"),
        "agent": frontmatter(ROOT / "agents/business-analyst/AGENT.md"),
        "approval": approval,
        "demand": demand,
        "event": event,
        "execution": execution,
        "lock": lock,
        "override": override,
        "project": load_yaml(ROOT / "examples/dotnet-project/.bach/project.yaml"),
        "result": result,
        "skill": frontmatter(ROOT / "skills/management/requirements-analysis/SKILL.md"),
        "state": state,
        "task": valid_task,
        "workflow": load_yaml(ROOT / "workflows/reference.yaml"),
    }
    return copy.deepcopy(samples)


@pytest.fixture
def valid_execution_v2(registry):
    revisions = []
    for name, version in (("execution", "2.0.0"), ("task", "1.0.0"), ("result", "2.0.0")):
        entry, _ = registry.resolve(name, version)
        revisions.append({
            "logical_name": name,
            "version": version,
            "schema_id": entry["schema_id"],
            "schema_sha256": entry["schema_sha256"],
        })
    return {
        "schema_version": "2.0.0", "execution_id": "EXEC-2", "demand_id": "DEM-2", "task_id": "TASK-2",
        "adapter_id": "generic", "library_revision": "a" * 40, "context_sha256": "b" * 64,
        "created_at": "2026-11-01T12:00:00Z", "execution_strategy": "direct", "attempt_number": 1,
        "contract_revisions": revisions,
    }


@pytest.fixture
def valid_demand_v2():
    return {
        "schema_version": "2.0.0", "demand_id": "DEM-2", "project_id": "PROJECT-1",
        "objective": "Synthetic objective", "workflow_id": "reference", "library_revision": "a" * 40,
        "delegation_limits": {
            "max_simultaneous_agent_executions": 1,
            "max_delegation_depth": 2,
            "max_delegations_per_demand": 5,
            "justification_required": True,
        },
        "budget": {
            "requirement": "advisory",
            "limits": [{"metric": "duration", "maximum": 120, "unit": "seconds"}],
        },
    }


@pytest.fixture
def valid_demand_v3(valid_demand_v2):
    demand = copy.deepcopy(valid_demand_v2)
    demand["schema_version"] = "3.0.0"
    demand["root_execution_id"] = "EXEC-ROOT"
    return demand


@pytest.fixture
def valid_event_v2():
    return {
        "schema_version": "2.0.0", "event_id": "EVT-2", "operation_id": "OP-2", "demand_id": "DEM-2",
        "revision": 1, "previous_revision": 0, "event_type": "demand_status_transition",
        "payload": {"from_status": "created", "to_status": "discovery"},
        "created_at": "2026-11-01T12:00:00Z",
    }


@pytest.fixture
def valid_result_v2():
    return {
        "schema_version": "2.0.0", "task_id": "TASK-2", "execution_id": "EXEC-2", "agent_id": "business-analyst",
        "status": "completed", "summary": "Synthetic result", "artifacts": [],
        "validation": {"status": "passed", "tests_passed": 1, "tests_failed": 0}, "risks": [], "blockers": [],
        "metrics": [{"metric_id": "input_tokens", "value": 12, "unit": "tokens", "provenance": "reported", "source": "synthetic-executor"}],
    }

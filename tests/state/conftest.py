from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts/validation") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts/validation"))

from scripts.state.engine import canonical_json  # noqa: E402
from scripts.validation.contracts import ContractRegistry  # noqa: E402


@pytest.fixture(scope="session")
def registry():
    return ContractRegistry()


@pytest.fixture
def event_factory():
    counter = {"event": 0, "operation": 0}

    def make(event_type, payload, *, revision, demand_id="DEM-STATE", event_id=None, operation_id=None, created_at=None):
        counter["event"] += 1
        counter["operation"] += 1
        return {
            "schema_version": "3.0.0",
            "event_id": event_id or f"EVT-{counter['event']}",
            "operation_id": operation_id or f"OP-{counter['operation']}",
            "demand_id": demand_id,
            "revision": revision,
            "previous_revision": revision - 1,
            "event_type": event_type,
            "payload": copy.deepcopy(payload),
            "created_at": created_at or "2026-12-02T12:00:00Z",
        }

    return make


@pytest.fixture
def demand_created(event_factory):
    return event_factory(
        "demand_created",
        {
            "demand_sha256": "a" * 64,
            "demand_schema_id": "urn:uuid:e8c5f2b8-b5bb-4974-9110-761690d2edb6",
            "delegation_limits": {
                "max_simultaneous_agent_executions": 1,
                "max_delegation_depth": 2,
                "max_delegations_per_demand": 5,
                "justification_required": True,
            },
            "initial_status": "created",
        },
        revision=1,
    )


@pytest.fixture
def assisted_event_factory():
    counter = {"event": 0, "operation": 0}

    def make(event_type, payload, *, revision, demand_id="DEM-STATE", event_id=None, operation_id=None, created_at=None):
        counter["event"] += 1
        counter["operation"] += 1
        body = copy.deepcopy(payload)
        body.setdefault("authorization_kind", "assisted_procedural")
        return {
            "schema_version": "4.0.0",
            "event_id": event_id or f"A-EVT-{counter['event']}",
            "operation_id": operation_id or f"A-OP-{counter['operation']}",
            "demand_id": demand_id,
            "revision": revision,
            "previous_revision": revision - 1,
            "event_type": event_type,
            "payload": body,
            "created_at": created_at or "2026-12-05T12:00:00Z",
        }

    return make


@pytest.fixture
def assisted_demand_created(assisted_event_factory):
    return assisted_event_factory(
        "demand_created",
        {
            "demand_sha256": "a" * 64,
            "demand_schema_id": "urn:uuid:e8c5f2b8-b5bb-4974-9110-761690d2edb6",
            "delegation_limits": {
                "max_simultaneous_agent_executions": 1,
                "max_delegation_depth": 2,
                "max_delegations_per_demand": 5,
                "justification_required": True,
            },
            "initial_status": "created",
            "assurance_mode": "assisted",
        },
        revision=1,
    )


@pytest.fixture
def root_history(event_factory, demand_created):
    root = "EXEC-ROOT"
    events = [demand_created]
    events.append(event_factory(
        "execution_attempt_recorded",
        {"task_id": "TASK-1", "execution_id": root, "attempt_number": 1, "execution_sha256": "b" * 64},
        revision=2,
    ))
    events.append(event_factory(
        "root_execution_established",
        {"root_execution_id": root, "execution_sha256": "b" * 64}, revision=3,
    ))
    events.append(event_factory(
        "execution_attempt_finished",
        {"execution_id": root, "attempt_number": 1, "execution_outcome": "completed", "result_sha256": "c" * 64},
        revision=4,
    ))
    return events


@pytest.fixture
def state_root(tmp_path):
    root = tmp_path / "state-data"
    root.mkdir()
    return root


@pytest.fixture
def source_demand_v2():
    return {
        "schema_version": "2.0.0", "demand_id": "DEM-MIGRATE", "project_id": "PROJECT-1",
        "objective": "Synthetic migration demand", "workflow_id": "reference", "library_revision": "a" * 40,
        "delegation_limits": {"max_simultaneous_agent_executions": 1, "max_delegation_depth": 2,
                              "max_delegations_per_demand": 5, "justification_required": True},
        "budget": {"requirement": "advisory", "limits": [{"metric": "duration", "maximum": 120, "unit": "seconds"}]},
    }


@pytest.fixture
def source_execution_v2(registry):
    revisions = []
    for name, version in (("execution", "2.0.0"), ("task", "1.0.0"), ("result", "2.0.0")):
        entry, _ = registry.resolve(name, version)
        revisions.append({"logical_name": name, "version": version, "schema_id": entry["schema_id"],
                          "schema_sha256": entry["schema_sha256"]})
    return {
        "schema_version": "2.0.0", "execution_id": "EXEC-ROOT", "demand_id": "DEM-MIGRATE",
        "task_id": "TASK-1", "adapter_id": "generic", "library_revision": "a" * 40,
        "context_sha256": "b" * 64, "created_at": "2026-12-02T12:00:00Z", "execution_strategy": "direct",
        "attempt_number": 1, "contract_revisions": revisions,
    }


def document_digest(document):
    return hashlib.sha256(canonical_json(document)).hexdigest()

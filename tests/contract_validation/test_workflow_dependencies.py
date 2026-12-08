import pytest
from pathlib import Path

import contracts
from contracts import ContractValidationError, load_yaml, validate_task_graph, validate_workflow_graph

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/contracts"


def workflow(steps):
    return {"steps": steps}


def test_mandatory_dependency_dag_validation():
    valid = load_yaml(FIXTURES / "workflow-acyclic.yaml")
    first = validate_workflow_graph(valid)
    assert first == validate_workflow_graph(valid)
    reordered = workflow(list(reversed(valid["steps"])))
    assert first == validate_workflow_graph(reordered)
    assert first.index("build") < first.index("report")
    assert first.index("build") < first.index("test")


def test_duplicate_workflow_node_ids_are_rejected():
    with pytest.raises(ContractValidationError, match="duplicate workflow node"):
        validate_workflow_graph(workflow([{"id": "same", "depends_on": []}, {"id": "same", "depends_on": []}]))


def test_missing_mandatory_dependency_is_rejected_before_topological_sort(monkeypatch):
    def must_not_run(*args, **kwargs):
        raise AssertionError("topological sort must not run with missing dependencies")

    monkeypatch.setattr(contracts, "TopologicalSorter", must_not_run)
    with pytest.raises(ContractValidationError, match="missing mandatory dependencies"):
        validate_workflow_graph(load_yaml(FIXTURES / "workflow-missing-dependency.yaml"))


def test_self_dependency_is_rejected():
    with pytest.raises(ContractValidationError, match="self-dependency"):
        validate_workflow_graph(load_yaml(FIXTURES / "workflow-self-dependency.yaml"))


def test_mandatory_cycle_is_rejected():
    with pytest.raises(ContractValidationError, match="Cycle detected"):
        validate_workflow_graph(load_yaml(FIXTURES / "workflow-cycle.yaml"))


def test_unmodeled_optional_relationships_are_rejected_by_strict_workflow_contract(registry):
    document = workflow([
        {"id": "a", "agent": "agent-a", "depends_on": [], "related_knowledge": ["b"]},
        {"id": "b", "agent": "agent-b", "depends_on": [], "related_knowledge": ["a"]},
    ])
    document.update({"id": "workflow", "version": "1.0", "failure_policy": {
        "max_correction_cycles": 2, "on_limit_reached": "escalate-to-human"
    }})
    with pytest.raises(ContractValidationError):
        registry.validate("workflow", document)


def test_task_dependency_graph_accepts_dag_and_rejects_invalid_edges(registry):
    tasks = load_yaml(FIXTURES / "task-dependencies-acyclic.yaml")["tasks"]
    for task in tasks:
        registry.validate("task", task, "2.0.0")
    expected = validate_task_graph(tasks)
    assert expected == validate_task_graph(list(reversed(tasks)))
    assert expected.index("TASK-A") < expected.index("TASK-B")
    assert expected.index("TASK-A") < expected.index("TASK-C")

    missing = load_yaml(FIXTURES / "task-dependencies-missing.yaml")["tasks"]
    for task in missing:
        registry.validate("task", task, "2.0.0")
    with pytest.raises(ContractValidationError, match="missing mandatory dependencies"):
        validate_task_graph(missing)
    with pytest.raises(ContractValidationError, match="self-dependency"):
        validate_task_graph([dict(tasks[0], depends_on=["TASK-A"])])
    cycle = load_yaml(FIXTURES / "task-dependencies-cycle.yaml")["tasks"]
    for task in cycle:
        registry.validate("task", task, "2.0.0")
    with pytest.raises(ContractValidationError, match="Cycle detected"):
        validate_task_graph(cycle)

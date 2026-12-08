from __future__ import annotations

import hashlib

import pytest

from context_resolution import ContextResolutionError
from context_resolution.resolver import DEFAULT_MAX_PACKAGE_BYTES, DEFAULT_MAX_RESOURCE_BYTES, DEFAULT_MAX_RESOURCES


def test_manifest_is_stable_and_hashes_consumed_bytes(context_case):
    first = context_case["resolve"]()
    second = context_case["resolve"]()
    assert first.manifest == second.manifest
    assert len(first.contents) == 1
    assert first.manifest["sources"][0]["sha256"] == hashlib.sha256(first.contents[0][1]).hexdigest()


def test_changed_content_changes_consumed_byte_digest(context_case):
    first = context_case["resolve"]()
    context_case["project"].joinpath("context.md").write_text("Updated synthetic context.", encoding="utf-8")
    second = context_case["resolve"]()
    assert first.manifest["sources"][0]["sha256"] != second.manifest["sources"][0]["sha256"]


def test_ambiguous_root_relative_aliases_are_rejected(context_case):
    policy = context_case["policy"]
    policy["sources"].append(dict(policy["sources"][0], source_id="project-context-alias"))
    grants = dict(context_case["grants"], sources=[*context_case["grants"]["sources"], "project-context-alias"])
    with pytest.raises(ContextResolutionError, match="ambiguous aliases"):
        context_case["resolve"](selected_source_ids=["project-context", "project-context-alias"], agent_permissions=grants, task_permissions=grants)


@pytest.mark.parametrize(("content_size", "resource_limit", "package_limit"), [
    (11, 10, 100),
    (10, 10, 9),
])
def test_resource_and_package_limits_reject_without_truncation(context_case, content_size, resource_limit, package_limit):
    context_case["project"].joinpath("context.md").write_bytes(b"x" * content_size)
    with pytest.raises(ContextResolutionError, match="size limit"):
        context_case["resolve"](max_resource_bytes=resource_limit, max_package_bytes=package_limit)


def test_resource_count_limit_rejects(context_case):
    policy = context_case["policy"]
    grants = context_case["grants"]
    for index in range(2):
        path = f"ctx{index}.md"
        (context_case["project"] / path).write_text("ok", encoding="utf-8")
        source_id = f"context-{index}"
        policy["sources"].append({"source_id": source_id, "kind": "project", "root_id": "project", "path": path, "classification": "public"})
        grants["sources"].append(source_id)
    with pytest.raises(ContextResolutionError, match="resource count"):
        context_case["resolve"](selected_source_ids=["project-context", "context-0", "context-1"], max_resources=2)


def test_exact_resource_package_and_count_limits_are_inclusive(context_case):
    context_case["project"].joinpath("context.md").write_bytes(b"x" * 10)
    result = context_case["resolve"](max_resource_bytes=10, max_package_bytes=10, max_resources=1)
    assert result.manifest["total_size_bytes"] == 10
    assert len(result.manifest["sources"]) == 1


def test_approved_default_limits_are_preserved():
    assert DEFAULT_MAX_RESOURCE_BYTES == 256 * 1024
    assert DEFAULT_MAX_PACKAGE_BYTES == 2048 * 1024
    assert DEFAULT_MAX_RESOURCES == 64


def _add_project_sources(context_case, count, *, content=b"x", start=0):
    policy = context_case["policy"]
    grants = context_case["grants"]
    selected = []
    paths = []
    for index in range(count):
        number = start + index
        source_id = f"boundary-{number:02d}"
        path = f"boundary/{number:02d}.txt"
        target = context_case["project"] / path
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(content)
        policy["sources"].append({
            "source_id": source_id, "kind": "project", "root_id": "project",
            "path": path, "classification": "public",
        })
        grants["sources"].append(source_id)
        selected.append(source_id)
        paths.append(path)
    return selected, paths


def test_actual_default_resource_limit_boundary(context_case):
    file = context_case["project"] / "context.md"
    file.write_bytes(b"x" * DEFAULT_MAX_RESOURCE_BYTES)
    result = context_case["resolve"]()
    assert result.manifest["total_size_bytes"] == DEFAULT_MAX_RESOURCE_BYTES
    file.write_bytes(b"x" * (DEFAULT_MAX_RESOURCE_BYTES + 1))
    with pytest.raises(ContextResolutionError, match="size limit"):
        context_case["resolve"]()


def test_actual_default_package_limit_boundary(context_case):
    selected, paths = _add_project_sources(context_case, 8, content=b"x" * DEFAULT_MAX_RESOURCE_BYTES)
    result = context_case["resolve"](selected_source_ids=selected, project_context_paths=paths)
    assert result.manifest["total_size_bytes"] == DEFAULT_MAX_PACKAGE_BYTES

    ninth, ninth_paths = _add_project_sources(context_case, 1, content=b"x", start=8)
    with pytest.raises(ContextResolutionError, match="size limit"):
        context_case["resolve"](
            selected_source_ids=[*selected, *ninth],
            project_context_paths=[*paths, *ninth_paths],
        )


@pytest.mark.parametrize("count,should_pass", [(64, True), (65, False)])
def test_actual_default_resource_count_boundary(context_case, count, should_pass):
    selected, paths = _add_project_sources(context_case, count)
    if should_pass:
        result = context_case["resolve"](selected_source_ids=selected, project_context_paths=paths)
        assert len(result.manifest["sources"]) == DEFAULT_MAX_RESOURCES
    else:
        with pytest.raises(ContextResolutionError, match="resource count"):
            context_case["resolve"](selected_source_ids=selected, project_context_paths=paths)


def test_identical_content_at_distinct_paths_is_preserved_once_per_path(context_case):
    selected, paths = _add_project_sources(context_case, 2, content=b"same synthetic bytes")
    result = context_case["resolve"](selected_source_ids=selected, project_context_paths=paths)
    assert len(result.contents) == 2
    assert result.contents[0][1] == result.contents[1][1] == b"same synthetic bytes"
    assert result.contents[0][0] != result.contents[1][0]

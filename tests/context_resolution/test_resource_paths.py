from __future__ import annotations

import os
import stat

import pytest

from context_resolution import ContextResolutionError
from context_resolution.resolver import _safe_read


@pytest.mark.parametrize("path", ["../outside", "/etc/passwd", "a/../b", "a\\b", ""])
def test_rejects_unsafe_path_syntax(context_case, path):
    with pytest.raises(ContextResolutionError):
        _safe_read(context_case["project"], path, 100)


def test_descriptor_read_rejects_symlink_escape_and_hardlink(context_case, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("synthetic", encoding="utf-8")
    (context_case["project"] / "escape.txt").symlink_to(outside)
    (context_case["project"] / "hardlink.txt").hardlink_to(outside)
    with pytest.raises(ContextResolutionError):
        _safe_read(context_case["project"], "escape.txt", 100)
    with pytest.raises(ContextResolutionError, match="multiply linked"):
        _safe_read(context_case["project"], "hardlink.txt", 100)


def test_descriptor_read_rejects_symlinked_parent(context_case, tmp_path):
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "data.md").write_text("synthetic", encoding="utf-8")
    (context_case["project"] / "linked-dir").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ContextResolutionError):
        _safe_read(context_case["project"], "linked-dir/data.md", 100)


def test_rejects_nonregular_and_oversized_resources(context_case, tmp_path):
    (context_case["project"] / "folder").mkdir()
    with pytest.raises(ContextResolutionError, match="regular file"):
        _safe_read(context_case["project"], "folder", 100)
    (context_case["project"] / "large.txt").write_bytes(b"x" * 10)
    with pytest.raises(ContextResolutionError, match="size limit"):
        _safe_read(context_case["project"], "large.txt", 9)


def test_rejects_missing_path_and_fifo_without_blocking(context_case):
    with pytest.raises(ContextResolutionError, match="safely opened"):
        _safe_read(context_case["project"], "missing.md", 100)
    fifo = context_case["project"] / "pipe"
    os.mkfifo(fifo)
    with pytest.raises(ContextResolutionError, match="regular file"):
        _safe_read(context_case["project"], "pipe", 100)


def test_safe_read_failure_does_not_retain_os_exception_or_path(context_case):
    path = str(context_case["project"] / "private-path-marker")
    with pytest.raises(ContextResolutionError, match="safely opened") as caught:
        _safe_read(context_case["project"], "private-path-marker", 100)
    assert caught.value.args == ("resource could not be safely opened",)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert path not in repr(caught.value.args)


def test_rejects_socket_and_device_file_types(context_case, monkeypatch):
    from types import SimpleNamespace
    from context_resolution import resolver

    (context_case["project"] / "nonregular-fixture").write_text("synthetic", encoding="utf-8")
    actual_fstat = os.fstat
    for mode in (stat.S_IFCHR, stat.S_IFSOCK):
        def nonregular_stat(fd, mode=mode):
            value = actual_fstat(fd)
            return SimpleNamespace(st_mode=mode, st_nlink=value.st_nlink, st_size=value.st_size)

        monkeypatch.setattr(resolver.os, "fstat", nonregular_stat)
        with pytest.raises(ContextResolutionError, match="regular file"):
            _safe_read(context_case["project"], "nonregular-fixture", 100)


def test_no_follow_descriptor_support_is_required(context_case, monkeypatch):
    from context_resolution import resolver

    monkeypatch.delattr(resolver.os, "O_NOFOLLOW", raising=False)
    with pytest.raises(ContextResolutionError, match="primitives unavailable"):
        resolver._safe_read(context_case["project"], "context.md", 100)


def test_skill_relative_resource_and_transitive_relative_resource_are_resolved(context_case):
    alpha = context_case["skills"] / "alpha"
    (alpha / "SKILL.md").write_text("# Alpha\n[guide](docs/guide.md)\n", encoding="utf-8")
    (alpha / "docs").mkdir()
    (alpha / "docs" / "guide.md").write_text("[details](details.md)\n", encoding="utf-8")
    (alpha / "docs" / "details.md").write_text("Synthetic details.\n", encoding="utf-8")
    sources = context_case["policy"]["sources"]
    sources.extend([
        {"source_id": "alpha-guide", "kind": "skill_resource", "skill_id": "alpha", "root_id": "skills", "path": "alpha/docs/guide.md", "classification": "public"},
        {"source_id": "alpha-details", "kind": "skill_resource", "skill_id": "alpha", "root_id": "skills", "path": "alpha/docs/details.md", "classification": "public"},
    ])
    context_case["grants"]["sources"].extend(["alpha-guide", "alpha-details"])
    result = context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert [source["source_id"] for source in result.manifest["sources"]] == [
        "skill-base", "skill-alpha", "alpha-details", "alpha-guide",
    ]


@pytest.mark.parametrize("markdown", [
    "[guide][guide-ref]\n\n[guide-ref]: guide.md\n",
    "[guide-ref]: guide.md\n",
    '<a href="guide.md">guide</a>\n',
    "[guide](\n",
    "[guide](guide.md\n",
    "[guide](guide.md \"unsupported title\")",
    "[outer [inner](hidden.md)](visible.md)",
])
def test_detectable_unsupported_reference_forms_fail_closed(context_case, markdown):
    from context_resolution.resolver import _linked_resources

    with pytest.raises(ContextResolutionError, match="unsupported resource reference syntax"):
        _linked_resources(markdown.encode())


def test_reference_looking_code_examples_are_not_active_resources(context_case):
    from context_resolution.resolver import _linked_resources

    tick = chr(96)
    content = (
        "Ordinary [bracketed] prose.\n\n~~~markdown\n"
        "[guide][ref]\n[ref]: guide.md\n<a href=\"bad.md\">bad</a>\n~~~\n"
        f"Inline code: {tick}[guide](missing.md){tick}\n"
    ).encode()
    assert _linked_resources(content) == []


def test_supported_inline_relative_reference_is_returned(context_case):
    from context_resolution.resolver import _linked_resources

    assert _linked_resources(b"Read [the guide](docs/guide.md).") == ["docs/guide.md"]


@pytest.mark.parametrize(("markdown", "expected"), [
    (r"\[guide](hidden.md)", []),
    (r"\\[guide](visible.md)", ["visible.md"]),
    (r"\\\[guide](hidden.md)", []),
    (r"[read [the guide]](docs/guide.md)", ["docs/guide.md"]),
    (r"[guide](docs/(nested).md)", ["docs/(nested).md"]),
    (r"[label with \] delimiter](guide.md)", ["guide.md"]),
    (r"Ordinary [bracketed] prose and [text] (not a link).", []),
    (r"Ordinary [first] [second] prose without a definition.", []),
    (r"`[code](hidden.md)` and `` `[also code](hidden.md) ``", []),
    ("`[multiline code](hidden.md)\ncontinued code`", []),
])
def test_minimal_markdown_scanner_escape_nesting_and_inert_text(markdown, expected):
    from context_resolution.resolver import _linked_resources

    assert _linked_resources(markdown.encode()) == expected


def test_escaped_allowlisted_target_does_not_trigger_resource_access(context_case, monkeypatch):
    from context_resolution import resolver

    alpha = context_case["skills"] / "alpha"
    (alpha / "SKILL.md").write_text("# Alpha\n\\[guide](guide.md)\n", encoding="utf-8")
    (alpha / "guide.md").write_text("Synthetic guide", encoding="utf-8")
    context_case["policy"]["sources"].append({
        "source_id": "alpha-guide", "kind": "skill_resource", "skill_id": "alpha",
        "root_id": "skills", "path": "alpha/guide.md", "classification": "public",
    })
    context_case["grants"]["sources"].append("alpha-guide")
    opened = []
    real_read = resolver._safe_read

    def record(root, path, limit):
        opened.append(path)
        return real_read(root, path, limit)

    monkeypatch.setattr(resolver, "_safe_read", record)
    result = context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert "alpha/guide.md" not in opened
    assert "alpha-guide" not in [item[0] for item in result.contents]


def test_referenced_resource_is_authorized_before_its_content_is_opened(context_case, monkeypatch):
    from context_resolution import resolver

    alpha = context_case["skills"] / "alpha"
    (alpha / "SKILL.md").write_text("# Alpha\n[guide](guide.md)\n", encoding="utf-8")
    (alpha / "guide.md").write_text("Synthetic guide", encoding="utf-8")
    context_case["policy"]["sources"].append({
        "source_id": "alpha-guide", "kind": "skill_resource", "skill_id": "alpha", "root_id": "skills", "path": "alpha/guide.md", "classification": "public"
    })
    opened = []
    read = resolver._safe_read

    def record(root, path, limit):
        opened.append(path)
        return read(root, path, limit)

    monkeypatch.setattr(resolver, "_safe_read", record)
    with pytest.raises(ContextResolutionError, match="permission intersection"):
        context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert "alpha/guide.md" not in opened


def test_missing_referenced_resource_fails_closed_without_target_read(context_case, monkeypatch):
    from context_resolution import resolver

    alpha = context_case["skills"] / "alpha"
    (alpha / "SKILL.md").write_text("# Alpha\n[missing](missing.md)\n", encoding="utf-8")
    opened = []
    read = resolver._safe_read

    def record(root, path, limit):
        opened.append(path)
        return read(root, path, limit)

    monkeypatch.setattr(resolver, "_safe_read", record)
    with pytest.raises(ContextResolutionError, match="not explicitly allowlisted"):
        context_case["resolve"](selected_skills=["alpha"], selected_source_ids=[])
    assert "alpha/missing.md" not in opened


def test_descriptor_open_resists_parent_path_replacement_between_components(context_case, monkeypatch, tmp_path):
    from context_resolution import resolver

    root = context_case["project"]
    safe = root / "safe"
    safe.mkdir()
    (safe / "data.md").write_text("in-root", encoding="utf-8")
    outside = tmp_path / "outside-race"
    outside.mkdir()
    (outside / "data.md").write_text("outside", encoding="utf-8")
    real_open = os.open
    replaced = False

    def replace_after_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal replaced
        descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
        if path == "safe" and dir_fd is not None and not replaced:
            os.rename(safe, root / "safe-original")
            safe.symlink_to(outside, target_is_directory=True)
            replaced = True
        return descriptor

    monkeypatch.setattr(resolver.os, "open", replace_after_open)
    monkeypatch.setattr(resolver.os, "supports_dir_fd", set(os.supports_dir_fd) | {replace_after_open})
    assert _safe_read(root, "safe/data.md", 100) == b"in-root"

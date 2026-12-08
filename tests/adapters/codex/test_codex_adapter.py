from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from adapters.codex.adapter import CodexAdapterError, CodexNativeAdapter, ExecutorProfile


def _fake_executable(tmp_path: Path) -> Path:
    binary = tmp_path / "codex"
    binary.write_text("synthetic executable", encoding="utf-8")
    binary.chmod(0o700)
    return binary


def _dedicated_home(tmp_path: Path, monkeypatch, workspace: Path | None = None, *, relative: str = ".local/state/bach/codex-home") -> tuple[Path, Path]:
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in tuple(os.environ):
        if (key.startswith("CODEX_") and key != "CODEX_HOME") or key.startswith("OPENAI_") or key.lower() in {
            "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        }:
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / relative
    home.mkdir(parents=True)
    home.chmod(0o700)
    workspace = workspace or tmp_path / "pilots/pilot-001/workspace"
    workspace.mkdir(parents=True)
    config = home / "config.toml"
    config.write_text(
        'approval_policy = "on-request"\n'
        'sandbox_mode = "workspace-write"\n'
        'project_root_markers = []\n'
        'project_doc_fallback_filenames = []\n'
        "\n[sandbox_workspace_write]\n"
        "network_access = false\n"
        "writable_roots = []\n"
        "\n[shell_environment_policy]\n"
        'inherit = "none"\n'
        "\n[skills]\n"
        "include_instructions = false\n"
        "\n[skills.bundled]\n"
        "enabled = false\n"
        f'\n[projects."{workspace.resolve()}"]\n'
        'trust_level = "trusted"\n',
        encoding="utf-8",
    )
    config.chmod(0o600)
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home, workspace


def test_discovery_binds_resolved_binary_version_and_required_supervised_options(tmp_path, monkeypatch):
    binary = _fake_executable(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    help_text = (
        "--strict-config --config <key=value> --disable <FEATURE> --sandbox workspace-write "
        "--ask-for-approval on-request --cd <DIR>"
    )

    def runner(argv, **kwargs):
        assert kwargs.get("shell") is not True
        assert kwargs.get("stdin") is subprocess.DEVNULL
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "codex-cli 0.174.0\n", "")
        assert argv == [str(binary.resolve()), "--help"]
        assert "OPENAI_API_KEY" not in kwargs["env"]
        return subprocess.CompletedProcess(argv, 0, help_text, "secret diagnostic must be ignored")

    adapter = CodexNativeAdapter(which=lambda _: str(binary), run=runner)
    profile = adapter.inspect()
    assert profile.executable == str(binary.resolve())
    assert profile.version == "0.174.0"
    assert profile.executable_sha256 == hashlib.sha256(binary.read_bytes()).hexdigest()
    assert profile.supported is True
    assert set(profile.capabilities) == set(CodexNativeAdapter.REQUIRED_TUI_OPTIONS)
    assert profile.as_dict()["help_sha256"] == hashlib.sha256(help_text.encode()).hexdigest()
    assert "secret diagnostic" not in repr(profile.as_dict())


def test_missing_executable_fails_closed_and_path_order_selects_one_binary(tmp_path, monkeypatch):
    adapter = CodexNativeAdapter(which=lambda _: None)
    with pytest.raises(CodexAdapterError, match="not found"):
        adapter.inspect()

    first_dir = tmp_path / "one"
    second_dir = tmp_path / "two"
    first_dir.mkdir()
    second_dir.mkdir()
    first = _fake_executable(first_dir)
    _fake_executable(second_dir)
    monkeypatch.setenv("PATH", f"{first_dir}{os.pathsep}{second_dir}")
    help_text = "--strict-config --config --disable <FEATURE> --sandbox workspace-write --ask-for-approval on-request --cd"

    def runner(argv, **kwargs):
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "codex-cli 0.174.0", "")
        return subprocess.CompletedProcess(argv, 0, help_text, "")

    profile = CodexNativeAdapter(which=lambda _: str(first), run=runner).inspect()
    assert profile.executable == str(first.resolve())


@pytest.mark.parametrize("failed_command", ["--version", "--help"])
def test_failed_discovery_command_blocks_profile(tmp_path, failed_command):
    binary = _fake_executable(tmp_path)

    def runner(argv, **kwargs):
        assert kwargs.get("stdin") is subprocess.DEVNULL
        if argv[-1] == failed_command:
            return subprocess.CompletedProcess(argv, 17, "", "synthetic failure")
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "codex-cli 0.174.0", "")
        return subprocess.CompletedProcess(
            argv, 0, "--strict-config --config --disable <FEATURE> --sandbox workspace-write --ask-for-approval on-request --cd", "",
        )

    with pytest.raises(CodexAdapterError, match="command failed"):
        CodexNativeAdapter(which=lambda _: str(binary), run=runner).inspect()


def test_unsupported_supervised_options_and_routing_overrides_block_profile(tmp_path, monkeypatch):
    binary = _fake_executable(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))

    def runner(argv, **kwargs):
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "codex-cli 0.174.0", "")
        return subprocess.CompletedProcess(argv, 0, "Codex CLI --sandbox --cd", "")

    assert CodexNativeAdapter(which=lambda _: str(binary), run=runner).inspect().supported is False
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    profile = CodexNativeAdapter(which=lambda _: str(binary), run=runner).inspect()
    assert profile.supported is False
    assert any("HTTPS_PROXY" in item for item in profile.limitations)


def test_dedicated_snapshot_binds_home_configuration_and_workspace_trust(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    first = CodexNativeAdapter.configuration_snapshot(workspace)
    config = home / "config.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace("project_root_markers = []", 'project_root_markers = [".git"]'),
        encoding="utf-8",
    )
    second = CodexNativeAdapter.configuration_snapshot(workspace)
    assert first["sha256"] != second["sha256"]
    assert first["codex_home"] == str(home)
    assert first["workspace_trust"] == "trusted"
    assert not first["unsupported_native_context"]
    assert "auth.json" not in repr(first)


def test_default_or_non_private_codex_home_fails_closed(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    default_snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("CODEX_HOME is not explicitly set" in item for item in default_snapshot["unsupported_native_context"])

    home, workspace = _dedicated_home(tmp_path / "private", monkeypatch)
    home.chmod(0o755)
    snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("private permissions" in item for item in snapshot["unsupported_native_context"])


def test_canonical_brini_codex_home_is_preferred_but_legacy_home_is_reused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    legacy = tmp_path / ".local/state/bach/codex-home"
    legacy.mkdir(parents=True)
    assert CodexNativeAdapter.default_config_home() == legacy
    canonical = tmp_path / ".local/state/brini/codex-home"
    canonical.mkdir(parents=True)
    assert CodexNativeAdapter.default_config_home() == canonical


def test_configuration_snapshot_accepts_canonical_brini_codex_home(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch, relative=".local/state/brini/codex-home")
    snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert snapshot["codex_home"] == str(home)
    assert not snapshot["unsupported_native_context"]
    assert snapshot["legacy_home_accepted"].endswith("/.local/state/bach/codex-home")


def test_native_instruction_hook_and_project_sources_are_hashed_and_blocked(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    (home / "hooks.json").write_text('{"hooks": []}', encoding="utf-8")
    (workspace / "AGENTS.md").write_text("synthetic unapproved instructions", encoding="utf-8")
    (workspace / ".codex").mkdir()
    (workspace / ".codex/rules").mkdir()
    (workspace / ".codex/rules/local.rules").write_text("deny = []", encoding="utf-8")
    snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("home-hooks" in item for item in snapshot["unsupported_native_context"])
    assert any("project-instructions" in item for item in snapshot["unsupported_native_context"])
    assert any("project Codex rules" in item for item in snapshot["unsupported_native_context"])
    assert "synthetic unapproved instructions" not in repr(snapshot)


def test_native_skill_changes_are_bound_and_unconfigured_skill_blocks(tmp_path, monkeypatch):
    _, workspace = _dedicated_home(tmp_path, monkeypatch)
    skill = workspace / ".agents/skills/engineering/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: engineering\ndescription: Synthetic test skill\n---\n", encoding="utf-8")
    snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("do not exactly match" in item for item in snapshot["unsupported_native_context"])
    before = snapshot["sha256"]
    skill.write_text(skill.read_text(encoding="utf-8") + "changed\n", encoding="utf-8")
    after = CodexNativeAdapter.configuration_snapshot(workspace)
    assert after["sha256"] != before
    assert any("engineering/SKILL.md" in item["path"] for item in after["skill_sources"])


def test_daily_codex_configuration_and_skills_are_outside_dedicated_context(tmp_path, monkeypatch):
    _, workspace = _dedicated_home(tmp_path, monkeypatch)
    personal_codex = tmp_path / ".codex"
    personal_codex.mkdir()
    (personal_codex / "config.toml").write_text('[hooks]\nstate = []\n', encoding="utf-8")
    (personal_codex / "AGENTS.md").write_text("personal instruction sentinel", encoding="utf-8")
    personal_skill = tmp_path / ".agents/skills/personal/SKILL.md"
    personal_skill.parent.mkdir(parents=True)
    personal_skill.write_text("personal skill sentinel", encoding="utf-8")

    snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert snapshot["unsupported_native_context"] == []
    assert all(str(personal_codex) not in item["path"] for item in snapshot["files"])
    assert all("personal" not in item["path"] for item in snapshot["skill_sources"])
    assert "personal instruction sentinel" not in repr(snapshot)
    assert "personal skill sentinel" not in repr(snapshot)


def test_known_codex_runtime_state_does_not_invalidate_context_but_unknown_home_source_blocks(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    baseline = CodexNativeAdapter.configuration_snapshot(workspace)
    (home / "history.jsonl").write_text("synthetic runtime history", encoding="utf-8")
    after_runtime_state = CodexNativeAdapter.configuration_snapshot(workspace)
    assert baseline["sha256"] == after_runtime_state["sha256"]
    (home / "unexpected-instructions.toml").write_text("unclassified", encoding="utf-8")
    blocked = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("unclassified sources" in item for item in blocked["unsupported_native_context"])


@pytest.mark.parametrize("name", ["state_unreviewed.sqlite", "codex-unreviewed.json"])
def test_unclassified_codex_home_prefixes_do_not_receive_generic_exemptions(tmp_path, monkeypatch, name):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    (home / name).write_text("unknown operational file", encoding="utf-8")
    snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any(name in item for item in snapshot["unsupported_native_context"])


def test_known_sqlite_sidecars_are_runtime_state_but_unknown_sidecars_block(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    for name in (
        "state_5.sqlite-shm", "state_5.sqlite-wal",
        "goals_1.sqlite-shm", "goals_1.sqlite-wal",
        "memories_1.sqlite-shm", "memories_1.sqlite-wal",
        "memories_v2_1.sqlite-shm", "memories_v2_1.sqlite-wal",
    ):
        (home / name).write_bytes(b"opaque sqlite sidecar test data")
    accepted = CodexNativeAdapter.configuration_snapshot(workspace)
    assert not accepted["unsupported_native_context"]
    assert "opaque sqlite sidecar test data" not in repr(accepted)

    (home / "unclassified.sqlite-wal").write_bytes(b"must remain unknown")
    blocked = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("unclassified sources" in item for item in blocked["unsupported_native_context"])


def test_native_plugin_cache_is_classified_only_under_disabled_plugin_features(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    cached = home / "plugins/cache/openai-curated-remote/sample/local/skills/sample/SKILL.md"
    cached.parent.mkdir(parents=True)
    cached.write_text("not authorized prompt context", encoding="utf-8")
    snapshot = CodexNativeAdapter.configuration_snapshot(workspace, codex_version="0.174.0")
    assert not snapshot["unsupported_native_context"]
    assert "not authorized prompt context" not in repr(snapshot)
    assert any(
        item["kind"] == "native-plugin-cache"
        and item["status"] == "plugins-and-remote-plugins-disabled-for-this-invocation"
        for item in snapshot["source_inventory"]
    )
    args = CodexNativeAdapter.invocation_arguments(workspace)
    assert args[:4] == ["--disable", "plugins", "--disable", "remote_plugin"]
    unqualified = CodexNativeAdapter.configuration_snapshot(workspace, codex_version="0.175.0")
    assert any("behaviorally qualified Codex version" in item for item in unqualified["unsupported_native_context"])
    missing_version = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("behaviorally qualified Codex version" in item for item in missing_version["unsupported_native_context"])

    (home / "plugins/active-plugin/manifest.json").parent.mkdir()
    (home / "plugins/active-plugin/manifest.json").write_text("{}", encoding="utf-8")
    blocked = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("outside the classified native cache" in item for item in blocked["unsupported_native_context"])


def test_exact_empty_plugin_install_staging_is_operational_and_digest_stable(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    (home / "plugins/cache").mkdir(parents=True)
    before = CodexNativeAdapter.configuration_snapshot(workspace, codex_version="0.174.0")
    staging = home / "plugins/.remote-plugin-install-staging"
    staging.mkdir()
    after = CodexNativeAdapter.configuration_snapshot(workspace, codex_version="0.174.0")
    assert not before["unsupported_native_context"]
    assert not after["unsupported_native_context"]
    assert after["sha256"] == before["sha256"]


@pytest.mark.parametrize("staging_kind", ["symlink", "file", "nonempty", "enumeration-error"])
def test_plugin_install_staging_rejects_unsafe_state(tmp_path, monkeypatch, staging_kind):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    (home / "plugins/cache").mkdir(parents=True)
    staging = home / "plugins/.remote-plugin-install-staging"
    if staging_kind == "symlink":
        target = tmp_path / "target"
        target.mkdir()
        staging.symlink_to(target, target_is_directory=True)
    elif staging_kind == "file":
        staging.write_text("not a directory", encoding="utf-8")
    else:
        staging.mkdir()
        if staging_kind == "nonempty":
            (staging / "payload").write_text("must block", encoding="utf-8")
        else:
            original_iterdir = Path.iterdir

            def failing_iterdir(path):
                if path == staging:
                    raise PermissionError("synthetic inspection failure")
                return original_iterdir(path)

            monkeypatch.setattr(Path, "iterdir", failing_iterdir)

    snapshot = CodexNativeAdapter.configuration_snapshot(workspace, codex_version="0.174.0")
    assert any("staging" in item for item in snapshot["unsupported_native_context"])


def test_workspace_trust_config_rejects_unclassified_project_fields(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    config = home / "config.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            'trust_level = "trusted"', 'trust_level = "trusted"\nunreviewed = true',
        ),
        encoding="utf-8",
    )
    snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("workspace trust entry contains unsupported settings" in item
               for item in snapshot["unsupported_native_context"])


@pytest.mark.parametrize("tui_text", [
    "[tui]\nscreen_reader_detection_done = 1\n",
    "[tui]\nunknown_ui_setting = true\n",
    "[tui.model_availability_nux]\n\"gpt-x\" = -1\n",
    "[tui.model_availability_nux]\n\"gpt-x\" = true\n",
])
def test_unsupported_or_mistyped_tui_settings_fail_closed(tmp_path, monkeypatch, tui_text):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    config = home / "config.toml"
    config.write_text(config.read_text(encoding="utf-8") + "\n" + tui_text, encoding="utf-8")
    snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert snapshot["unsupported_native_context"]


def test_only_classified_tui_state_is_excluded_from_authorization_identity(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    config = home / "config.toml"
    original = CodexNativeAdapter.configuration_snapshot(workspace)
    config.write_text(
        config.read_text(encoding="utf-8")
        + '\n[tui]\nscreen_reader_detection_done = true\n'
        + '[tui.model_availability_nux]\n"gpt-6.1-sol" = 1\n',
        encoding="utf-8",
    )
    first = CodexNativeAdapter.configuration_snapshot(workspace)
    assert first["sha256"] == original["sha256"]

    config.write_text(
        config.read_text(encoding="utf-8").replace('"gpt-6.1-sol" = 1', '"gpt-6.1-sol" = 2'),
        encoding="utf-8",
    )
    second = CodexNativeAdapter.configuration_snapshot(workspace)
    assert second["sha256"] == first["sha256"]

    config.write_text(
        config.read_text(encoding="utf-8").replace('network_access = false', 'network_access = true'),
        encoding="utf-8",
    )
    changed_permission = CodexNativeAdapter.configuration_snapshot(workspace)
    assert changed_permission["sha256"] != second["sha256"]
    assert changed_permission["unsupported_native_context"]


def test_symlinked_native_skill_directory_blocks_snapshot(tmp_path, monkeypatch):
    _, workspace = _dedicated_home(tmp_path, monkeypatch)
    target = tmp_path / "outside-skills"
    target.mkdir()
    skill = target / "SKILL.md"
    skill.write_text("external skill", encoding="utf-8")
    linked = workspace / ".agents/skills/external"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(target, target_is_directory=True)

    snapshot = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("symlink" in item for item in snapshot["unsupported_native_context"])


def test_effective_prompt_input_digest_ignores_only_volatile_ids(tmp_path, monkeypatch):
    _home, workspace = _dedicated_home(tmp_path, monkeypatch)
    profile = ExecutorProfile("/fake/codex", "0.174.0", "a" * 64, "b" * 64,
                              tuple(CodexNativeAdapter.REQUIRED_TUI_OPTIONS), True, ())
    outputs = iter((
        '[{"id":"volatile-one","role":"developer","content":[{"type":"text","text":"stable system context"}]}]',
        '[{"id":"volatile-two","role":"developer","content":[{"type":"text","text":"stable system context"}]}]',
        '[{"id":"volatile-three","role":"developer","content":[{"type":"text","text":"changed context"}]}]',
    ))
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, next(outputs), "secret stderr must not escape")

    adapter = CodexNativeAdapter(run=runner)
    one = adapter.effective_configuration_snapshot(workspace, profile)
    two = adapter.effective_configuration_snapshot(workspace, profile)
    three = adapter.effective_configuration_snapshot(workspace, profile)
    assert one["native_prompt_input_sha256"] == two["native_prompt_input_sha256"]
    assert one["sha256"] == two["sha256"]
    assert one["sha256"] != three["sha256"]
    assert one["native_prompt_input_item_count"] == 1
    assert "stable system context" not in repr(one)
    assert "secret stderr" not in repr(one)
    assert len(calls) == 3
    assert calls[0][0] == [
        "/fake/codex", "--disable", "plugins", "--disable", "remote_plugin",
        "debug", "prompt-input", "--config", "skills.bundled.enabled=false",
        "--config", "skills.include_instructions=false",
    ]
    assert calls[0][1]["cwd"] == str(workspace)
    assert calls[0][1]["env"]["HOME"] == str(tmp_path / ".local/state/bach/codex-home")
    assert "OPENAI_API_KEY" not in calls[0][1]["env"]


def test_effective_prompt_input_failure_blocks_without_diagnostic_leakage(tmp_path, monkeypatch):
    _home, workspace = _dedicated_home(tmp_path, monkeypatch)
    profile = ExecutorProfile("/fake/codex", "0.174.0", "a" * 64, "b" * 64,
                              tuple(CodexNativeAdapter.REQUIRED_TUI_OPTIONS), True, ())

    def runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 17, "", "secret prompt source diagnostic")

    snapshot = CodexNativeAdapter(run=runner).effective_configuration_snapshot(workspace, profile)
    assert snapshot["unsupported_native_context"]
    assert "effective prompt-input inventory failed" in snapshot["unsupported_native_context"][-1]
    assert "secret prompt source diagnostic" not in repr(snapshot)


def test_authentication_material_is_neither_read_nor_inherited(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    auth_file = home / "auth.json"
    auth_file.write_text('{"secret":"synthetic-secret-one"}', encoding="utf-8")
    first = CodexNativeAdapter.configuration_snapshot(workspace)
    auth_file.write_text('{"secret":"synthetic-secret-two"}', encoding="utf-8")
    second = CodexNativeAdapter.configuration_snapshot(workspace)
    assert first["sha256"] == second["sha256"]
    assert first["auth_file_present_without_reading"] is True
    assert "synthetic-secret" not in repr(first)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-secret-three")
    assert "OPENAI_API_KEY" not in CodexNativeAdapter.sanitized_environment(include_auth=True)
    assert "synthetic-secret-three" not in repr(CodexNativeAdapter.sanitized_environment(include_auth=True))
    blocked = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("OPENAI_API_KEY" in item for item in blocked["unsupported_native_context"])


def test_unknown_codex_environment_and_unknown_config_fail_closed(tmp_path, monkeypatch):
    home, workspace = _dedicated_home(tmp_path, monkeypatch)
    monkeypatch.setenv("CODEX_MANAGED_CONFIG_PATH", "/tmp/unreviewed.toml")
    first = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("CODEX_MANAGED_CONFIG_PATH" in item for item in first["unsupported_native_context"])
    monkeypatch.delenv("CODEX_MANAGED_CONFIG_PATH")
    config = home / "config.toml"
    config.write_text('notify = ["echo", "x"]\n' + config.read_text(encoding="utf-8"), encoding="utf-8")
    second = CodexNativeAdapter.configuration_snapshot(workspace)
    assert any("unsupported settings" in item for item in second["unsupported_native_context"])


def _digest_package(tmp_path):
    return type("Package", (), {
        "demand_sha256": "1" * 64, "task_sha256": "2" * 64, "root_identity_sha256": "3" * 64,
        "context_sha256": "4" * 64, "policy_sha256": "5" * 64, "configuration_sha256": "6" * 64,
        "workspace_root": tmp_path,
    })()


def test_authorization_identity_ignores_tty_help_wrapping_but_retains_help_evidence(tmp_path, monkeypatch):
    binary = _fake_executable(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    pipe_help = (
        "--strict-config --config <key=value> --disable <FEATURE> --sandbox workspace-write "
        "--ask-for-approval on-request --cd <DIR> description spanning a long terminal line"
    )
    tty_help = (
        "--strict-config --config <key=value> --disable <FEATURE> --sandbox workspace-write "
        "--ask-for-approval on-request --cd <DIR> description spanning a\nterminal line"
    )

    def profile_for(help_text):
        def runner(argv, **kwargs):
            assert kwargs.get("stdin") is subprocess.DEVNULL
            if argv[-1] == "--version":
                return subprocess.CompletedProcess(argv, 0, "codex-cli 0.174.0", "")
            return subprocess.CompletedProcess(argv, 0, help_text, "")

        return CodexNativeAdapter(which=lambda _: str(binary), run=runner).inspect()

    pipe_profile = profile_for(pipe_help)
    tty_profile = profile_for(tty_help)
    assert pipe_profile.help_sha256 != tty_profile.help_sha256
    assert pipe_profile.capabilities == tty_profile.capabilities
    assert pipe_profile.supported is tty_profile.supported is True
    assert pipe_profile.as_dict()["help_sha256"] != tty_profile.as_dict()["help_sha256"]
    assert "help_sha256" not in pipe_profile.authorization_dict()

    package = _digest_package(tmp_path)
    config = {"sha256": "c" * 64}
    prompt = "synthetic prompt"
    assert CodexNativeAdapter.authorization_digest(package, pipe_profile, config, prompt) == \
        CodexNativeAdapter.authorization_digest(package, tty_profile, config, prompt)


def test_authorization_digest_binds_version_binary_capabilities_arguments_config_and_prompt(tmp_path, monkeypatch):
    from dataclasses import replace

    package = _digest_package(tmp_path)
    profile = ExecutorProfile("/codex", "1.2.3", "a" * 64, "b" * 64, ("--sandbox",), True, ())
    config = {"sha256": "c" * 64}
    prompt = "synthetic prompt"
    original = CodexNativeAdapter.authorization_digest(package, profile, config, prompt)
    assert CodexNativeAdapter.authorization_digest(package, replace(profile, version="1.2.4"), config, prompt) != original
    assert CodexNativeAdapter.authorization_digest(package, replace(profile, executable="/other/codex"), config, prompt) != original
    assert CodexNativeAdapter.authorization_digest(package, replace(profile, executable_sha256="d" * 64), config, prompt) != original
    assert CodexNativeAdapter.authorization_digest(
        package, replace(profile, capabilities=("--sandbox", "--cd")), config, prompt,
    ) != original
    assert CodexNativeAdapter.authorization_digest(package, profile, {"sha256": "d" * 64}, prompt) != original
    assert CodexNativeAdapter.authorization_digest(package, profile, config, prompt + " changed") != original
    original_arguments = CodexNativeAdapter.invocation_arguments
    monkeypatch.setattr(
        CodexNativeAdapter,
        "invocation_arguments",
        staticmethod(lambda workspace: [*original_arguments(workspace), "--unreviewed-option"]),
    )
    assert CodexNativeAdapter.authorization_digest(package, profile, config, prompt) != original
    assert CodexNativeAdapter.AUTHORIZATION_DIGEST_VERSION == "codex-native-assisted-v3"
    assert len(original) == 64


def test_invocation_uses_only_reviewed_native_overrides_without_bypasses(tmp_path):
    profile = ExecutorProfile("/path/codex", "0.174.0", "a" * 64, "b" * 64, (), True, ())
    argv = CodexNativeAdapter.invocation_argv(profile, tmp_path, "synthetic prompt")
    assert argv == [
        "/path/codex", "--disable", "plugins", "--disable", "remote_plugin",
        "--strict-config", "--config", "skills.bundled.enabled=false",
        "--config", "skills.include_instructions=false", "--sandbox", "workspace-write",
        "--ask-for-approval", "on-request", "--cd", str(tmp_path), "synthetic prompt",
    ]
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv
    unsupported = ExecutorProfile("/path/codex", "0.1.0", "a" * 64, "b" * 64, (), False, ())
    with pytest.raises(CodexAdapterError):
        CodexNativeAdapter.invocation_argv(unsupported, tmp_path, "prompt")

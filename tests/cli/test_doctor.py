from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import bach, brini


@pytest.fixture
def local(monkeypatch, tmp_path):
    home = tmp_path / bach.CodexNativeAdapter.BRINI_CONFIG_HOME_RELATIVE
    home.mkdir(mode=0o700, parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(bach.platform, "python_version", lambda: "3.14.10")
    monkeypatch.setattr(bach.platform, "python_implementation", lambda: "CPython")
    monkeypatch.setattr(bach.platform, "system", lambda: "Linux")
    monkeypatch.setattr(bach.platform, "machine", lambda: "x86_64")
    versions = {"jsonschema": "4.26.0", "PyYAML": "6.0.3", "packaging": "26.0", "pytest": "9.0.0"}
    monkeypatch.setattr(bach, "version", versions.__getitem__)

    monkeypatch.setattr(bach.shutil, "which", lambda _: None)
    state = tmp_path / "state"
    return SimpleNamespace(home=home, state=state, versions=versions)


def diagnose(local, capsys):
    result = brini.main(["--state-root", str(local.state), "doctor"])
    checks = {}
    for line in capsys.readouterr().out.splitlines():
        heading, message = line.split(": ", 1)
        status = next(item for item in ("PASS", "WARNING", "FAIL", "NOT AVAILABLE") if heading.startswith(item + " "))
        category = heading[len(status) + 1:]
        assert category not in checks
        assert message
        checks[category] = status, message
    return result, checks


def test_doctor_statuses_and_assurance(local, capsys):
    assert brini.main is bach.main
    result, checks = diagnose(local, capsys)
    assert result == 0
    assert {label: status for label, (status, _) in checks.items()} == {
        "Python": "PASS",
        "Runtime dependencies": "PASS",
        "Development dependencies": "PASS",
        "brini.yaml": "PASS",
        "bach.yaml": "PASS",
        "Contract registry": "PASS",
        "State directory": "WARNING",
        "Executors": "NOT AVAILABLE",
        "Codex capabilities": "NOT AVAILABLE",
        "Codex authentication": "NOT AVAILABLE",
        "Codex configuration": "NOT AVAILABLE",
        "Assisted Direct": "PASS",
        "Enforced": "NOT AVAILABLE",
        "Focused and Orchestrated": "NOT AVAILABLE",
    }
    assert "3.14.10" in checks["Python"][1]
    assert "jsonschema 4.26.0" in checks["Runtime dependencies"][1]
    assert "pytest 9.0.0" in checks["Development dependencies"][1]
    assert "PATH" in checks["Executors"][1]
    assert "prepare" in checks["State directory"][1]
    assert "Direct strategy" in checks["Focused and Orchestrated"][1]
    assert not local.state.exists()


def test_usage_error_retains_argparse_exit_code(local, capsys):
    with pytest.raises(SystemExit) as error:
        brini.main(["doctor", "--invalid"])
    assert error.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


@pytest.mark.parametrize(("release", "status", "code"), [
    ((3, 11), "FAIL", 1),
    ((3, 12), "WARNING", 0),
    ((3, 13), "WARNING", 0),
])
def test_python_compatibility(local, monkeypatch, capsys, release, status, code):
    measured = ".".join(map(str, (*release, 0)))
    with monkeypatch.context() as patch:
        patch.setattr(bach.sys, "version_info", (*release, 0, "final", 0))
        patch.setattr(bach.platform, "python_version", lambda: measured)
        result = bach._doctor_python(">=3.12")
    assert result[0] == status
    assert measured in result[1]
    monkeypatch.setattr(bach, "_doctor_python", lambda _: result)
    assert diagnose(local, capsys)[0] == code


def test_missing_runtime_and_development_packages(local, monkeypatch, capsys):
    def version(name):
        if name in {"jsonschema", "pytest"}:
            raise bach.PackageNotFoundError(name)
        return local.versions[name]

    monkeypatch.setattr(bach, "version", version)
    monkeypatch.setattr(bach, "load_yaml_text", None)
    monkeypatch.setattr(bach, "ContractRegistry", None)
    result, checks = diagnose(local, capsys)
    assert result == 1
    assert checks["Runtime dependencies"][0] == "FAIL"
    assert "PyYAML 6.0.3" in checks["Runtime dependencies"][1]
    assert "Missing jsonschema" in checks["Runtime dependencies"][1]
    assert checks["Development dependencies"][0] == "WARNING"
    assert "development lock" in checks["Development dependencies"][1]
    assert checks["Contract registry"][0] == checks["bach.yaml"][0] == "NOT AVAILABLE"


@pytest.mark.parametrize(("installed", "status", "code"), [
    ("4.22.9", "FAIL", 1),
    ("4.23", "PASS", 0),
    ("4.99", "PASS", 0),
    ("5.0", "FAIL", 1),
])
def test_runtime_dependency_bounds(local, capsys, installed, status, code):
    local.versions["jsonschema"] = installed
    result, checks = diagnose(local, capsys)
    assert result == code
    actual, message = checks["Runtime dependencies"]
    assert actual == status
    assert f"jsonschema {installed}" in message
    if status == "FAIL":
        assert ">=4.23" in message and "<5" in message
        assert "runtime lock" in message


def test_incompatible_development_dependency(local, capsys):
    local.versions["pytest"] = "10.0"
    result, checks = diagnose(local, capsys)
    assert result == 0
    assert checks["Runtime dependencies"][0] == "PASS"
    status, message = checks["Development dependencies"]
    assert status == "WARNING"
    assert "pytest 10.0" in message
    assert "<10" in message
    assert "development lock" in message


@pytest.mark.parametrize(("installed", "status"), [
    ("4.23", "FAIL"),
    ("4.24", "PASS"),
    ("5.0", "PASS"),
    ("5.1", "FAIL"),
])
def test_exclusive_lower_and_inclusive_upper_bounds(local, installed, status):
    local.versions["jsonschema"] = installed
    assert bach._doctor_packages(["jsonschema>4.23,<=5"])[0] == status


def test_invalid_dependency_requirement(local):
    status, message = bach._doctor_packages(["jsonschema=>4.23"])
    assert status == "FAIL"
    assert "jsonschema=>4.23" in message
    assert "pyproject.toml" in message


def test_invalid_installed_dependency_version(local):
    local.versions["jsonschema"] = "invalid"
    status, message = bach._doctor_packages(["jsonschema>=4.23,<5"])
    assert status == "FAIL"
    assert "jsonschema has invalid installed version" in message
    assert "runtime lock" in message


def test_unreadable_project_files_and_invalid_registry(local, monkeypatch, capsys, tmp_path):
    root = bach.ROOT
    (tmp_path / "brini.yaml").write_bytes((root / "brini.yaml").read_bytes())
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    (contracts / "registry.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(bach, "ROOT", tmp_path)
    result, checks = diagnose(local, capsys)
    assert result == 1
    assert checks["Python"][0] == "FAIL"
    assert "pyproject.toml" in checks["Python"][1]
    assert checks["Runtime dependencies"][0] == "NOT AVAILABLE"
    assert checks["brini.yaml"][0] == "PASS"
    assert checks["bach.yaml"][0] == "FAIL"
    assert checks["Contract registry"][0] == "FAIL"
    assert "matching local schemas" in checks["Contract registry"][1]


@pytest.mark.parametrize("problem", ["public", "symlink", "parent symlink", "file", "inaccessible"])
def test_unsafe_or_inaccessible_state(local, monkeypatch, capsys, tmp_path, problem):
    if problem == "public":
        local.state.mkdir(mode=0o755)
    elif problem in {"symlink", "parent symlink"}:
        target = tmp_path / "target"
        target.mkdir(mode=0o700)
        local.state.symlink_to(target, target_is_directory=True)
        if problem == "parent symlink":
            (target / "nested").mkdir(mode=0o700)
            local.state /= "nested"
    elif problem == "file":
        local.state.touch()
    else:
        local.state.mkdir(mode=0o700)
        monkeypatch.setattr(bach.os, "access", lambda *_: False)
    result, checks = diagnose(local, capsys)
    assert result == 1
    status, message = checks["State directory"]
    assert status == "FAIL"
    assert any(word in message for word in ("symlink", "unsafe", "inaccessible"))


def test_codex_local_probes_and_read_only_inspection(local, monkeypatch, capsys, tmp_path):
    local.state.mkdir(mode=0o700)
    auth = local.home / "auth.json"
    auth.write_text("credential-canary", encoding="utf-8")
    auth.chmod(0o600)
    config = local.home / "config.toml"
    config.write_text('approval_policy = "on-request"\nsandbox_mode = "workspace-write"\n', encoding="utf-8")
    config.chmod(0o600)
    executable = tmp_path / "codex"
    executable.touch(mode=0o700)
    observe = (auth, config, local.state, local.home)
    before = [(path.stat().st_mtime_ns, path.stat().st_ctime_ns, path.stat().st_size) for path in observe]
    probes = []
    native_adapter = bach.CodexNativeAdapter
    options = native_adapter.REQUIRED_TUI_OPTIONS

    def probe(argv, **kwargs):
        assert argv[0] == str(executable)
        assert argv[1:] in (["--version"], ["--help"])
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["env"]["CODEX_HOME"] == str(local.home)
        assert "OPENAI_API_KEY" not in kwargs["env"]
        probes.append(argv[1])
        stdout = "codex-cli 0.174.0" if argv[1] == "--version" else "\n".join(options)
        return subprocess.CompletedProcess(argv, 0, stdout=stdout)

    def forbidden(*args, **kwargs):
        pytest.fail("Doctor attempted a write, unapproved process, model turn, or context operation")

    with monkeypatch.context() as patch:
        patch.setattr(bach.shutil, "which", {"codex": str(executable)}.__getitem__)
        patch.setattr(native_adapter, "routing_blockers", staticmethod(lambda: []))

        def guard_open(original):
            def guarded(path, mode="r", *args, **kwargs):
                if not isinstance(path, int):
                    assert Path(path).name != "auth.json"
                assert not any(flag in mode for flag in "wax+")
                return original(path, mode, *args, **kwargs)
            return guarded

        patch.setattr(io, "open", guard_open(io.open))
        patch.setattr("builtins.open", guard_open(open))
        original_open = os.open

        def guarded_os_open(path, flags, *args, **kwargs):
            assert Path(path).name != "auth.json"
            assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            return original_open(path, flags, *args, **kwargs)

        patch.setattr(os, "open", guarded_os_open)
        for name in ("mkdir", "unlink", "rename", "replace", "chmod", "rmdir"):
            patch.setattr(os, name, forbidden)
        patch.setattr(subprocess, "Popen", forbidden)
        patch.setattr(subprocess, "run", probe)
        patch.setattr(native_adapter, "effective_configuration_snapshot", forbidden)
        patch.setattr(native_adapter, "build_prompt", forbidden)
        patch.setattr(native_adapter, "invocation_argv", forbidden)
        patch.setattr(bach.GenericAdapter, "prepare", forbidden)
        result, checks = diagnose(local, capsys)

    assert result == 0
    assert probes == ["--version", "--help"]
    assert checks["Executors"][0] == checks["Codex capabilities"][0] == "PASS"
    assert "0.174.0" in checks["Executors"][1]
    assert "metadata only" in checks["Codex authentication"][1]
    assert checks["Codex configuration"][0] == checks["State directory"][0] == "PASS"
    assert "credential-canary" not in repr(checks)
    assert [(path.stat().st_mtime_ns, path.stat().st_ctime_ns, path.stat().st_size) for path in observe] == before


def test_codex_rejects_credential_aliases(local, capsys):
    credential = local.home / "secret"
    credential.write_bytes(b"credential-canary")
    (local.home / "auth.json").symlink_to(credential)
    (local.home / "config.toml").symlink_to(credential)
    result, checks = diagnose(local, capsys)
    assert result == 0
    assert checks["Codex authentication"][0] == checks["Codex configuration"][0] == "WARNING"
    assert "regular" in checks["Codex authentication"][1]
    assert "credential-canary" not in repr(checks)

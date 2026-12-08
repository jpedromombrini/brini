from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/validation"))

from contracts import ContractRegistry, load_yaml  # noqa: E402
from validate import frontmatter  # noqa: E402


@pytest.fixture(scope="session")
def registry():
    return ContractRegistry()


@pytest.fixture(scope="session")
def skills():
    return {
        path.parent.name: frontmatter(path)
        for path in sorted((ROOT / "skills").rglob("SKILL.md"))
    }


@pytest.fixture(scope="session")
def agents():
    return {
        path.parent.name: frontmatter(path)
        for path in sorted((ROOT / "agents").rglob("AGENT.md"))
    }


@pytest.fixture(scope="session")
def catalog():
    return load_yaml(ROOT / "skills/catalog.yaml")


@pytest.fixture
def mutable_catalog(catalog):
    return copy.deepcopy(catalog)

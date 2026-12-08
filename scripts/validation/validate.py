from pathlib import Path
import re
import sys
import tomllib
from jsonschema import ValidationError

from contracts import (
    ContractRegistry,
    load_json,
    load_yaml,
    load_yaml_text,
    validate_agent_contract_references,
    validate_capability_references,
    validate_workflow_graph,
)
from reference_components import (
    validate_agent_skill_references,
    validate_agent_skills_document,
    validate_skill_catalog,
    validate_task_skill_references,
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from context_resolution.resolver import resolve_context, validate_context_policy

ROOT = Path(__file__).resolve().parents[2]
_REGISTRY = None


def contract_registry():
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = ContractRegistry()
    return _REGISTRY


def validate(kind, data, version='1.0.0'):
    try:
        return contract_registry().validate(kind, data, version)
    except Exception as exc:
        from contracts import ContractValidationError
        if isinstance(exc, ContractValidationError) and 'validation failed:' in str(exc):
            raise ValidationError(str(exc)) from exc
        raise


def frontmatter(path):
    parts = path.read_text(encoding='utf-8').split('---', 2)
    if len(parts) != 3 or parts[0].strip():
        raise ValueError(f'Invalid YAML front matter in {path.name}')
    return load_yaml_text(parts[1], source=path.name)


def validate_workflow(data, agents):
    validate('workflow', data)
    for step in data['steps']:
        if 'agent' in step and step['agent'] not in agents:
            raise ValueError(f"workflow step {step['id']}: unknown agent {step['agent']}")
    return validate_workflow_graph(data)


def validate_project_metadata(project, manifest, framework_version):
    normalized_name = re.sub(r'[^a-z0-9]+', '-', manifest['name'].lower()).strip('-')
    if project['name'] != normalized_name:
        legacy_bach_alias = project['name'] == 'brini' and manifest.get('id') == 'bach'
        if not legacy_bach_alias:
            raise ValueError('Project distribution name mismatch with canonical display name')
    if project['version'] != framework_version or manifest['version'] != framework_version:
        raise ValueError('Framework version mismatch with VERSION')

def validate_framework_version():
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']
    manifest = load_framework_manifest()
    version = (ROOT / 'VERSION').read_text().strip()
    validate_project_metadata(project, manifest, version)


def load_framework_manifest():
    """Load the canonical Brini manifest, with explicit Bach-era fallback.

    If both files exist, the legacy file must remain a compatible alias for
    the same framework version and contract version. It may retain its legacy
    identifier and display name; it cannot silently define a different build.
    """
    brini_path = ROOT / 'brini.yaml'
    bach_path = ROOT / 'bach.yaml'
    if brini_path.exists():
        manifest = load_yaml(brini_path)
        if manifest.get('id') != 'brini':
            raise ValueError('Canonical brini.yaml must declare id: brini')
        if bach_path.exists():
            legacy = load_yaml(bach_path)
            if legacy.get('id') != 'bach':
                raise ValueError('Legacy bach.yaml must retain id: bach')
            if legacy.get('version') != manifest.get('version') or legacy.get('contract_version') != manifest.get('contract_version'):
                raise ValueError('Legacy Bach manifest conflicts with canonical Brini version metadata')
        return manifest
    if bach_path.exists():
        legacy = load_yaml(bach_path)
        if legacy.get('id') != 'bach':
            raise ValueError('Legacy bach.yaml must retain id: bach')
        return legacy
    raise ValueError('Neither brini.yaml nor the compatible legacy bach.yaml manifest exists')

def main():
    validate_framework_version()
    registry = contract_registry()
    agents = {}
    skills = {}
    for f in (ROOT/'agents').rglob('AGENT.md'):
        d=frontmatter(f); validate('agent',d); validate_agent_contract_references(d, registry)
        if d['id'] in agents: raise ValueError(f"duplicate agent identity: {d['id']}")
        agents[d['id']] = d
    for f in (ROOT/'skills').rglob('SKILL.md'):
        d=frontmatter(f); validate('skill',d)
        validate_agent_skills_document(d, f.parent)
        if d['name'] in skills: raise ValueError(f"duplicate skill identity: {d['name']}")
        skills[d['name']] = d
    validate_skill_catalog(load_yaml(ROOT/'skills/catalog.yaml'), set(skills))
    for agent in agents.values(): validate_agent_skill_references(agent, set(skills))
    for f in (ROOT/'workflows').glob('*.yaml'): validate_workflow(load_yaml(f), set(agents))
    project = load_yaml(ROOT/'examples/dotnet-project/.bach/project.yaml')
    validate('project', project)
    context_policy = load_yaml(ROOT/'examples/dotnet-project/.bach/context-policy.yaml')
    validate_context_policy(context_policy)
    context_grants = {
        "skills": [source for source in context_policy["allowed_skills"]],
        "sources": [source["source_id"] for source in context_policy["sources"]],
    }
    context_result = resolve_context(
        policy=context_policy,
        trusted_roots={
            "project": ROOT / "examples/dotnet-project",
            "skills": ROOT / "skills",
        },
        skill_catalog=load_yaml(ROOT / "skills/catalog.yaml"),
        project_skill_ids=project["skills"],
        project_context_paths=project["context_files"],
        selected_skills=project["skills"],
        selected_source_ids=["project-business-context"],
        agent_permissions=context_grants,
        task_permissions=context_grants,
    )
    if context_result.manifest["provider_transfer"] != "not_authorized":
        raise ValueError("context validation must not authorize provider transfer")
    adapter = load_yaml(ROOT/'adapters/generic/adapter.yaml')
    validate('adapter',adapter)
    task = load_json(ROOT/'tests/fixtures/task.valid.json')
    validate('task',task)
    validate_task_skill_references(task, set(skills))
    validate_capability_references(task,adapter)
    if len(registry.entries_by_id) == 0:
        raise ValueError('Contract registry must contain at least one canonical schema')
    print('Repository structural and contract validation passed')
if __name__ == '__main__': main()

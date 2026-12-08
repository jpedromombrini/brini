import json, sys
from pathlib import Path
import pytest
from jsonschema import ValidationError
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts/validation'))
import validate as validation
from validate import main, validate, validate_framework_version, validate_project_metadata, validate_workflow
def test_starter(): main()
def test_invalid_task():
    with pytest.raises(ValidationError): validate('task',json.loads((ROOT/'tests/fixtures/task.invalid.json').read_text()))
def test_cycle():
    w={'id':'test','version':'1','steps':[{'id':'a','agent':'ba','depends_on':['b']},{'id':'b','agent':'ba','depends_on':['a']}],'failure_policy':{'max_correction_cycles':2,'on_limit_reached':'escalate-to-human'}}
    with pytest.raises(ValueError,match='Cycle'): validate_workflow(w,{'ba'})
def test_framework_version_consistency(): validate_framework_version()
def test_framework_version_mismatch_is_rejected():
    with pytest.raises(ValueError, match='version mismatch'):
        validate_project_metadata({'name':'agnostic-agent-framework','version':'0.2.0'}, {'name':'Agnostic Agent Framework','version':'0.1.0'}, '0.1.0')

def test_canonical_brini_manifest_and_legacy_version_conflict(tmp_path, monkeypatch):
    (tmp_path / 'brini.yaml').write_text('id: brini\nname: Brini\nversion: 0.1.0\ncontract_version: 1.0.0\n', encoding='utf-8')
    (tmp_path / 'bach.yaml').write_text('id: bach\nname: Bach\nversion: 0.1.0\ncontract_version: 1.0.0\n', encoding='utf-8')
    monkeypatch.setattr(validation, 'ROOT', tmp_path)
    assert validation.load_framework_manifest()['id'] == 'brini'
    (tmp_path / 'bach.yaml').write_text('id: bach\nname: Bach\nversion: 0.2.0\ncontract_version: 1.0.0\n', encoding='utf-8')
    with pytest.raises(ValueError, match='Legacy Bach manifest conflicts'):
        validation.load_framework_manifest()

def test_legacy_bach_manifest_remains_supported_when_canonical_is_absent(tmp_path, monkeypatch):
    (tmp_path / 'bach.yaml').write_text('id: bach\nname: Bach\nversion: 0.1.0\ncontract_version: 1.0.0\n', encoding='utf-8')
    monkeypatch.setattr(validation, 'ROOT', tmp_path)
    manifest = validation.load_framework_manifest()
    assert manifest['id'] == 'bach'
    validation.validate_project_metadata({'name': 'brini', 'version': '0.1.0'}, manifest, '0.1.0')

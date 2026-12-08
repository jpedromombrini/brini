from pathlib import Path

import pytest

from contracts import ContractValidationError, load_json, load_yaml_text


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/contracts"


def test_duplicate_json_keys_are_rejected_before_validation():
    with pytest.raises(ContractValidationError, match="duplicate JSON object key"):
        load_json(FIXTURES / "duplicate-key.json")


def test_duplicate_yaml_keys_are_rejected_with_safe_loader():
    with pytest.raises(ContractValidationError, match="duplicate key"):
        load_yaml_text((FIXTURES / "duplicate-key.yaml").read_text(), source="duplicate-key.yaml")


def test_yaml_safe_loader_rejects_python_object_tags():
    with pytest.raises(ContractValidationError, match="invalid YAML"):
        load_yaml_text("value: !!python/object/apply:os.system ['echo unsafe']")


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("nested", [False, True])
def test_json_rejects_non_finite_numeric_constants(tmp_path, constant, nested):
    content = f'{{"value": [{constant}]}}' if nested else f'{{"value": {constant}}}'
    path = tmp_path / "non-finite.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ContractValidationError, match="invalid JSON numeric constant"):
        load_json(path)


def test_json_accepts_finite_numbers_and_strings_containing_constant_names(tmp_path):
    path = tmp_path / "finite.json"
    path.write_text(
        '{"integer": 12, "fraction": -0.25, "words": "NaN Infinity -Infinity"}',
        encoding="utf-8",
    )
    assert load_json(path) == {
        "integer": 12,
        "fraction": -0.25,
        "words": "NaN Infinity -Infinity",
    }


@pytest.mark.parametrize("constant", [".nan", ".inf", "-.inf"])
def test_yaml_rejects_non_finite_numeric_values(constant):
    with pytest.raises(ContractValidationError, match="non-finite numeric value"):
        load_yaml_text(f"nested:\n  value: {constant}\n")


def test_yaml_accepts_finite_numbers_and_constant_names_as_strings():
    assert load_yaml_text('value: 1.25\nwords: "NaN Infinity -Infinity"\n') == {
        "value": 1.25,
        "words": "NaN Infinity -Infinity",
    }


def test_yaml_rejects_recursive_alias_structures():
    with pytest.raises(ContractValidationError, match="cyclic YAML alias structure"):
        load_yaml_text("value: &recursive [*recursive]\n")

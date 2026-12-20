import pytest
from pydantic import ValidationError

from filewize_agents.contracts import Action
from filewize_agents.model import _invalid_action_code


def _code(payload: str) -> str:
    with pytest.raises(ValidationError) as failure:
        Action.model_validate_json(payload)
    return _invalid_action_code(failure.value)


def test_rule_violation_is_named_without_echoing_model_output():
    code = _code(
        '{"kind":"tool","tool":null,"proofing_path":null,"findings":[],"gaps":[],'
        '"recheck_role":null}'
    )
    assert code == "model_action_invalid_tool_action_mismatch"


def test_schema_violation_names_field_and_type_only():
    code = _code('{"kind":"SECRET-VALUE-123"}')
    assert "secret" not in code
    assert code.startswith("model_action_invalid_kind_")
    assert len(code) <= 80

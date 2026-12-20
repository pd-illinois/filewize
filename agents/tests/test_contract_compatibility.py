import importlib.util
import runpy
from pathlib import Path

import pytest
from conftest import assessments, make_task, uid
from pydantic import ValidationError

from filewize_agents.contracts import Role, Task
from filewize_agents.runtime import AgentRuntime


@pytest.fixture(scope="module")
def ledger_contracts():
    path = Path(__file__).resolve().parents[2] / "backend" / "filewize" / "contracts.py"
    spec = importlib.util.spec_from_file_location("ledger_contracts", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_report_and_assessments_match_current_ledger_wire_contracts(
    fraud,
    ledger_contracts,
):
    task, binding, planner = fraud
    result = await AgentRuntime(binding, planner).run(task, "wire-contract", "")
    report = ledger_contracts.AgentReport.model_validate_json(result.report.model_dump_json())
    assert report.examiner_id == task.examiner_id
    risk, verification = assessments(make_task())
    ledger_contracts.RiskAssessment.model_validate_json(risk.model_dump_json())
    parsed = ledger_contracts.VerificationAssessment.model_validate_json(
        verification.model_dump_json()
    )
    assert parsed.return_challenge_outcome == verification.return_challenge_outcome == "passed"


def test_legacy_verification_assessment_defaults_challenge_to_not_started(ledger_contracts):
    from filewize_agents.contracts import Verification

    _, verification = assessments(make_task(Role.VERIFICATION))
    legacy = verification.model_dump(exclude={"return_challenge_outcome"})
    assert Verification.model_validate(legacy).return_challenge_outcome == "not_started"
    assert (
        ledger_contracts.VerificationAssessment.model_validate(legacy).return_challenge_outcome
        == "not_started"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"document_completeness": "missing"},
        {"proofing_outcome": "failed"},
    ],
)
def test_passed_challenge_requires_complete_documents_and_passed_proofing(ledger_contracts, change):
    from filewize_agents.contracts import Verification

    _, verification = assessments(make_task(Role.VERIFICATION))
    payload = verification.model_dump() | change
    with pytest.raises(ValidationError):
        Verification.model_validate(payload)
    with pytest.raises(ValidationError):
        ledger_contracts.VerificationAssessment.model_validate(payload)


@pytest.mark.parametrize(
    "filename,role",
    [
        ("fraud_scoring.py", Role.FRAUD),
        ("verification.py", Role.VERIFICATION),
        ("examiner_assistant.py", Role.EXAMINER),
        ("taxpayer_help.py", Role.HELP),
    ],
)
def test_each_entrypoint_selects_its_fixed_role_without_starting_runtime(
    monkeypatch,
    filename,
    role,
):
    selected = []
    monkeypatch.setattr("filewize_agents.host.main", selected.append)
    runpy.run_path(str(Path(__file__).resolve().parents[1] / filename), run_name="__main__")
    assert selected == [role]


@pytest.mark.parametrize("role", [Role.FRAUD, Role.VERIFICATION])
def test_submission_keeps_actual_initiator_separate_from_oversight_examiner(role):
    task = make_task(role).model_copy(
        update={
            "trigger": "submission",
            "actor_id": uid("taxpayer"),
            "initiating_actor_id": uid("taxpayer"),
            "work_id": uid(f"submission-work:{role}"),
            "input_digest": "1" * 64,
        }
    )
    restored = Task.model_validate_json(task.model_dump_json())
    assert restored.actor_id != restored.examiner_id
    assert restored.actor_id == restored.initiating_actor_id
    assert restored.audience == "assigned-examiner"


@pytest.mark.parametrize(
    "change",
    [
        {"work_id": None},
        {"input_digest": None},
        {"initiating_actor_id": uid("different-initiator")},
        {"role": Role.EXAMINER},
    ],
)
def test_submission_cannot_omit_or_change_its_server_owned_binding(change):
    task = make_task().model_copy(
        update={
            "trigger": "submission",
            "actor_id": uid("taxpayer"),
            "initiating_actor_id": uid("taxpayer"),
            "work_id": uid("submission-work"),
            "input_digest": "1" * 64,
            **change,
        }
    )
    with pytest.raises(ValidationError, match="invalid_submission_binding"):
        Task.model_validate_json(task.model_dump_json())

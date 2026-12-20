from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import filewize.cases as cases_module
import pytest
from conftest import EXAMINER, OTHER_EXAMINER, OTHER_TAXPAYER
from filewize.auth import Principal
from filewize.cases import Cases
from filewize.contracts import (
    AgentReport,
    AgentRole,
    CaseCommand,
    CaseState,
    Filing,
    ProgressResult,
)
from filewize.errors import CaseError


def filing(**changes):
    return Filing(
        synthetic_reference="SYN-CLEAN-001",
        tax_year=2025,
        requested_refund_cents=120000,
        **changes,
    )


def submitted(database, principal):
    case, _ = Cases(database).submit(principal, filing(), uuid4())
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT payload FROM outbox WHERE case_id = %s", (case.case_id,)
        ).fetchone()
    return case, CaseCommand.model_validate(row["payload"])


def progress(command, **changes):
    content = {
        "message_id": uuid4(),
        "case_id": command.case_id,
        "correlation_id": command.correlation_id,
        "command_id": command.message_id,
        "created_at": datetime.now(UTC),
        "expires_at": command.expires_at,
        "expected_record_version": 1,
        "inputs": command.inputs,
        "state": "Assessing",
        "reason": "assessment_started",
    }
    return ProgressResult.model_validate(content | changes)


def test_submission_persists_case_owner_and_identifier_only_outbox(database, principal):
    case, command = submitted(database, principal)
    restored = Cases(database).get(principal, case.case_id)
    assert restored == case
    assert case.state == "Submitted"
    assert case.delivery == "pending"
    assert command.examiner_id == EXAMINER
    assert command.inputs.filing == 1
    assert "requested_refund_cents" not in command.model_dump()
    assert "taxpayer_id" not in case.model_dump()


def test_retry_is_idempotent_and_changed_payload_conflicts(database, principal):
    service = Cases(database)
    key = uuid4()
    first, created = service.submit(principal, filing(), key)
    again, created_again = service.submit(principal, filing(), key)
    assert created and not created_again
    assert first == again


def test_idempotency_rejects_modified_filing(database, principal):
    service = Cases(database)
    key = uuid4()
    service.submit(principal, filing(), key)
    changed = filing().model_copy(update={"requested_refund_cents": 120001})
    with pytest.raises(CaseError, match="idempotency_key_reused"):
        service.submit(principal, changed, key)
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM outbox").fetchone()["n"] == 1


def test_concurrent_submission_and_restart(database, principal):
    key = uuid4()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: Cases(database).submit(principal, filing(), key), range(4))
        )
    assert sum(created for _, created in results) == 1
    assert len({case.case_id for case, _ in results}) == 1
    assert len(Cases(database).list_taxpayer(principal)) == 1
    database.migrate()
    assert len(Cases(database).list_taxpayer(principal)) == 1


def test_case_and_report_reads_require_assigned_ownership(database, principal):
    case, _ = submitted(database, principal)
    for outsider, examiner in [
        (Principal(OTHER_TAXPAYER, frozenset({"Taxpayer"})), False),
        (Principal(OTHER_EXAMINER, frozenset({"Examiner"})), True),
    ]:
        with pytest.raises(CaseError, match="case_not_found"):
            Cases(database).get(outsider, case.case_id, examiner=examiner)
    for role in ["Supervisor", "TaxpayerHelp", "FraudScoring", "ExaminerAssistant"]:
        with pytest.raises(CaseError, match="role_not_permitted"):
            Cases(database).get(Principal(EXAMINER, frozenset({role})), case.case_id, examiner=True)


def test_result_commits_state_inbox_audit_and_ack_atomically(database, principal):
    case, command = submitted(database, principal)
    result = progress(command)
    assert Cases(database).accept_result(result) == "recorded"
    assert (
        Cases(database).accept_result(result, command.expires_at + timedelta(days=1)) == "duplicate"
    )
    restored = Cases(database).get(principal, case.case_id)
    assert restored.state == "Assessing"
    assert restored.record_version == 2
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM inbox").fetchone()["n"] == 1
        assert connection.execute("SELECT count(*) AS n FROM outbox").fetchone()["n"] == 2
        assert connection.execute("SELECT count(*) AS n FROM case_events").fetchone()["n"] == 2
    with pytest.raises(CaseError, match="replay_payload_changed"):
        Cases(database).accept_result(result.model_copy(update={"reason": "provider_unavailable"}))


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"correlation_id": uuid4()}, "correlation_mismatch"),
        ({"command_id": uuid4()}, "unknown_command"),
        ({"expected_record_version": 99}, "stale_record_version"),
        ({"state": CaseState.SUBMITTED}, "transition_not_permitted"),
        ({"reason": "provider_unavailable"}, "reason_not_permitted"),
        ({"created_at": datetime.now(UTC) + timedelta(days=3)}, "result_time_invalid"),
    ],
)
def test_invalid_results_do_not_change_state(database, principal, changes, code):
    case, command = submitted(database, principal)
    # model_copy allows isolated domain-guard tests, including malformed temporal intervals.
    result = progress(command).model_copy(update=changes)
    with pytest.raises(CaseError, match=code):
        Cases(database).accept_result(result)
    assert Cases(database).get(principal, case.case_id).record_version == 1
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM inbox").fetchone()["n"] == 0


def test_expired_and_stale_inputs_remain_pending(database, principal):
    case, command = submitted(database, principal)
    result = progress(command)
    with pytest.raises(CaseError, match="result_expired"):
        Cases(database).accept_result(result, now=command.expires_at)
    changed = result.model_copy(
        update={"inputs": command.inputs.model_copy(update={"evidence": 2})}
    )
    with pytest.raises(CaseError, match="stale_inputs"):
        Cases(database).accept_result(changed)
    assert Cases(database).get(principal, case.case_id).state == "Submitted"


def test_lost_ack_transaction_rolls_back_every_write(database, principal, monkeypatch):
    case, command = submitted(database, principal)

    def failed_ack(*_args):
        raise RuntimeError("injected_ack_failure")

    monkeypatch.setattr(cases_module, "enqueue", failed_ack)
    with pytest.raises(RuntimeError, match="injected_ack_failure"):
        Cases(database).accept_result(progress(command))
    assert Cases(database).get(principal, case.case_id).record_version == 1
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM inbox").fetchone()["n"] == 0
        assert connection.execute("SELECT count(*) AS n FROM case_events").fetchone()["n"] == 1


def test_concurrent_results_use_optimistic_version(database, principal):
    case, command = submitted(database, principal)

    def apply(_):
        try:
            return Cases(database).accept_result(progress(command))
        except CaseError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(apply, range(2)))
    assert sorted(outcomes) == ["recorded", "stale_record_version"]
    assert Cases(database).get(principal, case.case_id).record_version == 2


@pytest.mark.parametrize("role", list(AgentRole))
def test_each_agent_reports_independently_only_to_assigned_examiner(database, principal, role):
    case, command = submitted(database, principal)
    result = AgentReport(
        **{
            key: value
            for key, value in progress(command).model_dump().items()
            if key not in {"kind", "audience", "expected_record_version", "state", "reason"}
        },
        agent_role=role,
        examiner_id=EXAMINER,
        status="incomplete",
        reason="missing_evidence",
        result_reference=uuid4(),
    )
    Cases(database).accept_result(result)
    examiner = Principal(EXAMINER, frozenset({"Examiner"}))
    view = Cases(database).get(examiner, case.case_id, examiner=True)
    assert len(view.reports) == 1 and view.reports[0].agent_role == role
    safe = Cases(database).get(principal, case.case_id)
    assert "reports" not in safe.model_dump()
    assert safe.record_version == 1
    with pytest.raises(CaseError, match="examiner_mismatch"):
        Cases(database).accept_result(
            result.model_copy(
                update={
                    "message_id": uuid4(),
                    "examiner_id": OTHER_EXAMINER,
                }
            )
        )


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("AwaitingTaxpayer", "documents_required"),
        ("AwaitingTaxpayer", "proofing_required"),
        ("NeedsExaminerReview", "provider_unavailable"),
        ("NeedsExaminerReview", "human_review_required"),
    ],
)
def test_gaps_and_outages_do_not_become_fraud_or_release(database, principal, state, reason):
    case, command = submitted(database, principal)
    Cases(database).accept_result(progress(command))
    Cases(database).accept_result(
        progress(
            command,
            state=state,
            reason=reason,
            expected_record_version=2,
        )
    )
    current = Cases(database).get(principal, case.case_id)
    assert current.state == state
    assert current.record_version == 3
    assert "refund paid" not in current.next_step.lower()
    with database.transaction() as connection:
        stored = connection.execute(
            "SELECT action_reason FROM cases WHERE case_id=%s", (case.case_id,)
        ).fetchone()["action_reason"]
    assert stored == (reason if state == "AwaitingTaxpayer" else None)

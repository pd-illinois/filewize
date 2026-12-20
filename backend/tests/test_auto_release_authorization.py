from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from agent_assessments import commit_verification_assessment
from azure.core.exceptions import ResourceNotFoundError
from filewize.agent_consumers import AgentConsumers
from filewize.cases import Cases
from filewize.cloud.activities import run_activity
from filewize.cloud.policy import evaluate, operation_id, stable_id
from filewize.cloud.simulators import execute_simulated_hold, simulated_risk, simulated_verification
from filewize.contracts import (
    AuthorizationRequest,
    ExecutionAuthorized,
    PolicyDecision,
    ProgressResult,
    RiskAssessment,
    VerificationAssessment,
)
from filewize.errors import CaseError
from test_vertical_slice import envelope, outgoing, receipt_message, snapshot_of, start


def auto_policy(database, store, snapshot, risk, verification, *, enabled=True, waive=False):
    database.settings.auto_release_low_risk_enabled = enabled
    database.settings.demo_duplicate_waiver_enabled = waive
    policy = evaluate(
        snapshot,
        risk,
        verification,
        enabled=True,
        auto_release_enabled=enabled,
        auto_release_max_score=database.settings.auto_release_max_score,
        waive_unavailable_duplicate=waive,
    )
    store.put("policy", policy.decision_id, policy.model_dump(mode="json"))
    return policy


def ready(database, principal, *, score=0.1, enabled=True, scenario="clean_eligible", waive=False):
    case, command, store, ledger, task, risk, verification = commit_verification_assessment(
        database, principal, score=score, scenario=scenario
    )
    request, snapshot_ready, snapshot = snapshot_of(database, command, store, ledger)
    policy = auto_policy(
        database, store, snapshot, risk, verification, enabled=enabled, waive=waive
    )
    return case, command, store, ledger, snapshot, policy


def request_for(command, policy, version=None, **changes):
    return AuthorizationRequest(
        **envelope(command),
        expected_record_version=policy.record_version if version is None else version,
        inputs=command.inputs,
        policy_decision_id=policy.decision_id,
        operation_id=operation_id(command.case_id),
        human_decision_id=None,
        **changes,
    )


def read(database, case_id, now=None):
    with database.transaction() as connection:
        row = connection.execute("SELECT * FROM cases WHERE case_id=%s", (case_id,)).fetchone()
        return AgentConsumers(database).read_assessments(connection, row, now or datetime.now(UTC))


def test_low_risk_ml_score_is_released_by_policy_with_a_system_audit_event(database, principal):
    case, command, store, ledger, snapshot, policy = ready(database, principal)
    assert (policy.action, policy.reason) == ("release_hold_simulated", "auto_release_low_risk")

    request = request_for(command, policy)
    assert ledger.accept(request) == "recorded"
    assert ledger.accept(request) == "duplicate"
    assert Cases(database).get(principal, case.case_id).state == "ExecutionPending"
    with database.transaction() as connection:
        audit = connection.execute(
            "SELECT actor_id,actor_kind FROM case_events "
            "WHERE code='policy.auto_release_authorized'"
        ).fetchall()
        assert [(row["actor_id"], row["actor_kind"]) for row in audit] == [(None, "policy_system")]

    authorization = ExecutionAuthorized.model_validate(
        outgoing(database, "execution.authorized.v1")
    )
    assert authorization.policy_decision_id == policy.decision_id
    receipt = execute_simulated_hold(store, authorization.message_id, enabled=True)
    assert receipt.refund_paid is False
    assert ledger.accept(receipt_message(command, authorization)) == "recorded"
    assert Cases(database).get(principal, case.case_id).state == "HoldReleased"


def test_workflow_activities_use_the_published_verification_agent_assessments(database, principal):
    case, command, store, ledger, task, risk, verification = commit_verification_assessment(
        database, principal
    )
    _, snapshot_ready, _ = snapshot_of(database, command, store, ledger)
    database.settings.auto_release_low_risk_enabled = True
    runtime = SimpleNamespace(store=store, settings=database.settings)
    data = {"snapshot": snapshot_ready.model_dump(mode="json")}

    risk_id = run_activity(runtime, "risk", data)
    verification_id = run_activity(runtime, "verification", data)
    assert (risk_id, verification_id) == (str(risk.assessment_id), str(verification.assessment_id))

    decision = run_activity(
        runtime,
        "policy",
        data | {"risk_id": risk_id, "verification_id": verification_id, "human_decision_id": None},
    )
    assert (decision["action"], decision["reason"]) == (
        "release_hold_simulated",
        "auto_release_low_risk",
    )
    policy = PolicyDecision.model_validate(store.get("policy", UUID(decision["policy_id"])))
    assert ledger.accept(request_for(command, policy)) == "recorded"


def test_without_a_verification_completion_the_workflow_uses_simulators_and_cannot_auto_release(
    database, principal
):
    _, command, store, ledger = start(database, principal)
    _, snapshot_ready, snapshot = snapshot_of(database, command, store, ledger)
    database.settings.auto_release_low_risk_enabled = True
    runtime = SimpleNamespace(store=store, settings=database.settings)
    data = {"snapshot": snapshot_ready.model_dump(mode="json")}

    risk_id = run_activity(runtime, "risk", data)
    assert risk_id == str(stable_id(snapshot.command_id, "risk"))
    decision = run_activity(
        runtime,
        "policy",
        data
        | {
            "risk_id": risk_id,
            "verification_id": run_activity(runtime, "verification", data),
            "human_decision_id": None,
        },
    )
    assert decision["reason"] != "auto_release_low_risk"


def test_agent_required_workflow_waits_instead_of_authoring_simulated_assessments(
    database, principal
):
    _, command, store, ledger = start(database, principal)
    _, snapshot_ready, _ = snapshot_of(database, command, store, ledger)
    database.settings.workflow_require_agent_assessments = True
    runtime = SimpleNamespace(store=store, settings=database.settings)
    data = {"snapshot": snapshot_ready.model_dump(mode="json")}

    assert run_activity(runtime, "risk", data) == "agent_assessments_pending"
    assert run_activity(runtime, "verification", data) == "agent_assessments_pending"
    with pytest.raises(ResourceNotFoundError):
        store.get("assessment", stable_id(command.message_id, "risk"))


def test_unavailable_duplicate_check_blocks_auto_release_by_default(database, principal):
    _, command, store, ledger, snapshot, policy = ready(database, principal, scenario="unavailable")
    assert snapshot.duplicate_check == "unavailable"
    assert (policy.action, policy.reason) == ("review", "duplicate_not_clear")
    assert policy.demo_duplicate_waived is False


def test_demo_waiver_releases_with_a_visible_waiver_on_decision_and_receipt(database, principal):
    case, command, store, ledger, snapshot, policy = ready(
        database, principal, scenario="unavailable", waive=True
    )
    assert snapshot.duplicate_check == "unavailable"
    assert (policy.action, policy.reason) == ("release_hold_simulated", "auto_release_low_risk")
    assert policy.demo_duplicate_waived is True
    assert ledger.accept(request_for(command, policy)) == "recorded"
    authorization = ExecutionAuthorized.model_validate(
        outgoing(database, "execution.authorized.v1")
    )
    receipt = execute_simulated_hold(store, authorization.message_id, enabled=True)
    assert receipt.demo_duplicate_waived is True
    assert receipt.refund_paid is False


def test_waiver_is_refused_at_authorization_when_the_backend_switch_is_off(database, principal):
    _, command, store, ledger, snapshot, policy = ready(
        database, principal, scenario="unavailable", waive=True
    )
    database.settings.demo_duplicate_waiver_enabled = False
    with pytest.raises(CaseError, match="authorization_not_permitted"):
        ledger.accept(request_for(command, policy))


def test_waiver_never_applies_to_a_detected_duplicate(database, principal):
    _, _, store, _, snapshot, policy = ready(database, principal, waive=True)
    duplicate = snapshot.model_copy(update={"duplicate_check": "duplicate"})
    decision = evaluate(
        duplicate,
        RiskAssessment.model_validate(store.get("assessment", policy.risk_id)),
        VerificationAssessment.model_validate(store.get("assessment", policy.verification_id)),
        enabled=True,
        auto_release_enabled=True,
        waive_unavailable_duplicate=True,
    )
    assert decision.reason == "duplicate_not_clear"
    assert decision.demo_duplicate_waived is False


def test_second_auto_release_for_the_same_case_is_rejected(database, principal):
    _, command, store, ledger, snapshot, policy = ready(database, principal)
    assert ledger.accept(request_for(command, policy)) == "recorded"
    with pytest.raises(CaseError, match="stale_record_version"):
        ledger.accept(request_for(command, policy))


def test_auto_release_requires_the_backend_flag_at_authorization(database, principal):
    _, command, store, ledger, snapshot, policy = ready(database, principal)
    database.settings.auto_release_low_risk_enabled = False
    with pytest.raises(CaseError, match="human_authority_required"):
        ledger.accept(request_for(command, policy))


def test_default_settings_never_authorize_without_an_examiner(database, principal):
    _, command, store, ledger, snapshot, policy = ready(database, principal, enabled=False)
    assert policy.reason == "human_approval_required"
    with pytest.raises(CaseError, match="human_authority_required"):
        ledger.accept(request_for(command, policy))


def test_high_risk_ml_score_cannot_be_authorized_automatically(database, principal):
    _, command, store, ledger, snapshot, policy = ready(database, principal, score=0.5)
    assert (policy.action, policy.reason) == ("review", "high_risk")
    with pytest.raises(CaseError, match="authorization_not_permitted"):
        ledger.accept(request_for(command, policy))


def test_forged_auto_release_decision_is_caught_by_recomputation(database, principal):
    _, command, store, ledger, snapshot, policy = ready(database, principal, score=0.5)
    policy = policy.model_copy(
        update={"action": "release_hold_simulated", "reason": "auto_release_low_risk"}
    )
    store.content["policy", policy.decision_id] = policy.model_dump(mode="json")
    with pytest.raises(CaseError, match="policy_evaluation_mismatch"):
        ledger.accept(request_for(command, policy))


def test_auto_decision_cannot_be_paired_with_an_invented_examiner_decision(database, principal):
    _, command, store, ledger, snapshot, policy = ready(database, principal)
    request = request_for(command, policy).model_copy(update={"human_decision_id": uuid4()})
    with pytest.raises(CaseError, match="authorization_not_permitted"):
        ledger.accept(request)


def test_auto_release_is_refused_once_the_case_is_in_examiner_review(database, principal):
    _, command, store, ledger, snapshot, policy = ready(database, principal)
    Cases(database).accept_result(
        ProgressResult(
            **envelope(command),
            expected_record_version=2,
            inputs=command.inputs,
            state="NeedsExaminerReview",
            reason="human_review_required",
        )
    )
    with pytest.raises(CaseError, match="authorization_state_invalid"):
        ledger.accept(request_for(command, policy, version=3))


def test_cloud_side_cannot_invent_a_low_score_the_agent_never_committed(database, principal):
    _, command, store, ledger = start(database, principal)
    _, _, snapshot = snapshot_of(database, command, store, ledger)
    risk = RiskAssessment.model_validate(
        simulated_risk(snapshot).model_dump(mode="json")
        | {"source": "ml_model", "feature_schema_version": "tax-fraud-features-v1", "score": 0.0}
    )
    verification = simulated_verification(snapshot)
    store.put("assessment", risk.assessment_id, risk.model_dump(mode="json"))
    store.put("assessment", verification.assessment_id, verification.model_dump(mode="json"))
    policy = auto_policy(database, store, snapshot, risk, verification)
    assert policy.reason == "auto_release_low_risk"
    with pytest.raises(CaseError, match="agent_assessment_not_committed"):
        ledger.accept(request_for(command, policy))


def test_a_different_score_than_the_committed_one_is_refused(database, principal):
    _, command, store, ledger, snapshot, policy = ready(database, principal, score=0.1)
    risk = RiskAssessment.model_validate(store.get("assessment", policy.risk_id))
    lowered = risk.model_copy(update={"score": 0.0})
    store.content["assessment", policy.risk_id] = lowered.model_dump(mode="json")
    verification = VerificationAssessment.model_validate(
        store.get("assessment", policy.verification_id)
    )
    forged = auto_policy(database, store, snapshot, lowered, verification)
    with pytest.raises(CaseError, match="agent_assessment_not_committed"):
        ledger.accept(request_for(command, forged))


@pytest.mark.parametrize("change", ["revoked", "not_completed", "integrity", "inputs", "owner"])
def test_a_tampered_or_stale_agent_completion_is_not_used(database, principal, change):
    case, command, store, ledger, task, risk, verification = commit_verification_assessment(
        database, principal
    )
    assert read(database, case.case_id) == (risk, verification)
    with database.transaction() as connection:
        if change == "revoked":
            connection.execute("UPDATE agent_chains SET revoked=true")
        elif change == "not_completed":
            connection.execute("UPDATE agent_tasks SET status='active'")
        elif change == "integrity":
            connection.execute("UPDATE agent_completions SET canonical_hash='tampered'")
        elif change == "inputs":
            connection.execute("UPDATE cases SET inputs=jsonb_set(inputs,'{evidence}','99')")
        else:
            connection.execute("UPDATE cases SET examiner_id=%s", (uuid4(),))
    assert read(database, case.case_id) is None


def test_an_expired_agent_task_is_not_used(database, principal):
    case, _, _, _, task, _, _ = commit_verification_assessment(database, principal)
    assert read(database, case.case_id, task.expires_at + timedelta(seconds=1)) is None


@pytest.mark.parametrize("change", ["revoked", "integrity"])
def test_authorization_is_refused_when_the_completion_is_invalidated_after_policy(
    database, principal, change
):
    _, command, store, ledger, snapshot, policy = ready(database, principal)
    with database.transaction() as connection:
        if change == "revoked":
            connection.execute("UPDATE agent_chains SET revoked=true")
        else:
            connection.execute("UPDATE agent_completions SET canonical_hash='tampered'")
    with pytest.raises(CaseError, match="agent_assessment_not_committed"):
        ledger.accept(request_for(command, policy))

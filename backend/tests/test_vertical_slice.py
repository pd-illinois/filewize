import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Lock
from uuid import uuid4

import pytest
from azure.core.exceptions import ResourceNotFoundError
from conftest import OTHER_EXAMINER
from filewize.cases import Cases
from filewize.cloud.activities import run_activity
from filewize.cloud.policy import evaluate, operation_id, stable_id
from filewize.cloud.simulators import (
    execute_simulated_hold,
    simulated_document_completeness,
    simulated_risk,
    simulated_verification,
)
from filewize.contracts import (
    AuthorizationRequest,
    CaseCommand,
    CaseSnapshot,
    ExecutionAuthorized,
    ExecutionReceipt,
    Filing,
    HumanDecisionRequest,
    ProgressResult,
    RiskAssessment,
    SimulatedReceipt,
    SnapshotReady,
    SnapshotRequest,
    VerificationAssessment,
)
from filewize.errors import CaseError
from filewize.hybrid import HybridLedger
from filewize.protected_store import digest


class Artifacts:
    """Test-only immutable artifact store; production uses Entra-authenticated Azure Blob."""

    def __init__(self):
        self.content = {}
        self.lock = Lock()

    def get(self, kind, reference):
        try:
            return copy.deepcopy(self.content[kind, reference])
        except KeyError:
            raise ResourceNotFoundError("test artifact absent") from None

    def create_once(self, kind, reference, value):
        with self.lock:
            return copy.deepcopy(self.content.setdefault((kind, reference), copy.deepcopy(value)))

    def put(self, kind, reference, value):
        if self.create_once(kind, reference, value) != value:
            raise CaseError("immutable_artifact_conflict")
        return digest(value)


def outgoing(database, kind):
    with database.transaction() as connection:
        return connection.execute(
            "SELECT payload FROM outbox WHERE kind=%s ORDER BY payload->>'created_at' DESC", (kind,)
        ).fetchone()["payload"]


def envelope(command, **changes):
    return {
        "message_id": uuid4(),
        "case_id": command.case_id,
        "command_id": command.message_id,
        "correlation_id": command.correlation_id,
        "created_at": datetime.now(UTC),
        "expires_at": command.expires_at,
        **changes,
    }


def start(database, principal, scenario="clean_eligible", enabled=True):
    database.settings.simulation_enabled = enabled
    case, _ = Cases(database).submit(
        principal,
        Filing(
            synthetic_reference="SYN-SLICE-001",
            tax_year=2025,
            requested_refund_cents=120000,
            simulation_scenario=scenario,
        ),
        uuid4(),
    )
    command = CaseCommand.model_validate(outgoing(database, "case.submitted.v1"))
    Cases(database).accept_result(
        ProgressResult(
            **envelope(command),
            expected_record_version=1,
            inputs=command.inputs,
            state="Assessing",
            reason="assessment_started",
        )
    )
    store = Artifacts()
    ledger = HybridLedger(database, store)
    return case, command, store, ledger


def snapshot_of(database, command, store, ledger, version=2):
    request = SnapshotRequest(
        **envelope(command),
        expected_record_version=version,
        inputs=command.inputs,
    )
    assert ledger.accept(request) == "recorded"
    ready = SnapshotReady.model_validate(outgoing(database, "case.snapshot-ready.v1"))
    snapshot = CaseSnapshot.model_validate(store.get("snapshot", ready.snapshot_id))
    return request, ready, snapshot


def assessments(store, snapshot):
    try:
        return (
            RiskAssessment.model_validate(
                store.get("assessment", stable_id(snapshot.command_id, "risk"))
            ),
            VerificationAssessment.model_validate(
                store.get("assessment", stable_id(snapshot.command_id, "verification"))
            ),
        )
    except ResourceNotFoundError:
        pass
    risk, verification = simulated_risk(snapshot), simulated_verification(snapshot)
    store.put("assessment", risk.assessment_id, risk.model_dump(mode="json"))
    store.put("assessment", verification.assessment_id, verification.model_dump(mode="json"))
    return risk, verification


def policy_of(store, snapshot, human_id=None):
    risk, verification = assessments(store, snapshot)
    policy = evaluate(snapshot, risk, verification, enabled=True, human_decision_id=human_id)
    store.put("policy", policy.decision_id, policy.model_dump(mode="json"))
    return policy


def authorize(database, command, ledger, policy, version=None, **changes):
    request = AuthorizationRequest(
        **envelope(command),
        expected_record_version=policy.record_version if version is None else version,
        inputs=command.inputs,
        policy_decision_id=policy.decision_id,
        operation_id=operation_id(command.case_id),
        human_decision_id=policy.human_decision_id,
        **changes,
    )
    ledger.accept(request)
    return request, ExecutionAuthorized.model_validate(
        outgoing(database, "execution.authorized.v1")
    )


def approve_release(database, command, store, ledger):
    Cases(database).accept_result(
        ProgressResult(
            **envelope(command),
            expected_record_version=2,
            inputs=command.inputs,
            state="NeedsExaminerReview",
            reason="human_review_required",
        )
    )
    decision = HumanDecisionRequest(
        **envelope(command),
        actor_id=command.examiner_id,
        expected_record_version=3,
        action="release_hold_simulated",
        rationale="reviewed_synthetic_evidence",
    )
    assert ledger.examiner_decision(decision) == "recorded"
    _, _, snapshot = snapshot_of(database, command, store, ledger, version=4)
    policy = policy_of(store, snapshot, decision.message_id)
    assert policy.action == "release_hold_simulated"
    assert policy.reason == "authorized_examiner_release"
    return decision, snapshot, policy


def receipt_message(command, authorization, **changes):
    return ExecutionReceipt(
        **(
            envelope(command)
            | {
                "operation_id": authorization.operation_id,
                "receipt_id": authorization.operation_id,
            }
            | changes
        )
    )


def test_real_ledger_snapshot_policy_reservation_and_receipt(database, principal):
    case, command, store, ledger = start(database, principal)
    request, ready, snapshot = snapshot_of(database, command, store, ledger)
    assert ready.sha256 == digest(snapshot.model_dump(mode="json"))
    assert ledger.accept(request) == "duplicate"
    assert "filing" not in ready.model_dump()
    policy = policy_of(store, snapshot)
    assert policy.action == "review" and policy.reason == "human_approval_required"
    with pytest.raises(CaseError, match="human_authority_required"):
        authorize(database, command, ledger, policy)
    _, _, policy = approve_release(database, command, store, ledger)
    auth_request, authorization = authorize(database, command, ledger, policy)
    assert ledger.accept(auth_request) == "duplicate"
    assert Cases(database).get(principal, case.case_id).state == "ExecutionPending"
    receipt = execute_simulated_hold(store, authorization.message_id, enabled=True)
    assert receipt.refund_paid is False and receipt.synthetic is True
    delivered = receipt_message(command, authorization)
    assert ledger.accept(delivered) == "recorded"
    assert ledger.accept(delivered) == "duplicate"
    assert Cases(database).get(principal, case.case_id).state == "HoldReleased"
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM operations").fetchone()["n"] == 1
        assert connection.execute("SELECT count(*) AS n FROM case_events").fetchone()["n"] == 6


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("high_risk", "high_risk"),
        ("missing_document", "missing_evidence"),
        ("proofing_failed", "proofing_not_passed"),
        ("conflicting_evidence", "missing_evidence"),
        ("challenge_failed", "challenge_not_passed"),
        ("challenge_expired", "challenge_not_passed"),
        ("challenge_unavailable", "challenge_unavailable"),
    ],
)
def test_unsafe_scenarios_never_auto_release(database, principal, scenario, reason):
    _, command, store, ledger = start(database, principal, scenario)
    _, _, snapshot = snapshot_of(database, command, store, ledger)
    policy = policy_of(store, snapshot)
    assert policy.action == "review" and policy.reason == reason
    with pytest.raises(CaseError, match="human_authority_required"):
        authorize(database, command, ledger, policy)


@pytest.mark.parametrize(
    ("scenario", "outcome"),
    [
        ("clean_eligible", "passed"),
        ("challenge_failed", "failed"),
        ("challenge_expired", "expired"),
        ("challenge_unavailable", "unavailable"),
        ("proofing_failed", "not_started"),
    ],
)
def test_mock_return_challenge_is_explicit_and_version_bound(
    database, principal, scenario, outcome
):
    _, command, store, ledger = start(database, principal, scenario)
    _, _, snapshot = snapshot_of(database, command, store, ledger)
    verification = simulated_verification(snapshot)
    assert verification.return_challenge_outcome == outcome
    assert verification.case_id == snapshot.case_id
    assert verification.inputs == snapshot.inputs
    assert verification.synthetic is True


def test_unknown_mock_document_scenario_fails_closed():
    assert simulated_document_completeness("unexpected", enabled=True) == "unavailable"


def test_provider_outage_is_explicit_unavailable_not_low_risk(database, principal):
    _, command, store, ledger = start(database, principal, "provider_outage")
    _, ready, _ = snapshot_of(database, command, store, ledger)
    runtime = type("Runtime", (), {"store": store, "settings": database.settings})()
    data = {"snapshot": ready.model_dump(mode="json")}
    risk_id = run_activity(runtime, "risk", data)
    verification_id = run_activity(runtime, "verification", data)
    policy = run_activity(
        runtime,
        "policy",
        data
        | {
            "risk_id": risk_id,
            "verification_id": verification_id,
        },
    )
    assert policy["action"] == "review" and policy["reason"] == "dependency_unavailable"
    assert "score" not in store.get("assessment", stable_id(command.message_id, "risk"))


def test_policy_is_recomputed_and_snapshot_digest_fenced(database, principal):
    _, command, store, ledger = start(database, principal, "proofing_failed")
    _, _, snapshot = snapshot_of(database, command, store, ledger)
    policy = policy_of(store, snapshot).model_copy(
        update={
            "action": "release_hold_simulated",
            "reason": "human_approval_required",
            "human_decision_id": uuid4(),
        }
    )
    store.content["policy", policy.decision_id] = policy.model_dump(mode="json")
    with pytest.raises(CaseError, match="policy_evaluation_mismatch"):
        authorize(database, command, ledger, policy)
    store.content["snapshot", snapshot.snapshot_id]["filing"]["requested_refund_cents"] += 1
    with pytest.raises(CaseError, match="snapshot_digest_mismatch"):
        authorize(database, command, ledger, policy)


def test_simulation_disabled_fails_closed(database, principal):
    _, command, store, ledger = start(database, principal, enabled=False)
    _, _, snapshot = snapshot_of(database, command, store, ledger)
    assert not snapshot.simulation_enabled
    risk = simulated_risk(snapshot.model_copy(update={"simulation_enabled": True}))
    verification = simulated_verification(snapshot)
    policy = evaluate(snapshot, risk, verification, enabled=True)
    assert policy.action == "pending" and policy.reason == "policy_disabled"
    store.put("policy", policy.decision_id, policy.model_dump(mode="json"))
    with pytest.raises(CaseError, match="simulation_not_enabled"):
        authorize(database, command, ledger, policy)


def test_human_decision_owned_and_revalidated_before_execution(database, principal):
    case, command, store, ledger = start(database, principal, "high_risk")
    _, _, snapshot = snapshot_of(database, command, store, ledger)
    assert policy_of(store, snapshot).reason == "high_risk"
    Cases(database).accept_result(
        ProgressResult(
            **envelope(command),
            expected_record_version=2,
            inputs=command.inputs,
            state="NeedsExaminerReview",
            reason="human_review_required",
        )
    )
    request = HumanDecisionRequest(
        **envelope(command),
        actor_id=OTHER_EXAMINER,
        expected_record_version=3,
        action="release_hold_simulated",
        rationale="reviewed_synthetic_evidence",
    )
    assert ledger.examiner_decision(request) == "rejected"
    assert Cases(database).get(principal, case.case_id).state == "NeedsExaminerReview"
    request = request.model_copy(update={"message_id": uuid4(), "actor_id": command.examiner_id})
    assert ledger.examiner_decision(request) == "recorded"
    assert ledger.examiner_decision(request) == "duplicate"
    _, _, current = snapshot_of(database, command, store, ledger, version=4)
    policy = policy_of(store, current, request.message_id)
    assert policy.reason == "authorized_examiner_release"
    _, authorization = authorize(database, command, ledger, policy, version=4)
    assert authorization.record_version == 5


def test_duplicate_executors_and_late_receipt_recovery_do_not_repeat_effect(database, principal):
    case, command, store, ledger = start(database, principal)
    snapshot_of(database, command, store, ledger)
    _, _, policy = approve_release(database, command, store, ledger)
    _, authorization = authorize(database, command, ledger, policy)
    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(
            pool.map(
                lambda _: execute_simulated_hold(store, authorization.message_id, enabled=True),
                range(4),
            )
        )
    assert all(receipt == receipts[0] for receipt in receipts)
    assert len([key for key in store.content if key[0] == "receipt"]) == 1
    late = command.expires_at + timedelta(hours=1)
    assert ledger.queue_reconciliation(late) == 1
    assert ledger.queue_reconciliation(late + timedelta(minutes=1)) == 0
    assert ledger.accept(receipt_message(command, authorization), now=late) == "recorded"
    assert ledger.queue_reconciliation(late + timedelta(minutes=6)) == 0
    assert Cases(database).get(principal, case.case_id).state == "HoldReleased"
    assert (
        execute_simulated_hold(
            store,
            authorization.message_id,
            enabled=False,
            now=late,
        )
        == receipts[0]
    )


def test_unconfirmed_or_expired_authorization_cannot_be_called_success(database, principal):
    case, command, store, ledger = start(database, principal)
    snapshot_of(database, command, store, ledger)
    _, _, policy = approve_release(database, command, store, ledger)
    _, authorization = authorize(database, command, ledger, policy)
    with pytest.raises(ResourceNotFoundError):
        ledger.accept(receipt_message(command, authorization))
    assert Cases(database).get(principal, case.case_id).state == "ExecutionPending"
    with pytest.raises(CaseError, match="execution_authorization_expired"):
        execute_simulated_hold(
            store,
            authorization.message_id,
            enabled=True,
            now=authorization.expires_at + timedelta(seconds=1),
        )
    assert not [key for key in store.content if key[0] == "receipt"]


def test_receipt_must_match_reserved_authorization(database, principal):
    _, command, store, ledger = start(database, principal)
    snapshot_of(database, command, store, ledger)
    _, _, policy = approve_release(database, command, store, ledger)
    _, authorization = authorize(database, command, ledger, policy)
    wrong = SimulatedReceipt(
        operation_id=authorization.operation_id,
        authorization_id=uuid4(),
        case_id=command.case_id,
        inputs=command.inputs,
        policy_decision_id=authorization.policy_decision_id,
        executed_at=datetime.now(UTC),
    )
    store.put("receipt", authorization.operation_id, wrong.model_dump(mode="json"))
    with pytest.raises(CaseError, match="receipt_binding_invalid"):
        ledger.accept(receipt_message(command, authorization))


def test_concurrent_authorization_reserves_only_one_current_operation(database, principal):
    _, command, store, ledger = start(database, principal)
    snapshot_of(database, command, store, ledger)
    _, _, policy = approve_release(database, command, store, ledger)

    def attempt(_index):
        try:
            authorize(database, command, ledger, policy)
            return "reserved"
        except CaseError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=3) as pool:
        outcomes = list(pool.map(attempt, range(3)))
    assert outcomes.count("reserved") == 1
    assert outcomes.count("stale_record_version") == 2
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM operations").fetchone()["n"] == 1


def test_snapshot_replay_and_new_requests_recheck_inputs_and_versions(database, principal):
    _, command, store, ledger = start(database, principal)
    request, _, _ = snapshot_of(database, command, store, ledger)
    with pytest.raises(CaseError, match="replay_payload_changed"):
        ledger.accept(request.model_copy(update={"expected_record_version": 1}))
    with pytest.raises(CaseError, match="stale_record_version"):
        ledger.accept(
            request.model_copy(
                update={
                    "message_id": uuid4(),
                    "expected_record_version": 1,
                }
            )
        )
    with pytest.raises(CaseError, match="stale_inputs"):
        ledger.accept(
            request.model_copy(
                update={
                    "message_id": uuid4(),
                    "inputs": command.inputs.model_copy(update={"evidence": 2}),
                }
            )
        )


def test_owned_hold_retention_does_not_create_an_execution(database, principal):
    case, command, _, ledger = start(database, principal, "proofing_failed")
    Cases(database).accept_result(
        ProgressResult(
            **envelope(command),
            expected_record_version=2,
            inputs=command.inputs,
            state="NeedsExaminerReview",
            reason="human_review_required",
        )
    )
    request = HumanDecisionRequest(
        **envelope(command),
        actor_id=command.examiner_id,
        expected_record_version=3,
        action="retain_hold",
        rationale="additional_review_required",
    )
    extended = request.model_copy(
        update={
            "message_id": uuid4(),
            "expires_at": command.expires_at + timedelta(hours=1),
        }
    )
    assert ledger.examiner_decision(extended) == "rejected"
    assert ledger.examiner_decision(request) == "recorded"
    assert Cases(database).get(principal, case.case_id).state == "Held"
    with database.transaction() as connection:
        assert connection.execute("SELECT count(*) AS n FROM operations").fetchone()["n"] == 0

from datetime import UTC, datetime
from typing import Literal

from azure.core.exceptions import ResourceNotFoundError

from filewize.cloud.policy import stable_id
from filewize.contracts import (
    CaseSnapshot,
    ExecutionAuthorized,
    PolicyDecision,
    RiskAssessment,
    SimulatedReceipt,
    VerificationAssessment,
)
from filewize.errors import CaseError


def simulated_risk(snapshot: CaseSnapshot) -> RiskAssessment:
    scenario = snapshot.filing.simulation_scenario
    # Authored scenario rules, not a trained or calibrated fraud model.
    score = 0.9 if scenario == "high_risk" else 0.1
    if not snapshot.simulation_enabled or scenario in {"unavailable", "provider_outage"}:
        raise CaseError("simulated_scoring_unavailable", 503)
    return RiskAssessment(
        assessment_id=stable_id(snapshot.command_id, "risk"),
        case_id=snapshot.case_id,
        inputs=snapshot.inputs,
        source="simulation",
        model_version="authored-scenarios-v1",
        score=score,
        reason_codes=["authored_synthetic_scenario"],
        source_references=[snapshot.snapshot_id],
    )


def simulated_document_completeness(
    scenario: str, *, enabled: bool
) -> Literal["complete", "missing", "conflicting", "unavailable"]:
    if not enabled:
        return "unavailable"
    if scenario == "missing_document":
        return "missing"
    if scenario == "conflicting_evidence":
        return "conflicting"
    if scenario in {
        "clean_eligible",
        "high_risk",
        "proofing_failed",
        "challenge_failed",
        "challenge_expired",
        "challenge_unavailable",
    }:
        return "complete"
    return "unavailable"


def simulated_verification(snapshot: CaseSnapshot) -> VerificationAssessment:
    scenario = snapshot.filing.simulation_scenario
    unavailable = not snapshot.simulation_enabled or scenario in {"unavailable", "provider_outage"}
    documents = simulated_document_completeness(scenario, enabled=snapshot.simulation_enabled)
    proofing = (
        "unavailable"
        if unavailable
        else "failed"
        if scenario == "proofing_failed"
        else "not_started"
        if documents != "complete"
        else "passed"
    )
    challenge = (
        "unavailable"
        if unavailable or scenario == "challenge_unavailable"
        else "failed"
        if scenario == "challenge_failed"
        else "expired"
        if scenario == "challenge_expired"
        else "passed"
        if documents == "complete" and proofing == "passed"
        else "not_started"
    )
    return VerificationAssessment(
        assessment_id=stable_id(snapshot.command_id, "verification"),
        case_id=snapshot.case_id,
        inputs=snapshot.inputs,
        risk_assessment_id=stable_id(snapshot.command_id, "risk"),
        evidence_references=[snapshot.snapshot_id],
        document_completeness=documents,
        proofing_outcome=proofing,
        proofing_source="provider_simulation",
        return_challenge_outcome=challenge,
        method_version="authored-provider-challenge-simulator-v2",
    )


def execute_simulated_hold(store, authorization_id, *, enabled: bool, now=None):
    authorization = ExecutionAuthorized.model_validate(store.get("authorization", authorization_id))
    try:
        existing = SimulatedReceipt.model_validate(store.get("receipt", authorization.operation_id))
    except ResourceNotFoundError:
        existing = None
    if existing is not None:
        if existing.authorization_id != authorization.message_id:
            raise CaseError("operation_authorization_conflict")
        return existing
    now = now or datetime.now(UTC)
    if not enabled:
        raise CaseError("revenue_simulation_disabled", 503)
    if now < authorization.created_at or now > authorization.expires_at:
        raise CaseError("execution_authorization_expired")
    try:
        waived = PolicyDecision.model_validate(
            store.get("policy", authorization.policy_decision_id)
        ).demo_duplicate_waived
    except ResourceNotFoundError:
        waived = False
    receipt = SimulatedReceipt(
        operation_id=authorization.operation_id,
        authorization_id=authorization.message_id,
        case_id=authorization.case_id,
        inputs=authorization.inputs,
        policy_decision_id=authorization.policy_decision_id,
        demo_duplicate_waived=waived,
        executed_at=now,
    )
    # The atomic create IS the simulated effect. A losing writer reads the winner, never pays.
    stored = SimulatedReceipt.model_validate(
        store.create_once("receipt", receipt.operation_id, receipt.model_dump(mode="json"))
    )
    if stored.authorization_id != authorization.message_id:
        raise CaseError("operation_authorization_conflict")
    return stored

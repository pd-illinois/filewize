from uuid import NAMESPACE_URL, UUID, uuid5

from filewize.contracts import (
    CaseSnapshot,
    PolicyDecision,
    RiskAssessment,
    VerificationAssessment,
)


def stable_id(command_id: UUID, purpose: str) -> UUID:
    return uuid5(command_id, purpose)


def operation_id(case_id: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"filewize:synthetic-hold-release:{case_id}")


# Scores above this always need an examiner. The auto-release threshold may only be
# configured at or below it, so loosening it requires a code and policy review.
LOW_RISK_MAX_SCORE = 0.2
RISK_SOURCES = {"simulation", "ml_model"}
# Returned by the risk/verification activities when the workflow must wait for the
# Verification agent's committed assessments instead of authoring simulated ones.
AGENT_ASSESSMENTS_PENDING = "agent_assessments_pending"


def evaluate(
    snapshot: CaseSnapshot,
    risk: RiskAssessment,
    verification: VerificationAssessment,
    *,
    enabled: bool,
    human_decision_id: UUID | None = None,
    auto_release_enabled: bool = False,
    auto_release_max_score: float = LOW_RISK_MAX_SCORE,
    waive_unavailable_duplicate: bool = False,
) -> PolicyDecision:
    action, reason = "review", "dependency_unavailable"
    # Only an unavailable check can be waived, never a detected duplicate, and the waiver is
    # recorded on the decision and receipt instead of pretending the check was clear.
    waived = waive_unavailable_duplicate and snapshot.duplicate_check == "unavailable"
    if not enabled or not snapshot.simulation_enabled or snapshot.inputs.policy != "synthetic-v1":
        action, reason = "pending", "policy_disabled"
    elif (
        risk.case_id != snapshot.case_id
        or verification.case_id != snapshot.case_id
        or risk.inputs != snapshot.inputs
        or verification.inputs != snapshot.inputs
        or verification.risk_assessment_id != risk.assessment_id
        or risk.source not in RISK_SOURCES
        or verification.proofing_source != "provider_simulation"
        or not verification.evidence_references
    ):
        reason = "incompatible_inputs"
    elif snapshot.holds != ["identity"]:
        reason = "outstanding_holds"
    elif snapshot.duplicate_check != "clear" and not waived:
        reason = "duplicate_not_clear"
    elif verification.document_completeness == "unavailable":
        reason = "dependency_unavailable"
    elif verification.document_completeness != "complete":
        reason = "missing_evidence"
    elif verification.proofing_outcome == "unavailable":
        reason = "dependency_unavailable"
    elif verification.proofing_outcome != "passed":
        reason = "proofing_not_passed"
    elif verification.return_challenge_outcome == "unavailable":
        reason = "challenge_unavailable"
    elif verification.return_challenge_outcome != "passed":
        reason = "challenge_not_passed"
    elif human_decision_id is None:
        # Test policy: only a real model score may auto-release, and only at low risk.
        # Every precondition above must already hold; any gap routes to an examiner.
        if (
            auto_release_enabled
            and risk.source == "ml_model"
            and risk.score <= min(auto_release_max_score, LOW_RISK_MAX_SCORE)
        ):
            action, reason = "release_hold_simulated", "auto_release_low_risk"
        elif risk.score > LOW_RISK_MAX_SCORE:
            reason = "high_risk"
        else:
            reason = "human_approval_required"
    else:
        action = "release_hold_simulated"
        reason = "authorized_examiner_release"
    return PolicyDecision(
        decision_id=stable_id(snapshot.snapshot_id, f"policy:{human_decision_id}"),
        case_id=snapshot.case_id,
        snapshot_id=snapshot.snapshot_id,
        record_version=snapshot.record_version,
        inputs=snapshot.inputs,
        risk_id=risk.assessment_id,
        verification_id=verification.assessment_id,
        action=action,
        reason=reason,
        human_decision_id=human_decision_id,
        demo_duplicate_waived=waived and action == "release_hold_simulated",
    )

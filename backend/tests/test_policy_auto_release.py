from datetime import UTC, datetime
from uuid import uuid4

import pytest
from filewize.cloud.policy import LOW_RISK_MAX_SCORE, evaluate
from filewize.cloud.simulators import simulated_risk, simulated_verification
from filewize.config import Settings
from filewize.contracts import (
    CaseSnapshot,
    CaseState,
    Filing,
    InputVersions,
    RiskAssessment,
    VerificationAssessment,
)


def snapshot(scenario="clean_eligible", **changes):
    fields = {
        "snapshot_id": uuid4(),
        "case_id": uuid4(),
        "command_id": uuid4(),
        "record_version": 2,
        "inputs": InputVersions(
            filing=1, evidence=1, proofing_requirement=1, policy="synthetic-v1"
        ),
        "examiner_id": uuid4(),
        "state": CaseState.ASSESSING,
        "filing": Filing(
            synthetic_reference="SYN-AUTO-001",
            tax_year=2025,
            requested_refund_cents=120000,
            simulation_scenario=scenario,
        ),
        "holds": ["identity"],
        "duplicate_check": "clear",
        "simulation_enabled": True,
        "state_updated_at": datetime.now(UTC),
    }
    return CaseSnapshot(**(fields | changes))


def assessments(snap, *, source="ml_model", score=0.1, **verification_changes):
    risk = simulated_risk(snap).model_dump(mode="json")
    risk |= {
        "source": source,
        "score": score,
        "feature_schema_version": "tax-fraud-features-v1" if source == "ml_model" else None,
    }
    verification = simulated_verification(snap).model_dump(mode="json") | verification_changes
    return (
        RiskAssessment.model_validate(risk),
        VerificationAssessment.model_validate(verification),
    )


def decide(snap, risk, verification, **options):
    return evaluate(snap, risk, verification, enabled=True, **options)


def test_ml_model_risk_is_accepted_but_still_needs_an_examiner_by_default():
    snap = snapshot()
    decision = decide(snap, *assessments(snap))
    assert (decision.action, decision.reason) == ("review", "human_approval_required")


def test_rules_baseline_risk_is_still_rejected():
    snap = snapshot()
    risk, verification = assessments(snap, source="rules_baseline")
    assert decide(snap, risk, verification).reason == "incompatible_inputs"


def test_auto_release_for_low_risk_ml_score():
    snap = snapshot()
    decision = decide(snap, *assessments(snap, score=0.05), auto_release_enabled=True)
    assert (decision.action, decision.reason) == ("release_hold_simulated", "auto_release_low_risk")
    assert decision.human_decision_id is None


def test_auto_release_boundary_score():
    snap = snapshot()
    at_limit = decide(snap, *assessments(snap, score=LOW_RISK_MAX_SCORE), auto_release_enabled=True)
    above = decide(snap, *assessments(snap, score=0.2001), auto_release_enabled=True)
    assert at_limit.reason == "auto_release_low_risk"
    assert (above.action, above.reason) == ("review", "high_risk")


def test_configured_threshold_cannot_exceed_the_reviewed_limit():
    snap = snapshot()
    decision = decide(
        snap,
        *assessments(snap, score=0.25),
        auto_release_enabled=True,
        auto_release_max_score=0.5,
    )
    assert decision.reason == "high_risk"
    with pytest.raises(ValueError):
        Settings(auto_release_max_score=0.5)


def test_auto_release_is_off_by_default_and_for_simulated_scores():
    snap = snapshot()
    assert not Settings().auto_release_low_risk_enabled
    risk, verification = assessments(snap, source="simulation", score=0.1)
    decision = decide(snap, risk, verification, auto_release_enabled=True)
    assert (decision.action, decision.reason) == ("review", "human_approval_required")


@pytest.mark.parametrize(
    ("verification_changes", "reason"),
    [
        (
            {
                "document_completeness": "missing",
                "proofing_outcome": "not_started",
                "return_challenge_outcome": "not_started",
            },
            "missing_evidence",
        ),
        (
            {
                "document_completeness": "unavailable",
                "proofing_outcome": "unavailable",
                "return_challenge_outcome": "unavailable",
            },
            "dependency_unavailable",
        ),
        (
            {"proofing_outcome": "failed", "return_challenge_outcome": "not_started"},
            "proofing_not_passed",
        ),
        ({"return_challenge_outcome": "failed"}, "challenge_not_passed"),
        ({"return_challenge_outcome": "expired"}, "challenge_not_passed"),
        ({"return_challenge_outcome": "unavailable"}, "challenge_unavailable"),
        ({"evidence_references": []}, "incompatible_inputs"),
    ],
)
def test_auto_release_requires_complete_passed_verification(verification_changes, reason):
    snap = snapshot()
    decision = decide(snap, *assessments(snap, **verification_changes), auto_release_enabled=True)
    assert (decision.action, decision.reason) == ("review", reason)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"holds": ["identity", "other"]}, "outstanding_holds"),
        ({"duplicate_check": "duplicate"}, "duplicate_not_clear"),
        ({"duplicate_check": "unavailable"}, "duplicate_not_clear"),
    ],
)
def test_auto_release_requires_only_the_identity_hold_and_clear_duplicates(changes, reason):
    snap = snapshot(**changes)
    decision = decide(snap, *assessments(snap), auto_release_enabled=True)
    assert (decision.action, decision.reason) == ("review", reason)


def test_auto_release_fails_closed_when_policy_or_simulation_disabled():
    snap = snapshot()
    risk, verification = assessments(snap)
    off = evaluate(snap, risk, verification, enabled=False, auto_release_enabled=True)
    assert (off.action, off.reason) == ("pending", "policy_disabled")


def test_mismatched_assessment_inputs_do_not_auto_release():
    snap = snapshot()
    risk, verification = assessments(snap)
    stale = RiskAssessment.model_validate(
        risk.model_dump(mode="json") | {"inputs": snap.inputs.model_dump() | {"evidence": 2}}
    )
    decision = decide(snap, stale, verification, auto_release_enabled=True)
    assert decision.reason == "incompatible_inputs"


def test_examiner_decision_path_is_unchanged_when_auto_release_is_on():
    snap = snapshot()
    human = uuid4()
    decision = decide(
        snap, *assessments(snap, score=0.9), human_decision_id=human, auto_release_enabled=True
    )
    assert (decision.action, decision.reason) == (
        "release_hold_simulated",
        "authorized_examiner_release",
    )
    assert decision.human_decision_id == human

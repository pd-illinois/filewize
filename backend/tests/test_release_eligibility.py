from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from filewize.contracts import InputVersions, RiskAssessment
from filewize.errors import CaseError
from filewize.id_extraction import ALL_FIELDS, FieldResult, IdExtractionResult
from filewize.identity_proofing import (
    AssertionValidation,
    AssuranceLevel,
    IdentityProviderResult,
    ProofingStatus,
)
from filewize.release_eligibility import (
    DEMO_CHALLENGE_CODE,
    DEMO_SPECIMEN_WAIVER_CODE,
    DEMO_UNCOMPARED_CODE,
    DUPLICATE_WAIVED_CODE,
    CheckStatus,
    HoldStatus,
    ReleaseEligibilityDecision,
    ReleaseEligibilityService,
    ReleaseFacts,
    ReleaseOutcome,
    ReleasePolicy,
    TamperingFinding,
)
from filewize.return_challenge import ChallengeStatus, ReturnChallengeResult

ACTOR = "verification-backend"
CASE = uuid4()
INPUTS = InputVersions(filing=1, evidence=3, proofing_requirement=1, policy="synthetic-v1")
T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
DOC = uuid4()
ELIGIBLE = ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW


class Clock:
    def __init__(self):
        self.now = T0 + timedelta(minutes=30)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


class Source:
    def __init__(self, facts=None):
        self.facts = facts
        self.error = None

    def load(self, case_id):
        if self.error:
            raise self.error
        return self.facts


def identity(**overrides):
    values = {
        "result_id": uuid4(),
        "case_id": CASE,
        "transaction_ref": "txn-synthetic-1",
        "provider": "mock-provider",
        "provider_version": "1",
        "simulation": True,
        "status": ProofingStatus.VERIFIED,
        "required_assurance": AssuranceLevel.IAL2,
        "achieved_assurance": AssuranceLevel.IAL2,
        "assertion_validation": AssertionValidation(
            signature_valid=True,
            issuer_valid=True,
            audience_valid=True,
            nonce_valid=True,
            transaction_binding_valid=True,
            not_expired=True,
            assurance_met=True,
        ),
        "created_at": T0,
        "updated_at": T0 + timedelta(minutes=5),
        "expires_at": T0 + timedelta(minutes=30),
    }
    return IdentityProviderResult(**(values | overrides))


def extraction(**overrides):
    values = {
        "result_id": uuid4(),
        "document_id": DOC,
        "case_id": CASE,
        "status": "complete",
        "document_type_detected": "driver_license",
        "fields": {name: FieldResult(present=True, confidence=0.99) for name in ALL_FIELDS},
        "missing_fields": [],
        "mismatch_codes": [],
        "reason_codes": [],
        "review_recommendation": "none_additional",
        "extractor_version": "id-extraction-v2",
        "input_sha256": "a" * 64,
        "created_at": T0,
        "expires_at": T0 + timedelta(hours=24),
    }
    return IdExtractionResult(**(values | overrides))


def tampering(**overrides):
    values = {
        "document_id": DOC,
        "classification": "NO_MANIPULATION_DETECTED",
        "model_version": "idnet-pa-document-tampering-cnn-v1",
        "assessed_at": T0,
    }
    return TamperingFinding(**(values | overrides))


def challenge(**overrides):
    values = {
        "challenge_id": uuid4(),
        "case_id": CASE,
        "return_ref": "return-synthetic-001",
        "evidence_version": INPUTS.evidence,
        "status": ChallengeStatus.PASSED,
        "max_attempts": 3,
        "attempts_remaining": 3,
        "assisted_route_available": True,
        "created_at": T0 + timedelta(minutes=10),
        "expires_at": T0 + timedelta(minutes=40),
        "completed_at": T0 + timedelta(minutes=12),
    }
    return ReturnChallengeResult(**(values | overrides))


def risk(**overrides):
    values = {
        "assessment_id": uuid4(),
        "case_id": CASE,
        "inputs": INPUTS,
        "source": "ml_model",
        "model_version": "fraud-v1",
        "feature_schema_version": "features-v1",
        "score": 0.05,
        "reason_codes": ["synthetic"],
        "source_references": [uuid4()],
    }
    return RiskAssessment(**(values | overrides))


def facts(**overrides):
    values = {
        "case_id": CASE,
        "inputs": INPUTS,
        "hold_status": HoldStatus.IDENTITY_HOLD,
        "duplicate_check": "clear",
        "risk": risk(),
        "identity": identity(),
        "extraction": extraction(),
        "tampering": tampering(),
        "challenge": challenge(),
    }
    return ReleaseFacts(**(values | overrides))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def events():
    return []


@pytest.fixture
def source():
    return Source(facts())


def make(source, clock, events, policy=None):
    return ReleaseEligibilityService(facts=source, policy=policy, clock=clock, audit=events.append)


@pytest.fixture
def service(source, clock, events):
    return make(source, clock, events)


def evaluate(service):
    return service.evaluate_hold_release(CASE, actor=ACTOR)


def error_code(call) -> str:
    with pytest.raises(CaseError) as raised:
        call()
    return raised.value.code


def test_all_checks_pass_is_eligible_for_review_only(service, events):
    decision = evaluate(service)
    assert decision.outcome is ELIGIBLE
    assert decision.reason_codes == []
    assert set(decision.checks.values()) == {CheckStatus.PASS}
    assert decision.examiner_approval_required is True
    assert decision.release_authorized is False
    assert decision.simulation is True
    assert [e.action for e in events] == ["release_eligibility_evaluated"]
    assert events[0].actor == ACTOR


def test_decision_is_deterministic_and_idempotent(service):
    assert evaluate(service) == evaluate(service)


def test_decision_cannot_claim_release():
    with pytest.raises(ValueError):
        ReleaseEligibilityDecision.model_validate(evaluate_dict() | {"release_authorized": True})


def evaluate_dict():
    service = ReleaseEligibilityService(facts=Source(facts()), clock=Clock())
    return evaluate(service).model_dump()


@pytest.mark.parametrize(
    ("overrides", "outcome", "code"),
    [
        (
            {"identity": None},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "identity_proofing_not_started",
        ),
        (
            {"identity": identity(status=ProofingStatus.UNAVAILABLE)},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "identity_provider_unavailable",
        ),
        (
            {"identity": identity(status=ProofingStatus.PENDING)},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "identity_proofing_pending",
        ),
        (
            {"identity": identity(status=ProofingStatus.FAILED)},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "identity_proofing_failed",
        ),
        (
            {"identity": identity(status=ProofingStatus.REVIEW_REQUIRED)},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "identity_proofing_review_required",
        ),
        (
            {"identity": identity(case_id=uuid4())},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "identity_result_case_mismatch",
        ),
        (
            {"identity": identity(assertion_validation=None)},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "assertion_validation_missing",
        ),
        (
            {"identity": identity(achieved_assurance=AssuranceLevel.IAL1)},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "assurance_insufficient",
        ),
        (
            {"identity": identity(achieved_assurance=AssuranceLevel.LIVENESS_MATCH_DEMO)},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "assurance_insufficient",
        ),
    ],
)
def test_identity_results_that_are_not_verified_never_pass(
    source, clock, events, overrides, outcome, code
):
    source.facts = facts(**overrides)
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is outcome
    assert code in decision.reason_codes


def test_invalid_assertion_reports_each_failed_claim(source, clock, events):
    bad = AssertionValidation(
        signature_valid=False,
        issuer_valid=True,
        audience_valid=False,
        nonce_valid=True,
        transaction_binding_valid=True,
        not_expired=True,
        assurance_met=True,
    )
    source.facts = facts(identity=identity(assertion_validation=bad))
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is ReleaseOutcome.MANUAL_REVIEW_REQUIRED
    assert {"assertion_signature_valid_failed", "assertion_audience_valid_failed"} <= set(
        decision.reason_codes
    )


def test_demo_assurance_only_counts_when_explicitly_allowed(source, clock, events):
    demo = identity(achieved_assurance=AssuranceLevel.LIVENESS_MATCH_DEMO)
    source.facts = facts(identity=demo)
    allowed = ReleasePolicy(allow_demo_assurance=True)
    assert evaluate(make(source, clock, events, allowed)).outcome is ELIGIBLE
    assert evaluate(make(source, clock, events)).outcome is not ELIGIBLE
    real = ReleasePolicy(allow_demo_assurance=True, simulation_mode=False)
    source.facts = facts(
        identity=identity(achieved_assurance=AssuranceLevel.LIVENESS_MATCH_DEMO, simulation=False)
    )
    assert evaluate(make(source, clock, events, real)).outcome is not ELIGIBLE


def test_demo_challenge_only_counts_when_demo_assurance_is_allowed(source, clock, events):
    demo = identity(achieved_assurance=AssuranceLevel.LIVENESS_MATCH_DEMO)
    marked = challenge(reason_codes=[DEMO_CHALLENGE_CODE])
    source.facts = facts(identity=demo, challenge=marked)
    allowed = ReleasePolicy(allow_demo_assurance=True)
    decision = evaluate(make(source, clock, events, allowed))
    assert decision.outcome is ELIGIBLE
    assert DEMO_CHALLENGE_CODE in decision.reason_codes
    refused = evaluate(make(source, clock, events, ReleasePolicy()))
    assert refused.outcome is not ELIGIBLE
    assert "demo_challenge_not_permitted" in refused.reason_codes


def test_unavailable_duplicate_check_is_waived_only_by_explicit_demo_policy(source, clock, events):
    source.facts = facts(duplicate_check="unavailable")
    assert evaluate(make(source, clock, events)).outcome is not ELIGIBLE
    waiver = ReleasePolicy(waive_unavailable_duplicate_check=True)
    decision = evaluate(make(source, clock, events, waiver))
    assert decision.outcome is ELIGIBLE
    assert DUPLICATE_WAIVED_CODE in decision.reason_codes
    real = ReleasePolicy(waive_unavailable_duplicate_check=True, simulation_mode=False)
    assert evaluate(make(source, clock, events, real)).outcome is not ELIGIBLE


def uncompared(**overrides):
    values = {
        "reason_codes": ["document_number_not_compared", "date_of_birth_not_compared"],
        "review_recommendation": "examiner_review",
    }
    return extraction(**(values | overrides))


def test_uncompared_filing_fields_are_accepted_only_under_the_demo_switch(source, clock, events):
    source.facts = facts(extraction=uncompared())
    assert evaluate(make(source, clock, events)).outcome is not ELIGIBLE
    demo = ReleasePolicy(allow_demo_assurance=True)
    decision = evaluate(make(source, clock, events, demo))
    assert decision.outcome is ELIGIBLE and DEMO_UNCOMPARED_CODE in decision.reason_codes
    real = ReleasePolicy(allow_demo_assurance=True, simulation_mode=False)
    assert evaluate(make(source, clock, events, real)).outcome is not ELIGIBLE


@pytest.mark.parametrize(
    "overrides",
    [
        {"mismatch_codes": ["name_mismatch"]},
        {"reason_codes": ["document_number_not_compared", "name_mismatch"]},
        {"reason_codes": ["something_else"]},
        {"reason_codes": []},
        {"missing_fields": ["expiry"]},
    ],
)
def test_demo_tolerance_never_covers_a_mismatch_or_other_review_reason(
    source, clock, events, overrides
):
    source.facts = facts(extraction=uncompared(**overrides))
    demo = ReleasePolicy(allow_demo_assurance=True)
    assert evaluate(make(source, clock, events, demo)).outcome is not ELIGIBLE


def waived(**overrides):
    fields = {name: FieldResult(present=True, confidence=0.99) for name in ALL_FIELDS}
    fields["document_number"] = FieldResult(present=True, confidence=0.71, low_confidence=True)
    values = {
        "fields": fields,
        "reason_codes": [
            "document_number_not_compared",
            "date_of_birth_not_compared",
            DEMO_SPECIMEN_WAIVER_CODE,
        ],
        "waived_fields": ["document_number"],
        "review_recommendation": "examiner_review",
    }
    return extraction(**(values | overrides))


def test_specimen_waiver_counts_only_under_its_own_demo_policy(source, clock, events):
    source.facts = facts(extraction=waived())
    for policy in (
        ReleasePolicy(allow_demo_assurance=True),
        ReleasePolicy(allow_demo_specimen_waiver=True),
        ReleasePolicy(
            allow_demo_assurance=True, allow_demo_specimen_waiver=True, simulation_mode=False
        ),
    ):
        assert evaluate(make(source, clock, events, policy)).outcome is not ELIGIBLE
    policy = ReleasePolicy(allow_demo_assurance=True, allow_demo_specimen_waiver=True)
    decision = evaluate(make(source, clock, events, policy))
    assert decision.outcome is ELIGIBLE
    assert DEMO_SPECIMEN_WAIVER_CODE in decision.reason_codes
    assert DEMO_SPECIMEN_WAIVER_CODE in events[-1].reason_codes


@pytest.mark.parametrize(
    "overrides",
    [
        {"mismatch_codes": ["document_expired"]},
        {"missing_fields": ["address"]},
        {"waived_fields": []},
    ],
)
def test_specimen_waiver_never_covers_mismatch_gap_or_unlisted_low_reading(
    source, clock, events, overrides
):
    source.facts = facts(extraction=waived(**overrides))
    policy = ReleasePolicy(allow_demo_assurance=True, allow_demo_specimen_waiver=True)
    assert evaluate(make(source, clock, events, policy)).outcome is not ELIGIBLE


def test_pending_risk_fills_only_a_missing_assessment(source, clock, events):
    service = make(source, clock, events)
    source.facts = facts(risk=None)
    assert evaluate(service).outcome is not ELIGIBLE
    pending = risk(score=0.026)
    decision = service.evaluate_with_pending_risk(CASE, pending, actor=ACTOR)
    assert decision.outcome is ELIGIBLE

    committed = risk(score=0.9)
    source.facts = facts(risk=committed)
    assert service.evaluate_with_pending_risk(CASE, pending, actor=ACTOR).outcome is not ELIGIBLE


def test_pending_risk_for_other_inputs_is_not_eligible(source, clock, events):
    service = make(source, clock, events)
    source.facts = facts(risk=None)
    stale = risk(inputs=INPUTS.model_copy(update={"evidence": 2}))
    assert service.evaluate_with_pending_risk(CASE, stale, actor=ACTOR).outcome is not ELIGIBLE


def test_a_detected_duplicate_is_never_waived(source, clock, events):
    source.facts = facts(duplicate_check="duplicate")
    waiver = ReleasePolicy(waive_unavailable_duplicate_check=True)
    decision = evaluate(make(source, clock, events, waiver))
    assert decision.outcome is not ELIGIBLE
    assert "duplicate_check_not_clear" in decision.reason_codes


def test_simulated_provider_result_rejected_outside_simulation_mode(source, clock, events):
    policy = ReleasePolicy(simulation_mode=False)
    decision = evaluate(make(source, clock, events, policy))
    assert decision.outcome is ReleaseOutcome.KEEP_ON_HOLD
    assert "simulation_result_not_permitted" in decision.reason_codes
    assert decision.simulation is False


@pytest.mark.parametrize(
    ("extraction_overrides", "outcome", "code"),
    [
        (
            {"status": "inconclusive"},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "extraction_inconclusive",
        ),
        (
            {"status": "unsupported"},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "document_type_unsupported",
        ),
        (
            {"status": "unavailable"},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "extraction_unavailable",
        ),
        (
            {"missing_fields": ["address"]},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "document_fields_missing",
        ),
        (
            {"mismatch_codes": ["name_mismatch"]},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "document_data_mismatch",
        ),
        (
            {"review_recommendation": "examiner_review"},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "extraction_review_recommended",
        ),
        (
            {"expires_at": T0},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "extraction_result_expired",
        ),
        (
            {"case_id": uuid4()},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "document_result_case_mismatch",
        ),
    ],
)
def test_extraction_problems_block_eligibility(
    source, clock, events, extraction_overrides, outcome, code
):
    source.facts = facts(extraction=extraction(**extraction_overrides))
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is outcome
    assert code in decision.reason_codes


def test_low_confidence_field_needs_review(source, clock, events):
    fields = {name: FieldResult(present=True, confidence=0.99) for name in ALL_FIELDS}
    fields["name"] = FieldResult(present=True, confidence=0.4, low_confidence=True)
    source.facts = facts(extraction=extraction(fields=fields))
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is ReleaseOutcome.MANUAL_REVIEW_REQUIRED
    assert "document_low_confidence" in decision.reason_codes


@pytest.mark.parametrize(
    ("finding", "outcome", "code"),
    [
        (None, ReleaseOutcome.VERIFICATION_INCOMPLETE, "document_tampering_not_assessed"),
        (
            tampering(classification="MANIPULATED"),
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "document_manipulation_flagged",
        ),
        (
            tampering(classification="INCONCLUSIVE"),
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "document_analysis_inconclusive",
        ),
        (
            tampering(document_id=uuid4()),
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "document_analysis_mismatch",
        ),
        (
            tampering(assessed_at=T0 - timedelta(days=2)),
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "tampering_result_stale",
        ),
    ],
)
def test_tampering_result_cannot_be_skipped_or_misapplied(
    source, clock, events, finding, outcome, code
):
    source.facts = facts(tampering=finding)
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is outcome
    assert code in decision.reason_codes


@pytest.mark.parametrize(
    ("overrides", "outcome", "code"),
    [
        (
            {"challenge": None},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "return_challenge_not_started",
        ),
        (
            {"challenge": challenge(status=ChallengeStatus.INCOMPLETE, completed_at=None)},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "return_challenge_incomplete",
        ),
        (
            {"challenge": challenge(status=ChallengeStatus.EXPIRED, completed_at=None)},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "return_challenge_expired",
        ),
        (
            {"challenge": challenge(status=ChallengeStatus.FAILED, completed_at=None)},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "return_challenge_failed",
        ),
        (
            {"challenge": challenge(status=ChallengeStatus.ASSISTED_REQUIRED, completed_at=None)},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "return_challenge_assisted_required",
        ),
        (
            {"challenge": challenge(evidence_version=2)},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "return_challenge_stale_evidence_version",
        ),
        (
            {"challenge": challenge(case_id=uuid4())},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "return_challenge_case_mismatch",
        ),
        (
            {"challenge": challenge(completed_at=None)},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "return_challenge_completion_missing",
        ),
        (
            {"challenge": challenge(completed_at=T0 - timedelta(days=2))},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "return_challenge_stale",
        ),
    ],
)
def test_return_challenge_must_be_current_and_passed(
    source, clock, events, overrides, outcome, code
):
    source.facts = facts(**overrides)
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is outcome
    assert code in decision.reason_codes


def test_challenge_passed_before_identity_proofing_is_rejected(source, clock, events):
    early = challenge(created_at=T0 + timedelta(minutes=1), completed_at=T0 + timedelta(minutes=2))
    source.facts = facts(challenge=early)
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is ReleaseOutcome.MANUAL_REVIEW_REQUIRED
    assert "return_challenge_preceded_identity_proofing" in decision.reason_codes


def test_passed_challenge_does_not_substitute_for_identity_proofing(source, clock, events):
    source.facts = facts(identity=identity(status=ProofingStatus.PENDING))
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is ReleaseOutcome.VERIFICATION_INCOMPLETE
    assert "return_challenge_requires_identity_proofing" in decision.reason_codes


def test_stale_identity_result_is_incomplete(source, clock, events):
    clock.advance(hours=25)
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is ReleaseOutcome.VERIFICATION_INCOMPLETE
    assert "identity_result_stale" in decision.reason_codes


@pytest.mark.parametrize(
    ("overrides", "outcome", "code"),
    [
        ({"risk": None}, ReleaseOutcome.VERIFICATION_INCOMPLETE, "fraud_assessment_missing"),
        ({"risk": risk(score=0.9)}, ReleaseOutcome.MANUAL_REVIEW_REQUIRED, "high_risk_score"),
        (
            {"risk": risk(inputs=INPUTS.model_copy(update={"evidence": 2}))},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "fraud_assessment_stale",
        ),
        (
            {"risk": risk(case_id=uuid4())},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "fraud_assessment_case_mismatch",
        ),
        (
            {"unresolved_fraud_indicators": ["device_reuse"]},
            ReleaseOutcome.KEEP_ON_HOLD,
            "unresolved_fraud_indicators",
        ),
        (
            {"outstanding_examiner_requirements": ["document_re_review"]},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "examiner_requirement_outstanding",
        ),
        (
            {"hold_status": HoldStatus.OTHER_HOLD},
            ReleaseOutcome.KEEP_ON_HOLD,
            "other_hold_outstanding",
        ),
        (
            {"hold_status": HoldStatus.NO_HOLD},
            ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
            "no_identity_hold_to_review",
        ),
        (
            {"hold_status": HoldStatus.UNKNOWN},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "hold_status_unavailable",
        ),
        (
            {"duplicate_check": "duplicate"},
            ReleaseOutcome.KEEP_ON_HOLD,
            "duplicate_check_not_clear",
        ),
        (
            {"duplicate_check": "unavailable"},
            ReleaseOutcome.VERIFICATION_INCOMPLETE,
            "duplicate_check_unavailable",
        ),
    ],
)
def test_fraud_hold_and_examiner_conditions(source, clock, events, overrides, outcome, code):
    source.facts = facts(**overrides)
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is outcome
    assert code in decision.reason_codes


def test_most_severe_condition_wins_and_reasons_accumulate(source, clock, events):
    source.facts = facts(
        identity=None,
        challenge=challenge(status=ChallengeStatus.FAILED, completed_at=None),
        unresolved_fraud_indicators=["device_reuse"],
    )
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is ReleaseOutcome.KEEP_ON_HOLD
    assert {
        "identity_proofing_not_started",
        "return_challenge_failed",
        "unresolved_fraud_indicators",
    } <= set(decision.reason_codes)
    assert decision.reason_codes == sorted(decision.reason_codes)


def test_failed_or_unavailable_verification_is_never_a_fraud_hold(source, clock, events):
    for status in (ProofingStatus.FAILED, ProofingStatus.UNAVAILABLE):
        source.facts = facts(identity=identity(status=status))
        decision = evaluate(make(source, clock, events))
        assert decision.outcome is not ReleaseOutcome.KEEP_ON_HOLD
        assert "unresolved_fraud_indicators" not in decision.reason_codes


def test_facts_source_unavailable_fails_closed_and_is_audited(source, clock, events):
    source.error = RuntimeError("backend down")
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is ReleaseOutcome.VERIFICATION_INCOMPLETE
    assert decision.reason_codes == ["case_facts_unavailable"]
    assert events[-1].action == "release_eligibility_unavailable"


def test_facts_for_another_case_are_not_used(source, clock, events):
    source.facts = facts(case_id=uuid4())
    decision = evaluate(make(source, clock, events))
    assert decision.outcome is ReleaseOutcome.VERIFICATION_INCOMPLETE
    assert decision.reason_codes == ["case_facts_unavailable"]


def test_missing_case_facts_fail_closed(source, clock, events):
    source.facts = None
    assert evaluate(make(source, clock, events)).outcome is ReleaseOutcome.VERIFICATION_INCOMPLETE


def test_fraud_indicators_must_be_opaque_codes():
    with pytest.raises(ValueError):
        facts(unresolved_fraud_indicators=["Jane Doe lives at 1 Main St"])


def test_gate_accepts_current_eligible_decision(service, events):
    decision = evaluate(service)
    assert service.require_current_eligibility(decision, actor=ACTOR) == decision
    assert events[-1].action == "release_eligibility_rechecked"


def test_gate_rejects_expired_decision(service, clock):
    decision = evaluate(service)
    clock.advance(hours=1)
    assert error_code(lambda: service.require_current_eligibility(decision, actor=ACTOR)) == (
        "release_evaluation_expired"
    )


def test_gate_rejects_decision_after_evidence_changes(service, source):
    decision = evaluate(service)
    changed = INPUTS.model_copy(update={"evidence": 4})
    source.facts = facts(inputs=changed, risk=risk(inputs=changed))
    assert error_code(lambda: service.require_current_eligibility(decision, actor=ACTOR)) == (
        "stale_release_evaluation"
    )


def test_gate_rejects_decision_after_new_fraud_indicator(service, source):
    decision = evaluate(service)
    source.facts = facts(unresolved_fraud_indicators=["device_reuse"])
    assert error_code(lambda: service.require_current_eligibility(decision, actor=ACTOR)) == (
        "stale_release_evaluation"
    )


def test_gate_rejects_forged_eligible_decision(service, source):
    source.facts = facts(identity=None)
    real = evaluate(service)
    forged_outcome = real.model_copy(update={"outcome": ELIGIBLE})
    assert error_code(lambda: service.require_current_eligibility(forged_outcome, actor=ACTOR)) == (
        "release_not_eligible"
    )
    forged_id = real.model_copy(update={"outcome": ELIGIBLE, "decision_id": uuid4()})
    assert error_code(lambda: service.require_current_eligibility(forged_id, actor=ACTOR)) == (
        "stale_release_evaluation"
    )


def test_gate_rejects_non_eligible_decision(service, source):
    source.facts = facts(identity=None)
    decision = evaluate(service)
    assert error_code(lambda: service.require_current_eligibility(decision, actor=ACTOR)) == (
        "release_not_eligible"
    )


def test_gate_rejects_when_facts_become_unavailable(service, source):
    decision = evaluate(service)
    source.error = RuntimeError("backend down")
    assert error_code(lambda: service.require_current_eligibility(decision, actor=ACTOR)) == (
        "stale_release_evaluation"
    )


def test_audit_and_decision_are_privacy_safe(service, events):
    decision = evaluate(service)
    rendered = decision.model_dump_json() + events[0].model_dump_json()
    for forbidden in ("transaction_ref", "txn-synthetic", "return-synthetic", "assertion_digest"):
        assert forbidden not in rendered

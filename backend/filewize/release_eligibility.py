"""Deterministic hold-release eligibility evaluation for the Verification capability.

This module answers one question: do the current, backend-held results meet the
configured criteria for an authorized examiner to *review* releasing the hold?
It never releases a hold. ``ELIGIBLE_FOR_RELEASE_REVIEW`` is not ``hold_released``:
every decision carries ``examiner_approval_required=True`` and
``release_authorized=False``. The only release path remains the existing examiner
decision -> policy -> execution authorization flow in ``hybrid.py``.

Rules enforced here:
* The service loads the facts itself from a backend ``ReleaseFactsSource``. A
  caller (including an agent tool) supplies only a case reference, never facts.
* Missing, stale, mismatched, pending, or unavailable inputs fail closed. A failed
  or unavailable digital route is never a fraud finding; it is ``manual review``
  or ``verification incomplete``.
* A document-tampering result, OCR success, or provider proofing alone cannot
  make a case eligible. All checks must pass, and a return challenge only counts
  when it was issued after identity proofing completed.
* Decisions are bound to the evidence version and expire. A presented decision is
  only honored if re-evaluating the current facts reproduces it exactly.
* Facts, audit events, and decisions carry opaque references and reason codes only.
"""

import hashlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4, uuid5

from pydantic import AwareDatetime, Field

from filewize.cloud.policy import LOW_RISK_MAX_SCORE
from filewize.contracts import Contract, InputVersions, RiskAssessment
from filewize.errors import CaseError
from filewize.id_extraction import REQUIRED_FIELDS, IdExtractionResult
from filewize.identity_proofing import AssuranceLevel, IdentityProviderResult, ProofingStatus
from filewize.return_challenge import ChallengeStatus, ReturnChallengeResult

POLICY_VERSION = "hold-release-review-v1"
DECISION_NAMESPACE = UUID("3c8e5a1d-7b2f-4e69-9a04-d1f6b8c27e35")
DEFAULT_MAX_RESULT_AGE = timedelta(hours=24)
DEFAULT_DECISION_TTL = timedelta(minutes=30)

logger = logging.getLogger("filewize.release_eligibility")


def log_release_failure(event: str, error: Exception) -> None:
    """Log a failed evaluation by class and SQLSTATE only; messages can echo row data."""
    logger.warning(
        "%s error_class=%s sqlstate=%s",
        event,
        type(error).__name__,
        getattr(error, "sqlstate", None) or "none",
    )


# Opaque codes only: free text could carry personal information into a decision.
Code = Annotated[str, Field(pattern=r"^[a-z0-9_]{1,64}$")]


class ReleaseOutcome(StrEnum):
    ELIGIBLE_FOR_RELEASE_REVIEW = "eligible_for_release_review"
    KEEP_ON_HOLD = "keep_on_hold"
    MANUAL_REVIEW_REQUIRED = "manual_review_required"
    VERIFICATION_INCOMPLETE = "verification_incomplete"


class CheckStatus(StrEnum):
    PASS = "pass"
    INCOMPLETE = "incomplete"
    REVIEW = "review"
    HOLD = "hold"


# Higher wins: a hold the verification cannot clear outranks a review, which
# outranks work that is simply not finished.
_SEVERITY = {
    CheckStatus.PASS: 0,
    CheckStatus.INCOMPLETE: 1,
    CheckStatus.REVIEW: 2,
    CheckStatus.HOLD: 3,
}
_OUTCOME = {
    CheckStatus.PASS: ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW,
    CheckStatus.INCOMPLETE: ReleaseOutcome.VERIFICATION_INCOMPLETE,
    CheckStatus.REVIEW: ReleaseOutcome.MANUAL_REVIEW_REQUIRED,
    CheckStatus.HOLD: ReleaseOutcome.KEEP_ON_HOLD,
}


class HoldStatus(StrEnum):
    IDENTITY_HOLD = "identity_hold"
    OTHER_HOLD = "other_hold"
    NO_HOLD = "no_hold"
    UNKNOWN = "unknown"


class TamperingFinding(Contract):
    """Agent-safe tampering summary. It is not evidence of authenticity."""

    document_id: UUID
    classification: Literal["NO_MANIPULATION_DETECTED", "MANIPULATED", "INCONCLUSIVE"]
    model_version: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,80}$")
    assessed_at: AwareDatetime


class ReleaseFacts(Contract):
    """Backend-held results for one case. Never supplied by a caller or an agent."""

    case_id: UUID
    inputs: InputVersions
    hold_status: HoldStatus
    duplicate_check: Literal["clear", "unavailable", "duplicate"]
    risk: RiskAssessment | None = None
    unresolved_fraud_indicators: list[Code] = Field(default_factory=list, max_length=20)
    outstanding_examiner_requirements: list[Code] = Field(default_factory=list, max_length=20)
    identity: IdentityProviderResult | None = None
    extraction: IdExtractionResult | None = None
    tampering: TamperingFinding | None = None
    challenge: ReturnChallengeResult | None = None


@dataclass(frozen=True)
class ReleasePolicy:
    version: str = POLICY_VERSION
    # Synthetic provider results are accepted only while this is True.
    simulation_mode: bool = True
    required_assurance: AssuranceLevel = AssuranceLevel.IAL2
    # Demo exception: a liveness-plus-face-match result may stand in for IAL2, and only
    # for a simulated provider result while simulation_mode is on.
    allow_demo_assurance: bool = False
    # Demo exception: an unavailable duplicate check is waived, visibly, never relabelled clear.
    waive_unavailable_duplicate_check: bool = False
    # Demo exception: under-threshold readings on an allowlisted specimen are accepted, labelled.
    allow_demo_specimen_waiver: bool = False
    max_risk_score: float = LOW_RISK_MAX_SCORE
    max_result_age: timedelta = DEFAULT_MAX_RESULT_AGE
    decision_ttl: timedelta = DEFAULT_DECISION_TTL


class ReleaseEligibilityDecision(Contract):
    """Not an execution authorization or a receipt."""

    decision_id: UUID
    case_id: UUID
    evidence_version: int | None
    policy_version: str
    outcome: ReleaseOutcome
    reason_codes: list[str]
    checks: dict[str, CheckStatus]
    references: dict[str, UUID]
    simulation: bool
    evaluated_at: AwareDatetime
    expires_at: AwareDatetime
    # Eligibility only ever routes to an examiner; it never releases a hold.
    examiner_approval_required: Literal[True] = True
    release_authorized: Literal[False] = False


AuditAction = Literal[
    "release_eligibility_evaluated",
    "release_eligibility_rechecked",
    "release_eligibility_unavailable",
]


class ReleaseAuditEvent(Contract):
    event_id: UUID
    occurred_at: AwareDatetime
    action: AuditAction
    actor: str = Field(min_length=1, max_length=128)
    case_id: UUID
    decision_id: UUID
    outcome: ReleaseOutcome
    policy_version: str
    reason_codes: list[str]
    simulation: bool


class ReleaseFactsSource(Protocol):
    def load(self, case_id: UUID) -> ReleaseFacts | None: ...


Check = tuple[CheckStatus, list[str]]
_PASS: Check = (CheckStatus.PASS, [])


def _age(now: datetime, then: datetime) -> timedelta:
    return now - then


DUPLICATE_WAIVED_CODE = "duplicate_check_waived_by_demo_policy"
DEMO_CHALLENGE_CODE = "demo_face_liveness_check"


def _hold(facts: ReleaseFacts, policy: ReleasePolicy) -> Check:
    if facts.hold_status is HoldStatus.UNKNOWN:
        return CheckStatus.INCOMPLETE, ["hold_status_unavailable"]
    if facts.hold_status is HoldStatus.OTHER_HOLD:
        return CheckStatus.HOLD, ["other_hold_outstanding"]
    if facts.hold_status is HoldStatus.NO_HOLD:
        return CheckStatus.REVIEW, ["no_identity_hold_to_review"]
    if facts.duplicate_check == "unavailable":
        if policy.waive_unavailable_duplicate_check and policy.simulation_mode:
            return CheckStatus.PASS, [DUPLICATE_WAIVED_CODE]
        return CheckStatus.INCOMPLETE, ["duplicate_check_unavailable"]
    if facts.duplicate_check == "duplicate":
        return CheckStatus.HOLD, ["duplicate_check_not_clear"]
    return _PASS


def _identity(facts: ReleaseFacts, policy: ReleasePolicy, now: datetime) -> Check:
    result = facts.identity
    if result is None:
        return CheckStatus.INCOMPLETE, ["identity_proofing_not_started"]
    if result.case_id != facts.case_id:
        return CheckStatus.REVIEW, ["identity_result_case_mismatch"]
    if result.simulation and not policy.simulation_mode:
        return CheckStatus.HOLD, ["simulation_result_not_permitted"]
    pending = {
        ProofingStatus.PENDING: "identity_proofing_pending",
        ProofingStatus.UNAVAILABLE: "identity_provider_unavailable",
        ProofingStatus.EXPIRED: "identity_proofing_expired",
        ProofingStatus.CANCELLED: "identity_proofing_cancelled",
    }
    if result.status in pending:
        return CheckStatus.INCOMPLETE, [pending[result.status]]
    if result.status is ProofingStatus.FAILED:
        return CheckStatus.REVIEW, ["identity_proofing_failed"]
    if result.status is ProofingStatus.REVIEW_REQUIRED:
        return CheckStatus.REVIEW, ["identity_proofing_review_required"]
    if _age(now, result.updated_at) > policy.max_result_age:
        return CheckStatus.INCOMPLETE, ["identity_result_stale"]
    return _PASS


def _assertion(facts: ReleaseFacts, policy: ReleasePolicy) -> Check:
    result = facts.identity
    if result is None or result.status is not ProofingStatus.VERIFIED:
        return CheckStatus.INCOMPLETE, []
    validation = result.assertion_validation
    if validation is None:
        return CheckStatus.REVIEW, ["assertion_validation_missing"]
    if not validation.valid:
        return CheckStatus.REVIEW, validation.failure_codes()
    achieved = result.achieved_assurance
    if achieved is None:
        return CheckStatus.REVIEW, ["assurance_not_reported"]
    demo_ok = (
        policy.allow_demo_assurance
        and policy.simulation_mode
        and result.simulation
        and achieved is AssuranceLevel.LIVENESS_MATCH_DEMO
    )
    if achieved.rank < policy.required_assurance.rank and not demo_ok:
        return CheckStatus.REVIEW, ["assurance_insufficient"]
    return _PASS


DEMO_UNCOMPARED_CODE = "demo_uncompared_id_fields_accepted"
DEMO_SPECIMEN_WAIVER_CODE = "demo_specimen_waiver"
# Readings the filing cannot be compared against (the portal collects no licence number and
# DOB is optional). Accepted only under the demo switch; never a mismatch, gap or low reading.
_UNCOMPARED = frozenset(
    {"document_number_not_compared", "date_of_birth_not_compared", "address_not_compared"}
)


def _extraction(facts: ReleaseFacts, policy: ReleasePolicy, now: datetime) -> Check:
    result = facts.extraction
    if result is None:
        return CheckStatus.INCOMPLETE, ["document_extraction_missing"]
    if result.case_id != facts.case_id:
        return CheckStatus.REVIEW, ["document_result_case_mismatch"]
    if result.expires_at <= now:
        return CheckStatus.INCOMPLETE, ["extraction_result_expired"]
    if result.status == "unavailable":
        return CheckStatus.INCOMPLETE, ["extraction_unavailable"]
    if result.status == "unsupported":
        return CheckStatus.REVIEW, ["document_type_unsupported"]
    if result.status != "complete":
        return CheckStatus.REVIEW, ["extraction_inconclusive"]
    codes: list[str] = []
    if result.document_type_detected != "driver_license":
        codes.append("document_type_unsupported")
    present = {name for name, found in result.fields.items() if found.present}
    if result.missing_fields or not set(REQUIRED_FIELDS) <= present:
        codes.append("document_fields_missing")
    if result.mismatch_codes:
        codes.append("document_data_mismatch")
    # A waiver recorded on the result counts only while this policy enables it.
    waiver_active = policy.allow_demo_specimen_waiver and policy.simulation_mode
    waived = set(result.waived_fields) if waiver_active else set()
    if any(found.low_confidence and name not in waived for name, found in result.fields.items()):
        codes.append("document_low_confidence")
    accepted = [DEMO_SPECIMEN_WAIVER_CODE] if waived else []
    if result.review_recommendation != "none_additional":
        only_uncompared = (
            result.review_recommendation == "examiner_review"
            and not codes
            and bool(result.reason_codes)
            and set(result.reason_codes) <= _UNCOMPARED | {DEMO_SPECIMEN_WAIVER_CODE}
        )
        if only_uncompared and policy.allow_demo_assurance and policy.simulation_mode:
            return CheckStatus.PASS, [DEMO_UNCOMPARED_CODE, *accepted]
        codes.append("extraction_review_recommended")
    return (CheckStatus.REVIEW, codes) if codes else (CheckStatus.PASS, accepted)


def _tampering(facts: ReleaseFacts, policy: ReleasePolicy, now: datetime) -> Check:
    finding = facts.tampering
    if finding is None:
        return CheckStatus.INCOMPLETE, ["document_tampering_not_assessed"]
    if facts.extraction is not None and finding.document_id != facts.extraction.document_id:
        return CheckStatus.REVIEW, ["document_analysis_mismatch"]
    if _age(now, finding.assessed_at) > policy.max_result_age:
        return CheckStatus.INCOMPLETE, ["tampering_result_stale"]
    if finding.classification == "MANIPULATED":
        return CheckStatus.REVIEW, ["document_manipulation_flagged"]
    if finding.classification == "INCONCLUSIVE":
        return CheckStatus.REVIEW, ["document_analysis_inconclusive"]
    return _PASS


def _challenge(facts: ReleaseFacts, policy: ReleasePolicy, now: datetime) -> Check:
    result = facts.challenge
    if result is None:
        return CheckStatus.INCOMPLETE, ["return_challenge_not_started"]
    if result.case_id != facts.case_id:
        return CheckStatus.REVIEW, ["return_challenge_case_mismatch"]
    if result.evidence_version != facts.inputs.evidence:
        return CheckStatus.INCOMPLETE, ["return_challenge_stale_evidence_version"]
    waiting = {
        ChallengeStatus.INCOMPLETE: "return_challenge_incomplete",
        ChallengeStatus.EXPIRED: "return_challenge_expired",
        ChallengeStatus.CANCELLED: "return_challenge_cancelled",
    }
    if result.status in waiting:
        return CheckStatus.INCOMPLETE, [waiting[result.status]]
    if result.status is ChallengeStatus.FAILED:
        return CheckStatus.REVIEW, ["return_challenge_failed"]
    if result.status is ChallengeStatus.ASSISTED_REQUIRED:
        return CheckStatus.REVIEW, ["return_challenge_assisted_required"]
    if result.completed_at is None:
        return CheckStatus.REVIEW, ["return_challenge_completion_missing"]
    if _age(now, result.completed_at) > policy.max_result_age:
        return CheckStatus.INCOMPLETE, ["return_challenge_stale"]
    identity = facts.identity
    if identity is None or identity.status is not ProofingStatus.VERIFIED:
        return CheckStatus.INCOMPLETE, ["return_challenge_requires_identity_proofing"]
    if result.created_at < identity.updated_at:
        return CheckStatus.REVIEW, ["return_challenge_preceded_identity_proofing"]
    if DEMO_CHALLENGE_CODE in result.reason_codes:
        # The live-face check is a demo-level challenge, accepted only under the demo switch.
        if not (policy.allow_demo_assurance and policy.simulation_mode and result.simulation):
            return CheckStatus.REVIEW, ["demo_challenge_not_permitted"]
        return CheckStatus.PASS, [DEMO_CHALLENGE_CODE]
    return _PASS


def _risk(facts: ReleaseFacts, policy: ReleasePolicy) -> Check:
    risk = facts.risk
    if risk is None:
        return CheckStatus.INCOMPLETE, ["fraud_assessment_missing"]
    if risk.case_id != facts.case_id:
        return CheckStatus.REVIEW, ["fraud_assessment_case_mismatch"]
    if risk.inputs != facts.inputs:
        return CheckStatus.INCOMPLETE, ["fraud_assessment_stale"]
    if risk.source == "simulation" and not policy.simulation_mode:
        return CheckStatus.HOLD, ["simulation_result_not_permitted"]
    if risk.score > policy.max_risk_score:
        return CheckStatus.REVIEW, ["high_risk_score"]
    return _PASS


def _indicators(facts: ReleaseFacts) -> Check:
    if facts.unresolved_fraud_indicators:
        return CheckStatus.HOLD, ["unresolved_fraud_indicators"]
    return _PASS


def _requirements(facts: ReleaseFacts) -> Check:
    if facts.outstanding_examiner_requirements:
        return CheckStatus.REVIEW, ["examiner_requirement_outstanding"]
    return _PASS


def _references(facts: ReleaseFacts) -> dict[str, UUID]:
    found = {
        "risk": facts.risk and facts.risk.assessment_id,
        "identity": facts.identity and facts.identity.result_id,
        "extraction": facts.extraction and facts.extraction.result_id,
        "tampering_document": facts.tampering and facts.tampering.document_id,
        "challenge": facts.challenge and facts.challenge.challenge_id,
    }
    return {name: value for name, value in found.items() if value}


def decide(facts: ReleaseFacts, policy: ReleasePolicy, now: datetime) -> ReleaseEligibilityDecision:
    """Pure and deterministic: the same facts, policy, and clock give the same decision."""
    checks = {
        "hold_status": _hold(facts, policy),
        "identity_result": _identity(facts, policy, now),
        "assertion_validity": _assertion(facts, policy),
        "document_extraction": _extraction(facts, policy, now),
        "document_analysis": _tampering(facts, policy, now),
        "return_challenge": _challenge(facts, policy, now),
        "fraud_risk": _risk(facts, policy),
        "fraud_indicators": _indicators(facts),
        "examiner_requirements": _requirements(facts),
    }
    worst = max((status for status, _ in checks.values()), key=_SEVERITY.__getitem__)
    outcome = _OUTCOME[worst]
    reasons = sorted({code for _, codes in checks.values() for code in codes})
    digest = hashlib.sha256(facts.model_dump_json(exclude_none=False).encode("utf-8")).hexdigest()
    return ReleaseEligibilityDecision(
        decision_id=uuid5(
            DECISION_NAMESPACE, f"{facts.case_id}:{policy.version}:{outcome.value}:{digest}"
        ),
        case_id=facts.case_id,
        evidence_version=facts.inputs.evidence,
        policy_version=policy.version,
        outcome=outcome,
        reason_codes=reasons,
        checks={name: status for name, (status, _) in checks.items()},
        references=_references(facts),
        simulation=policy.simulation_mode,
        evaluated_at=now,
        expires_at=now + policy.decision_ttl,
    )


def _unavailable(case_id: UUID, policy: ReleasePolicy, now: datetime) -> ReleaseEligibilityDecision:
    return ReleaseEligibilityDecision(
        decision_id=uuid5(DECISION_NAMESPACE, f"{case_id}:{policy.version}:unavailable"),
        case_id=case_id,
        evidence_version=None,
        policy_version=policy.version,
        outcome=ReleaseOutcome.VERIFICATION_INCOMPLETE,
        reason_codes=["case_facts_unavailable"],
        checks={"case_facts": CheckStatus.INCOMPLETE},
        references={},
        simulation=policy.simulation_mode,
        evaluated_at=now,
        expires_at=now + policy.decision_ttl,
    )


class ReleaseEligibilityService:
    def __init__(
        self,
        *,
        facts: ReleaseFactsSource,
        policy: ReleasePolicy | None = None,
        clock: Callable[[], datetime] | None = None,
        audit: Callable[[ReleaseAuditEvent], None] | None = None,
    ):
        self._facts = facts
        self._policy = policy or ReleasePolicy()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._audit = audit or (lambda event: None)
        self._lock = threading.Lock()

    def evaluate_hold_release(self, case_id: UUID, *, actor: str) -> ReleaseEligibilityDecision:
        return self._evaluate(case_id, actor, "release_eligibility_evaluated")

    def require_current_eligibility(
        self, presented: ReleaseEligibilityDecision, *, actor: str
    ) -> ReleaseEligibilityDecision:
        """Gate for a release path: honor a decision only if it is still exactly current.

        Re-evaluates against the latest facts, so a changed evidence version, a new
        fraud indicator, an expired result, or a forged decision all fail closed.
        """
        now = self._clock()
        if presented.expires_at <= now:
            raise CaseError("release_evaluation_expired")
        current = self._evaluate(presented.case_id, actor, "release_eligibility_rechecked")
        if current.decision_id != presented.decision_id:
            raise CaseError("stale_release_evaluation")
        if current.outcome is not ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW:
            raise CaseError("release_not_eligible")
        return current

    def evaluate_with_pending_risk(
        self, case_id: UUID, risk: RiskAssessment, *, actor: str
    ) -> ReleaseEligibilityDecision:
        """Evaluate before the Verification report is committed.

        Committed Fraud/Verification assessments are not readable until the Verification
        task completes, so the backend supplies the risk result it validated itself. A
        committed assessment, if present, always wins; the caller never supplies other facts.
        """
        return self._evaluate(case_id, actor, "release_eligibility_evaluated", pending_risk=risk)

    def _evaluate(
        self,
        case_id: UUID,
        actor: str,
        action: AuditAction,
        pending_risk: RiskAssessment | None = None,
    ):
        now = self._clock()
        try:
            facts = self._facts.load(case_id)
        except Exception as error:
            log_release_failure("release_facts_load_failed", error)
            facts = None
        if facts is not None and facts.risk is None and pending_risk is not None:
            facts = facts.model_copy(update={"risk": pending_risk})
        if facts is None or facts.case_id != case_id:
            decision = _unavailable(case_id, self._policy, now)
            action = "release_eligibility_unavailable"
        else:
            decision = decide(facts, self._policy, now)
        with self._lock:
            self._audit(
                ReleaseAuditEvent(
                    event_id=uuid4(),
                    occurred_at=now,
                    action=action,
                    actor=actor,
                    case_id=case_id,
                    decision_id=decision.decision_id,
                    outcome=decision.outcome,
                    policy_version=decision.policy_version,
                    reason_codes=decision.reason_codes,
                    simulation=decision.simulation,
                )
            )
        return decision

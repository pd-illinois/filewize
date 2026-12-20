"""Backend logic behind the Verification agent's evaluation and release tools.

The agent only *asks*. Eligibility is computed by ``ReleaseEligibilityService`` from
backend-held facts, and a hold changes state only through an injected
``HoldReleaseExecutor`` that wraps the existing examiner-decision -> policy -> execution
flow in ``hybrid.py``. Every gate here fails closed: an unbound executor, a missing
examiner approval, a stale or forged evaluation, or any executor error yields a
non-release result and never a fabricated success.

``eligible_for_release_review`` is not ``hold_released``. Even an eligible, current
evaluation releases nothing without a recorded examiner approval for the same case.
"""

from enum import StrEnum
from typing import Literal, Protocol
from uuid import UUID

from pydantic import AwareDatetime, ValidationError

from filewize.contracts import Contract
from filewize.errors import CaseError
from filewize.release_eligibility import (
    ReleaseEligibilityDecision,
    ReleaseEligibilityService,
    ReleaseOutcome,
)


class ReleaseResultStatus(StrEnum):
    RELEASED_SIMULATED = "released_simulated"
    APPROVAL_REQUIRED = "examiner_approval_required"
    NOT_ELIGIBLE = "not_eligible"
    UNAVAILABLE = "unavailable"


class HoldReleaseReceipt(Contract):
    """Prototype receipt. It never represents a refund payment."""

    receipt_id: UUID
    case_id: UUID
    decision_id: UUID
    approval_id: UUID
    released_at: AwareDatetime
    simulated: Literal[True] = True
    refund_paid: Literal[False] = False


class HoldReleaseExecutor(Protocol):
    """Existing authorized release path; must itself re-validate case state and approval."""

    def release(
        self,
        *,
        case_id: UUID,
        decision_id: UUID,
        approval_id: UUID,
        idempotency_key: UUID,
    ) -> HoldReleaseReceipt: ...


class ReleaseResult(Contract):
    status: ReleaseResultStatus
    code: str
    receipt: HoldReleaseReceipt | None = None


def evaluation_evidence_text(decision: ReleaseEligibilityDecision) -> str:
    """Codes and references only; the JSON round-trips through ``parse_evaluation``."""
    return decision.model_dump_json()


def parse_evaluation(text: str) -> ReleaseEligibilityDecision | None:
    try:
        return ReleaseEligibilityDecision.model_validate_json(text)
    except ValidationError:
        return None


def evaluation_unavailable(decision: ReleaseEligibilityDecision) -> bool:
    return decision.evidence_version is None


def release_hold(
    *,
    service: ReleaseEligibilityService | None,
    executor: HoldReleaseExecutor | None,
    presented: ReleaseEligibilityDecision,
    approval_id: UUID | None,
    idempotency_key: UUID,
    actor: str,
) -> ReleaseResult:
    if service is None:
        return ReleaseResult(status=ReleaseResultStatus.UNAVAILABLE, code="evaluator_not_bound")
    try:
        current = service.require_current_eligibility(presented, actor=actor)
    except CaseError as error:
        return ReleaseResult(status=ReleaseResultStatus.NOT_ELIGIBLE, code=error.code)
    if current.outcome is not ReleaseOutcome.ELIGIBLE_FOR_RELEASE_REVIEW:
        return ReleaseResult(status=ReleaseResultStatus.NOT_ELIGIBLE, code="release_not_eligible")
    if approval_id is None:
        return ReleaseResult(
            status=ReleaseResultStatus.APPROVAL_REQUIRED, code="examiner_approval_missing"
        )
    if executor is None:
        return ReleaseResult(status=ReleaseResultStatus.UNAVAILABLE, code="executor_not_bound")
    try:
        receipt = executor.release(
            case_id=current.case_id,
            decision_id=current.decision_id,
            approval_id=approval_id,
            idempotency_key=idempotency_key,
        )
    except Exception:
        return ReleaseResult(status=ReleaseResultStatus.UNAVAILABLE, code="executor_failed")
    if (
        receipt.case_id != current.case_id
        or receipt.decision_id != current.decision_id
        or receipt.approval_id != approval_id
    ):
        return ReleaseResult(status=ReleaseResultStatus.UNAVAILABLE, code="receipt_binding_invalid")
    return ReleaseResult(
        status=ReleaseResultStatus.RELEASED_SIMULATED,
        code="hold_released_simulated",
        receipt=receipt,
    )


def release_evidence_text(result: ReleaseResult) -> str:
    parts = [f"release_hold status={result.status.value}", f"code={result.code}"]
    if result.receipt:
        parts += [f"receipt={result.receipt.receipt_id}", "simulated=true", "refund_paid=false"]
    return "; ".join(parts)


class ReleaseRoute(StrEnum):
    # The tool only chooses a route. The hold itself is released later, and only, by the case
    # workflow (policy, authorization, simulator receipt); it never pays a refund.
    AUTO_RELEASE = "auto_release_requested"
    EXAMINER = "examiner_review"


def route_evidence_text(route: ReleaseRoute, codes: list[str], decision_id: UUID | None) -> str:
    """Codes and references only; never document values."""
    parts = [f"release_hold route={route.value}", f"codes={','.join(sorted(codes)) or 'none'}"]
    if decision_id is not None:
        parts.append(f"decision={decision_id}")
    return "; ".join(parts + ["simulated=true", "refund_paid=false"])

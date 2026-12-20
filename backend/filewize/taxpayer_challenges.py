"""Taxpayer-facing return-challenge operations.

The taxpayer is the only caller. The client never supplies the return reference or the
evidence version: both are read from the owned case row, so a challenge can only bind to
the caller's own filing at its current evidence version. The plaintext token is returned
only by ``issue`` and is never logged or sent to an agent.
"""

from typing import Literal
from uuid import UUID

from pydantic import Field

from filewize.auth import Principal
from filewize.cases import require_role
from filewize.challenge_delivery import build_challenge_delivery
from filewize.contracts import CaseState, Contract
from filewize.errors import CaseError
from filewize.return_challenge import ReturnChallengeResult, ReturnChallengeService

# Verification runs in parallel with fraud scoring, so the applicant may verify as soon as the
# filing is received. Closed cases (released or otherwise finished) accept no new proofing.
CHALLENGE_STATES = frozenset(
    {
        CaseState.SUBMITTED,
        CaseState.ASSESSING,
        CaseState.AWAITING_TAXPAYER,
        CaseState.NEEDS_EXAMINER,
        CaseState.HELD,
    }
)


class ChallengeToken(Contract):
    token: str = Field(min_length=1, max_length=64, repr=False)


class ChallengeDelivery(Contract):
    channel: Literal["email"]
    destination: str = Field(max_length=120)


class IssuedReturnChallenge(Contract):
    challenge: ReturnChallengeResult
    # None when the code was mailed (see ``delivery``) and on an idempotent replay: the
    # plaintext is never stored and cannot be shown again.
    token: str | None = Field(default=None, repr=False)
    delivery: ChallengeDelivery | None = None


class TaxpayerChallenges:
    def __init__(self, database, service: ReturnChallengeService | None, delivery=None):
        self.database = database
        self._service = service
        self._delivery = delivery

    def _owned_binding(self, principal: Principal, case_id: UUID) -> tuple[str, int, str]:
        require_role(principal, "Taxpayer")
        if self._service is None:
            raise CaseError("return_challenge_unavailable", 503)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT claim_reference, state, inputs FROM cases "
                "WHERE case_id=%s AND taxpayer_id=%s",
                (case_id, principal.subject),
            ).fetchone()
        if row is None:
            raise CaseError("case_not_found", 404)
        inputs = row["inputs"]
        evidence = inputs.get("evidence") if isinstance(inputs, dict) else None
        if not isinstance(evidence, int) or isinstance(evidence, bool) or evidence < 1:
            raise CaseError("return_challenge_unavailable", 503)
        return row["claim_reference"], evidence, row["state"]

    @staticmethod
    def _actor(principal: Principal) -> str:
        return f"taxpayer:{principal.subject}"

    def issue(
        self, principal: Principal, case_id: UUID, idempotency_key: UUID
    ) -> IssuedReturnChallenge:
        return_ref, evidence, state = self._owned_binding(principal, case_id)
        if state not in CHALLENGE_STATES:
            raise CaseError("return_challenge_not_applicable", 409)
        issued = self._service.create_return_challenge(
            case_id,
            return_ref=return_ref,
            evidence_version=evidence,
            idempotency_key=str(idempotency_key),
            actor=self._actor(principal),
        )
        if issued.token is None or self._delivery is None:
            return IssuedReturnChallenge(challenge=issued.result, token=issued.token)
        ttl = issued.result.expires_at - issued.result.created_at
        if not self._delivery.send(issued.token, round(ttl.total_seconds() / 60)):
            # Fail closed: a code nobody received must not stay usable, and the taxpayer can
            # request another one or ask for assisted verification.
            self._service.cancel_return_challenge(
                issued.result.challenge_id,
                case_id=case_id,
                return_ref=return_ref,
                actor=self._actor(principal),
            )
            raise CaseError("challenge_delivery_failed", 503)
        return IssuedReturnChallenge(
            challenge=issued.result,
            delivery=ChallengeDelivery(channel="email", destination=self._delivery.destination),
        )

    def verify(
        self, principal: Principal, case_id: UUID, challenge_id: UUID, token: str
    ) -> ReturnChallengeResult:
        return_ref, evidence, _ = self._owned_binding(principal, case_id)
        return self._service.verify_return_challenge(
            challenge_id,
            case_id=case_id,
            return_ref=return_ref,
            evidence_version=evidence,
            token=token,
            actor=self._actor(principal),
        )

    def status(
        self, principal: Principal, case_id: UUID, challenge_id: UUID
    ) -> ReturnChallengeResult:
        return_ref, _, _ = self._owned_binding(principal, case_id)
        return self._service.get_return_challenge_status(
            challenge_id, case_id=case_id, return_ref=return_ref, actor=self._actor(principal)
        )

    def latest(self, principal: Principal, case_id: UUID) -> ReturnChallengeResult:
        return_ref, _, _ = self._owned_binding(principal, case_id)
        result = self._service.get_latest_return_challenge_status(
            case_id, return_ref=return_ref, actor=self._actor(principal)
        )
        if result is None:
            raise CaseError("challenge_not_found", 404)
        return result

    def request_assisted(
        self, principal: Principal, case_id: UUID, challenge_id: UUID
    ) -> ReturnChallengeResult:
        return_ref, _, _ = self._owned_binding(principal, case_id)
        return self._service.request_assisted_verification(
            challenge_id, case_id=case_id, return_ref=return_ref, actor=self._actor(principal)
        )


def build_taxpayer_challenges(database) -> TaxpayerChallenges:
    """Production binding. Without the hash key every operation fails closed with 503."""
    key = database.settings.return_challenge_hash_key
    if key is None:
        return TaxpayerChallenges(database, None)
    from filewize.release_store import ReleaseStore
    from filewize.return_challenge_store import PostgresChallengeStore

    service = ReturnChallengeService(
        hash_key=key.get_secret_value().encode(),
        store=PostgresChallengeStore(database, ReleaseStore(database)),
    )
    return TaxpayerChallenges(database, service, build_challenge_delivery(database.settings))

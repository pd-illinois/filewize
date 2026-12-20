"""Taxpayer-facing demo face-liveness operations.

The taxpayer is the only caller. The client never supplies the evidence version: it is read
from the owned case row, so an attempt can only bind to the caller's own filing at its
current evidence version. The Face session credentials are returned only by ``start``.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from filewize.auth import Principal
from filewize.cases import require_role
from filewize.contracts import Contract
from filewize.errors import CaseError
from filewize.face_proofing import CONSENT_VERSION, FaceProofingService
from filewize.identity_proofing import ProofingStatus
from filewize.taxpayer_challenges import CHALLENGE_STATES

TRANSACTION_REF_PATTERN = r"^idv_[A-Za-z0-9_-]{8,64}$"


class FaceLivenessAvailability(Contract):
    available: bool
    consent_version: str
    assurance_label: Literal["liveness_match_demo"] = "liveness_match_demo"


class BiometricConsent(Contract):
    accepted: Literal[True]
    consent_version: str = Field(min_length=1, max_length=40)


class FaceLivenessSession(Contract):
    transaction_ref: str
    session_id: str
    auth_token: str = Field(repr=False)
    expires_at: datetime


class FaceLivenessStatus(Contract):
    transaction_ref: str
    status: ProofingStatus
    reason_codes: list[str]
    attempts_used: int
    attempts_remaining: int
    updated_at: datetime


class TaxpayerFace:
    def __init__(self, database, service: FaceProofingService | None):
        self.database = database
        self._service = service

    def availability(self, principal: Principal) -> FaceLivenessAvailability:
        require_role(principal, "Taxpayer")
        return FaceLivenessAvailability(
            available=self._service is not None, consent_version=CONSENT_VERSION
        )

    def _owned(self, principal: Principal, case_id: UUID) -> int:
        require_role(principal, "Taxpayer")
        if self._service is None:
            raise CaseError("face_liveness_unavailable", 503)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT state, inputs FROM cases WHERE case_id=%s AND taxpayer_id=%s",
                (case_id, principal.subject),
            ).fetchone()
        if row is None:
            raise CaseError("case_not_found", 404)
        if row["state"] not in CHALLENGE_STATES:
            raise CaseError("face_liveness_not_applicable", 409)
        inputs = row["inputs"]
        evidence = inputs.get("evidence") if isinstance(inputs, dict) else None
        if not isinstance(evidence, int) or isinstance(evidence, bool) or evidence < 1:
            raise CaseError("face_liveness_unavailable", 503)
        return evidence

    @staticmethod
    def _actor(principal: Principal) -> str:
        return f"taxpayer:{principal.subject}"

    def consent(self, principal: Principal, case_id: UUID, request: BiometricConsent) -> None:
        self._owned(principal, case_id)
        if request.consent_version != CONSENT_VERSION:
            raise CaseError("consent_version_mismatch", 409)
        self._service.record_consent(case_id, self._actor(principal))

    def start(self, principal: Principal, case_id: UUID) -> FaceLivenessSession:
        evidence = self._owned(principal, case_id)
        handoff = self._service.start(case_id, evidence, self._actor(principal))
        return FaceLivenessSession(
            transaction_ref=handoff.transaction_ref,
            session_id=handoff.session_id,
            auth_token=handoff.auth_token,
            expires_at=handoff.expires_at,
        )

    def status(
        self, principal: Principal, case_id: UUID, transaction_ref: str
    ) -> FaceLivenessStatus:
        evidence = self._owned(principal, case_id)
        outcome = self._service.status(case_id, evidence, transaction_ref, self._actor(principal))
        return FaceLivenessStatus(
            transaction_ref=outcome.transaction_ref,
            status=outcome.status,
            reason_codes=outcome.reason_codes,
            attempts_used=outcome.attempts_used,
            attempts_remaining=outcome.attempts_remaining,
            updated_at=outcome.updated_at,
        )


def build_taxpayer_face(database) -> TaxpayerFace:
    from filewize.face_proofing import build_face_proofing

    return TaxpayerFace(database, build_face_proofing(database))

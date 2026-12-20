"""Face check before filing.

A taxpayer can complete the demo live-face check before the claim exists. The result lives in a
draft bound to that taxpayer and is copied onto the case inside the filing transaction, once.
Nothing here decides an outcome: the identity result it records goes through the same
deterministic release policy as a check done after filing.

A failed, inconclusive, expired or missing check never blocks filing and is never a fraud
finding. The claim is filed with the failure attached and the release policy routes it to an
examiner. Draft audit rows reuse ``face_proofing_audit`` with the draft id in ``case_id``.
"""

import secrets
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from filewize.auth import Principal
from filewize.cases import require_role
from filewize.contracts import Contract
from filewize.errors import CaseError
from filewize.face_liveness import FaceServiceError, decide_session
from filewize.face_proofing import (
    CONSENT_VERSION,
    MAX_ATTEMPTS,
    MAX_REFERENCE_BYTES,
    SESSION_TTL_SECONDS,
    FaceHandoff,
    FaceOutcome,
    FaceProofingService,
)
from filewize.identity_proofing import ProofingStatus
from filewize.release_store import ReleaseStore
from filewize.taxpayer_face import BiometricConsent, FaceLivenessSession, FaceLivenessStatus

DRAFT_TTL_SECONDS = 3600
MAX_OPEN_DRAFTS = 5
NOT_PROVIDED = "face_check_not_provided_before_filing"
INCOMPLETE = "face_check_incomplete_before_filing"
DRAFT_EXPIRED = "face_draft_expired"
# Filing creates evidence version 1; a draft is only ever bound to that first version.
FILING_EVIDENCE_VERSION = 1


class FaceDraftService(FaceProofingService):
    def create(self, taxpayer_id: UUID, actor: str) -> tuple[UUID, datetime]:
        with self._transaction() as connection:
            now = self._clock()
            self._lock(connection, taxpayer_id)
            open_drafts = connection.execute(
                "SELECT count(*) AS n FROM face_proofing_drafts WHERE taxpayer_id=%s "
                "AND consumed_at IS NULL AND expires_at>%s",
                (taxpayer_id, now),
            ).fetchone()["n"]
            if open_drafts >= MAX_OPEN_DRAFTS:
                self._audit(
                    connection,
                    "draft_refused",
                    actor,
                    taxpayer_id,
                    None,
                    "refused",
                    ["draft_limit"],
                )
                raise CaseError("face_draft_limit_reached", 429)
            draft_id = uuid4()
            expires_at = now + timedelta(seconds=DRAFT_TTL_SECONDS)
            connection.execute(
                "INSERT INTO face_proofing_drafts (draft_id,taxpayer_id,consent_version,"
                "consented_at,created_at,expires_at) VALUES (%s,%s,%s,%s,%s,%s)",
                (draft_id, taxpayer_id, CONSENT_VERSION, now, now, expires_at),
            )
            self._audit(connection, "draft_created", actor, draft_id, None, "recorded", [])
            return draft_id, expires_at

    def start_draft(self, draft_id: UUID, taxpayer_id: UUID, actor: str) -> FaceHandoff:
        with self._transaction() as connection:
            self._lock(connection, draft_id)
            now = self._clock()
            self._open_draft(connection, draft_id, taxpayer_id, now)
            refusal = self._draft_refusal(connection, draft_id)
            if refusal is not None:
                code, status = refusal
                self._audit(connection, "start_refused", actor, draft_id, None, "refused", [code])
                raise CaseError(code, status)
            for row in connection.execute(
                "SELECT transaction_ref, face_session_id FROM face_proofing_draft_attempts "
                "WHERE draft_id=%s AND status='pending' FOR UPDATE",
                (draft_id,),
            ).fetchall():
                self._delete_session(row["face_session_id"])
                connection.execute(
                    "UPDATE face_proofing_draft_attempts SET status='cancelled', updated_at=%s, "
                    "reasons=%s WHERE transaction_ref=%s",
                    (now, Jsonb(["superseded_by_new_attempt"]), row["transaction_ref"]),
                )
            if self._client is None:
                return self._unavailable(connection, actor, draft_id, "face_service_not_configured")
            try:
                image = self._reference()
            except Exception:
                image = None
            if not image or len(image) > MAX_REFERENCE_BYTES:
                return self._unavailable(connection, actor, draft_id, "reference_image_unavailable")
            try:
                session = self._client.create_session(
                    reference_image=image,
                    device_correlation_id=str(uuid4()),
                    ttl_seconds=SESSION_TTL_SECONDS,
                    mode="PassiveActive",
                )
            except FaceServiceError as error:
                return self._unavailable(connection, actor, draft_id, error.reason_code)
            ref = f"idv_{secrets.token_urlsafe(18)}"
            expires_at = now + timedelta(seconds=SESSION_TTL_SECONDS)
            connection.execute(
                "INSERT INTO face_proofing_draft_attempts (transaction_ref,draft_id,nonce,"
                "face_session_id,status,reasons,created_at,updated_at,expires_at) "
                "VALUES (%s,%s,%s,%s,'pending',%s,%s,%s,%s)",
                (
                    ref,
                    draft_id,
                    secrets.token_urlsafe(24),
                    session.session_id,
                    Jsonb([]),
                    now,
                    now,
                    expires_at,
                ),
            )
            self._audit(connection, "attempt_started", actor, draft_id, ref, "pending", [])
            return FaceHandoff(ref, session.session_id, session.auth_token, expires_at)

    def draft_status(
        self, draft_id: UUID, taxpayer_id: UUID, transaction_ref: str, actor: str
    ) -> FaceOutcome:
        with self._transaction() as connection:
            self._lock(connection, draft_id)
            now = self._clock()
            self._open_draft(connection, draft_id, taxpayer_id, now)
            row = connection.execute(
                "SELECT * FROM face_proofing_draft_attempts "
                "WHERE transaction_ref=%s AND draft_id=%s FOR UPDATE",
                (transaction_ref, draft_id),
            ).fetchone()
            if row is None:
                raise CaseError("transaction_not_found", 404)
            if row["status"] != "pending":
                return self._draft_outcome(connection, row)
            if now >= row["expires_at"]:
                self._settle(connection, row, actor, ProofingStatus.EXPIRED, ["session_expired"])
                return self._draft_outcome(connection, self._reload_attempt(connection, row))
            if self._client is None:
                raise CaseError("face_liveness_unavailable", 503)
            try:
                session = self._client.get_session(row["face_session_id"])
            except FaceServiceError as error:
                self._audit(
                    connection,
                    "poll_unavailable",
                    actor,
                    draft_id,
                    transaction_ref,
                    "pending",
                    [error.reason_code],
                )
                raise CaseError("face_liveness_unavailable", 503) from error
            decision, reason = decide_session(session, min_match_confidence=self._min_match)
            if decision == "pending":
                return self._draft_outcome(connection, row)
            self._audit_provider_diagnostics(connection, session, actor, draft_id, transaction_ref)
            digest = None
            if decision == "verified":
                status, reasons, digest, _ = self._validated(row, now)
            else:
                status = (
                    ProofingStatus.FAILED
                    if decision == "failed"
                    else ProofingStatus.REVIEW_REQUIRED
                )
                reasons = [reason or "face_result_unparseable"]
            self._settle(connection, row, actor, status, reasons, digest)
            return self._draft_outcome(connection, self._reload_attempt(connection, row))

    def consume(
        self,
        connection,
        draft_id: UUID,
        taxpayer_id: UUID,
        case_id: UUID,
        evidence_version: int,
        actor: str,
    ) -> None:
        """Attach the draft to the case being filed. Runs inside the filing transaction.

        The draft is single use: it is locked, must belong to this taxpayer and must not have
        been consumed. Any outcome other than a verified, unexpired check files the claim with
        the failure attached so the release policy sends it to an examiner.
        """
        self._lock(connection, draft_id)
        now = self._clock()
        draft = connection.execute(
            "SELECT * FROM face_proofing_drafts WHERE draft_id=%s AND taxpayer_id=%s FOR UPDATE",
            (draft_id, taxpayer_id),
        ).fetchone()
        if draft is None:
            raise CaseError("face_draft_not_found", 404)
        if draft["consumed_at"] is not None:
            raise CaseError("face_draft_already_used", 409)
        expired = now >= draft["expires_at"]
        rows = connection.execute(
            "SELECT * FROM face_proofing_draft_attempts WHERE draft_id=%s "
            "ORDER BY created_at, transaction_ref FOR UPDATE",
            (draft_id,),
        ).fetchall()

        copied = []
        for row in rows:
            status, reasons, digest = row["status"], list(row["reasons"]), row["assertion_digest"]
            if status == "pending":
                self._delete_session(row["face_session_id"])
                status, reasons = "cancelled", ["filed_before_completion"]
            elif status == "verified" and expired:
                status, reasons = "cancelled", [DRAFT_EXPIRED]
            copied.append({**row, "status": status, "reasons": reasons, "assertion_digest": digest})

        verified = next((row for row in copied if row["status"] == "verified"), None)
        validation = None
        if verified is not None:
            outcome, reasons, digest, validation = self._validated(verified, now)
            verified.update(status=outcome.value, reasons=reasons, assertion_digest=digest)
        decisive = self._decisive(copied, verified)
        terminal = None
        if decisive is None:
            terminal = self._terminal(now, DRAFT_EXPIRED if expired else INCOMPLETE)
            copied.append(terminal)
            decisive = terminal

        connection.execute(
            "INSERT INTO biometric_consents (consent_id,case_id,consent_version,actor,granted_at) "
            "VALUES (%s,%s,%s,%s,%s)",
            (uuid4(), case_id, draft["consent_version"], actor, draft["consented_at"]),
        )
        self._insert_attempts(connection, case_id, evidence_version, copied)
        self._record_decisive(connection, case_id, evidence_version, decisive, validation, now)
        connection.execute(
            "UPDATE face_proofing_drafts SET consumed_at=%s, case_id=%s WHERE draft_id=%s",
            (now, case_id, draft_id),
        )
        self._audit(
            connection,
            "draft_consumed",
            actor,
            case_id,
            decisive["transaction_ref"],
            decisive["status"],
            list(decisive["reasons"]),
        )

    def file_without_check(
        self,
        connection,
        case_id: UUID,
        evidence_version: int,
        actor: str,
        reason: str = NOT_PROVIDED,
    ) -> None:
        """No face check came with the filing: attach that fact so an examiner reviews it."""
        now = self._clock()
        terminal = self._terminal(now, reason)
        self._insert_attempts(connection, case_id, evidence_version, [terminal])
        self._record_decisive(connection, case_id, evidence_version, terminal, None, now)
        self._audit(
            connection,
            "filed_without_check",
            actor,
            case_id,
            terminal["transaction_ref"],
            terminal["status"],
            [reason],
        )

    @staticmethod
    def _decisive(copied, verified):
        """The row that stands for the check: the verified one, else a final non-pass row."""
        if verified is not None:
            return verified
        final = [row for row in copied if row["status"] in ("failed", "review_required")]
        settled = (
            any(
                row["status"] == "review_required" or "liveness_spoof_suspected" in row["reasons"]
                for row in final
            )
            or len(copied) >= MAX_ATTEMPTS
        )
        return final[-1] if final and settled else None

    @staticmethod
    def _terminal(now: datetime, reason: str) -> dict:
        return {
            "transaction_ref": f"idv_{secrets.token_urlsafe(18)}",
            "nonce": secrets.token_urlsafe(24),
            "face_session_id": str(uuid4()),
            "status": "review_required",
            "reasons": [reason],
            "assertion_digest": None,
            "created_at": now,
            "updated_at": now,
            "expires_at": now + timedelta(seconds=SESSION_TTL_SECONDS),
        }

    @staticmethod
    def _insert_attempts(connection, case_id, evidence_version, rows) -> None:
        for row in rows:
            connection.execute(
                "INSERT INTO face_proofing_transactions (transaction_ref,case_id,evidence_version,"
                "nonce,face_session_id,status,reasons,assertion_digest,created_at,updated_at,"
                "expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    row["transaction_ref"],
                    case_id,
                    evidence_version,
                    row["nonce"],
                    row["face_session_id"],
                    row["status"],
                    Jsonb(list(row["reasons"])),
                    row["assertion_digest"],
                    row["created_at"],
                    row["updated_at"],
                    row["expires_at"],
                ),
            )

    def _record_decisive(self, connection, case_id, evidence_version, row, validation, now) -> None:
        status = ProofingStatus(row["status"])
        self._record(
            connection,
            case_id,
            evidence_version,
            row["transaction_ref"],
            status,
            list(row["reasons"]),
            row["created_at"],
            now,
            row["expires_at"],
            row["assertion_digest"],
            validation if status is ProofingStatus.VERIFIED else None,
        )
        if status is ProofingStatus.VERIFIED:
            self._record_demo_challenge(
                connection,
                {
                    "case_id": case_id,
                    "transaction_ref": row["transaction_ref"],
                    "evidence_version": evidence_version,
                },
                now,
            )

    def _open_draft(self, connection, draft_id: UUID, taxpayer_id: UUID, now: datetime):
        draft = connection.execute(
            "SELECT * FROM face_proofing_drafts WHERE draft_id=%s AND taxpayer_id=%s FOR UPDATE",
            (draft_id, taxpayer_id),
        ).fetchone()
        if draft is None:
            raise CaseError("face_draft_not_found", 404)
        if draft["consumed_at"] is not None:
            raise CaseError("face_draft_already_used", 409)
        if now >= draft["expires_at"]:
            raise CaseError("face_draft_expired", 409)
        return draft

    @staticmethod
    def _draft_refusal(connection, draft_id: UUID):
        rows = connection.execute(
            "SELECT status, reasons FROM face_proofing_draft_attempts WHERE draft_id=%s",
            (draft_id,),
        ).fetchall()
        if any(row["status"] == "verified" for row in rows):
            return "identity_already_verified", 409
        if any(
            row["status"] == "failed" and "liveness_spoof_suspected" in row["reasons"]
            for row in rows
        ):
            return "face_attempt_requires_review", 409
        if len(rows) >= MAX_ATTEMPTS:
            return "face_attempt_limit_reached", 429
        return None

    def _settle(self, connection, row, actor, status, reasons, digest=None) -> None:
        connection.execute(
            "UPDATE face_proofing_draft_attempts SET status=%s, reasons=%s, assertion_digest=%s, "
            "updated_at=%s WHERE transaction_ref=%s",
            (status.value, Jsonb(reasons), digest, self._clock(), row["transaction_ref"]),
        )
        self._audit(
            connection,
            "attempt_finished",
            actor,
            row["draft_id"],
            row["transaction_ref"],
            status.value,
            reasons,
        )
        self._delete_session(row["face_session_id"])

    def _draft_outcome(self, connection, row) -> FaceOutcome:
        used = connection.execute(
            "SELECT count(*) AS n FROM face_proofing_draft_attempts WHERE draft_id=%s",
            (row["draft_id"],),
        ).fetchone()["n"]
        return FaceOutcome(
            transaction_ref=row["transaction_ref"],
            status=ProofingStatus(row["status"]),
            reason_codes=list(row["reasons"]),
            attempts_used=used,
            attempts_remaining=max(0, MAX_ATTEMPTS - used),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _reload_attempt(connection, row):
        return connection.execute(
            "SELECT * FROM face_proofing_draft_attempts WHERE transaction_ref=%s",
            (row["transaction_ref"],),
        ).fetchone()


class FaceDraft(Contract):
    draft_id: UUID
    expires_at: datetime
    consent_version: str = CONSENT_VERSION


class TaxpayerFaceDrafts:
    """Taxpayer-facing surface. The caller's own subject is the only key; a draft belonging to
    anyone else answers 404."""

    def __init__(self, service: FaceDraftService | None):
        self._service = service

    def _ready(self, principal: Principal) -> FaceDraftService:
        require_role(principal, "Taxpayer")
        if self._service is None:
            raise CaseError("face_before_filing_unavailable", 503)
        return self._service

    @staticmethod
    def _actor(principal: Principal) -> str:
        return f"taxpayer:{principal.subject}"

    def create(self, principal: Principal, request: BiometricConsent) -> FaceDraft:
        service = self._ready(principal)
        if request.consent_version != CONSENT_VERSION:
            raise CaseError("consent_version_mismatch", 409)
        draft_id, expires_at = service.create(principal.subject, self._actor(principal))
        return FaceDraft(draft_id=draft_id, expires_at=expires_at)

    def start(self, principal: Principal, draft_id: UUID) -> FaceLivenessSession:
        handoff = self._ready(principal).start_draft(
            draft_id, principal.subject, self._actor(principal)
        )
        return FaceLivenessSession(
            transaction_ref=handoff.transaction_ref,
            session_id=handoff.session_id,
            auth_token=handoff.auth_token,
            expires_at=handoff.expires_at,
        )

    def status(
        self, principal: Principal, draft_id: UUID, transaction_ref: str
    ) -> FaceLivenessStatus:
        outcome = self._ready(principal).draft_status(
            draft_id, principal.subject, transaction_ref, self._actor(principal)
        )
        return FaceLivenessStatus(
            transaction_ref=outcome.transaction_ref,
            status=outcome.status,
            reason_codes=outcome.reason_codes,
            attempts_used=outcome.attempts_used,
            attempts_remaining=outcome.attempts_remaining,
            updated_at=outcome.updated_at,
        )


def build_face_drafts(database) -> FaceDraftService | None:
    """Production binding. Off unless the flag is set; works without a Face client so a filing
    can still record that no check was possible."""
    settings = database.settings
    if not (settings.simulation_enabled and settings.verification_requires_face_before_filing):
        return None
    from filewize.face_liveness import AzureFaceRestClient
    from filewize.face_proofing import demo_reference_loader

    configured = bool(
        settings.face_endpoint and settings.face_demo_reference_blob and settings.blob_account_url
    )
    return FaceDraftService(
        database,
        AzureFaceRestClient(settings.face_endpoint) if configured else None,
        demo_reference_loader(settings) if configured else (lambda: None),
        ReleaseStore(database),
        diagnostics_enabled=settings.face_provider_diagnostics_enabled,
    )

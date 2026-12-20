"""Durable demo face-liveness proofing for the taxpayer portal.

Answers one question: was a live person at the camera, and did that face match the
presenter's reference photo? It is not government-ID proofing and it never reaches IAL2;
results carry ``simulation=True`` and the ``liveness_match_demo`` assurance label, which the
release policy accepts only in simulation mode.

State lives in Postgres so every replica agrees. Each operation runs in one transaction
that holds a per-case advisory lock, and commits its audit row even when it refuses the
request. The browser receives the Face session credentials exactly once, from ``start``.
The outcome is never taken from the browser: ``status`` reads the Face service
server-to-server, signs and validates an assertion through the Phase 5 protocol checks,
and records an agent-safe identity result in the same transaction. No image, face
template, Face session token or provider assertion is stored or returned.
"""

import secrets
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4, uuid5

import psycopg
from psycopg.types.json import Jsonb

from filewize.errors import CaseError
from filewize.face_liveness import (
    ASSERTION_LIFETIME_SECONDS,
    DEFAULT_MIN_MATCH_CONFIDENCE,
    AzureFaceLivenessProvider,
    AzureFaceRestClient,
    FaceLivenessClient,
    FaceServiceError,
    decide_session,
    provider_diagnostic_codes,
)
from filewize.identity_proofing import (
    RESULT_NAMESPACE,
    AssertionValidation,
    AssuranceLevel,
    HmacAssertionVerifier,
    IdentityProviderResult,
    ProofingStatus,
    assertion_digest,
    validate_assertion,
)
from filewize.release_eligibility import DEMO_CHALLENGE_CODE
from filewize.release_store import ReleaseStore
from filewize.return_challenge import ChallengeStatus, ReturnChallengeResult

CONSENT_VERSION = "face-demo-v1"
SESSION_TTL_SECONDS = 600
MAX_ATTEMPTS = 3
MAX_REFERENCE_BYTES = 4 * 1024 * 1024
REQUIRED_ASSURANCE = AssuranceLevel.LIVENESS_MATCH_DEMO

ReferenceLoader = Callable[[], bytes | None]


@dataclass(frozen=True)
class FaceHandoff:
    """One-time credentials for the Azure Face browser widget. Never logged or sent to agents."""

    transaction_ref: str
    session_id: str
    auth_token: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True)
class FaceOutcome:
    transaction_ref: str
    status: ProofingStatus
    reason_codes: list[str]
    attempts_used: int
    attempts_remaining: int
    updated_at: datetime


class FaceProofingService:
    def __init__(
        self,
        database,
        client: FaceLivenessClient,
        reference_loader: ReferenceLoader,
        release_store: ReleaseStore,
        *,
        clock: Callable[[], datetime] | None = None,
        min_match_confidence: float = DEFAULT_MIN_MATCH_CONFIDENCE,
        diagnostics_enabled: bool = False,
    ):
        self._database = database
        self._client = client
        self._reference = reference_loader
        self._release_store = release_store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._min_match = min_match_confidence
        self._diagnostics_enabled = diagnostics_enabled

    def record_consent(self, case_id: UUID, actor: str) -> None:
        """Append-only and idempotent for the current consent text."""
        with self._transaction() as connection:
            self._lock(connection, case_id)
            now = self._clock()
            connection.execute(
                "INSERT INTO biometric_consents "
                "(consent_id,case_id,consent_version,actor,granted_at) "
                "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (case_id, consent_version) DO NOTHING",
                (uuid4(), case_id, CONSENT_VERSION, actor, now),
            )
            self._audit(connection, "consent_recorded", actor, case_id, None, "recorded", [])

    def start(self, case_id: UUID, evidence_version: int, actor: str) -> FaceHandoff:
        with self._transaction() as connection:
            self._lock(connection, case_id)
            now = self._clock()
            refusal = self._start_refusal(connection, case_id, evidence_version)
            if refusal is not None:
                code, status = refusal
                self._audit(connection, "start_refused", actor, case_id, None, "refused", [code])
                raise CaseError(code, status)

            # Restarting (for example after a reload) replaces a pending attempt; it still
            # counts towards the attempt limit, so this cannot be used to retry indefinitely.
            for row in connection.execute(
                "SELECT transaction_ref, face_session_id FROM face_proofing_transactions "
                "WHERE case_id=%s AND status='pending' FOR UPDATE",
                (case_id,),
            ).fetchall():
                self._delete_session(row["face_session_id"])
                connection.execute(
                    "UPDATE face_proofing_transactions SET status='cancelled', updated_at=%s, "
                    "reasons=%s WHERE transaction_ref=%s",
                    (now, Jsonb(["superseded_by_new_attempt"]), row["transaction_ref"]),
                )
                self._audit(
                    connection,
                    "attempt_superseded",
                    actor,
                    case_id,
                    row["transaction_ref"],
                    "cancelled",
                    ["superseded_by_new_attempt"],
                )

            try:
                image = self._reference()
            except Exception:
                image = None
            if not image or len(image) > MAX_REFERENCE_BYTES:
                return self._unavailable(connection, actor, case_id, "reference_image_unavailable")
            try:
                session = self._client.create_session(
                    reference_image=image,
                    device_correlation_id=str(uuid4()),
                    ttl_seconds=SESSION_TTL_SECONDS,
                    mode="PassiveActive",
                )
            except FaceServiceError as error:
                return self._unavailable(connection, actor, case_id, error.reason_code)

            ref = f"idv_{secrets.token_urlsafe(18)}"
            expires_at = now + timedelta(seconds=SESSION_TTL_SECONDS)
            connection.execute(
                "INSERT INTO face_proofing_transactions (transaction_ref,case_id,evidence_version,"
                "nonce,face_session_id,status,reasons,created_at,updated_at,expires_at) "
                "VALUES (%s,%s,%s,%s,%s,'pending',%s,%s,%s,%s)",
                (
                    ref,
                    case_id,
                    evidence_version,
                    secrets.token_urlsafe(24),
                    session.session_id,
                    Jsonb([]),
                    now,
                    now,
                    expires_at,
                ),
            )
            self._record(
                connection,
                case_id,
                evidence_version,
                ref,
                ProofingStatus.PENDING,
                [],
                now,
                now,
                expires_at,
            )
            self._audit(connection, "attempt_started", actor, case_id, ref, "pending", [])
            return FaceHandoff(ref, session.session_id, session.auth_token, expires_at)

    def status(
        self, case_id: UUID, evidence_version: int, transaction_ref: str, actor: str
    ) -> FaceOutcome:
        with self._transaction() as connection:
            self._lock(connection, case_id)
            now = self._clock()
            row = connection.execute(
                "SELECT * FROM face_proofing_transactions "
                "WHERE transaction_ref=%s AND case_id=%s FOR UPDATE",
                (transaction_ref, case_id),
            ).fetchone()
            if row is None:
                raise CaseError("transaction_not_found", 404)
            if row["status"] != "pending":
                return self._outcome(connection, row)

            if row["evidence_version"] != evidence_version:
                self._finish(
                    connection, row, actor, ProofingStatus.CANCELLED, ["evidence_version_changed"]
                )
                raise CaseError("stale_evidence_version", 409)
            if now >= row["expires_at"]:
                self._finish(connection, row, actor, ProofingStatus.EXPIRED, ["session_expired"])
                return self._outcome(connection, self._reload(connection, transaction_ref))

            try:
                session = self._client.get_session(row["face_session_id"])
            except FaceServiceError as error:
                self._audit(
                    connection,
                    "poll_unavailable",
                    actor,
                    case_id,
                    transaction_ref,
                    "pending",
                    [error.reason_code],
                )
                raise CaseError("face_liveness_unavailable", 503) from error
            decision, reason = decide_session(session, min_match_confidence=self._min_match)
            if decision == "pending":
                return self._outcome(connection, row)

            self._audit_provider_diagnostics(connection, session, actor, case_id, transaction_ref)
            if decision == "verified":
                status, reasons, digest, validation = self._validated(row, now)
            else:
                status = (
                    ProofingStatus.FAILED
                    if decision == "failed"
                    else ProofingStatus.REVIEW_REQUIRED
                )
                reasons, digest, validation = [reason or "face_result_unparseable"], None, None
            self._finish(connection, row, actor, status, reasons, digest, validation)
            return self._outcome(connection, self._reload(connection, transaction_ref))

    def _validated(
        self, row, now: datetime
    ) -> tuple[ProofingStatus, list[str], str, AssertionValidation]:
        # The decision was read server-to-server; the assertion exists so this result passes
        # the same issuer, audience, nonce, transaction and expiry checks as any provider's.
        verifier = HmacAssertionVerifier(secrets.token_bytes(32))
        epoch = int(now.timestamp())
        token = verifier.sign(
            {
                "iss": AzureFaceLivenessProvider.issuer,
                "aud": AzureFaceLivenessProvider.audience,
                "iat": epoch,
                "exp": epoch + ASSERTION_LIFETIME_SECONDS,
                "nonce": row["nonce"],
                "txn": row["transaction_ref"],
                "ial": REQUIRED_ASSURANCE.value,
            }
        )
        validation, _ = validate_assertion(
            token,
            verifier=verifier,
            issuer=AzureFaceLivenessProvider.issuer,
            audience=AzureFaceLivenessProvider.audience,
            nonce=row["nonce"],
            transaction_ref=row["transaction_ref"],
            required=REQUIRED_ASSURANCE,
            now=now,
        )
        digest = assertion_digest(token)
        if validation.valid:
            return ProofingStatus.VERIFIED, [], digest, validation
        return ProofingStatus.REVIEW_REQUIRED, validation.failure_codes(), digest, validation

    def _finish(
        self,
        connection,
        row,
        actor: str,
        status: ProofingStatus,
        reasons: list[str],
        digest: str | None = None,
        validation: AssertionValidation | None = None,
    ) -> None:
        now = self._clock()
        connection.execute(
            "UPDATE face_proofing_transactions SET status=%s, reasons=%s, assertion_digest=%s, "
            "updated_at=%s WHERE transaction_ref=%s",
            (status.value, Jsonb(reasons), digest, now, row["transaction_ref"]),
        )
        self._record(
            connection,
            row["case_id"],
            row["evidence_version"],
            row["transaction_ref"],
            status,
            reasons,
            row["created_at"],
            now,
            row["expires_at"],
            digest,
            validation,
        )
        if status is ProofingStatus.VERIFIED:
            self._record_demo_challenge(connection, row, now)
        self._audit(
            connection,
            "attempt_finished",
            actor,
            row["case_id"],
            row["transaction_ref"],
            status.value,
            reasons,
        )
        self._delete_session(row["face_session_id"])

    def _record_demo_challenge(self, connection, row, now: datetime) -> None:
        """Count a verified live-face check as the demo return challenge, when switched on.

        It is demo-level: labelled by a reason code, simulated, and accepted by the release
        policy only under the demo-assurance switch. It is not identity proof.
        """
        settings = self._database.settings
        if not (settings.simulation_enabled and settings.demo_assurance_enabled):
            return
        case = connection.execute(
            "SELECT claim_reference FROM cases WHERE case_id=%s", (row["case_id"],)
        ).fetchone()
        if case is None:
            return
        self._release_store.record_challenge(
            ReturnChallengeResult(
                challenge_id=uuid5(RESULT_NAMESPACE, f"demo-challenge:{row['transaction_ref']}"),
                case_id=row["case_id"],
                return_ref=case["claim_reference"],
                evidence_version=row["evidence_version"],
                status=ChallengeStatus.PASSED,
                reason_codes=[DEMO_CHALLENGE_CODE],
                max_attempts=MAX_ATTEMPTS,
                attempts_remaining=0,
                assisted_route_available=True,
                created_at=now,
                expires_at=now + timedelta(hours=24),
                completed_at=now,
            ),
            connection=connection,
        )

    def _record(
        self,
        connection,
        case_id: UUID,
        evidence_version: int,
        ref: str,
        status: ProofingStatus,
        reasons: list[str],
        created_at: datetime,
        updated_at: datetime,
        expires_at: datetime,
        digest: str | None = None,
        validation: AssertionValidation | None = None,
    ) -> None:
        result = IdentityProviderResult(
            result_id=uuid5(RESULT_NAMESPACE, ref),
            case_id=case_id,
            transaction_ref=ref,
            provider=AzureFaceLivenessProvider.name,
            provider_version=AzureFaceLivenessProvider.version,
            simulation=True,
            status=status,
            required_assurance=REQUIRED_ASSURANCE,
            achieved_assurance=REQUIRED_ASSURANCE if status is ProofingStatus.VERIFIED else None,
            assertion_validation=validation,
            assertion_digest=digest,
            reason_codes=reasons,
            created_at=created_at,
            updated_at=updated_at,
            expires_at=expires_at,
        )
        self._release_store.record_identity(result, evidence_version, connection=connection)

    def _start_refusal(self, connection, case_id: UUID, evidence_version: int):
        consent = connection.execute(
            "SELECT 1 FROM biometric_consents WHERE case_id=%s AND consent_version=%s",
            (case_id, CONSENT_VERSION),
        ).fetchone()
        if consent is None:
            return "biometric_consent_required", 409
        rows = connection.execute(
            "SELECT status, reasons FROM face_proofing_transactions "
            "WHERE case_id=%s AND evidence_version=%s",
            (case_id, evidence_version),
        ).fetchall()
        if any(row["status"] == "verified" for row in rows):
            return "identity_already_verified", 409
        # A presentation attack is final for this evidence version: it goes to an examiner.
        if any(
            row["status"] == "failed" and "liveness_spoof_suspected" in row["reasons"]
            for row in rows
        ):
            return "face_attempt_requires_review", 409
        if len(rows) >= MAX_ATTEMPTS:
            return "face_attempt_limit_reached", 429
        return None

    def _unavailable(self, connection, actor: str, case_id: UUID, reason: str):
        self._audit(connection, "start_unavailable", actor, case_id, None, "unavailable", [reason])
        raise CaseError("face_liveness_unavailable", 503)

    def _outcome(self, connection, row) -> FaceOutcome:
        used = connection.execute(
            "SELECT count(*) AS n FROM face_proofing_transactions "
            "WHERE case_id=%s AND evidence_version=%s",
            (row["case_id"], row["evidence_version"]),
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
    def _reload(connection, transaction_ref: str):
        return connection.execute(
            "SELECT * FROM face_proofing_transactions WHERE transaction_ref=%s", (transaction_ref,)
        ).fetchone()

    def _delete_session(self, session_id: str) -> None:
        try:
            self._client.delete_session(session_id)
        except Exception:
            pass  # short-lived, and it holds no stored session image

    def _audit(
        self,
        connection,
        action: str,
        actor: str,
        case_id: UUID,
        ref: str | None,
        outcome: str,
        reasons: list[str],
    ) -> None:
        connection.execute(
            "INSERT INTO face_proofing_audit "
            "(event_id,occurred_at,action,actor,case_id,transaction_ref,outcome,reason_codes) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (uuid4(), self._clock(), action, actor, case_id, ref, outcome, Jsonb(reasons)),
        )

    def _audit_provider_diagnostics(self, connection, session, actor, case_id, ref) -> None:
        if self._diagnostics_enabled:
            for codes in provider_diagnostic_codes(session):
                self._audit(
                    connection, "provider_diagnostic", actor, case_id, ref, "recorded", codes
                )

    @staticmethod
    def _lock(connection, case_id: UUID) -> None:
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"face:{case_id}",)
        )

    @contextmanager
    def _transaction(self):
        try:
            with self._database.transaction() as connection:
                try:
                    yield connection
                except CaseError:
                    # A refusal keeps its audit row.
                    connection.commit()
                    raise
        except psycopg.Error as exc:
            raise CaseError("face_store_unavailable", 503) from exc


def demo_reference_loader(settings) -> ReferenceLoader:
    """Read the presenter's consented reference photo from protected storage on demand."""
    container, _, blob_name = settings.face_demo_reference_blob.partition("/")

    def load() -> bytes | None:
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import BlobServiceClient

        with (
            DefaultAzureCredential(exclude_interactive_browser_credential=True) as credential,
            BlobServiceClient(
                settings.blob_account_url, credential=credential, logging_enable=False
            ) as client,
        ):
            blob = client.get_blob_client(container, blob_name)
            if blob.get_blob_properties().size > MAX_REFERENCE_BYTES:
                return None
            return blob.download_blob(max_concurrency=1, timeout=10).readall()

    return load


def build_face_proofing(database) -> FaceProofingService | None:
    """Production binding. Missing settings or simulation mode off means no live-face step."""
    settings = database.settings
    if not (
        settings.simulation_enabled
        and settings.face_endpoint
        and settings.face_demo_reference_blob
        and settings.blob_account_url
    ):
        return None
    return FaceProofingService(
        database,
        AzureFaceRestClient(settings.face_endpoint),
        demo_reference_loader(settings),
        ReleaseStore(database),
        diagnostics_enabled=settings.face_provider_diagnostics_enabled,
    )

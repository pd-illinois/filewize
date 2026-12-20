"""Durable, agent-safe verification results and release-evaluation audit events.

Identity-proofing, return-challenge and document-tampering results were in-memory only.
This stores exactly the validated contract objects the evaluator reads (opaque references,
statuses and reason codes), so the backend can re-evaluate a case in any process. Nothing
here accepts raw images, extracted ID values, provider assertions or challenge tokens.
"""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from filewize.errors import CaseError
from filewize.identity_proofing import IdentityProviderResult
from filewize.release_eligibility import ReleaseAuditEvent, TamperingFinding
from filewize.return_challenge import ReturnChallengeResult

RECORD_NAMESPACE = uuid5(NAMESPACE_URL, "https://filewize.invalid/verification-results/v1")

IDENTITY = "identity_proofing"
CHALLENGE = "return_challenge"
TAMPERING = "document_tampering"
EXTRACTION = "document_extraction"


class ExtractionPointer(BaseModel):
    """Reference to the protected ID-extraction result; never the extracted values."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: UUID
    evidence_version: int = Field(ge=1)
    document_id: UUID
    result_id: UUID


_MODELS = {
    IDENTITY: IdentityProviderResult,
    CHALLENGE: ReturnChallengeResult,
    TAMPERING: TamperingFinding,
    EXTRACTION: ExtractionPointer,
}


class ReleaseStore:
    def __init__(self, database, *, clock: Callable[[], datetime] | None = None):
        self.database = database
        self._clock = clock or (lambda: datetime.now(UTC))

    def record_identity(
        self, result: IdentityProviderResult, evidence_version: int, *, connection=None
    ) -> UUID:
        return self._record(IDENTITY, result.case_id, evidence_version, result, connection)

    def record_challenge(self, result: ReturnChallengeResult, *, connection=None) -> UUID:
        return self._record(CHALLENGE, result.case_id, result.evidence_version, result, connection)

    def record_tampering(
        self, case_id: UUID, evidence_version: int, finding: TamperingFinding, *, connection=None
    ) -> UUID:
        """Pass `connection` when the caller already holds the case row lock.

        The row has a foreign key to cases, so a second connection would wait on that lock.
        """
        return self._record(TAMPERING, case_id, evidence_version, finding, connection)

    def record_extraction(
        self,
        case_id: UUID,
        evidence_version: int,
        document_id: UUID,
        result_id: UUID,
        *,
        connection=None,
    ) -> UUID:
        pointer = ExtractionPointer(
            case_id=case_id,
            evidence_version=evidence_version,
            document_id=document_id,
            result_id=result_id,
        )
        return self._record(EXTRACTION, case_id, evidence_version, pointer, connection)

    def _record(
        self, kind: str, case_id: UUID, evidence_version: int, model, connection=None
    ) -> UUID:
        if evidence_version < 1:
            raise CaseError("verification_result_invalid")
        payload = model.model_dump(mode="json")
        sha256 = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        # Identical re-delivery maps to the same row; a changed result is a new row.
        record_id = uuid5(RECORD_NAMESPACE, f"{kind}:{case_id}:{sha256}")
        statement = (
            "INSERT INTO verification_results "
            "(record_id,case_id,kind,evidence_version,payload,payload_sha256,recorded_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (record_id) DO NOTHING"
        )
        values = (record_id, case_id, kind, evidence_version, Jsonb(payload), sha256, self._clock())
        if connection is not None:
            connection.execute(statement, values)
        else:
            with self.database.transaction() as owned:
                owned.execute(statement, values)
        return record_id

    @staticmethod
    def latest(connection, case_id: UUID, kind: str):
        """Return the most recently recorded result, None if none, or raise if unreadable.

        A stored row that no longer validates is an error, not "not started": it must never
        read as an absent result that a retry could paper over.
        """
        row = connection.execute(
            "SELECT payload FROM verification_results WHERE case_id=%s AND kind=%s "
            "ORDER BY recorded_at DESC, record_id DESC LIMIT 1",
            (case_id, kind),
        ).fetchone()
        if row is None:
            return None
        try:
            return _MODELS[kind].model_validate(row["payload"])
        except ValidationError:
            raise CaseError("verification_result_invalid", 503) from None

    def record_audit(self, event: ReleaseAuditEvent) -> None:
        """Audit sink for ReleaseEligibilityService; a failure propagates and fails closed."""
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO release_eligibility_audit "
                "(event_id,occurred_at,action,actor,case_id,decision_id,outcome,"
                "policy_version,reason_codes,simulation) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (event_id) DO NOTHING",
                (
                    event.event_id,
                    event.occurred_at,
                    event.action,
                    event.actor,
                    event.case_id,
                    event.decision_id,
                    event.outcome.value,
                    event.policy_version,
                    Jsonb(event.reason_codes),
                    event.simulation,
                ),
            )

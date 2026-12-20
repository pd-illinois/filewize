"""Postgres-backed state for ``ReturnChallengeService`` so every replica sees one state.

Each service operation runs in one transaction: the challenge row, its audit event and the
agent-safe result row in ``verification_results`` are committed together. Only a keyed
token hash is stored. A ``CaseError`` raised by the service after a deliberate state change
(an expiry, a stale-version cancellation, a rate-limit or replay audit) still commits that
change, so a refused request cannot erase its own audit trail.
"""

from contextlib import contextmanager
from uuid import UUID

import psycopg
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from filewize.errors import CaseError
from filewize.release_store import ReleaseStore
from filewize.return_challenge import (
    ChallengeAuditEvent,
    ChallengeStatus,
    ReturnChallengeResult,
    _Challenge,
)

COLUMNS = (
    "challenge_id,case_id,return_ref,evidence_version,idempotency_key,token_hash,status,"
    "attempts_used,last_attempt_at,reasons,created_at,expires_at,completed_at"
)


class _Transaction:
    def __init__(self, connection, release_store: ReleaseStore):
        self._connection = connection
        self._release_store = release_store

    def lock_binding(self, case_id: UUID, return_ref: str) -> None:
        """Serialize issuance for one case and return across replicas."""
        self._connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{case_id}:{return_ref}",)
        )

    def find_by_key(self, key: str) -> _Challenge | None:
        return self._one(
            f"SELECT {COLUMNS} FROM return_challenges WHERE idempotency_key=%s FOR UPDATE", (key,)
        )

    def find(self, challenge_id: UUID) -> _Challenge | None:
        return self._one(
            f"SELECT {COLUMNS} FROM return_challenges WHERE challenge_id=%s FOR UPDATE",
            (challenge_id,),
        )

    def find_related(self, case_id: UUID, return_ref: str) -> list[_Challenge]:
        rows = self._connection.execute(
            f"SELECT {COLUMNS} FROM return_challenges WHERE case_id=%s AND return_ref=%s "
            "ORDER BY created_at, challenge_id FOR UPDATE",
            (case_id, return_ref),
        ).fetchall()
        return [_challenge(row) for row in rows]

    def add(self, challenge: _Challenge) -> None:
        try:
            self._connection.execute(
                f"INSERT INTO return_challenges ({COLUMNS}) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                _values(challenge),
            )
        except UniqueViolation as exc:
            raise CaseError("idempotency_conflict", 409) from exc

    def save(self, challenge: _Challenge) -> None:
        self._connection.execute(
            "UPDATE return_challenges SET status=%s, attempts_used=%s, last_attempt_at=%s, "
            "reasons=%s, completed_at=%s WHERE challenge_id=%s",
            (
                challenge.status.value,
                challenge.attempts_used,
                challenge.last_attempt_at,
                Jsonb(challenge.reasons),
                challenge.completed_at,
                challenge.challenge_id,
            ),
        )

    def audit(self, event: ChallengeAuditEvent) -> None:
        self._connection.execute(
            "INSERT INTO return_challenge_audit "
            "(event_id,occurred_at,action,actor,case_id,challenge_id,return_ref,"
            "evidence_version,outcome,reason_codes) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                event.event_id,
                event.occurred_at,
                event.action,
                event.actor,
                event.case_id,
                event.challenge_id,
                event.return_ref,
                event.evidence_version,
                event.outcome.value,
                Jsonb(event.reason_codes),
            ),
        )

    def record(self, result: ReturnChallengeResult) -> None:
        self._release_store.record_challenge(result, connection=self._connection)

    def _one(self, statement: str, values: tuple) -> _Challenge | None:
        row = self._connection.execute(statement, values).fetchone()
        return None if row is None else _challenge(row)


class PostgresChallengeStore:
    def __init__(self, database, release_store: ReleaseStore):
        self._database = database
        self._release_store = release_store

    @contextmanager
    def transaction(self):
        try:
            with self._database.transaction() as connection:
                try:
                    yield _Transaction(connection, self._release_store)
                except CaseError:
                    connection.commit()
                    raise
        except psycopg.Error as exc:
            raise CaseError("challenge_store_unavailable", 503) from exc


def _values(challenge: _Challenge) -> tuple:
    return (
        challenge.challenge_id,
        challenge.case_id,
        challenge.return_ref,
        challenge.evidence_version,
        challenge.idempotency_key,
        challenge.token_hash,
        challenge.status.value,
        challenge.attempts_used,
        challenge.last_attempt_at,
        Jsonb(challenge.reasons),
        challenge.created_at,
        challenge.expires_at,
        challenge.completed_at,
    )


def _challenge(row) -> _Challenge:
    return _Challenge(
        challenge_id=row["challenge_id"],
        case_id=row["case_id"],
        return_ref=row["return_ref"],
        evidence_version=row["evidence_version"],
        idempotency_key=row["idempotency_key"],
        token_hash=row["token_hash"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        status=ChallengeStatus(row["status"]),
        attempts_used=row["attempts_used"],
        last_attempt_at=row["last_attempt_at"],
        completed_at=row["completed_at"],
        reasons=list(row["reasons"]),
    )

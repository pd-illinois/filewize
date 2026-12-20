"""Taxpayer-facing demo "filing for someone else" path.

A tax professional can file on a taxpayer's behalf. That is never identity proof: neither the
preparer's attestation nor a taxpayer-issued authorization code verifies who the applicant is,
and neither can release a hold. Both only record who is acting and add an outstanding examiner
requirement, so the case stays in examiner review. The code is short-lived, single-use and
retry-limited; only a keyed hash is stored and the plaintext is returned once, never logged
and never sent to an agent. The preparer details are synthetic and live only in the portal's
own audit and route tables.

In this prototype the taxpayer and the preparer share one Entra identity. A separate preparer
principal would need its own app role and a case-ownership change, which is out of scope.
"""

import base64
import hashlib
import hmac
import secrets
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from pydantic import Field, StringConstraints

from filewize.auth import Principal
from filewize.cases import require_role
from filewize.contracts import Contract
from filewize.errors import CaseError
from filewize.return_challenge import format_token, normalize_token

ATTESTATION_VERSION = "preparer-2026-12"
CODE_TTL = timedelta(minutes=60)
MAX_ATTEMPTS = 3
MAX_ISSUES_PER_DAY = 5

Route = Literal["taxpayer_authorized", "attested_only"]
CodeResult = Literal["accepted", "not_provided", "invalid", "expired", "locked", "unavailable"]


class IssuedAuthorization(Contract):
    authorization_id: UUID
    code: str = Field(repr=False)
    expires_at: datetime


class RepresentativeRequest(Contract):
    preparer_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
    ]
    credential_ref: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]{4,20}$")]
    attestation_accepted: Literal[True]
    attestation_version: str = Field(min_length=1, max_length=40)
    authorization_code: str | None = Field(default=None, max_length=64, repr=False)


class RepresentativeStatus(Contract):
    route: Route
    preparer_name: str
    credential_ref: str
    requires_examiner_review: Literal[True] = True
    # Only set by the record call; a later read cannot know what the preparer last entered.
    code_result: CodeResult | None = None
    code_attempts_remaining: int | None = None


class TaxpayerRepresentatives:
    def __init__(
        self,
        database,
        hash_key: bytes | None,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self._database = database
        self._key = hash_key
        self._clock = clock or (lambda: datetime.now(UTC))

    @staticmethod
    def _actor(principal: Principal) -> str:
        return f"taxpayer:{principal.subject}"

    def _hash(self, authorization_id: UUID, code: str) -> str:
        message = f"representative:{authorization_id}:{code}".encode()
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def issue(self, principal: Principal) -> IssuedAuthorization:
        require_role(principal, "Taxpayer")
        if self._key is None:
            raise CaseError("representative_authorization_unavailable", 503)
        actor = self._actor(principal)
        with self._transaction() as connection:
            self._lock(connection, f"representative-auth:{principal.subject}")
            now = self._clock()
            recent = connection.execute(
                "SELECT count(*) AS n FROM representative_authorizations "
                "WHERE taxpayer_id=%s AND created_at > %s",
                (principal.subject, now - timedelta(days=1)),
            ).fetchone()["n"]
            if recent >= MAX_ISSUES_PER_DAY:
                self._audit(
                    connection,
                    "authorization_issue_refused",
                    actor,
                    None,
                    None,
                    "refused",
                    ["authorization_issue_limit_reached"],
                )
                raise CaseError("authorization_issue_limit_reached", 409)
            for row in connection.execute(
                "UPDATE representative_authorizations SET status='revoked' "
                "WHERE taxpayer_id=%s AND status='issued' RETURNING authorization_id",
                (principal.subject,),
            ).fetchall():
                self._audit(
                    connection,
                    "authorization_revoked",
                    actor,
                    None,
                    row["authorization_id"],
                    "revoked",
                    ["superseded_by_new_code"],
                )
            authorization_id = uuid4()
            code = base64.b32encode(secrets.token_bytes(10)).decode().rstrip("=")
            expires_at = now + CODE_TTL
            connection.execute(
                "INSERT INTO representative_authorizations "
                "(authorization_id,taxpayer_id,code_hash,status,created_at,expires_at) "
                "VALUES (%s,%s,%s,'issued',%s,%s)",
                (
                    authorization_id,
                    principal.subject,
                    self._hash(authorization_id, code),
                    now,
                    expires_at,
                ),
            )
            self._audit(
                connection, "authorization_issued", actor, None, authorization_id, "issued", []
            )
        return IssuedAuthorization(
            authorization_id=authorization_id, code=format_token(code), expires_at=expires_at
        )

    def record(
        self, principal: Principal, case_id: UUID, request: RepresentativeRequest
    ) -> RepresentativeStatus:
        require_role(principal, "Taxpayer")
        if request.attestation_version != ATTESTATION_VERSION:
            raise CaseError("attestation_version_mismatch", 409)
        actor = self._actor(principal)
        with self._transaction() as connection:
            self._lock(connection, f"representative:{case_id}")
            if not connection.execute(
                "SELECT 1 FROM cases WHERE case_id=%s AND taxpayer_id=%s",
                (case_id, principal.subject),
            ).fetchone():
                raise CaseError("case_not_found", 404)
            now = self._clock()
            existing = connection.execute(
                "SELECT * FROM case_representatives WHERE case_id=%s FOR UPDATE", (case_id,)
            ).fetchone()
            if existing and (
                existing["preparer_name"] != request.preparer_name
                or existing["credential_ref"] != request.credential_ref
            ):
                self._audit(
                    connection,
                    "representative_refused",
                    actor,
                    case_id,
                    None,
                    "refused",
                    ["representative_already_recorded"],
                )
                raise CaseError("representative_already_recorded", 409)
            if existing and existing["route"] == "taxpayer_authorized":
                return self._status(existing, "accepted", None)

            result, remaining, authorization_id = "not_provided", None, None
            if request.authorization_code is not None:
                result, remaining, authorization_id = self._redeem(
                    connection, principal, case_id, request.authorization_code, now
                )
            route = "taxpayer_authorized" if result == "accepted" else "attested_only"
            if existing and route == "attested_only":
                return self._status(existing, result, remaining)

            row = connection.execute(
                "INSERT INTO case_representatives (case_id,route,preparer_name,credential_ref,"
                "attestation_version,authorization_id,actor,created_at,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (case_id) DO UPDATE SET "
                "route=EXCLUDED.route, authorization_id=EXCLUDED.authorization_id, "
                "updated_at=EXCLUDED.updated_at RETURNING *",
                (
                    case_id,
                    route,
                    request.preparer_name,
                    request.credential_ref,
                    ATTESTATION_VERSION,
                    authorization_id,
                    actor,
                    now,
                    now,
                ),
            ).fetchone()
            self._audit(
                connection, "representative_recorded", actor, case_id, authorization_id, route, []
            )
            return self._status(row, result, remaining)

    def status(self, principal: Principal, case_id: UUID) -> RepresentativeStatus:
        require_role(principal, "Taxpayer")
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT r.* FROM case_representatives r JOIN cases c ON c.case_id=r.case_id "
                "WHERE r.case_id=%s AND c.taxpayer_id=%s",
                (case_id, principal.subject),
            ).fetchone()
        if row is None:
            raise CaseError("representative_not_found", 404)
        return self._status(row, None, None)

    def _redeem(self, connection, principal: Principal, case_id: UUID, code: str, now):
        """Validate and consume the code. Failures are audited and counted, never raised."""
        actor = self._actor(principal)
        if self._key is None:
            return "unavailable", None, None
        self._lock(connection, f"representative-auth:{principal.subject}")
        row = connection.execute(
            "SELECT * FROM representative_authorizations WHERE taxpayer_id=%s "
            "ORDER BY created_at DESC LIMIT 1 FOR UPDATE",
            (principal.subject,),
        ).fetchone()
        if row is None:
            return "unavailable", None, None
        authorization_id = row["authorization_id"]
        if row["status"] == "locked":
            return "locked", 0, None
        if row["status"] == "redeemed":
            self._audit(
                connection,
                "authorization_code_replayed",
                actor,
                case_id,
                authorization_id,
                "refused",
                ["authorization_code_already_used"],
            )
            return "unavailable", None, None
        if row["status"] != "issued":
            return "unavailable", None, None
        if now >= row["expires_at"]:
            connection.execute(
                "UPDATE representative_authorizations SET status='expired' "
                "WHERE authorization_id=%s",
                (authorization_id,),
            )
            self._audit(
                connection,
                "authorization_code_expired",
                actor,
                case_id,
                authorization_id,
                "refused",
                ["authorization_code_expired"],
            )
            return "expired", None, None

        normalized = normalize_token(code)
        expected = row["code_hash"]
        candidate = self._hash(authorization_id, normalized) if normalized else "0" * 64
        if normalized and hmac.compare_digest(candidate, expected):
            connection.execute(
                "UPDATE representative_authorizations SET status='redeemed', "
                "redeemed_case_id=%s, redeemed_at=%s WHERE authorization_id=%s",
                (case_id, now, authorization_id),
            )
            self._audit(
                connection,
                "authorization_code_redeemed",
                actor,
                case_id,
                authorization_id,
                "accepted",
                [],
            )
            return "accepted", None, authorization_id

        attempts = row["attempts_used"] + 1
        locked = attempts >= MAX_ATTEMPTS
        connection.execute(
            "UPDATE representative_authorizations SET attempts_used=%s, status=%s "
            "WHERE authorization_id=%s",
            (attempts, "locked" if locked else "issued", authorization_id),
        )
        reason = "authorization_attempts_exhausted" if locked else "authorization_code_invalid"
        self._audit(
            connection,
            "authorization_code_rejected",
            actor,
            case_id,
            authorization_id,
            "locked" if locked else "rejected",
            [reason],
        )
        return ("locked" if locked else "invalid"), max(MAX_ATTEMPTS - attempts, 0), None

    @staticmethod
    def _status(row, code_result, remaining) -> RepresentativeStatus:
        return RepresentativeStatus(
            route=row["route"],
            preparer_name=row["preparer_name"],
            credential_ref=row["credential_ref"],
            code_result=code_result,
            code_attempts_remaining=remaining,
        )

    def _audit(self, connection, action, actor, case_id, authorization_id, outcome, reasons):
        connection.execute(
            "INSERT INTO representative_audit "
            "(event_id,occurred_at,action,actor,case_id,authorization_id,outcome,reason_codes) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                uuid4(),
                self._clock(),
                action,
                actor,
                case_id,
                authorization_id,
                outcome,
                Jsonb(reasons),
            ),
        )

    @staticmethod
    def _lock(connection, name: str) -> None:
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (name,))

    @contextmanager
    def _transaction(self):
        try:
            with self._database.transaction() as connection:
                try:
                    yield connection
                except CaseError:
                    # A refusal keeps its audit row and any failed-attempt count.
                    connection.commit()
                    raise
        except psycopg.Error as exc:
            raise CaseError("representative_store_unavailable", 503) from exc


def build_taxpayer_representatives(database) -> TaxpayerRepresentatives:
    """Without the hash key the code route fails closed; attestation alone still works."""
    key = database.settings.return_challenge_hash_key
    return TaxpayerRepresentatives(
        database, key.get_secret_value().encode() if key is not None else None
    )

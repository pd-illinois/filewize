"""Return-specific verification challenge for the Verification capability.

This module answers one question: is the person responding doing so about this
specific case and tax return? It does not establish who the person is (that is
identity proofing) and it never decides hold release. A passed challenge is one
input to the deterministic policy service.

Rules enforced here:
* The challenge is a random, single-use, short-lived token. It is not a
  knowledge-based question: nothing about addresses, birth dates, public
  records, or personal history is asked or used.
* The plaintext token is returned once, to the authenticated applicant portal
  caller that issues it. Only a keyed hash is stored. Agent-facing results,
  audit events, and logs never contain the token, its hash, or tax-return fields.
* The challenge is bound to the case, an opaque return reference, and the
  evidence version. A binding mismatch looks identical to "not found".
* Retry limits, a minimum interval between attempts, expiry, and replay
  protection all fail closed. A failed, expired, or exhausted challenge is not a
  fraud finding; it offers an assisted route that goes to an examiner.
* Only ``passed`` means the challenge was satisfied. Assisted verification never
  counts as a pass.
"""

import base64
import hashlib
import hmac
import re
import secrets
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field

from filewize.contracts import Contract
from filewize.errors import CaseError

DEFAULT_CHALLENGE_TTL = timedelta(minutes=30)
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MIN_ATTEMPT_INTERVAL = timedelta(seconds=2)
DEFAULT_MAX_ISSUES = 3
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
RETURN_REF = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TOKEN_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
TOKEN_LENGTH = 16
DELIVERY_CHANNEL = "authenticated_portal"


class ChallengeStatus(StrEnum):
    # Issued and awaiting the applicant. Called "incomplete" because the return
    # challenge has not been satisfied yet; policy treats it as not passed.
    INCOMPLETE = "incomplete"
    PASSED = "passed"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    ASSISTED_REQUIRED = "assisted_required"


class ReturnChallengeResult(Contract):
    """Agent-safe result: no token, no token hash, no tax-return fields."""

    challenge_id: UUID
    case_id: UUID
    return_ref: str
    evidence_version: int = Field(ge=1)
    status: ChallengeStatus
    reason_codes: list[str] = Field(default_factory=list)
    max_attempts: int
    attempts_remaining: int
    delivery_channel: Literal["authenticated_portal"] = DELIVERY_CHANNEL
    # True when the applicant may switch to examiner-assisted verification.
    assisted_route_available: bool
    # Synthetic prototype challenge, not a production proof of return possession.
    simulation: Literal[True] = True
    created_at: AwareDatetime
    expires_at: AwareDatetime
    completed_at: AwareDatetime | None = None

    @property
    def satisfied(self) -> bool:
        return self.status is ChallengeStatus.PASSED


ChallengeAction = Literal[
    "return_challenge_issued",
    "return_challenge_attempted",
    "return_challenge_passed",
    "return_challenge_failed",
    "return_challenge_expired",
    "return_challenge_cancelled",
    "return_challenge_assisted_requested",
    "return_challenge_replay_rejected",
    "return_challenge_rate_limited",
]


class ChallengeAuditEvent(Contract):
    event_id: UUID
    occurred_at: AwareDatetime
    action: ChallengeAction
    actor: str = Field(min_length=1, max_length=128)
    case_id: UUID
    challenge_id: UUID
    return_ref: str
    evidence_version: int
    outcome: ChallengeStatus
    reason_codes: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class IssuedChallenge:
    """Returned only to the authenticated portal caller that issued the challenge.

    ``token`` is None on an idempotent replay: the plaintext is never stored, so it
    cannot be shown again. The caller must not forward this object to an agent.
    """

    result: ReturnChallengeResult
    token: str | None = field(default=None, repr=False)


@dataclass
class _Challenge:
    challenge_id: UUID
    case_id: UUID
    return_ref: str
    evidence_version: int
    idempotency_key: str
    token_hash: str = field(repr=False)
    created_at: datetime
    expires_at: datetime
    status: ChallengeStatus = ChallengeStatus.INCOMPLETE
    attempts_used: int = 0
    last_attempt_at: datetime | None = None
    completed_at: datetime | None = None
    reasons: list[str] = field(default_factory=list)


def normalize_token(raw: object) -> str | None:
    """Canonical form of a user-typed token, or None if it cannot be a valid token."""
    if not isinstance(raw, str) or len(raw) > 64:
        return None
    candidate = re.sub(r"[\s-]", "", raw).upper()
    if len(candidate) != TOKEN_LENGTH or not set(candidate) <= TOKEN_ALPHABET:
        return None
    return candidate


def format_token(token: str) -> str:
    return "-".join(token[i : i + 4] for i in range(0, len(token), 4))


class MemoryChallengeStore:
    """Process-local state for tests and single-process demos. Not safe across replicas."""

    def __init__(
        self,
        audit: Callable[[ChallengeAuditEvent], None] | None = None,
        record: Callable[[ReturnChallengeResult], None] | None = None,
    ):
        self._audit = audit or (lambda _event: None)
        self._record = record or (lambda _result: None)
        self._lock = threading.RLock()
        self.by_id: dict[UUID, _Challenge] = {}
        self.by_key: dict[str, _Challenge] = {}

    @contextmanager
    def transaction(self):
        with self._lock:
            yield self

    def lock_binding(self, case_id: UUID, return_ref: str) -> None:
        """The store lock already serializes everything."""

    def find_by_key(self, key: str) -> _Challenge | None:
        return self.by_key.get(key)

    def find_related(self, case_id: UUID, return_ref: str) -> list[_Challenge]:
        return [
            c for c in self.by_id.values() if c.case_id == case_id and c.return_ref == return_ref
        ]

    def find(self, challenge_id: UUID) -> _Challenge | None:
        return self.by_id.get(challenge_id)

    def add(self, challenge: _Challenge) -> None:
        self.by_id[challenge.challenge_id] = challenge
        self.by_key[challenge.idempotency_key] = challenge

    def save(self, challenge: _Challenge) -> None:
        """Challenges are mutated in place, so there is nothing to write."""

    def audit(self, event: ChallengeAuditEvent) -> None:
        self._audit(event)

    def record(self, result: ReturnChallengeResult) -> None:
        self._record(result)


class ReturnChallengeService:
    """Backend-owned lifecycle of return challenges.

    State lives behind a store: in memory by default, or Postgres through
    ``filewize.return_challenge_store.PostgresChallengeStore`` so every replica sees one
    state. Whether a challenge may be issued (for example only after identity proofing
    passed) is a policy-service decision, not made here.
    """

    def __init__(
        self,
        *,
        hash_key: bytes | None = None,
        clock: Callable[[], datetime] | None = None,
        audit: Callable[[ChallengeAuditEvent], None] | None = None,
        store=None,
        ttl: timedelta = DEFAULT_CHALLENGE_TTL,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        min_attempt_interval: timedelta = DEFAULT_MIN_ATTEMPT_INTERVAL,
        max_issues: int = DEFAULT_MAX_ISSUES,
    ):
        if hash_key is not None and len(hash_key) < 32:
            raise ValueError("hash_key must be at least 32 bytes")
        if store is not None and audit is not None:
            raise ValueError("audit belongs to the store when one is supplied")
        self._key = hash_key or secrets.token_bytes(32)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._store = store or MemoryChallengeStore(audit)
        self._ttl = ttl
        self._max_attempts = max_attempts
        self._min_interval = min_attempt_interval
        self._max_issues = max_issues

    def create_return_challenge(
        self,
        case_id: UUID,
        *,
        return_ref: str,
        evidence_version: int,
        idempotency_key: str,
        actor: str,
    ) -> IssuedChallenge:
        if not IDEMPOTENCY_KEY.fullmatch(idempotency_key):
            raise CaseError("invalid_idempotency_key", 422)
        if not RETURN_REF.fullmatch(return_ref) or evidence_version < 1:
            raise CaseError("invalid_challenge_binding", 422)
        with self._store.transaction() as tx:
            tx.lock_binding(case_id, return_ref)
            existing = tx.find_by_key(idempotency_key)
            if existing is not None:
                if not self._bound(existing, case_id, return_ref, evidence_version):
                    raise CaseError("idempotency_conflict", 409)
                self._expire_if_due(tx, existing, actor)
                return IssuedChallenge(self._result(existing))

            related = tx.find_related(case_id, return_ref)
            for challenge in related:
                self._expire_if_due(tx, challenge, actor)
            if any(
                c.status is ChallengeStatus.PASSED and c.evidence_version == evidence_version
                for c in related
            ):
                raise CaseError("return_challenge_already_passed", 409)
            if len(related) >= self._max_issues:
                raise CaseError("challenge_issue_limit_reached", 409)
            # Only one outstanding challenge per case and return; a new one supersedes it.
            for challenge in related:
                if challenge.status is ChallengeStatus.INCOMPLETE:
                    self._close(
                        tx,
                        challenge,
                        ChallengeStatus.CANCELLED,
                        ["superseded_by_new_challenge"],
                        "return_challenge_cancelled",
                        actor,
                    )

            now = self._clock()
            token = secrets.token_bytes(10)
            plaintext = _b32(token)
            challenge_id = uuid4()
            challenge = _Challenge(
                challenge_id=challenge_id,
                case_id=case_id,
                return_ref=return_ref,
                evidence_version=evidence_version,
                idempotency_key=idempotency_key,
                token_hash=self._hash(challenge_id, plaintext),
                created_at=now,
                expires_at=now + self._ttl,
            )
            tx.add(challenge)
            self._emit(tx, "return_challenge_issued", actor, challenge)
            tx.record(self._result(challenge))
            return IssuedChallenge(self._result(challenge), format_token(plaintext))

    def verify_return_challenge(
        self,
        challenge_id: UUID,
        *,
        case_id: UUID,
        return_ref: str,
        evidence_version: int,
        token: str,
        actor: str,
    ) -> ReturnChallengeResult:
        with self._store.transaction() as tx:
            challenge = self._get(tx, challenge_id, case_id, return_ref)
            self._expire_if_due(tx, challenge, actor)
            if challenge.status is ChallengeStatus.PASSED:
                self._emit(
                    tx,
                    "return_challenge_replay_rejected",
                    actor,
                    challenge,
                    ["challenge_already_used"],
                )
                raise CaseError("challenge_already_used", 409)
            if challenge.status is ChallengeStatus.EXPIRED:
                raise CaseError("challenge_expired", 409)
            if challenge.status is ChallengeStatus.FAILED:
                raise CaseError("attempt_limit_reached", 409)
            if challenge.status is not ChallengeStatus.INCOMPLETE:
                raise CaseError("challenge_not_active", 409)
            if challenge.evidence_version != evidence_version:
                self._close(
                    tx,
                    challenge,
                    ChallengeStatus.CANCELLED,
                    ["evidence_version_changed"],
                    "return_challenge_cancelled",
                    actor,
                )
                raise CaseError("stale_case_version", 409)

            candidate = normalize_token(token)
            if candidate is None:
                # Cannot be correct, so it does not consume an attempt or reveal anything.
                raise CaseError("invalid_challenge_token", 422)

            now = self._clock()
            if (
                challenge.last_attempt_at is not None
                and now - challenge.last_attempt_at < self._min_interval
            ):
                self._emit(tx, "return_challenge_rate_limited", actor, challenge, ["rate_limited"])
                raise CaseError("rate_limited", 429)

            challenge.attempts_used += 1
            challenge.last_attempt_at = now
            expected = challenge.token_hash
            if hmac.compare_digest(self._hash(challenge.challenge_id, candidate), expected):
                self._close(
                    tx,
                    challenge,
                    ChallengeStatus.PASSED,
                    ["challenge_token_matched"],
                    "return_challenge_passed",
                    actor,
                )
            elif challenge.attempts_used >= self._max_attempts:
                self._close(
                    tx,
                    challenge,
                    ChallengeStatus.FAILED,
                    ["challenge_token_mismatch", "attempt_limit_reached"],
                    "return_challenge_failed",
                    actor,
                )
            else:
                challenge.reasons = ["challenge_token_mismatch"]
                tx.save(challenge)
                self._emit(tx, "return_challenge_attempted", actor, challenge)
            return self._result(challenge)

    def get_return_challenge_status(
        self, challenge_id: UUID, *, case_id: UUID, return_ref: str, actor: str
    ) -> ReturnChallengeResult:
        with self._store.transaction() as tx:
            challenge = self._get(tx, challenge_id, case_id, return_ref)
            self._expire_if_due(tx, challenge, actor)
            return self._result(challenge)

    def get_latest_return_challenge_status(
        self, case_id: UUID, *, return_ref: str, actor: str
    ) -> ReturnChallengeResult | None:
        with self._store.transaction() as tx:
            related = tx.find_related(case_id, return_ref)
            if not related:
                return None
            latest = max(related, key=lambda challenge: challenge.created_at)
            self._expire_if_due(tx, latest, actor)
            return self._result(latest)

    def request_assisted_verification(
        self, challenge_id: UUID, *, case_id: UUID, return_ref: str, actor: str
    ) -> ReturnChallengeResult:
        """Move an unresolved challenge to the examiner-assisted route.

        The token stops working. This is not a pass; policy keeps the case on hold
        or in the examiner queue.
        """
        with self._store.transaction() as tx:
            challenge = self._get(tx, challenge_id, case_id, return_ref)
            self._expire_if_due(tx, challenge, actor)
            if challenge.status is ChallengeStatus.ASSISTED_REQUIRED:
                return self._result(challenge)
            if challenge.status is ChallengeStatus.PASSED:
                raise CaseError("challenge_already_used", 409)
            if challenge.status is ChallengeStatus.CANCELLED:
                raise CaseError("challenge_not_active", 409)
            self._close(
                tx,
                challenge,
                ChallengeStatus.ASSISTED_REQUIRED,
                ["assisted_verification_requested"],
                "return_challenge_assisted_requested",
                actor,
            )
            return self._result(challenge)

    def cancel_return_challenge(
        self, challenge_id: UUID, *, case_id: UUID, return_ref: str, actor: str
    ) -> ReturnChallengeResult:
        with self._store.transaction() as tx:
            challenge = self._get(tx, challenge_id, case_id, return_ref)
            self._expire_if_due(tx, challenge, actor)
            if challenge.status is ChallengeStatus.INCOMPLETE:
                self._close(
                    tx,
                    challenge,
                    ChallengeStatus.CANCELLED,
                    ["cancelled_by_backend"],
                    "return_challenge_cancelled",
                    actor,
                )
            return self._result(challenge)

    def _hash(self, challenge_id: UUID, token: str) -> str:
        message = f"{challenge_id}:{token}".encode()
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    @staticmethod
    def _bound(challenge: _Challenge, case_id: UUID, return_ref: str, version: int) -> bool:
        return (
            challenge.case_id == case_id
            and challenge.return_ref == return_ref
            and challenge.evidence_version == version
        )

    @staticmethod
    def _get(tx, challenge_id: UUID, case_id: UUID, return_ref: str) -> _Challenge:
        challenge = tx.find(challenge_id)
        # A wrong case or return is indistinguishable from an unknown challenge.
        if challenge is None or challenge.case_id != case_id or challenge.return_ref != return_ref:
            raise CaseError("challenge_not_found", 404)
        return challenge

    def _expire_if_due(self, tx, challenge: _Challenge, actor: str) -> None:
        if challenge.status is ChallengeStatus.INCOMPLETE and self._clock() >= challenge.expires_at:
            self._close(
                tx,
                challenge,
                ChallengeStatus.EXPIRED,
                ["challenge_expired"],
                "return_challenge_expired",
                actor,
            )

    def _close(
        self,
        tx,
        challenge: _Challenge,
        status: ChallengeStatus,
        reasons: list[str],
        action: ChallengeAction,
        actor: str,
    ) -> None:
        challenge.status = status
        challenge.reasons = reasons
        challenge.completed_at = self._clock()
        tx.save(challenge)
        self._emit(tx, action, actor, challenge)
        tx.record(self._result(challenge))

    def _result(self, challenge: _Challenge) -> ReturnChallengeResult:
        status = challenge.status
        return ReturnChallengeResult(
            challenge_id=challenge.challenge_id,
            case_id=challenge.case_id,
            return_ref=challenge.return_ref,
            evidence_version=challenge.evidence_version,
            status=status,
            reason_codes=list(challenge.reasons),
            max_attempts=self._max_attempts,
            attempts_remaining=max(0, self._max_attempts - challenge.attempts_used),
            assisted_route_available=status
            in {
                ChallengeStatus.INCOMPLETE,
                ChallengeStatus.FAILED,
                ChallengeStatus.EXPIRED,
                ChallengeStatus.ASSISTED_REQUIRED,
            },
            created_at=challenge.created_at,
            expires_at=challenge.expires_at,
            completed_at=challenge.completed_at,
        )

    def _emit(
        self,
        tx,
        action: ChallengeAction,
        actor: str,
        challenge: _Challenge,
        reasons: list[str] | None = None,
    ) -> None:
        tx.audit(
            ChallengeAuditEvent(
                event_id=uuid4(),
                occurred_at=self._clock(),
                action=action,
                actor=actor,
                case_id=challenge.case_id,
                challenge_id=challenge.challenge_id,
                return_ref=challenge.return_ref,
                evidence_version=challenge.evidence_version,
                outcome=challenge.status,
                reason_codes=list(reasons if reasons is not None else challenge.reasons),
            )
        )


def _b32(data: bytes) -> str:
    return base64.b32encode(data).decode()

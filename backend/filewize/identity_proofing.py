"""Provider-independent identity-proofing adapter for the Verification capability.

This module answers one question: did an authorized identity provider assert,
through a validly signed and correctly bound assertion, that this transaction
completed at the required assurance level? It does not establish that the
applicant is responding about a particular tax return (that is the separate
return challenge) and it never decides hold release.

Rules enforced here for every provider, including the mock:
* The service never trusts a provider-declared "verified". ``VERIFIED`` is only
  produced after the assertion's signature, issuer, audience, nonce,
  transaction binding, expiry, and assurance level all validate.
* Anything missing, malformed, late, replayed, or unavailable fails closed. A
  provider outage is ``unavailable`` and retryable; it is never treated as
  confirmed fraud or as a pass.
* Assertions and personal data are not stored. Only a SHA-256 digest of the
  assertion, reason codes, and opaque references are kept.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal, Protocol
from uuid import UUID, uuid4, uuid5

from pydantic import AwareDatetime, Field

from filewize.contracts import Contract
from filewize.errors import CaseError

DEFAULT_TRANSACTION_TTL = timedelta(minutes=30)
DEFAULT_MAX_ATTEMPTS = 3
CLOCK_LEEWAY = timedelta(seconds=30)
RESULT_NAMESPACE = UUID("0b6c1f0e-6f43-4f0a-9a3e-2b7c1d9f5a41")
SCENARIO_NAMESPACE = UUID("5d2f7a64-8c1e-4d58-b0a7-3e9b6c4a1f20")
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


class AssuranceLevel(StrEnum):
    IAL1 = "ial1"
    # Demo-only: live presence plus a face match against a reference photo. Ranked below
    # IAL2 so it can never satisfy an IAL2 requirement.
    LIVENESS_MATCH_DEMO = "liveness_match_demo"
    IAL2 = "ial2"

    @property
    def rank(self) -> int:
        return {"ial1": 1, "liveness_match_demo": 2, "ial2": 3}[self.value]


class ProofingStatus(StrEnum):
    PENDING = "pending"
    VERIFIED = "verified"
    FAILED = "failed"
    REVIEW_REQUIRED = "review_required"
    UNAVAILABLE = "unavailable"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


TERMINAL = frozenset(
    {
        ProofingStatus.VERIFIED,
        ProofingStatus.FAILED,
        ProofingStatus.REVIEW_REQUIRED,
        ProofingStatus.EXPIRED,
        ProofingStatus.CANCELLED,
    }
)


class AssertionValidation(Contract):
    signature_valid: bool
    issuer_valid: bool
    audience_valid: bool
    nonce_valid: bool
    transaction_binding_valid: bool
    not_expired: bool
    assurance_met: bool

    @property
    def valid(self) -> bool:
        return all(self.model_dump().values())

    def failure_codes(self) -> list[str]:
        return [f"assertion_{name}_failed" for name, ok in self.model_dump().items() if not ok]


class IdentityProviderResult(Contract):
    """Agent-safe result: no assertion, no personal data, no provider tokens."""

    result_id: UUID
    case_id: UUID
    transaction_ref: str | None
    provider: str
    provider_version: str
    # True when the provider is a synthetic demo adapter, not a real identity source.
    simulation: bool
    status: ProofingStatus
    required_assurance: AssuranceLevel
    achieved_assurance: AssuranceLevel | None = None
    assertion_validation: AssertionValidation | None = None
    assertion_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reason_codes: list[str] = Field(default_factory=list)
    # Provider proofing is never evidence that the applicant answered for this return.
    return_challenge_satisfied: Literal[False] = False
    created_at: AwareDatetime
    updated_at: AwareDatetime
    expires_at: AwareDatetime


AuditAction = Literal[
    "identity_verification_started",
    "identity_verification_unavailable",
    "identity_verification_polled",
    "identity_assertion_evaluated",
    "identity_verification_cancelled",
    "identity_verification_expired",
]


class ProofingAuditEvent(Contract):
    event_id: UUID
    occurred_at: AwareDatetime
    action: AuditAction
    actor: str = Field(min_length=1, max_length=128)
    case_id: UUID
    transaction_ref: str | None
    provider: str
    provider_version: str
    simulation: bool
    outcome: ProofingStatus
    reason_codes: list[str] = Field(default_factory=list)


class ProviderUnavailable(Exception):
    """Raised by an adapter when the provider cannot be reached or answered."""

    def __init__(
        self, message: str = "provider unavailable", *, reason_code: str = "provider_unavailable"
    ):
        super().__init__(message)
        self.reason_code = reason_code


def _unavailable_reason(error: Exception) -> str:
    return error.reason_code if isinstance(error, ProviderUnavailable) else "provider_unavailable"


@dataclass(frozen=True)
class ProviderStartRequest:
    transaction_ref: str
    nonce: str
    required_assurance: AssuranceLevel
    expires_at: datetime
    # Opaque internal reference. Real adapters must not send it to the provider.
    case_id: UUID


@dataclass(frozen=True)
class ProviderPoll:
    status: Literal["pending", "verified", "failed", "review_required"]
    assertion: str | None = field(default=None, repr=False)
    reason_code: str | None = None


class AssertionVerifier(Protocol):
    def verify(self, token: str) -> dict | None:
        """Return the claims only if the signature is valid, else None."""


class IdentityProvider(Protocol):
    name: str
    version: str
    issuer: str
    audience: str
    simulation: bool
    verifier: AssertionVerifier

    def start(self, request: ProviderStartRequest) -> None: ...

    def poll(self, transaction_ref: str) -> ProviderPoll: ...

    def cancel(self, transaction_ref: str) -> None: ...


def assertion_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def validate_assertion(
    token: str,
    *,
    verifier: AssertionVerifier,
    issuer: str,
    audience: str,
    nonce: str,
    transaction_ref: str,
    required: AssuranceLevel,
    now: datetime,
) -> tuple[AssertionValidation, AssuranceLevel | None]:
    """Validate protocol claims. Claims are untrusted until the signature verifies."""
    try:
        claims = verifier.verify(token)
    except Exception:
        claims = None
    if not isinstance(claims, dict):
        return AssertionValidation(**dict.fromkeys(AssertionValidation.model_fields, False)), None

    aud = claims.get("aud")
    exp, iat = claims.get("exp"), claims.get("iat")
    numeric = all(isinstance(v, int) and not isinstance(v, bool) for v in (exp, iat))
    stamp = now.timestamp()
    try:
        achieved = AssuranceLevel(claims.get("ial"))
    except ValueError:
        achieved = None
    validation = AssertionValidation(
        signature_valid=True,
        issuer_valid=_equal(claims.get("iss"), issuer),
        audience_valid=_equal(aud, audience) or (isinstance(aud, list) and audience in aud),
        nonce_valid=_equal(claims.get("nonce"), nonce),
        transaction_binding_valid=_equal(claims.get("txn"), transaction_ref),
        not_expired=numeric
        and stamp < exp
        and iat <= stamp + CLOCK_LEEWAY.total_seconds()
        and exp > iat,
        assurance_met=achieved is not None and achieved.rank >= required.rank,
    )
    return validation, achieved


def _equal(value: object, expected: str) -> bool:
    return isinstance(value, str) and hmac.compare_digest(value.encode(), expected.encode())


class MockOutcome(StrEnum):
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    PENDING = "PENDING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"


def mock_case_id(outcome: MockOutcome) -> UUID:
    """Reproducible synthetic case id that drives the mock to ``outcome``."""
    return uuid5(SCENARIO_NAMESPACE, f"mock-identity-proofing-{outcome.value.lower()}")


class HmacAssertionVerifier:
    """Verifies the mock's compact HMAC-signed assertions (demo only)."""

    def __init__(self, key: bytes):
        self._key = key

    def sign(self, claims: Mapping[str, object]) -> str:
        body = _b64(json.dumps(claims, sort_keys=True).encode())
        return f"{body}.{_b64(hmac.new(self._key, body.encode(), 'sha256').digest())}"

    def verify(self, token: str) -> dict | None:
        body, _, signature = token.partition(".")
        expected = _b64(hmac.new(self._key, body.encode(), "sha256").digest())
        if not body or not hmac.compare_digest(signature.encode(), expected.encode()):
            return None
        try:
            claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except ValueError:
            return None
        return claims if isinstance(claims, dict) else None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class MockIdentityProvider:
    """Synthetic provider with reproducible outcomes. Not an identity source."""

    name = "mock-synthetic"
    version = "mock-idp-v1"
    issuer = "https://mock-idp.invalid"
    audience = "filewize-verification"
    simulation = True

    def __init__(
        self,
        scenarios: Mapping[UUID, MockOutcome] | None = None,
        *,
        key: bytes | None = None,
        polls_before_result: int = 1,
        assurance: AssuranceLevel = AssuranceLevel.IAL2,
        clock: Callable[[], datetime] | None = None,
    ):
        self.scenarios = dict(scenarios or {mock_case_id(o): o for o in MockOutcome})
        self.verifier = HmacAssertionVerifier(key or secrets.token_bytes(32))
        self.polls_before_result = polls_before_result
        self.assurance = assurance
        self._clock = clock or (lambda: datetime.now(UTC))
        self._open: dict[str, dict] = {}

    def start(self, request: ProviderStartRequest) -> None:
        # Unmapped cases go to review rather than hanging or passing.
        outcome = self.scenarios.get(request.case_id, MockOutcome.REVIEW_REQUIRED)
        if outcome is MockOutcome.PROVIDER_UNAVAILABLE:
            raise ProviderUnavailable("mock provider unavailable")
        self._open[request.transaction_ref] = {
            "outcome": outcome,
            "request": request,
            "polls": 0,
            "unmapped": request.case_id not in self.scenarios,
        }

    def poll(self, transaction_ref: str) -> ProviderPoll:
        entry = self._open.get(transaction_ref)
        if entry is None:
            raise ProviderUnavailable("unknown transaction")
        entry["polls"] += 1
        outcome: MockOutcome = entry["outcome"]
        if outcome is MockOutcome.PENDING or entry["polls"] <= self.polls_before_result:
            return ProviderPoll("pending")
        if outcome is MockOutcome.FAILED:
            return ProviderPoll("failed", reason_code="provider_failed")
        if outcome is MockOutcome.REVIEW_REQUIRED:
            code = "mock_unmapped_case" if entry["unmapped"] else "provider_requires_review"
            return ProviderPoll("review_required", reason_code=code)
        return ProviderPoll("verified", assertion=self.issue_assertion(transaction_ref))

    def cancel(self, transaction_ref: str) -> None:
        self._open.pop(transaction_ref, None)

    def issue_assertion(self, transaction_ref: str, **overrides: object) -> str:
        """Sign an assertion for an open transaction; overrides let tests forge faults."""
        request: ProviderStartRequest = self._open[transaction_ref]["request"]
        now = int(self._clock().timestamp())
        claims: dict[str, object] = {
            "iss": self.issuer,
            "aud": self.audience,
            "iat": now,
            "exp": now + 300,
            "nonce": request.nonce,
            "txn": transaction_ref,
            "ial": self.assurance.value,
        }
        claims.update(overrides)
        return self.verifier.sign({k: v for k, v in claims.items() if v is not None})


@dataclass
class _Transaction:
    case_id: UUID
    transaction_ref: str
    idempotency_key: str
    required: AssuranceLevel
    nonce: str = field(repr=False)
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    status: ProofingStatus = ProofingStatus.PENDING
    achieved: AssuranceLevel | None = None
    validation: AssertionValidation | None = None
    digest: str | None = None
    reasons: list[str] = field(default_factory=list)


class IdentityProofingService:
    """Backend-owned lifecycle around an ``IdentityProvider``.

    State is held in memory for this prototype phase; durable case storage and
    audit persistence are wired in when the workflow is integrated.
    """

    def __init__(
        self,
        provider: IdentityProvider,
        *,
        clock: Callable[[], datetime] | None = None,
        audit: Callable[[ProofingAuditEvent], None] | None = None,
        ttl: timedelta = DEFAULT_TRANSACTION_TTL,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ):
        self.provider = provider
        self._clock = clock or (lambda: datetime.now(UTC))
        self._audit = audit or (lambda _event: None)
        self._ttl = ttl
        self._max_attempts = max_attempts
        self._lock = threading.RLock()
        self._by_ref: dict[str, _Transaction] = {}
        self._by_key: dict[str, _Transaction] = {}
        self._consumed: set[str] = set()

    def start_identity_verification(
        self,
        case_id: UUID,
        *,
        required_assurance: AssuranceLevel = AssuranceLevel.IAL2,
        idempotency_key: str,
        actor: str,
    ) -> IdentityProviderResult:
        if not IDEMPOTENCY_KEY.fullmatch(idempotency_key):
            raise CaseError("invalid_idempotency_key", 422)
        with self._lock:
            existing = self._by_key.get(idempotency_key)
            if existing is not None:
                if existing.case_id != case_id or existing.required != required_assurance:
                    raise CaseError("idempotency_conflict", 409)
                self._expire_if_due(existing, actor)
                return self._result(existing)
            attempts = [t for t in self._by_ref.values() if t.case_id == case_id]
            for txn in attempts:
                self._expire_if_due(txn, actor)
            if any(t.status is ProofingStatus.VERIFIED for t in attempts):
                raise CaseError("identity_already_verified", 409)
            if any(t.status is ProofingStatus.PENDING for t in attempts):
                raise CaseError("verification_in_progress", 409)
            if len(attempts) >= self._max_attempts:
                raise CaseError("attempt_limit_reached", 409)

            now = self._clock()
            txn = _Transaction(
                case_id=case_id,
                transaction_ref=f"idv_{secrets.token_urlsafe(18)}",
                idempotency_key=idempotency_key,
                required=required_assurance,
                nonce=secrets.token_urlsafe(24),
                created_at=now,
                updated_at=now,
                expires_at=now + self._ttl,
            )
            request = ProviderStartRequest(
                txn.transaction_ref, txn.nonce, required_assurance, txn.expires_at, case_id
            )
            try:
                self.provider.start(request)
            except Exception as error:
                # Retryable outage: nothing stored, so the same key can try again.
                transient = self._transient(txn, [_unavailable_reason(error)])
                self._emit("identity_verification_unavailable", actor, txn, transient)
                return transient
            self._by_ref[txn.transaction_ref] = txn
            self._by_key[idempotency_key] = txn
            result = self._result(txn)
            self._emit("identity_verification_started", actor, txn, result)
            return result

    def get_identity_verification_status(
        self, transaction_ref: str, *, actor: str
    ) -> IdentityProviderResult:
        with self._lock:
            txn = self._get(transaction_ref)
            self._expire_if_due(txn, actor)
            if txn.status is not ProofingStatus.PENDING:
                return self._result(txn)
            try:
                poll = self.provider.poll(transaction_ref)
            except Exception as error:
                transient = self._transient(txn, [_unavailable_reason(error)])
                self._emit("identity_verification_unavailable", actor, txn, transient)
                return transient
            if poll.status == "verified":
                self._apply_assertion(txn, poll.assertion, actor)
            elif poll.status in ("failed", "review_required"):
                reason = poll.reason_code or f"provider_{poll.status}"
                self._close(txn, ProofingStatus(poll.status), [reason])
                self._emit("identity_verification_polled", actor, txn, self._result(txn))
            return self._result(txn)

    def validate_identity_assertion(
        self, transaction_ref: str, assertion: str, *, actor: str
    ) -> IdentityProviderResult:
        with self._lock:
            txn = self._get(transaction_ref)
            self._expire_if_due(txn, actor)
            digest = assertion_digest(assertion)
            if txn.status is ProofingStatus.VERIFIED and txn.digest == digest:
                return self._result(txn)
            if digest in self._consumed:
                raise CaseError("assertion_replay", 409)
            if txn.status is not ProofingStatus.PENDING:
                raise CaseError("transaction_closed", 409)
            self._apply_assertion(txn, assertion, actor)
            return self._result(txn)

    def cancel_identity_verification(
        self, transaction_ref: str, *, actor: str
    ) -> IdentityProviderResult:
        with self._lock:
            txn = self._get(transaction_ref)
            self._expire_if_due(txn, actor)
            if txn.status is ProofingStatus.CANCELLED:
                return self._result(txn)
            if txn.status is not ProofingStatus.PENDING:
                raise CaseError("transaction_closed", 409)
            self._best_effort_cancel(txn)
            self._close(txn, ProofingStatus.CANCELLED, ["cancelled_by_request"])
            result = self._result(txn)
            self._emit("identity_verification_cancelled", actor, txn, result)
            return result

    def _apply_assertion(self, txn: _Transaction, token: str | None, actor: str) -> None:
        if not token:
            self._close(txn, ProofingStatus.REVIEW_REQUIRED, ["assertion_missing"])
        else:
            digest = assertion_digest(token)
            validation, achieved = validate_assertion(
                token,
                verifier=self.provider.verifier,
                issuer=self.provider.issuer,
                audience=self.provider.audience,
                nonce=txn.nonce,
                transaction_ref=txn.transaction_ref,
                required=txn.required,
                now=self._clock(),
            )
            if digest in self._consumed:
                self._close(txn, ProofingStatus.REVIEW_REQUIRED, ["assertion_replay"])
            elif validation.valid:
                self._consumed.add(digest)
                self._close(txn, ProofingStatus.VERIFIED, [], validation, achieved, digest)
            else:
                self._close(
                    txn,
                    ProofingStatus.REVIEW_REQUIRED,
                    validation.failure_codes(),
                    validation,
                    achieved,
                    digest,
                )
        self._emit("identity_assertion_evaluated", actor, txn, self._result(txn))

    def _expire_if_due(self, txn: _Transaction, actor: str) -> None:
        if txn.status is ProofingStatus.PENDING and self._clock() >= txn.expires_at:
            self._best_effort_cancel(txn)
            self._close(txn, ProofingStatus.EXPIRED, ["transaction_expired"])
            self._emit("identity_verification_expired", actor, txn, self._result(txn))

    def _best_effort_cancel(self, txn: _Transaction) -> None:
        try:
            self.provider.cancel(txn.transaction_ref)
        except Exception:
            pass

    def _close(
        self,
        txn: _Transaction,
        status: ProofingStatus,
        reasons: list[str],
        validation: AssertionValidation | None = None,
        achieved: AssuranceLevel | None = None,
        digest: str | None = None,
    ) -> None:
        txn.status, txn.reasons = status, reasons
        txn.validation, txn.achieved, txn.digest = validation, achieved, digest
        txn.updated_at = self._clock()

    def _get(self, transaction_ref: str) -> _Transaction:
        txn = self._by_ref.get(transaction_ref)
        if txn is None:
            raise CaseError("transaction_not_found", 404)
        return txn

    def _result(self, txn: _Transaction) -> IdentityProviderResult:
        return self._build(txn, txn.status, txn.reasons, txn.transaction_ref)

    def _transient(self, txn: _Transaction, reasons: list[str]) -> IdentityProviderResult:
        ref = txn.transaction_ref if txn.transaction_ref in self._by_ref else None
        return self._build(txn, ProofingStatus.UNAVAILABLE, reasons, ref)

    def _build(
        self, txn: _Transaction, status: ProofingStatus, reasons: list[str], ref: str | None
    ) -> IdentityProviderResult:
        return IdentityProviderResult(
            result_id=uuid5(RESULT_NAMESPACE, txn.transaction_ref),
            case_id=txn.case_id,
            transaction_ref=ref,
            provider=self.provider.name,
            provider_version=self.provider.version,
            simulation=self.provider.simulation,
            status=status,
            required_assurance=txn.required,
            achieved_assurance=txn.achieved,
            assertion_validation=txn.validation,
            assertion_digest=txn.digest,
            reason_codes=list(reasons),
            created_at=txn.created_at,
            updated_at=txn.updated_at,
            expires_at=txn.expires_at,
        )

    def _emit(
        self, action: AuditAction, actor: str, txn: _Transaction, result: IdentityProviderResult
    ) -> None:
        self._audit(
            ProofingAuditEvent(
                event_id=uuid4(),
                occurred_at=self._clock(),
                action=action,
                actor=actor,
                case_id=txn.case_id,
                transaction_ref=result.transaction_ref,
                provider=result.provider,
                provider_version=result.provider_version,
                simulation=result.simulation,
                outcome=result.status,
                reason_codes=result.reason_codes,
            )
        )

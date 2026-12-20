import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from filewize.errors import CaseError
from filewize.identity_proofing import (
    AssuranceLevel,
    IdentityProofingService,
    MockIdentityProvider,
    MockOutcome,
    ProofingStatus,
    ProviderPoll,
    ProviderUnavailable,
    mock_case_id,
)
from pydantic import ValidationError

ACTOR = "verification-backend"
KEY = "idem-key-0001"


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def events():
    return []


def make(clock, events, **provider_kwargs):
    provider = MockIdentityProvider(clock=clock, **provider_kwargs)
    service = IdentityProofingService(provider, clock=clock, audit=events.append)
    return provider, service


def start(service, outcome=MockOutcome.VERIFIED, key=KEY):
    return service.start_identity_verification(
        mock_case_id(outcome), idempotency_key=key, actor=ACTOR
    )


def poll(service, ref, times=2):
    result = None
    for _ in range(times):
        result = service.get_identity_verification_status(ref, actor=ACTOR)
    return result


def test_verified_flow_validates_assertion_and_is_simulation(clock, events):
    _, service = make(clock, events)
    started = start(service)
    assert started.status is ProofingStatus.PENDING
    assert started.simulation is True
    assert (
        service.get_identity_verification_status(started.transaction_ref, actor=ACTOR).status
        is ProofingStatus.PENDING
    )

    done = service.get_identity_verification_status(started.transaction_ref, actor=ACTOR)
    assert done.status is ProofingStatus.VERIFIED
    assert done.achieved_assurance is AssuranceLevel.IAL2
    assert done.assertion_validation.valid
    assert done.assertion_digest
    assert done.return_challenge_satisfied is False
    assert [e.action for e in events] == [
        "identity_verification_started",
        "identity_assertion_evaluated",
    ]


@pytest.mark.parametrize(
    ("outcome", "status", "reason"),
    [
        (MockOutcome.FAILED, ProofingStatus.FAILED, "provider_failed"),
        (MockOutcome.REVIEW_REQUIRED, ProofingStatus.REVIEW_REQUIRED, "provider_requires_review"),
    ],
)
def test_provider_failure_and_review_are_not_verified(clock, events, outcome, status, reason):
    _, service = make(clock, events)
    ref = start(service, outcome).transaction_ref
    result = poll(service, ref)
    assert result.status is status
    assert result.reason_codes == [reason]
    assert result.assertion_validation is None


def test_pending_stays_pending_then_expires(clock, events):
    _, service = make(clock, events)
    ref = start(service, MockOutcome.PENDING).transaction_ref
    assert poll(service, ref, 3).status is ProofingStatus.PENDING
    clock.advance(minutes=31)
    result = service.get_identity_verification_status(ref, actor=ACTOR)
    assert result.status is ProofingStatus.EXPIRED
    assert result.reason_codes == ["transaction_expired"]
    assert events[-1].action == "identity_verification_expired"


def test_unmapped_case_routes_to_review(clock, events):
    _, service = make(clock, events)
    started = service.start_identity_verification(uuid4(), idempotency_key=KEY, actor=ACTOR)
    assert poll(service, started.transaction_ref).reason_codes == ["mock_unmapped_case"]


def test_provider_unavailable_on_start_is_retryable_with_same_key(clock, events):
    provider, service = make(clock, events)
    unavailable = start(service, MockOutcome.PROVIDER_UNAVAILABLE)
    assert unavailable.status is ProofingStatus.UNAVAILABLE
    assert unavailable.transaction_ref is None
    assert events[-1].action == "identity_verification_unavailable"

    provider.scenarios[mock_case_id(MockOutcome.PROVIDER_UNAVAILABLE)] = MockOutcome.PENDING
    retry = start(service, MockOutcome.PROVIDER_UNAVAILABLE)
    assert retry.status is ProofingStatus.PENDING and retry.transaction_ref


def test_provider_outage_while_polling_never_verifies_and_keeps_transaction(clock, events):
    provider, service = make(clock, events)
    ref = start(service).transaction_ref

    def broken(_ref):
        raise ProviderUnavailable("down")

    original, provider.poll = provider.poll, broken
    outage = service.get_identity_verification_status(ref, actor=ACTOR)
    assert outage.status is ProofingStatus.UNAVAILABLE
    assert outage.transaction_ref == ref

    provider.poll = original
    assert poll(service, ref).status is ProofingStatus.VERIFIED


def test_start_is_idempotent_and_conflicts_are_rejected(clock, events):
    _, service = make(clock, events)
    first = start(service)
    again = start(service)
    assert again.transaction_ref == first.transaction_ref
    assert again.result_id == first.result_id
    with pytest.raises(CaseError) as conflict:
        start(service, MockOutcome.FAILED)
    assert conflict.value.code == "idempotency_conflict"
    with pytest.raises(CaseError) as busy:
        start(service, key="idem-key-0002")
    assert busy.value.code == "verification_in_progress"
    with pytest.raises(CaseError):
        start(service, key="short")


def test_verified_case_cannot_start_again_and_attempts_are_limited(clock, events):
    _, service = make(clock, events)
    ref = start(service).transaction_ref
    poll(service, ref)
    with pytest.raises(CaseError) as done:
        start(service, key="idem-key-0002")
    assert done.value.code == "identity_already_verified"

    _, limited = make(clock, [])
    for index in range(3):
        failed = start(limited, MockOutcome.FAILED, key=f"idem-key-{index:04d}")
        poll(limited, failed.transaction_ref)
    with pytest.raises(CaseError) as over:
        start(limited, MockOutcome.FAILED, key="idem-key-9999")
    assert over.value.code == "attempt_limit_reached"


def forged(provider, ref, **overrides):
    return provider.issue_assertion(ref, **overrides)


@pytest.mark.parametrize(
    ("overrides", "failed_check"),
    [
        ({"iss": "https://evil.invalid"}, "issuer_valid"),
        ({"aud": "someone-else"}, "audience_valid"),
        ({"nonce": "not-the-nonce"}, "nonce_valid"),
        ({"txn": "idv_other"}, "transaction_binding_valid"),
        ({"exp": 1, "iat": 0}, "not_expired"),
        ({"ial": "ial1"}, "assurance_met"),
        ({"ial": None}, "assurance_met"),
    ],
)
def test_assertion_claim_failures_route_to_review(clock, events, overrides, failed_check):
    provider, service = make(clock, events)
    ref = start(service, MockOutcome.PENDING).transaction_ref
    result = service.validate_identity_assertion(
        ref, forged(provider, ref, **overrides), actor=ACTOR
    )
    assert result.status is ProofingStatus.REVIEW_REQUIRED
    assert getattr(result.assertion_validation, failed_check) is False
    assert f"assertion_{failed_check}_failed" in result.reason_codes


def test_forged_signature_and_garbage_assertions_never_verify(clock, events):
    for kind in ("wrong_key", "not-a-token", "a.b", "x"):
        provider, service = make(clock, [])
        ref = start(service, MockOutcome.PENDING).transaction_ref
        token = kind
        if kind == "wrong_key":
            attacker = MockIdentityProvider(clock=clock)
            attacker._open[ref] = provider._open[ref]
            token = attacker.issue_assertion(ref)
        result = service.validate_identity_assertion(ref, token, actor=ACTOR)
        assert result.status is ProofingStatus.REVIEW_REQUIRED
        assert not result.assertion_validation.valid
        assert result.assertion_validation.signature_valid is False


def test_expired_transaction_rejects_otherwise_valid_assertion(clock, events):
    provider, service = make(clock, events)
    ref = start(service, MockOutcome.PENDING).transaction_ref
    token = forged(provider, ref, exp=int((clock.now + timedelta(hours=2)).timestamp()))
    clock.advance(minutes=31)
    with pytest.raises(CaseError) as closed:
        service.validate_identity_assertion(ref, token, actor=ACTOR)
    assert closed.value.code == "transaction_closed"
    assert service.get_identity_verification_status(ref, actor=ACTOR).status is (
        ProofingStatus.EXPIRED
    )


def test_assertion_replay_is_rejected_but_same_assertion_is_idempotent(clock, events):
    provider, service = make(clock, events)
    ref = start(service, MockOutcome.PENDING).transaction_ref
    token = forged(provider, ref)
    first = service.validate_identity_assertion(ref, token, actor=ACTOR)
    assert first.status is ProofingStatus.VERIFIED
    assert service.validate_identity_assertion(ref, token, actor=ACTOR) == first

    other_ref = service.start_identity_verification(
        uuid4(), idempotency_key="idem-key-0002", actor=ACTOR
    ).transaction_ref
    with pytest.raises(CaseError) as replay:
        service.validate_identity_assertion(other_ref, token, actor=ACTOR)
    assert replay.value.code == "assertion_replay"


def test_verified_result_cannot_be_downgraded_or_overwritten(clock, events):
    provider, service = make(clock, events)
    ref = start(service, MockOutcome.PENDING).transaction_ref
    service.validate_identity_assertion(ref, forged(provider, ref), actor=ACTOR)
    with pytest.raises(CaseError):
        service.validate_identity_assertion(ref, forged(provider, ref, iat=1), actor=ACTOR)
    with pytest.raises(CaseError):
        service.cancel_identity_verification(ref, actor=ACTOR)
    assert service.get_identity_verification_status(ref, actor=ACTOR).status is (
        ProofingStatus.VERIFIED
    )


def test_provider_claiming_verified_without_assertion_is_not_verified(clock, events):
    provider, service = make(clock, events)
    ref = start(service).transaction_ref
    provider.poll = lambda _ref: ProviderPoll("verified", assertion=None)
    result = service.get_identity_verification_status(ref, actor=ACTOR)
    assert result.status is ProofingStatus.REVIEW_REQUIRED
    assert result.reason_codes == ["assertion_missing"]


def test_cancel_is_idempotent_and_blocks_later_assertions(clock, events):
    provider, service = make(clock, events)
    ref = start(service, MockOutcome.PENDING).transaction_ref
    token = forged(provider, ref)
    assert service.cancel_identity_verification(ref, actor=ACTOR).status is (
        ProofingStatus.CANCELLED
    )
    assert service.cancel_identity_verification(ref, actor=ACTOR).status is (
        ProofingStatus.CANCELLED
    )
    with pytest.raises(CaseError) as closed:
        service.validate_identity_assertion(ref, token, actor=ACTOR)
    assert closed.value.code == "transaction_closed"


def test_unknown_transaction_is_not_found(clock, events):
    _, service = make(clock, events)
    with pytest.raises(CaseError) as missing:
        service.get_identity_verification_status("idv_unknown", actor=ACTOR)
    assert missing.value.status == 404


def test_results_and_audit_contain_no_assertion_or_nonce(clock, events, caplog):
    provider, service = make(clock, events)
    caplog.set_level(logging.DEBUG)
    ref = start(service).transaction_ref
    result = poll(service, ref)
    serialized = result.model_dump_json() + "".join(e.model_dump_json() for e in events)
    assert provider._open[ref]["request"].nonce not in serialized
    assert caplog.text == ""
    with pytest.raises(ValidationError):
        type(result)(**{**result.model_dump(), "return_challenge_satisfied": True})
    assert all(e.actor == ACTOR and e.simulation for e in events)

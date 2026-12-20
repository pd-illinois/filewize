from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from filewize.errors import CaseError
from filewize.return_challenge import (
    ChallengeStatus,
    ReturnChallengeResult,
    ReturnChallengeService,
    normalize_token,
)

ACTOR = "verification-backend"
CASE = uuid4()
RETURN_REF = "return-synthetic-001"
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


@pytest.fixture
def service(clock, events):
    return ReturnChallengeService(clock=clock, audit=events.append)


def issue(service, *, case=CASE, ref=RETURN_REF, version=1, key=KEY):
    return service.create_return_challenge(
        case, return_ref=ref, evidence_version=version, idempotency_key=key, actor=ACTOR
    )


def verify(service, issued, token, *, case=CASE, ref=RETURN_REF, version=1):
    return service.verify_return_challenge(
        issued.result.challenge_id,
        case_id=case,
        return_ref=ref,
        evidence_version=version,
        token=token,
        actor=ACTOR,
    )


def wrong_token(issued):
    return "AAAA-AAAA-AAAA-AAAA" if issued.token != "AAAA-AAAA-AAAA-AAAA" else "BBBB-BBBB-BBBB-BBBB"


def error_code(call) -> str:
    with pytest.raises(CaseError) as raised:
        call()
    return raised.value.code


def test_issue_then_pass_with_correct_token(service, events):
    issued = issue(service)
    assert issued.result.status is ChallengeStatus.INCOMPLETE
    assert issued.result.attempts_remaining == 3
    assert issued.result.simulation is True
    result = verify(service, issued, issued.token)
    assert result.status is ChallengeStatus.PASSED
    assert result.satisfied is True
    assert [e.action for e in events] == ["return_challenge_issued", "return_challenge_passed"]


def test_token_is_normalized_for_typing_variants(service):
    issued = issue(service)
    typed = " " + issued.token.lower().replace("-", " ") + " "
    assert verify(service, issued, typed).status is ChallengeStatus.PASSED


def test_replay_after_pass_is_rejected_and_audited(service, clock, events):
    issued = issue(service)
    verify(service, issued, issued.token)
    clock.advance(seconds=5)
    assert error_code(lambda: verify(service, issued, issued.token)) == "challenge_already_used"
    assert events[-1].action == "return_challenge_replay_rejected"
    assert (
        service.get_return_challenge_status(
            issued.result.challenge_id, case_id=CASE, return_ref=RETURN_REF, actor=ACTOR
        ).status
        is ChallengeStatus.PASSED
    )


def test_wrong_token_consumes_attempt_then_locks_out(service, clock):
    issued = issue(service)
    first = verify(service, issued, wrong_token(issued))
    assert (first.status, first.attempts_remaining) == (ChallengeStatus.INCOMPLETE, 2)
    assert first.reason_codes == ["challenge_token_mismatch"]
    clock.advance(seconds=3)
    verify(service, issued, wrong_token(issued))
    clock.advance(seconds=3)
    last = verify(service, issued, wrong_token(issued))
    assert last.status is ChallengeStatus.FAILED
    assert last.reason_codes == ["challenge_token_mismatch", "attempt_limit_reached"]
    assert last.assisted_route_available is True
    clock.advance(seconds=3)
    # Even the correct token cannot pass once the attempts are exhausted.
    assert error_code(lambda: verify(service, issued, issued.token)) == "attempt_limit_reached"


def test_attempts_are_rate_limited_without_consuming(service, clock, events):
    issued = issue(service)
    verify(service, issued, wrong_token(issued))
    assert error_code(lambda: verify(service, issued, issued.token)) == "rate_limited"
    assert events[-1].action == "return_challenge_rate_limited"
    clock.advance(seconds=3)
    result = verify(service, issued, issued.token)
    assert result.status is ChallengeStatus.PASSED
    assert result.attempts_remaining == 1


@pytest.mark.parametrize("bad", ["", "short", "A" * 80, "1111-1111-1111-1111", None, 12345])
def test_malformed_tokens_do_not_consume_attempts(service, bad):
    issued = issue(service)
    assert error_code(lambda: verify(service, issued, bad)) == "invalid_challenge_token"
    status = service.get_return_challenge_status(
        issued.result.challenge_id, case_id=CASE, return_ref=RETURN_REF, actor=ACTOR
    )
    assert status.attempts_remaining == 3


def test_expired_challenge_cannot_pass(service, clock, events):
    issued = issue(service)
    clock.advance(minutes=31)
    assert error_code(lambda: verify(service, issued, issued.token)) == "challenge_expired"
    status = service.get_return_challenge_status(
        issued.result.challenge_id, case_id=CASE, return_ref=RETURN_REF, actor=ACTOR
    )
    assert status.status is ChallengeStatus.EXPIRED
    assert status.assisted_route_available is True
    assert "return_challenge_expired" in [e.action for e in events]


def test_binding_mismatch_looks_like_not_found_and_uses_no_attempt(service):
    issued = issue(service)
    assert (
        error_code(lambda: verify(service, issued, issued.token, case=uuid4()))
        == "challenge_not_found"
    )
    assert (
        error_code(lambda: verify(service, issued, issued.token, ref="another-return"))
        == "challenge_not_found"
    )
    unknown = type(issued)(result=issued.result.model_copy(update={"challenge_id": uuid4()}))
    assert error_code(lambda: verify(service, unknown, issued.token)) == "challenge_not_found"
    assert verify(service, issued, issued.token).status is ChallengeStatus.PASSED


def test_challenge_from_another_case_cannot_be_used(service):
    other_case = uuid4()
    mine = issue(service)
    theirs = issue(service, case=other_case, key="idem-key-0002")
    assert (
        error_code(lambda: verify(service, mine, theirs.token, case=other_case))
        == "challenge_not_found"
    )
    # Another case's token never validates mine either.
    assert verify(service, mine, theirs.token).status is ChallengeStatus.INCOMPLETE


def test_stale_evidence_version_invalidates_challenge(service):
    issued = issue(service, version=1)
    assert error_code(lambda: verify(service, issued, issued.token, version=2)) == (
        "stale_case_version"
    )
    status = service.get_return_challenge_status(
        issued.result.challenge_id, case_id=CASE, return_ref=RETURN_REF, actor=ACTOR
    )
    assert status.status is ChallengeStatus.CANCELLED
    assert status.reason_codes == ["evidence_version_changed"]
    assert status.assisted_route_available is False


def test_new_challenge_supersedes_outstanding_one(service):
    first = issue(service)
    second = issue(service, key="idem-key-0002")
    assert first.token != second.token
    assert error_code(lambda: verify(service, first, first.token)) == "challenge_not_active"
    assert verify(service, second, second.token).status is ChallengeStatus.PASSED


def test_issue_is_idempotent_and_never_returns_the_token_twice(service):
    first = issue(service)
    replay = issue(service)
    assert replay.result.challenge_id == first.result.challenge_id
    assert replay.token is None
    assert error_code(lambda: issue(service, ref="another-return")) == "idempotency_conflict"
    assert error_code(lambda: issue(service, key="short")) == "invalid_idempotency_key"


def test_cannot_reissue_after_pass_but_new_evidence_version_can(service):
    first = issue(service)
    verify(service, first, first.token)
    assert error_code(lambda: issue(service, key="idem-key-0002")) == (
        "return_challenge_already_passed"
    )
    fresh = issue(service, version=2, key="idem-key-0003")
    assert fresh.result.status is ChallengeStatus.INCOMPLETE


def test_issue_limit_per_case_and_return(service):
    for index in range(3):
        issue(service, key=f"idem-key-000{index}")
    assert error_code(lambda: issue(service, key="idem-key-0009")) == (
        "challenge_issue_limit_reached"
    )


@pytest.mark.parametrize(
    ("ref", "version"), [("bad ref!", 1), ("", 1), ("x" * 65, 1), (RETURN_REF, 0)]
)
def test_invalid_binding_is_rejected(service, ref, version):
    assert error_code(lambda: issue(service, ref=ref, version=version)) == (
        "invalid_challenge_binding"
    )


def test_assisted_route_stops_the_token_and_is_never_a_pass(service, events):
    issued = issue(service)
    result = service.request_assisted_verification(
        issued.result.challenge_id, case_id=CASE, return_ref=RETURN_REF, actor=ACTOR
    )
    assert result.status is ChallengeStatus.ASSISTED_REQUIRED
    assert result.satisfied is False
    assert error_code(lambda: verify(service, issued, issued.token)) == "challenge_not_active"
    again = service.request_assisted_verification(
        issued.result.challenge_id, case_id=CASE, return_ref=RETURN_REF, actor=ACTOR
    )
    assert again.status is ChallengeStatus.ASSISTED_REQUIRED
    assert [e.action for e in events].count("return_challenge_assisted_requested") == 1


def test_assisted_route_after_pass_is_rejected(service):
    issued = issue(service)
    verify(service, issued, issued.token)
    assert (
        error_code(
            lambda: service.request_assisted_verification(
                issued.result.challenge_id, case_id=CASE, return_ref=RETURN_REF, actor=ACTOR
            )
        )
        == "challenge_already_used"
    )


def test_cancel_is_idempotent_and_does_not_undo_a_pass(service):
    first = issue(service)
    args = {"case_id": CASE, "return_ref": RETURN_REF, "actor": ACTOR}
    cancelled = service.cancel_return_challenge(first.result.challenge_id, **args)
    assert cancelled.status is ChallengeStatus.CANCELLED
    assert service.cancel_return_challenge(first.result.challenge_id, **args).status is (
        ChallengeStatus.CANCELLED
    )
    second = issue(service, key="idem-key-0002")
    verify(service, second, second.token)
    assert service.cancel_return_challenge(second.result.challenge_id, **args).status is (
        ChallengeStatus.PASSED
    )


def test_secrets_never_appear_in_results_audit_or_repr(service, events):
    issued = issue(service)
    verify(service, issued, wrong_token(issued))
    stored = service._store.by_id[issued.result.challenge_id]
    exposed = [
        issued.result.model_dump_json(),
        *(event.model_dump_json() for event in events),
        repr(stored),
        repr(issued),
    ]
    plain = issued.token.replace("-", "")
    for text in exposed:
        assert plain not in text.upper()
        assert issued.token not in text
        assert stored.token_hash not in text
    assert set(ReturnChallengeResult.model_fields).isdisjoint({"token", "token_hash"})


def test_token_hash_is_keyed_and_tokens_are_high_entropy():
    first = ReturnChallengeService(hash_key=b"k" * 32)
    second = ReturnChallengeService(hash_key=b"z" * 32)
    cid = uuid4()
    assert first._hash(cid, "ABCDEFGHIJKLMNOP") != second._hash(cid, "ABCDEFGHIJKLMNOP")
    tokens = {issue(first, key=f"idem-key-{i:04d}", case=uuid4()).token for i in range(50)}
    assert len(tokens) == 50
    assert all(normalize_token(t) is not None for t in tokens)
    with pytest.raises(ValueError):
        ReturnChallengeService(hash_key=b"short")

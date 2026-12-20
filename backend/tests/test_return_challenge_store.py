from datetime import UTC, datetime, timedelta
from threading import Barrier, Thread
from uuid import uuid4

import pytest
from filewize.cases import Cases
from filewize.errors import CaseError
from filewize.release_store import CHALLENGE, ReleaseStore
from filewize.return_challenge import ChallengeStatus, ReturnChallengeService
from filewize.return_challenge_store import PostgresChallengeStore
from test_cases import filing

ACTOR = "verification-backend"
RETURN_REF = "return-synthetic-001"
KEY = "idem-key-0001"
HASH_KEY = b"k" * 32


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

    def __call__(self):
        # Strictly increasing so "latest" ordering never ties.
        self.now += timedelta(milliseconds=1)
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def case_id(database, principal):
    case, _ = Cases(database).submit(principal, filing(), uuid4())
    return case.case_id


def build(database, clock, **kwargs):
    return ReturnChallengeService(
        hash_key=HASH_KEY,
        clock=clock,
        store=PostgresChallengeStore(database, ReleaseStore(database, clock=clock)),
        **kwargs,
    )


@pytest.fixture
def service(database, clock):
    return build(database, clock)


def issue(service, case_id, *, ref=RETURN_REF, version=1, key=KEY):
    return service.create_return_challenge(
        case_id, return_ref=ref, evidence_version=version, idempotency_key=key, actor=ACTOR
    )


def verify(service, issued, token, case_id, *, ref=RETURN_REF, version=1):
    return service.verify_return_challenge(
        issued.result.challenge_id,
        case_id=case_id,
        return_ref=ref,
        evidence_version=version,
        token=token,
        actor=ACTOR,
    )


def wrong(issued):
    return "AAAA-AAAA-AAAA-AAAA" if issued.token != "AAAA-AAAA-AAAA-AAAA" else "BBBB-BBBB-BBBB-BBBB"


def code_of(call):
    with pytest.raises(CaseError) as raised:
        call()
    return raised.value.code


def audit_actions(database, case_id):
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT action FROM return_challenge_audit WHERE case_id=%s "
            "ORDER BY occurred_at, event_id",
            (case_id,),
        ).fetchall()
    return [row["action"] for row in rows]


def stored(database, challenge_id):
    with database.transaction() as connection:
        return connection.execute(
            "SELECT * FROM return_challenges WHERE challenge_id=%s", (challenge_id,)
        ).fetchone()


def test_issue_and_pass_persists_state_audit_and_an_agent_safe_result(
    database, service, clock, case_id
):
    issued = issue(service, case_id)
    assert verify(service, issued, issued.token, case_id).status is ChallengeStatus.PASSED

    row = stored(database, issued.result.challenge_id)
    assert row["status"] == "passed"
    assert issued.token not in str(dict(row))
    assert audit_actions(database, case_id) == [
        "return_challenge_issued",
        "return_challenge_passed",
    ]
    with database.transaction() as connection:
        latest = ReleaseStore.latest(connection, case_id, CHALLENGE)
        payloads = connection.execute(
            "SELECT payload::text AS text FROM verification_results WHERE case_id=%s", (case_id,)
        ).fetchall()
        audit = connection.execute(
            "SELECT * FROM return_challenge_audit WHERE case_id=%s", (case_id,)
        ).fetchall()
    assert latest.status is ChallengeStatus.PASSED
    assert len(payloads) == 2
    assert all(row["token_hash"] not in p["text"] for p in payloads)
    assert issued.token not in str([dict(r) for r in audit]) + str(payloads)


def test_a_second_replica_sees_the_same_state(database, clock, case_id):
    first, second = build(database, clock), build(database, clock)
    issued = issue(first, case_id)
    replay = issue(second, case_id)
    assert replay.result.challenge_id == issued.result.challenge_id
    assert replay.token is None
    wrong_try = verify(second, issued, wrong(issued), case_id)
    assert wrong_try.attempts_remaining == 2
    clock.advance(seconds=3)
    assert verify(first, issued, issued.token, case_id).status is ChallengeStatus.PASSED
    assert code_of(lambda: verify(second, issued, issued.token, case_id)) == (
        "challenge_already_used"
    )


def test_a_replica_with_another_hash_key_cannot_verify(database, clock, case_id):
    issued = issue(build(database, clock), case_id)
    other = ReturnChallengeService(
        hash_key=b"z" * 32,
        clock=clock,
        store=PostgresChallengeStore(database, ReleaseStore(database, clock=clock)),
    )
    clock.advance(seconds=3)
    result = verify(other, issued, issued.token, case_id)
    assert result.status is ChallengeStatus.INCOMPLETE
    assert result.reason_codes == ["challenge_token_mismatch"]


def test_binding_conflict_on_a_reused_key_is_refused(service, case_id):
    issue(service, case_id)
    assert code_of(lambda: issue(service, case_id, ref="return-synthetic-002")) == (
        "idempotency_conflict"
    )


def test_wrong_token_limit_locks_out_and_persists(database, service, clock, case_id):
    issued = issue(service, case_id)
    for _ in range(3):
        clock.advance(seconds=3)
        verify(service, issued, wrong(issued), case_id)
    row = stored(database, issued.result.challenge_id)
    assert (row["status"], row["attempts_used"]) == ("failed", 3)
    clock.advance(seconds=3)
    assert code_of(lambda: verify(service, issued, issued.token, case_id)) == (
        "attempt_limit_reached"
    )


def test_rate_limited_attempt_still_persists_its_audit(database, service, case_id):
    issued = issue(service, case_id)
    verify(service, issued, wrong(issued), case_id)
    assert code_of(lambda: verify(service, issued, wrong(issued), case_id)) == "rate_limited"
    assert "return_challenge_rate_limited" in audit_actions(database, case_id)


def test_expiry_is_persisted_even_though_the_call_is_refused(database, service, clock, case_id):
    issued = issue(service, case_id)
    clock.advance(minutes=31)
    assert code_of(lambda: verify(service, issued, issued.token, case_id)) == "challenge_expired"
    assert stored(database, issued.result.challenge_id)["status"] == "expired"
    assert "return_challenge_expired" in audit_actions(database, case_id)


def test_a_new_challenge_supersedes_the_open_one(database, service, case_id):
    first = issue(service, case_id, key="idem-key-0001")
    second = issue(service, case_id, key="idem-key-0002")
    assert stored(database, first.result.challenge_id)["status"] == "cancelled"
    assert stored(database, second.result.challenge_id)["status"] == "incomplete"
    assert code_of(lambda: verify(service, first, first.token, case_id)) == ("challenge_not_active")


def test_wrong_case_or_return_looks_like_not_found(database, service, principal, case_id):
    other_case, _ = Cases(database).submit(principal, filing(), uuid4())
    issued = issue(service, case_id)
    assert code_of(lambda: verify(service, issued, issued.token, other_case.case_id)) == (
        "challenge_not_found"
    )
    assert code_of(lambda: verify(service, issued, issued.token, case_id, ref="other-ref")) == (
        "challenge_not_found"
    )


def test_unknown_case_cannot_hold_a_challenge(service):
    assert code_of(lambda: issue(service, uuid4())) == "challenge_store_unavailable"


def test_stale_evidence_version_cancels_the_challenge(database, service, case_id):
    issued = issue(service, case_id)
    assert code_of(lambda: verify(service, issued, issued.token, case_id, version=2)) == (
        "stale_case_version"
    )
    assert stored(database, issued.result.challenge_id)["status"] == "cancelled"


def test_concurrent_issue_of_one_key_yields_one_challenge(database, clock, case_id):
    barrier = Barrier(4)
    outcomes = []

    def worker():
        replica = build(database, clock)
        barrier.wait()
        try:
            outcomes.append(issue(replica, case_id))
        except CaseError as exc:
            outcomes.append(exc)

    threads = [Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    issued = [o for o in outcomes if not isinstance(o, CaseError)]
    assert len(issued) == 4
    assert len({o.result.challenge_id for o in issued}) == 1
    assert sum(o.token is not None for o in issued) == 1
    with database.transaction() as connection:
        count = connection.execute(
            "SELECT count(*) AS n FROM return_challenges WHERE case_id=%s", (case_id,)
        ).fetchone()["n"]
    assert count == 1

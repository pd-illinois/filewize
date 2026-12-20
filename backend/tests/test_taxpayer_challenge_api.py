import logging
from uuid import uuid4

import pytest
from conftest import EXAMINER, OTHER_TAXPAYER
from fastapi.testclient import TestClient
from filewize.api import create_app
from filewize.auth import Principal
from filewize.cases import Cases
from filewize.release_store import ReleaseStore
from filewize.return_challenge import ReturnChallengeService
from filewize.return_challenge_store import PostgresChallengeStore
from pydantic import SecretStr
from test_cases import filing
from test_return_challenge_store import HASH_KEY, Clock


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def keyed_app(database, principal, clock):
    database.settings.return_challenge_hash_key = SecretStr("k" * 32)
    app = create_app(database.settings)
    app.dependency_overrides[app.state.authentication] = lambda: principal
    # A controllable clock keeps the attempt-interval limit from slowing the tests.
    app.state.challenges._service = ReturnChallengeService(
        hash_key=HASH_KEY,
        clock=clock,
        store=PostgresChallengeStore(database, ReleaseStore(database, clock=clock)),
    )
    return app


@pytest.fixture
def api(keyed_app):
    with TestClient(keyed_app) as test_client:
        yield test_client


@pytest.fixture
def case_id(database, principal):
    case, _ = Cases(database).submit(principal, filing(), uuid4())
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cases SET state='AwaitingTaxpayer' WHERE case_id=%s", (case.case_id,)
        )
    return str(case.case_id)


def base(case_id):
    return f"/api/v1/cases/{case_id}/return-challenges"


def issue(api, case_id, key=None):
    return api.post(base(case_id), headers={"Idempotency-Key": str(key or uuid4())})


def verify(api, case_id, challenge_id, token):
    return api.post(f"{base(case_id)}/{challenge_id}/verification", json={"token": token})


def test_issue_verify_and_status_succeed_for_the_owner(api, case_id, database, clock):
    issued = issue(api, case_id)
    assert issued.status_code == 201
    assert issued.headers["Cache-Control"] == "no-store"
    body = issued.json()
    challenge_id = body["challenge"]["challenge_id"]
    assert len(body["token"]) == 19

    clock.advance(seconds=5)
    passed = verify(api, case_id, challenge_id, body["token"])
    assert passed.status_code == 200
    assert passed.json()["status"] == "passed"
    assert "token" not in passed.json()

    status = api.get(f"{base(case_id)}/{challenge_id}")
    assert status.json()["status"] == "passed"
    with database.transaction() as connection:
        results = connection.execute(
            "SELECT count(*) AS n FROM verification_results WHERE case_id=%s", (case_id,)
        ).fetchone()["n"]
    assert results >= 1


def test_the_binding_comes_from_the_case_not_the_client(api, case_id, database):
    body = issue(api, case_id).json()
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT return_ref, evidence_version FROM return_challenges WHERE case_id=%s",
            (case_id,),
        ).fetchone()
        reference = connection.execute(
            "SELECT claim_reference FROM cases WHERE case_id=%s", (case_id,)
        ).fetchone()["claim_reference"]
    assert row["return_ref"] == reference
    assert body["challenge"]["status"] == "incomplete"
    extra = api.post(
        f"{base(case_id)}/{body['challenge']['challenge_id']}/verification",
        json={"token": body["token"], "return_ref": "someone-else", "evidence_version": 9},
    )
    assert extra.status_code == 422
    assert body["token"] not in extra.text


def test_replayed_issue_returns_no_second_token(api, case_id):
    key = uuid4()
    first = issue(api, case_id, key).json()
    replay = issue(api, case_id, key).json()
    assert replay["challenge"]["challenge_id"] == first["challenge"]["challenge_id"]
    assert replay["token"] is None


def test_used_code_cannot_be_replayed(api, case_id, clock):
    body = issue(api, case_id).json()
    clock.advance(seconds=5)
    challenge_id = body["challenge"]["challenge_id"]
    assert verify(api, case_id, challenge_id, body["token"]).status_code == 200
    clock.advance(seconds=5)
    replay = verify(api, case_id, challenge_id, body["token"])
    assert replay.status_code == 409
    assert replay.json()["error"]["code"] == "challenge_already_used"


def test_wrong_code_is_counted_and_limited(api, case_id, clock):
    body = issue(api, case_id).json()
    challenge_id = body["challenge"]["challenge_id"]
    other = (
        "AAAA-AAAA-AAAA-AAAA" if body["token"] != "AAAA-AAAA-AAAA-AAAA" else "BBBB-BBBB-BBBB-BBBB"
    )
    seen = []
    for _ in range(4):
        clock.advance(seconds=5)
        seen.append(verify(api, case_id, challenge_id, other))
    assert seen[0].json()["attempts_remaining"] == 2
    assert seen[-1].status_code == 409
    assert seen[-1].json()["error"]["code"] == "attempt_limit_reached"


def test_malformed_code_is_rejected_without_echo(api, case_id):
    challenge_id = issue(api, case_id).json()["challenge"]["challenge_id"]
    response = verify(api, case_id, challenge_id, "not a code!")
    assert response.status_code == 422
    assert "not a code" not in response.text


class FakeDelivery:
    channel = "email"
    destination = "a***@example.test"

    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def send(self, token, ttl_minutes):
        self.sent.append((token, ttl_minutes))
        return self.ok


def test_mailed_code_is_not_returned_to_the_browser(keyed_app, api, case_id, clock):
    delivery = keyed_app.state.challenges._delivery = FakeDelivery()
    response = issue(api, case_id)
    body = response.json()
    assert response.status_code == 201
    assert body["token"] is None
    assert body["delivery"] == {"channel": "email", "destination": "a***@example.test"}
    code, minutes = delivery.sent[0]
    assert minutes == 30 and code not in response.text

    clock.advance(seconds=5)
    passed = verify(api, case_id, body["challenge"]["challenge_id"], code)
    assert passed.json()["status"] == "passed"


def test_failed_delivery_cancels_the_challenge_and_fails_closed(keyed_app, api, case_id):
    delivery = keyed_app.state.challenges._delivery = FakeDelivery(ok=False)
    response = issue(api, case_id)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "challenge_delivery_failed"
    assert delivery.sent[0][0] not in response.text
    latest = api.get(f"{base(case_id)}/latest").json()
    assert latest["status"] == "cancelled"
    assert latest["reason_codes"] == ["cancelled_by_backend"]


def test_missing_hash_key_fails_closed(database, principal, case_id):
    database.settings.return_challenge_hash_key = None
    app = create_app(database.settings)
    app.dependency_overrides[app.state.authentication] = lambda: principal
    with TestClient(app) as client:
        response = issue(client, case_id)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "return_challenge_unavailable"


def test_only_the_owning_taxpayer_can_use_challenges(keyed_app, api, case_id):
    body = issue(api, case_id).json()
    challenge_id = body["challenge"]["challenge_id"]

    keyed_app.dependency_overrides[keyed_app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Taxpayer"})
    )
    assert issue(api, case_id).status_code == 404
    assert verify(api, case_id, challenge_id, body["token"]).status_code == 404
    assert api.get(f"{base(case_id)}/{challenge_id}").status_code == 404
    assert api.post(f"{base(case_id)}/{challenge_id}/assisted").status_code == 404

    keyed_app.dependency_overrides[keyed_app.state.authentication] = lambda: Principal(
        EXAMINER, frozenset({"Examiner"})
    )
    for response in (
        issue(api, case_id),
        verify(api, case_id, challenge_id, body["token"]),
        api.get(f"{base(case_id)}/{challenge_id}"),
        api.post(f"{base(case_id)}/{challenge_id}/assisted"),
    ):
        assert response.status_code == 403


def test_challenge_is_not_issued_for_a_case_that_does_not_need_it(api, case_id, database):
    with database.transaction() as connection:
        connection.execute("UPDATE cases SET state='HoldReleased' WHERE case_id=%s", (case_id,))
    response = issue(api, case_id)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "return_challenge_not_applicable"


def test_challenge_is_issued_while_fraud_scoring_is_still_running(api, case_id, database):
    for state in ("Submitted", "Assessing"):
        with database.transaction() as connection:
            connection.execute("UPDATE cases SET state=%s WHERE case_id=%s", (state, case_id))
        assert issue(api, case_id).status_code == 201


def test_new_evidence_makes_the_code_stale(api, case_id, database, clock):
    body = issue(api, case_id).json()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cases SET inputs = jsonb_set(inputs, '{evidence}', '2') WHERE case_id=%s",
            (case_id,),
        )
    clock.advance(seconds=5)
    response = verify(api, case_id, body["challenge"]["challenge_id"], body["token"])
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "stale_case_version"


def test_latest_challenge_survives_a_reload_without_the_code(api, case_id, clock):
    missing = api.get(f"{base(case_id)}/latest")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "challenge_not_found"

    first = issue(api, case_id).json()
    clock.advance(seconds=1)
    second = issue(api, case_id).json()
    latest = api.get(f"{base(case_id)}/latest")
    assert latest.status_code == 200
    assert latest.json()["challenge_id"] == second["challenge"]["challenge_id"]
    assert latest.json()["status"] == "incomplete"
    assert first["token"] not in latest.text and second["token"] not in latest.text
    clock.advance(minutes=31)
    assert api.get(f"{base(case_id)}/latest").json()["status"] == "expired"


def test_latest_challenge_is_owner_only(keyed_app, api, case_id):
    issue(api, case_id)
    keyed_app.dependency_overrides[keyed_app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Taxpayer"})
    )
    assert api.get(f"{base(case_id)}/latest").status_code == 404
    keyed_app.dependency_overrides[keyed_app.state.authentication] = lambda: Principal(
        EXAMINER, frozenset({"Examiner"})
    )
    assert api.get(f"{base(case_id)}/latest").status_code == 403


def test_assisted_route_is_available_and_is_not_a_finding(api, case_id):
    challenge_id = issue(api, case_id).json()["challenge"]["challenge_id"]
    response = api.post(f"{base(case_id)}/{challenge_id}/assisted")
    assert response.status_code == 200
    assert response.json()["status"] == "assisted_required"


def test_the_code_never_reaches_logs_or_audit(api, case_id, database, clock, caplog):
    caplog.set_level(logging.DEBUG)
    body = issue(api, case_id).json()
    clock.advance(seconds=5)
    verify(api, case_id, body["challenge"]["challenge_id"], body["token"])
    plain = body["token"]
    compact = plain.replace("-", "")
    assert plain not in caplog.text and compact not in caplog.text
    with database.transaction() as connection:
        stored = connection.execute(
            "SELECT (SELECT string_agg(t::text, ' ') FROM return_challenge_audit t) AS audit, "
            "(SELECT string_agg(t::text, ' ') FROM return_challenges t) AS challenges, "
            "(SELECT string_agg(t::text, ' ') FROM verification_results t) AS results"
        ).fetchone()
    for text in stored.values():
        assert plain not in text and compact not in text

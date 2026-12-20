import json
from uuid import uuid4

import pytest
from conftest import EXAMINER, OTHER_TAXPAYER
from fastapi.testclient import TestClient
from filewize.api import create_app
from filewize.auth import Principal
from filewize.cases import Cases
from filewize.representatives import ATTESTATION_VERSION
from pydantic import SecretStr
from test_cases import filing
from test_return_challenge_store import Clock

PREPARER = {"preparer_name": "Synthetic Preparer", "credential_ref": "P-0123456"}


@pytest.fixture
def clock():
    return Clock()


def make_app(database, principal, clock, *, keyed=True):
    database.settings.return_challenge_hash_key = SecretStr("k" * 32) if keyed else None
    app = create_app(database.settings)
    app.dependency_overrides[app.state.authentication] = lambda: principal
    app.state.representatives._clock = clock
    return app


@pytest.fixture
def api(database, principal, clock):
    with TestClient(make_app(database, principal, clock)) as client:
        yield client


@pytest.fixture
def case_id(database, principal):
    case, _ = Cases(database).submit(principal, filing(), uuid4())
    return str(case.case_id)


def issue(api):
    return api.post("/api/v1/representative-authorizations")


def record(api, case_id, code=None, **overrides):
    body = {
        **PREPARER,
        "attestation_accepted": True,
        "attestation_version": ATTESTATION_VERSION,
        **overrides,
    }
    if code is not None:
        body["authorization_code"] = code
    return api.post(f"/api/v1/cases/{case_id}/representative", json=body)


def audit_actions(database):
    with database.transaction() as connection:
        return [
            row["action"]
            for row in connection.execute(
                "SELECT action FROM representative_audit ORDER BY occurred_at, event_id"
            ).fetchall()
        ]


def test_issued_code_is_returned_once_and_never_stored_in_plaintext(api, database):
    issued = issue(api)
    assert issued.status_code == 201
    assert issued.headers["Cache-Control"] == "no-store"
    code = issued.json()["code"]
    assert len(code) == 19
    with database.transaction() as connection:
        stored = json.dumps(
            connection.execute("SELECT * FROM representative_authorizations").fetchall(),
            default=str,
        )
        audit = json.dumps(
            connection.execute("SELECT * FROM representative_audit").fetchall(), default=str
        )
    assert code not in stored and code.replace("-", "") not in stored
    assert code not in audit and code.replace("-", "") not in audit


def test_valid_code_makes_the_filing_taxpayer_authorized(api, case_id, database):
    code = issue(api).json()["code"]
    done = record(api, case_id, code)
    assert done.status_code == 200
    body = done.json()
    assert body["route"] == "taxpayer_authorized"
    assert body["code_result"] == "accepted"
    assert body["requires_examiner_review"] is True
    assert code not in done.text
    assert audit_actions(database) == [
        "authorization_issued",
        "authorization_code_redeemed",
        "representative_recorded",
    ]
    # Repeating the call is idempotent and does not need the (now consumed) code.
    again = record(api, case_id, code)
    assert again.status_code == 200 and again.json()["route"] == "taxpayer_authorized"
    assert api.get(f"/api/v1/cases/{case_id}/representative").json()["route"] == (
        "taxpayer_authorized"
    )


def test_attestation_alone_is_recorded_as_attested_only(api, case_id):
    body = record(api, case_id).json()
    assert body["route"] == "attested_only"
    assert body["code_result"] == "not_provided"


def test_wrong_code_never_fails_filing_and_locks_after_three_attempts(api, case_id, database):
    issue(api)
    first = record(api, case_id, "AAAA-AAAA-AAAA-AAAA")
    assert first.status_code == 200
    assert first.json()["route"] == "attested_only"
    assert first.json()["code_result"] == "invalid"
    assert first.json()["code_attempts_remaining"] == 2
    record(api, case_id, "AAAA-AAAA-AAAA-AAAA")
    third = record(api, case_id, "AAAA-AAAA-AAAA-AAAA").json()
    assert third["code_result"] == "locked" and third["code_attempts_remaining"] == 0
    assert record(api, case_id, "AAAA-AAAA-AAAA-AAAA").json()["code_result"] == "locked"
    assert "authorization_code_rejected" in audit_actions(database)


def test_attested_only_upgrades_when_a_valid_code_is_later_redeemed(api, case_id):
    code = issue(api).json()["code"]
    assert record(api, case_id, "AAAA-AAAA-AAAA-AAAA").json()["route"] == "attested_only"
    upgraded = record(api, case_id, code).json()
    assert upgraded["route"] == "taxpayer_authorized"
    assert upgraded["code_result"] == "accepted"


def test_expired_code_is_not_accepted(api, case_id, clock):
    code = issue(api).json()["code"]
    clock.advance(minutes=61)
    result = record(api, case_id, code).json()
    assert result["route"] == "attested_only"
    assert result["code_result"] == "expired"


def test_code_is_single_use_across_cases(api, database, principal, case_id):
    code = issue(api).json()["code"]
    assert record(api, case_id, code).json()["route"] == "taxpayer_authorized"
    other, _ = Cases(database).submit(principal, filing(), uuid4())
    replay = record(api, str(other.case_id), code).json()
    assert replay["route"] == "attested_only"
    assert replay["code_result"] == "unavailable"
    assert "authorization_code_replayed" in audit_actions(database)


def test_new_code_supersedes_the_previous_one(api, case_id):
    old = issue(api).json()["code"]
    new = issue(api).json()["code"]
    assert record(api, case_id, old).json()["code_result"] == "invalid"
    assert record(api, case_id, new).json()["route"] == "taxpayer_authorized"


def test_issue_limit_is_enforced(api):
    for _ in range(5):
        assert issue(api).status_code == 201
    refused = issue(api)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "authorization_issue_limit_reached"


def test_different_preparer_for_the_same_case_is_refused(api, case_id):
    assert record(api, case_id).status_code == 200
    changed = record(api, case_id, preparer_name="Someone Else")
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "representative_already_recorded"


@pytest.mark.parametrize(
    "overrides",
    [
        {"attestation_accepted": False},
        {"credential_ref": "x y"},
        {"credential_ref": "abc"},
        {"preparer_name": "   "},
        {"preparer_name": "x" * 81},
        {"unexpected": 1},
    ],
)
def test_malformed_requests_are_rejected(api, case_id, overrides):
    assert record(api, case_id, **overrides).status_code == 422


def test_stale_attestation_version_is_refused(api, case_id):
    stale = record(api, case_id, attestation_version="preparer-2020-01")
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "attestation_version_mismatch"


def test_only_the_owning_taxpayer_can_record_or_read(database, principal, clock, case_id):
    record_body = {
        **PREPARER,
        "attestation_accepted": True,
        "attestation_version": ATTESTATION_VERSION,
    }
    stranger = Principal(OTHER_TAXPAYER, frozenset({"Taxpayer"}))
    with TestClient(make_app(database, stranger, clock)) as client:
        assert (
            client.post(f"/api/v1/cases/{case_id}/representative", json=record_body).status_code
            == 404
        )
        assert client.get(f"/api/v1/cases/{case_id}/representative").status_code == 404
    examiner = Principal(EXAMINER, frozenset({"Examiner"}))
    with TestClient(make_app(database, examiner, clock)) as client:
        assert (
            client.post(f"/api/v1/cases/{case_id}/representative", json=record_body).status_code
            == 403
        )
        assert client.post("/api/v1/representative-authorizations").status_code == 403


def test_status_is_404_before_a_representative_is_recorded(api, case_id):
    assert api.get(f"/api/v1/cases/{case_id}/representative").status_code == 404


def test_without_the_hash_key_codes_fail_closed_but_attestation_still_routes_to_review(
    database, principal, clock, case_id
):
    with TestClient(make_app(database, principal, clock, keyed=False)) as client:
        refused = client.post("/api/v1/representative-authorizations")
        assert refused.status_code == 503
        done = record(client, case_id, "AAAA-AAAA-AAAA-AAAA").json()
        assert done["route"] == "attested_only"
        assert done["code_result"] == "unavailable"


def test_representative_filing_is_an_outstanding_requirement_never_identity_proof(
    api, case_id, database
):
    record(api, case_id)
    with database.transaction() as connection:
        route = connection.execute(
            "SELECT route FROM case_representatives WHERE case_id=%s", (case_id,)
        ).fetchone()["route"]
        proofs = connection.execute(
            "SELECT count(*) AS n FROM verification_results WHERE case_id=%s", (case_id,)
        ).fetchone()["n"]
    assert route == "attested_only"
    assert proofs == 0
    assert audit_actions(database) == ["representative_recorded"]

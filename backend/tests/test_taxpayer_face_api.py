from uuid import uuid4

import pytest
from conftest import EXAMINER, OTHER_TAXPAYER
from fastapi.testclient import TestClient
from filewize.api import create_app
from filewize.auth import Principal
from filewize.cases import Cases
from filewize.release_store import IDENTITY, ReleaseStore
from test_cases import filing
from test_face_proofing import REFERENCE, SECRET_TOKEN, Clock, FakeFace, build


@pytest.fixture
def face():
    return FakeFace()


@pytest.fixture
def faced_app(database, principal, face):
    clock = Clock()
    app = create_app(database.settings)
    app.dependency_overrides[app.state.authentication] = lambda: principal
    app.state.face._service = build(database, clock, face, reference=lambda: REFERENCE)
    return app


@pytest.fixture
def api(faced_app):
    with TestClient(faced_app) as test_client:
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
    return f"/api/v1/cases/{case_id}/face-liveness"


def consent(api, case_id, version="face-demo-v1"):
    return api.post(base(case_id) + "/consent", json={"accepted": True, "consent_version": version})


def test_consent_start_and_status_succeed_for_the_owner(api, case_id, face, database):
    assert consent(api, case_id).status_code == 204
    started = api.post(base(case_id))
    assert started.status_code == 201
    assert started.headers["Cache-Control"] == "no-store"
    body = started.json()
    assert body["auth_token"] == SECRET_TOKEN

    pending = api.get(f"{base(case_id)}/{body['transaction_ref']}")
    assert pending.json()["status"] == "pending"
    assert SECRET_TOKEN not in pending.text and body["session_id"] not in pending.text

    face.finish(body["session_id"])
    done = api.get(f"{base(case_id)}/{body['transaction_ref']}")
    assert done.status_code == 200
    assert done.json()["status"] == "verified"
    assert done.json()["attempts_remaining"] == 2
    with database.transaction() as connection:
        latest = ReleaseStore.latest(connection, case_id, IDENTITY)
    assert latest.status.value == "verified"


def test_start_without_consent_is_refused(api, case_id):
    response = api.post(base(case_id))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "biometric_consent_required"


def test_consent_must_be_explicit_and_current(api, case_id):
    assert (
        api.post(
            base(case_id) + "/consent", json={"accepted": False, "consent_version": "face-demo-v1"}
        ).status_code
        == 422
    )
    stale = consent(api, case_id, "face-demo-v0")
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "consent_version_mismatch"


def test_availability_reflects_configuration(database, principal, api):
    assert api.get("/api/v1/face-liveness/availability").json()["available"] is True
    app = create_app(database.settings)
    app.dependency_overrides[app.state.authentication] = lambda: principal
    with TestClient(app) as unconfigured:
        assert unconfigured.get("/api/v1/face-liveness/availability").json() == {
            "available": False,
            "consent_version": "face-demo-v1",
            "assurance_label": "liveness_match_demo",
        }


def test_unconfigured_deployment_fails_closed(database, principal, case_id):
    app = create_app(database.settings)
    app.dependency_overrides[app.state.authentication] = lambda: principal
    with TestClient(app) as client:
        assert consent(client, case_id).status_code == 503
        response = client.post(base(case_id))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "face_liveness_unavailable"


def test_only_the_owning_taxpayer_can_use_face_liveness(faced_app, api, case_id):
    consent(api, case_id)
    ref = api.post(base(case_id)).json()["transaction_ref"]

    faced_app.dependency_overrides[faced_app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Taxpayer"})
    )
    assert consent(api, case_id).status_code == 404
    assert api.post(base(case_id)).status_code == 404
    assert api.get(f"{base(case_id)}/{ref}").status_code == 404

    faced_app.dependency_overrides[faced_app.state.authentication] = lambda: Principal(
        EXAMINER, frozenset({"Examiner"})
    )
    for response in (
        consent(api, case_id),
        api.post(base(case_id)),
        api.get(f"{base(case_id)}/{ref}"),
        api.get("/api/v1/face-liveness/availability"),
    ):
        assert response.status_code == 403


def test_not_offered_for_a_case_that_does_not_need_it(api, case_id, database):
    with database.transaction() as connection:
        connection.execute("UPDATE cases SET state='HoldReleased' WHERE case_id=%s", (case_id,))
    response = api.post(base(case_id))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "face_liveness_not_applicable"


def test_malformed_transaction_reference_is_rejected(api, case_id):
    assert api.get(f"{base(case_id)}/not-a-ref").status_code == 422

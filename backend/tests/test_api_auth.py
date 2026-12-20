from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from conftest import TAXPAYER
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from filewize.api import create_app
from filewize.auth import EntraAuthentication
from filewize.config import Settings
from filewize.contracts import Filing, ProgressResult
from filewize.errors import CaseError
from jwt.exceptions import PyJWKClientConnectionError
from pydantic import ValidationError
from test_cases import progress, submitted


def test_http_submission_retry_and_no_unrestricted_detail(client, required_documents):
    filing = Filing(
        synthetic_reference="SYN-PORTAL-001",
        tax_year=2025,
        requested_refund_cents=50000,
        documents=required_documents,
    )
    headers = {"Idempotency-Key": str(uuid4())}
    first = client.post("/api/v1/cases", json=filing.model_dump(mode="json"), headers=headers)
    assert first.status_code == 201
    replay = client.post("/api/v1/cases", json=filing.model_dump(mode="json"), headers=headers)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert client.get("/api/v1/cases").json() == [first.json()]
    assert client.get(f"/api/v1/cases/{first.json()['case_id']}").json() == first.json()
    assert client.get(f"/api/v1/examiner/cases/{first.json()['case_id']}").status_code == 403
    assert client.post("/api/v1/results", json={}).status_code == 404


def test_no_missing_identity_success_and_readiness_is_honest():
    app = create_app(
        Settings(
            _env_file=None,
            database_url=None,
            tenant_id=None,
            api_client_id=None,
            servicebus_namespace=None,
        )
    )
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        response = client.get("/health/ready")
        assert response.status_code == 503
        assert response.json()["agents"] == "deployment_pending"
        assert response.json()["messaging"] == "not_configured"
        assert client.get("/api/v1/cases").json()["error"]["code"] == "identity_not_configured"


def test_readiness_requires_all_unchanged_migrations(database):
    settings = database.settings.model_copy(update={"tenant_id": uuid4(), "api_client_id": uuid4()})
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/health/ready").json()["database"] == "ready"
        with database.transaction() as connection:
            migration = connection.execute(
                "DELETE FROM schema_migrations WHERE name=%s RETURNING name,sha256",
                ("010_agent_delivery.sql",),
            ).fetchone()
        try:
            response = client.get("/health/ready")
            assert response.status_code == 503
            assert response.json()["database"] == "migration_pending"
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO schema_migrations VALUES (%s,%s)",
                    (migration["name"], "mismatched-checksum"),
                )
            response = client.get("/health/ready")
            assert response.status_code == 503
            assert response.json()["database"] == "migration_mismatch"
        finally:
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO schema_migrations VALUES (%s,%s) "
                    "ON CONFLICT(name) DO UPDATE SET sha256=EXCLUDED.sha256",
                    (migration["name"], migration["sha256"]),
                )


def test_invalid_input_never_echoes_submitted_sensitive_fields(client):
    body = {
        "synthetic_reference": "NOT-A-SYNTHETIC-REFERENCE",
        "tax_year": 2025,
        "requested_refund_cents": 10,
        "ssn": "DO-NOT-ECHO",
    }
    response = client.post(
        "/api/v1/cases",
        json=body,
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 422
    assert response.json() == {"error": {"code": "invalid_request"}}
    assert "DO-NOT-ECHO" not in response.text
    schema = client.get("/openapi.json").json()
    error_schema = schema["paths"]["/api/v1/cases"]["post"]["responses"]["422"]
    assert error_schema["content"]["application/json"]["schema"]["$ref"].endswith("/ErrorResponse")


def test_contract_rejects_bad_audience_version_and_payment_state(database, principal):
    _, command = submitted(database, principal)
    body = progress(command).model_dump(mode="json")
    for changed in [
        {"schema_version": "2"},
        {"audience": "taxpayer"},
        {"state": "RefundPaid"},
        {"kind": "refund.pay.v1"},
        {"extra": "untrusted"},
    ]:
        with pytest.raises(ValidationError):
            ProgressResult.model_validate(body | changed)


@pytest.fixture
def signed_auth(monkeypatch):
    tenant, client_id = uuid4(), uuid4()
    settings = Settings(_env_file=None, tenant_id=tenant, api_client_id=client_id)
    auth = EntraAuthentication(settings)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        auth.keys,
        "get_signing_key_from_jwt",
        lambda _token: SimpleNamespace(key=private.public_key()),
    )
    now = datetime.now(UTC)
    claims = {
        "oid": str(TAXPAYER),
        "tid": str(tenant),
        "aud": str(client_id),
        "iss": f"https://login.microsoftonline.com/{tenant}/v2.0",
        "iat": now,
        "nbf": now,
        "exp": now + timedelta(minutes=5),
        "roles": ["Taxpayer"],
        "scp": "Cases.Access",
    }

    def credentials(changes=None):
        token = jwt.encode(claims | (changes or {}), private, algorithm="RS256")
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    return auth, credentials


def test_entra_signature_and_subject_are_validated(signed_auth):
    auth, credentials = signed_auth
    principal = auth(credentials())
    assert principal.subject == TAXPAYER and principal.roles == frozenset({"Taxpayer"})
    with pytest.raises(CaseError, match="authentication_required"):
        auth(None)


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": "wrong"},
        {"iss": "wrong"},
        {"tid": str(uuid4())},
        {"exp": datetime.now(UTC) - timedelta(days=1)},
        {"roles": "Taxpayer"},
        {"oid": "not-a-uuid"},
        {"scp": "Unrelated.Scope"},
    ],
)
def test_entra_wrong_authority_expiry_and_role_claims_denied(signed_auth, changes):
    auth, credentials = signed_auth
    with pytest.raises(CaseError):
        auth(credentials(changes))


def test_identity_outage_is_not_invalid_credentials_or_anonymous_success(signed_auth, monkeypatch):
    auth, credentials = signed_auth

    def outage(_token):
        raise PyJWKClientConnectionError("injected identity outage")

    monkeypatch.setattr(auth.keys, "get_signing_key_from_jwt", outage)
    with pytest.raises(CaseError, match="identity_provider_unavailable"):
        auth(credentials())

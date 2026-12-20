import os
import sys
from datetime import UTC, datetime
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from filewize.api import create_app
from filewize.auth import Principal
from filewize.config import Settings
from filewize.db import Database

TAXPAYER = UUID("10000000-0000-4000-8000-000000000001")
OTHER_TAXPAYER = UUID("10000000-0000-4000-8000-000000000002")
EXAMINER = UUID("20000000-0000-4000-8000-000000000001")
OTHER_EXAMINER = UUID("20000000-0000-4000-8000-000000000002")
sys.dont_write_bytecode = True


@pytest.fixture
def database():
    url = os.environ.get("FILEWIZE_TEST_DATABASE_URL")
    if not url:
        pytest.fail("A disposable PostgreSQL database is required. Run npm run test:postgres.")
    settings = Settings(
        _env_file=None,
        database_url=url,
        examiner_id=EXAMINER,
        tenant_id=None,
        api_client_id=None,
    )
    db = Database(settings)
    db.migrate()
    with db.transaction() as connection:
        connection.execute("TRUNCATE cases, agent_admission_failures, document_reviews CASCADE")
        connection.execute("TRUNCATE return_challenge_audit, face_proofing_audit")
        connection.execute("TRUNCATE examiner_package_audit, examiner_decision_audit")
        connection.execute("TRUNCATE representative_audit, representative_authorizations")
        connection.execute("TRUNCATE examiner_roster")
        connection.execute("TRUNCATE synthetic_taxpayer_profiles CASCADE")
        connection.execute("UPDATE examiner_assignment_cursor SET position=0")
        connection.execute(
            "INSERT INTO examiner_roster VALUES (%s,%s,true,'entra_role_assignment')",
            (EXAMINER, datetime.now(UTC)),
        )
    return db


@pytest.fixture
def principal():
    return Principal(TAXPAYER, frozenset({"Taxpayer"}))


@pytest.fixture
def client(database, principal):
    app = create_app(database.settings)
    app.dependency_overrides[app.state.authentication] = lambda: principal
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def sample_quarantine(database, monkeypatch):
    from filewize.azure_adapters import BlobQuarantine

    database.settings.blob_account_url = "https://synthetic.blob.core.windows.net"
    database.settings.quarantine_container = "quarantine"
    uploaded = {}

    def store(_self, taxpayer_id, document_id, kind, content, content_type, digest):
        uploaded[document_id] = (taxpayer_id, kind, content, content_type, digest)

    monkeypatch.setattr(BlobQuarantine, "upload_document", store)
    return uploaded


@pytest.fixture
def required_documents(client, sample_quarantine):
    from uuid import uuid4

    references = []
    for kind in ("w2", "pa40", "driver_license"):
        response = client.post(
            f"/api/v1/documents/{kind}",
            content=b"%PDF-1.7\nsynthetic-only",
            headers={"Idempotency-Key": str(uuid4()), "Content-Type": "application/pdf"},
        )
        assert response.status_code == 201
        references.append(response.json()["document_id"])
    return references

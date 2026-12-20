from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from conftest import EXAMINER
from filewize.auth import Principal
from psycopg.types.json import Jsonb

PDF = b"%PDF-1.7\nsynthetic-only"


def license_analysis():
    def field(value, confidence=0.95, kind="valueString"):
        return {kind: value, "content": value, "confidence": confidence}

    return {
        "documents": [
            {
                "docType": "idDocument.driverLicense",
                "fields": {
                    "FirstName": field("Sample"),
                    "LastName": field("Person"),
                    "DateOfBirth": field("1980-01-02", kind="valueDate"),
                    "DateOfExpiration": field("2030-05-06", kind="valueDate"),
                    "DocumentNumber": field("99 999 999"),
                    "Address": field("1 Test Street, Harrisburg, PA 17101"),
                },
            }
        ]
    }


def submit_case_with_documents(client, required_documents):
    response = client.post(
        "/api/v1/cases",
        json={
            "synthetic_reference": "SYN-EXTRACT-001",
            "tax_year": 2025,
            "requested_refund_cents": 120000,
            "documents": required_documents,
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201
    return response.json()["case_id"]


def write_confirmed_identity(database, case_id, date_of_birth=None):
    with database.transaction() as connection:
        filing = connection.execute(
            "SELECT filing FROM cases WHERE case_id = %s", (case_id,)
        ).fetchone()["filing"]
        filing["confirmed_information"] = {
            "full_name": "Sample Person",
            "address": "1 Test Street Harrisburg PA 17101",
            "total_income_cents": 7200000,
            "state_refund_cents": 120000,
            "tax_year": 2025,
            **({"date_of_birth": date_of_birth} if date_of_birth else {}),
        }
        connection.execute(
            "UPDATE cases SET filing = %s WHERE case_id = %s",
            (Jsonb(filing), case_id),
        )


@pytest.fixture
def extraction_setup(database, client, monkeypatch):
    import filewize.api as api

    database.settings.document_intelligence_endpoint = "https://demo.cognitiveservices.azure.com"
    database.settings.exchange_account_url = "https://demo.blob.core.windows.net"
    database.settings.blob_account_url = "https://demo.blob.core.windows.net"
    database.settings.quarantine_container = "quarantine"

    store = {}

    class FakeStore:
        def get(self, kind, reference):
            payload = store.get((kind, reference))
            if payload is None:
                from azure.core.exceptions import ResourceNotFoundError

                raise ResourceNotFoundError("missing")
            return payload

        def put(self, kind, reference, value):
            store[(kind, reference)] = value
            return "digest"

    @contextmanager
    def fake_protected_store(_settings):
        yield FakeStore()

    monkeypatch.setattr(api, "protected_store", fake_protected_store)
    monkeypatch.setattr(api.BlobQuarantine, "read_document", lambda _self, _row: PDF)
    return store


def test_extraction_endpoint_uses_new_container_cache_and_audits_each_run(
    client, database, required_documents, extraction_setup, monkeypatch
):
    import filewize.api as api

    class Analyzer:
        calls = 0

        def __init__(self, _endpoint):
            pass

        def analyze(self, content, content_type):
            assert content == PDF and content_type == "application/pdf"
            Analyzer.calls += 1
            return license_analysis()

    monkeypatch.setattr(api, "DocumentIntelligenceIdAnalyzer", Analyzer)

    case_id = submit_case_with_documents(client, required_documents)
    write_confirmed_identity(database, case_id)
    driver_document_id = required_documents[2]
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        EXAMINER, frozenset({"Examiner"})
    )

    first = client.post(f"/api/v1/cases/{case_id}/documents/{driver_document_id}/extraction")
    second = client.post(f"/api/v1/cases/{case_id}/documents/{driver_document_id}/extraction")
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["result_id"] == second.json()["result_id"]
    assert Analyzer.calls == 1
    assert first.json()["review_recommendation"] == "examiner_review"
    assert "date_of_birth_not_compared" in first.json()["reason_codes"]
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT count(*) AS n FROM case_events WHERE case_id=%s AND code=%s",
            (case_id, "document.extraction_completed"),
        ).fetchone()
    assert rows["n"] == 2


@pytest.mark.parametrize(
    ("portal_dob", "present"),
    [("1980-01-02", None), ("1975-07-08", "date_of_birth_mismatch")],
)
def test_extraction_compares_portal_date_of_birth_without_returning_it(
    client, database, required_documents, extraction_setup, monkeypatch, portal_dob, present
):
    import filewize.api as api

    class Analyzer:
        def __init__(self, _endpoint):
            pass

        def analyze(self, _content, _content_type):
            return license_analysis()

    monkeypatch.setattr(api, "DocumentIntelligenceIdAnalyzer", Analyzer)
    case_id = submit_case_with_documents(client, required_documents)
    write_confirmed_identity(database, case_id, portal_dob)
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        EXAMINER, frozenset({"Examiner"})
    )
    response = client.post(f"/api/v1/cases/{case_id}/documents/{required_documents[2]}/extraction")
    assert response.status_code == 200
    body = response.json()
    reasons = set(body["reason_codes"])
    mismatches = set(body["mismatch_codes"])
    assert "date_of_birth_not_compared" not in reasons
    assert ("date_of_birth_mismatch" in mismatches) is (present is not None)
    assert portal_dob not in response.text and "1980-01-02" not in response.text


@pytest.mark.parametrize("value", ["1899-12-31", "2999-01-01"])
def test_claim_information_rejects_implausible_date_of_birth(value):
    from filewize.contracts import ClaimInformation
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ClaimInformation(
            full_name="Sample Person",
            address="1 Test Street",
            total_income_cents=1,
            state_refund_cents=1,
            tax_year=2025,
            date_of_birth=value,
        )


def test_extraction_endpoint_requires_examiner_role(client, required_documents):
    case_id = submit_case_with_documents(client, required_documents)
    response = client.post(f"/api/v1/cases/{case_id}/documents/{required_documents[2]}/extraction")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "role_not_permitted"


def test_extraction_endpoint_rejects_non_driver_license_document(
    client, database, required_documents, extraction_setup
):
    case_id = submit_case_with_documents(client, required_documents)
    write_confirmed_identity(database, case_id)
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        EXAMINER, frozenset({"Examiner"})
    )
    response = client.post(f"/api/v1/cases/{case_id}/documents/{required_documents[0]}/extraction")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "document_type_not_supported"


def test_extraction_endpoint_rejects_disallowed_case_state(
    client, database, required_documents, extraction_setup
):
    case_id = submit_case_with_documents(client, required_documents)
    write_confirmed_identity(database, case_id)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cases SET state = %s, updated_at = %s WHERE case_id = %s",
            ("HoldReleased", datetime.now(UTC), case_id),
        )
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        EXAMINER, frozenset({"Examiner"})
    )
    response = client.post(f"/api/v1/cases/{case_id}/documents/{required_documents[2]}/extraction")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "extraction_state_not_permitted"


def test_extraction_endpoint_reports_assisted_route_when_analyzer_unavailable(
    client, database, required_documents, extraction_setup, monkeypatch
):
    import filewize.api as api

    class OutageAnalyzer:
        def __init__(self, _endpoint):
            pass

        def analyze(self, _content, _content_type):
            raise RuntimeError("provider outage details")

    monkeypatch.setattr(api, "DocumentIntelligenceIdAnalyzer", OutageAnalyzer)
    case_id = submit_case_with_documents(client, required_documents)
    write_confirmed_identity(database, case_id)
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        EXAMINER, frozenset({"Examiner"})
    )
    response = client.post(f"/api/v1/cases/{case_id}/documents/{required_documents[2]}/extraction")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["review_recommendation"] == "assisted_route"
    assert "provider outage details" not in response.text

import re
from importlib.resources import files
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from conftest import OTHER_TAXPAYER
from filewize.auth import Principal
from filewize.azure_adapters import BlobQuarantine
from filewize.cases import Cases
from filewize.errors import CaseError
from psycopg.errors import RaiseException
from test_cases import filing
from test_documents import filing as document_filing


def test_short_references_are_unique_stable_and_immutable(database, principal):
    service = Cases(database)
    key = uuid4()
    first, _ = service.submit(principal, filing(), key)
    second, _ = service.submit(principal, filing(), uuid4())
    assert re.fullmatch(r"FW-\d{4}-[A-F0-9]{8}", first.claim_reference)
    assert first.claim_reference != second.claim_reference
    assert service.submit(principal, filing(), key)[0].claim_reference == first.claim_reference
    assert service.get(principal, first.case_id).claim_reference == first.claim_reference
    with pytest.raises(RaiseException, match="claim_reference_is_immutable"):
        with database.transaction() as connection:
            connection.execute(
                "UPDATE cases SET claim_reference = %s WHERE case_id = %s",
                ("FW-2026-AAAAAAAA", first.case_id),
            )
    assert service.get(principal, first.case_id).claim_reference == first.claim_reference


def test_reference_migration_backfills_existing_cases_without_changing_ids(database):
    migration = files("filewize").joinpath("migrations/009_claim_references.sql").read_text()
    identifiers = [uuid4(), uuid4()]
    with database.transaction() as connection:
        connection.execute("CREATE SCHEMA claim_reference_backfill_test")
        connection.execute("SET LOCAL search_path TO claim_reference_backfill_test")
        connection.execute("CREATE TABLE cases (case_id uuid PRIMARY KEY, created_at timestamptz)")
        for case_id in identifiers:
            connection.execute("INSERT INTO cases VALUES (%s, '2025-12-31T23:59:59Z')", (case_id,))
        connection.execute(migration)
        rows = connection.execute("SELECT * FROM cases").fetchall()
        assert {row["case_id"] for row in rows} == set(identifiers)
        assert all(re.fullmatch(r"FW-2025-[A-F0-9]{8}", row["claim_reference"]) for row in rows)
        assert len({row["claim_reference"] for row in rows}) == 2
        connection.execute("DROP SCHEMA claim_reference_backfill_test CASCADE")


def test_submission_details_are_owned_and_honest_about_legacy_information(
    client, required_documents
):
    created = client.post(
        "/api/v1/cases",
        json=document_filing(required_documents),
        headers={"Idempotency-Key": str(uuid4())},
    ).json()
    url = f"/api/v1/cases/{created['case_id']}/submission"
    response = client.get(url)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    details = response.json()
    assert details["claim_reference"] == created["claim_reference"]
    assert details["submitted_at"] == created["submitted_at"]
    assert details["tax_year"] == 2025
    assert details["confirmed_information"] is None
    assert details["requested_refund_cents"] == 120000
    assert {item["document_id"] for item in details["documents"]} == set(required_documents)
    assert all(item["scan_status"] == "not_scanned" for item in details["documents"])
    assert not {"controls", "taxpayer_id", "filing_hash", "review_id"} & details.keys()
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Taxpayer"})
    )
    denied = client.get(url)
    assert denied.status_code == 404 and created["claim_reference"] not in denied.text


def test_document_download_requires_matching_case_and_owner_before_reading_blob(
    client, required_documents, monkeypatch
):
    created = client.post(
        "/api/v1/cases",
        json=document_filing(required_documents),
        headers={"Idempotency-Key": str(uuid4())},
    ).json()
    read = MagicMock(return_value=b"%PDF-1.7\nsample-download")
    monkeypatch.setattr(BlobQuarantine, "read_document", read)
    prefix = f"/api/v1/cases/{created['case_id']}/documents"
    response = client.get(f"{prefix}/{required_documents[0]}")
    assert response.status_code == 200 and response.content == read.return_value
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]
    read.assert_called_once()
    assert client.get(f"{prefix}/{uuid4()}").status_code == 404
    assert (
        client.get(f"/api/v1/cases/{uuid4()}/documents/{required_documents[0]}").status_code == 404
    )
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Taxpayer"})
    )
    assert client.get(f"{prefix}/{required_documents[0]}").status_code == 404
    assert read.call_count == 1
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Examiner"})
    )
    assert client.get(f"{prefix}/{required_documents[0]}").status_code == 403
    assert client.get(f"/api/v1/cases/{created['case_id']}/submission").status_code == 403
    assert read.call_count == 1
    client.app.dependency_overrides.clear()
    assert client.get(f"{prefix}/{required_documents[0]}").status_code == 503
    assert read.call_count == 1


def test_document_read_failure_is_not_a_successful_download(
    client, required_documents, monkeypatch
):
    case = client.post(
        "/api/v1/cases",
        json=document_filing(required_documents),
        headers={"Idempotency-Key": str(uuid4())},
    ).json()
    monkeypatch.setattr(
        BlobQuarantine,
        "read_document",
        MagicMock(side_effect=CaseError("document_integrity_failed", 422)),
    )
    response = client.get(f"/api/v1/cases/{case['case_id']}/documents/{required_documents[0]}")
    assert response.status_code == 422
    assert response.json() == {"error": {"code": "document_integrity_failed"}}
    assert "content-disposition" not in response.headers

from unittest.mock import MagicMock
from uuid import UUID, uuid4

import filewize.azure_adapters as adapters
import pytest
from azure.core.exceptions import ResourceExistsError, ServiceRequestError
from conftest import OTHER_TAXPAYER
from filewize.auth import Principal
from filewize.contracts import DocumentType
from filewize.documents import MAX_DOCUMENT_BYTES
from filewize.errors import CaseError


def upload(
    client, kind="w2", content=b"%PDF-1.7\nsynthetic-only", media="application/pdf", key=None
):
    return client.post(
        f"/api/v1/documents/{kind}",
        content=content,
        headers={"Idempotency-Key": str(key or uuid4()), "Content-Type": media},
    )


def filing(references):
    return {
        "synthetic_reference": "SYN-UPLOAD-001",
        "tax_year": 2025,
        "requested_refund_cents": 120000,
        "documents": references,
    }


@pytest.mark.parametrize(
    ("media", "content"),
    [
        ("application/pdf", b"%PDF-1.7\nsynthetic-only"),
        ("image/png", b"\x89PNG\r\n\x1a\nsynthetic-only"),
        ("image/jpeg", b"\xff\xd8\xffsynthetic-only"),
    ],
)
def test_accepts_supported_signatures_and_records_private_unscanned_receipt(
    client, database, sample_quarantine, media, content
):
    result = upload(client, content=content, media=media)
    assert result.status_code == 201
    body = result.json()
    assert body["scan_status"] == "not_scanned" and body["synthetic"] is True
    assert body["content_type"] == media and body["size_bytes"] == len(content)
    assert set(body) == {
        "document_id",
        "document_type",
        "content_type",
        "size_bytes",
        "scan_status",
        "synthetic",
    }
    assert UUID(body["document_id"]) in sample_quarantine
    with database.transaction() as connection:
        row = connection.execute("SELECT * FROM uploaded_documents").fetchone()
    assert row["case_id"] is None and row["content_sha256"]


@pytest.mark.parametrize(
    ("media", "content", "status"),
    [
        ("image/svg+xml", b"<svg/>", 422),
        ("image/png", b"%PDF-1.7\nsynthetic-only", 422),
        ("application/pdf", b"arbitrary untrusted bytes", 422),
        ("application/pdf", b"", 413),
        ("application/pdf", b"%PDF-" + b"0" * MAX_DOCUMENT_BYTES, 413),
    ],
)
def test_rejects_bad_formats_empty_and_oversized_files_before_blob_write(
    client, sample_quarantine, media, content, status
):
    result = upload(client, content=content, media=media)
    assert result.status_code == status
    assert not sample_quarantine
    assert "untrusted bytes" not in result.text


def test_ten_megabyte_boundary_and_document_retry_are_idempotent(client, sample_quarantine):
    key = uuid4()
    content = b"%PDF-" + b"0" * (MAX_DOCUMENT_BYTES - 5)
    first = upload(client, content=content, key=key)
    again = upload(client, content=content, key=key)
    assert first.status_code == 201 and again.status_code == 200
    assert first.json() == again.json() and len(sample_quarantine) == 1
    assert upload(client, key=key).status_code == 409
    assert upload(client, kind="pa40", content=content, key=key).status_code == 409


def test_requires_every_category_and_immutably_attaches_owned_documents(
    client, database, required_documents
):
    key = {"Idempotency-Key": str(uuid4())}
    for references in ([], required_documents[:2], [required_documents[0]] * 3):
        assert client.post("/api/v1/cases", json=filing(references), headers=key).status_code == 422
    same_category = [upload(client).json()["document_id"] for _ in range(3)]
    response = client.post("/api/v1/cases", json=filing(same_category), headers=key)
    assert response.json()["error"]["code"] == "documents_required"
    first = client.post("/api/v1/cases", json=filing(required_documents), headers=key)
    assert first.status_code == 201
    again = client.post("/api/v1/cases", json=filing(required_documents), headers=key)
    assert again.status_code == 200 and first.json() == again.json()
    other = client.post(
        "/api/v1/cases", json=filing(required_documents), headers={"Idempotency-Key": str(uuid4())}
    )
    assert other.json()["error"]["code"] == "document_not_available"
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT case_id FROM uploaded_documents WHERE case_id IS NOT NULL"
        ).fetchall()
    assert len(rows) == 3
    assert {str(row["case_id"]) for row in rows} == {first.json()["case_id"]}


def test_another_taxpayer_cannot_attach_documents(client, required_documents):
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Taxpayer"})
    )
    result = client.post(
        "/api/v1/cases",
        json=filing(required_documents),
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert result.json()["error"]["code"] == "document_not_available"


def test_filing_enforces_combined_size_and_file_count(client, database, required_documents):
    with database.transaction() as connection:
        connection.execute("UPDATE uploaded_documents SET size_bytes = %s", (MAX_DOCUMENT_BYTES,))
    extra = upload(client).json()["document_id"]
    response = client.post(
        "/api/v1/cases",
        json=filing([*required_documents, extra]),
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "filing_documents_too_large"
    response = client.post(
        "/api/v1/cases",
        json=filing([str(uuid4()) for _ in range(21)]),
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    response = client.post(
        "/api/v1/cases",
        json=filing(required_documents),
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201


def test_upload_requires_taxpayer_role_and_has_no_public_download(client, sample_quarantine):
    client.app.dependency_overrides[client.app.state.authentication] = lambda: Principal(
        OTHER_TAXPAYER, frozenset({"Examiner"})
    )
    assert upload(client).status_code == 403
    assert not sample_quarantine
    assert client.get("/api/v1/documents/w2").status_code == 405


def test_unconfigured_storage_is_not_success(client):
    result = upload(client)
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "evidence_storage_not_configured"


def test_quarantine_recovery_checks_immutable_metadata_and_private_access(database, monkeypatch):
    database.settings.blob_account_url = "https://synthetic.blob.core.windows.net"
    database.settings.quarantine_container = "quarantine"
    service = MagicMock()
    monkeypatch.setattr(adapters, "BlobServiceClient", service)
    monkeypatch.setattr(adapters, "DefaultAzureCredential", MagicMock())
    container = service.return_value.__enter__.return_value.get_container_client.return_value
    container.get_container_properties.return_value.public_access = None
    blob = container.get_blob_client.return_value
    content = b"%PDF-1.7\nsynthetic-only"
    store = adapters.BlobQuarantine(database.settings)
    owner, document_id = uuid4(), uuid4()
    store.upload_document(owner, document_id, DocumentType.W2, content, "application/pdf", "a" * 64)
    kwargs = blob.upload_blob.call_args.kwargs
    assert kwargs["overwrite"] is False
    assert kwargs["metadata"]["scan_status"] == "not_scanned"
    assert kwargs["content_settings"].content_disposition == "attachment"
    assert str(owner) in container.get_blob_client.call_args.args[0]
    blob.upload_blob.side_effect = ResourceExistsError("already stored")
    blob.get_blob_properties.return_value.metadata = kwargs["metadata"]
    blob.get_blob_properties.return_value.size = len(content)
    store.upload_document(owner, document_id, DocumentType.W2, content, "application/pdf", "a" * 64)
    blob.get_blob_properties.return_value.metadata = {}
    with pytest.raises(CaseError, match="document_key_reused"):
        store.upload_document(
            owner, document_id, DocumentType.W2, content, "application/pdf", "a" * 64
        )
    container.get_container_properties.return_value.public_access = "blob"
    with pytest.raises(CaseError, match="evidence_quarantine_not_private"):
        store.upload_document(
            owner, document_id, DocumentType.W2, content, "application/pdf", "a" * 64
        )
    container.get_container_properties.side_effect = ServiceRequestError("restricted SDK details")
    with pytest.raises(CaseError, match="evidence_storage_unavailable"):
        store.upload_document(
            owner, document_id, DocumentType.W2, content, "application/pdf", "a" * 64
        )

import hashlib
from datetime import UTC, datetime
from uuid import UUID, uuid5

from filewize.auth import Principal
from filewize.azure_adapters import BlobQuarantine
from filewize.contracts import DocumentType, UploadedDocument
from filewize.db import Database
from filewize.errors import CaseError

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_FILING_BYTES = 30 * 1024 * 1024
CONTENT_SIGNATURES = {
    "application/pdf": b"%PDF-",
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
}


def validate_content(content: bytes, content_type: str):
    if not content or len(content) > MAX_DOCUMENT_BYTES:
        raise CaseError("document_size_invalid", 413)
    if content_type not in CONTENT_SIGNATURES or not content.startswith(
        CONTENT_SIGNATURES[content_type]
    ):
        raise CaseError("document_format_invalid", 422)


def receipt(row) -> UploadedDocument:
    return UploadedDocument(
        document_id=row["document_id"],
        document_type=row["document_type"],
        content_type=row["content_type"],
        size_bytes=row["size_bytes"],
    )


class Documents:
    def __init__(self, database: Database):
        self.database = database

    def download(
        self, principal: Principal, case_id: UUID, document_id: UUID
    ) -> tuple[UploadedDocument, bytes]:
        if "Taxpayer" not in principal.roles:
            raise CaseError("role_not_permitted", 403)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT d.* FROM uploaded_documents d JOIN cases c ON c.case_id = d.case_id "
                "WHERE d.document_id = %s AND d.case_id = %s "
                "AND d.taxpayer_id = %s AND c.taxpayer_id = %s",
                (document_id, case_id, principal.subject, principal.subject),
            ).fetchone()
            if row is None:
                raise CaseError("document_not_found", 404)
        return receipt(row), BlobQuarantine(self.database.settings).read_document(row)

    def upload(
        self,
        principal: Principal,
        kind: DocumentType,
        key: UUID,
        content: bytes,
        content_type: str,
    ) -> tuple[UploadedDocument, bool]:
        if "Taxpayer" not in principal.roles:
            raise CaseError("role_not_permitted", 403)
        validate_content(content, content_type)
        digest = hashlib.sha256(content).hexdigest()
        document_id = uuid5(principal.subject, f"document:{key}")
        with self.database.transaction() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"document:{principal.subject}:{key}",),
            )
            existing = connection.execute(
                "SELECT * FROM uploaded_documents WHERE taxpayer_id = %s AND idempotency_key = %s",
                (principal.subject, key),
            ).fetchone()
            if existing:
                if (
                    existing["content_sha256"] != digest
                    or existing["document_type"] != kind
                    or existing["content_type"] != content_type
                ):
                    raise CaseError("document_key_reused")
                return receipt(existing), False
            BlobQuarantine(self.database.settings).upload_document(
                principal.subject, document_id, kind, content, content_type, digest
            )
            row = connection.execute(
                "INSERT INTO uploaded_documents "
                "(document_id,taxpayer_id,idempotency_key,document_type,content_type,"
                "size_bytes,content_sha256,uploaded_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "RETURNING *",
                (
                    document_id,
                    principal.subject,
                    key,
                    kind,
                    content_type,
                    len(content),
                    digest,
                    datetime.now(UTC),
                ),
            ).fetchone()
            return receipt(row), True


def validate_attachments(connection, principal: Principal, document_ids: list[UUID]):
    if len(set(document_ids)) != len(document_ids):
        raise CaseError("documents_required", 422)
    rows = connection.execute(
        "SELECT * FROM uploaded_documents WHERE document_id = ANY(%s) "
        "AND taxpayer_id = %s ORDER BY document_id FOR UPDATE",
        (document_ids, principal.subject),
    ).fetchall()
    if len(rows) != len(document_ids) or any(row["case_id"] is not None for row in rows):
        raise CaseError("document_not_available", 422)
    kinds = {row["document_type"] for row in rows}
    if kinds != set(DocumentType) and kinds != {DocumentType.W2, DocumentType.DRIVER_LICENSE}:
        raise CaseError("documents_required", 422)
    if sum(row["size_bytes"] for row in rows) > MAX_FILING_BYTES:
        raise CaseError("filing_documents_too_large", 413)
    return rows

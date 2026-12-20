CREATE TABLE uploaded_documents (
    document_id uuid PRIMARY KEY,
    taxpayer_id uuid NOT NULL,
    idempotency_key uuid NOT NULL,
    document_type text NOT NULL CHECK (document_type IN ('w2', 'pa40', 'driver_license')),
    content_type text NOT NULL CHECK (content_type IN ('application/pdf', 'image/png', 'image/jpeg')),
    size_bytes integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760),
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[a-f0-9]{64}$'),
    scan_status text NOT NULL DEFAULT 'not_scanned' CHECK (scan_status = 'not_scanned'),
    case_id uuid REFERENCES cases(case_id),
    uploaded_at timestamptz NOT NULL,
    UNIQUE (taxpayer_id, idempotency_key)
);
CREATE INDEX uploaded_documents_owner ON uploaded_documents(taxpayer_id, case_id);

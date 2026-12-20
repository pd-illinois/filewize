CREATE TABLE document_reviews (
    review_id uuid PRIMARY KEY,
    taxpayer_id uuid NOT NULL,
    idempotency_key uuid NOT NULL,
    document_ids uuid[] NOT NULL,
    result jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    UNIQUE (taxpayer_id, idempotency_key)
);

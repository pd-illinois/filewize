-- Examiner Assistant exchange: request/reply ledger for idempotent replay. Rows hold ids and
-- command names only; the reply payload carries the evidence-package projection, which is itself
-- opaque references, statuses and reason codes.
CREATE TABLE examiner_assistant_requests (
    request_id uuid PRIMARY KEY,
    intent_hash text NOT NULL,
    examiner_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    command text NOT NULL CHECK (command IN ('get_package','build_package','decision_status')),
    created_at timestamptz NOT NULL
);
CREATE TABLE examiner_assistant_replies (
    request_id uuid PRIMARY KEY REFERENCES examiner_assistant_requests(request_id),
    payload jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    published_at timestamptz
);

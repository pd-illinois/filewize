CREATE TABLE cases (
    case_id uuid PRIMARY KEY,
    taxpayer_id uuid NOT NULL,
    examiner_id uuid NOT NULL,
    idempotency_key uuid NOT NULL,
    filing_hash text NOT NULL,
    filing jsonb NOT NULL,
    inputs jsonb NOT NULL,
    state text NOT NULL CHECK (state IN
        ('Submitted', 'Assessing', 'AwaitingTaxpayer', 'NeedsExaminerReview')),
    record_version integer NOT NULL CHECK (record_version > 0),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE (taxpayer_id, idempotency_key)
);
CREATE INDEX cases_taxpayer ON cases(taxpayer_id, created_at DESC);
CREATE INDEX cases_examiner ON cases(examiner_id, created_at DESC);

CREATE TABLE outbox (
    message_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    kind text NOT NULL,
    payload jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    published_at timestamptz,
    expired_at timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    last_error text
);
CREATE INDEX outbox_pending ON outbox(expires_at)
    WHERE published_at IS NULL AND expired_at IS NULL;

CREATE TABLE inbox (
    message_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    payload_hash text NOT NULL,
    received_at timestamptz NOT NULL
);

CREATE TABLE agent_reports (
    message_id uuid PRIMARY KEY REFERENCES inbox(message_id),
    case_id uuid NOT NULL REFERENCES cases(case_id),
    examiner_id uuid NOT NULL,
    role text NOT NULL,
    payload jsonb NOT NULL
);

CREATE TABLE case_events (
    event_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    record_version integer NOT NULL,
    code text NOT NULL,
    actor_id uuid,
    actor_kind text NOT NULL CHECK (actor_kind IN ('taxpayer', 'workflow_transport')),
    source_message_id uuid,
    occurred_at timestamptz NOT NULL
);

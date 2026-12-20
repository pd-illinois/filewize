-- Additive delivery state; existing claims are never backfilled.
CREATE TABLE agent_delivery_work (
    work_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    role text NOT NULL CHECK (role IN ('FraudScoring','Verification')),
    inputs jsonb NOT NULL,
    input_digest text NOT NULL CHECK (input_digest ~ '^[a-f0-9]{64}$'),
    record_version integer NOT NULL,
    initiating_actor_id uuid NOT NULL,
    examiner_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN
        ('queued','accepted','started','blocked','retrying','completed')),
    reason text NOT NULL,
    task_id uuid REFERENCES agent_tasks(task_id),
    dispatch_id uuid REFERENCES agent_dispatches(dispatch_id),
    executor_id uuid,
    invocation_hash text,
    queued_at timestamptz NOT NULL,
    accepted_at timestamptz,
    started_at timestamptz,
    completed_at timestamptz,
    expires_at timestamptz NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    published_at timestamptz,
    next_attempt_at timestamptz,
    UNIQUE (case_id,role,inputs)
);
CREATE TABLE agent_delivery_events (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id uuid NOT NULL UNIQUE,
    work_id uuid NOT NULL REFERENCES agent_delivery_work(work_id),
    status text NOT NULL,
    reason text NOT NULL,
    occurred_at timestamptz NOT NULL,
    executor_id uuid,
    invocation_hash text
);
CREATE INDEX agent_delivery_pending ON agent_delivery_work(next_attempt_at,queued_at)
    WHERE status IN ('queued','retrying');

-- Admission is hash-bound and can only be recorded by an approved scanner/admission path.
-- No existing upload is implicitly scanned or admitted by this migration.
CREATE TABLE document_admissions (
    document_id uuid PRIMARY KEY REFERENCES uploaded_documents(document_id),
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[a-f0-9]{64}$'),
    scan_result text NOT NULL CHECK (scan_result IN ('clean','rejected')),
    scanner_version text NOT NULL,
    admitted boolean NOT NULL,
    recorded_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL
);

ALTER TABLE agent_chains DROP CONSTRAINT agent_chains_case_id_key;

ALTER TABLE agent_completions ADD COLUMN canonical_hash text;
ALTER TABLE agent_binding_outbox ADD COLUMN consumed_at timestamptz;

CREATE TABLE agent_work_items (
    event_id uuid PRIMARY KEY REFERENCES agent_binding_outbox(event_id),
    case_id uuid NOT NULL REFERENCES cases(case_id),
    task_id uuid NOT NULL REFERENCES agent_tasks(task_id),
    examiner_id uuid NOT NULL,
    reference uuid,
    kind text NOT NULL,
    audience text NOT NULL CHECK (audience = 'assigned-examiner'),
    record_version integer NOT NULL,
    inputs jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('available', 'blocked', 'rejected')),
    reason text NOT NULL,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE TABLE agent_consumer_receipts (
    event_id uuid PRIMARY KEY REFERENCES agent_binding_outbox(event_id),
    event_hash text NOT NULL,
    disposition text NOT NULL CHECK (disposition IN ('available', 'blocked', 'rejected')),
    reason text NOT NULL,
    consumed_at timestamptz NOT NULL
);
CREATE INDEX agent_pending_consumption ON agent_binding_outbox(expires_at, event_id)
    WHERE consumed_at IS NULL;

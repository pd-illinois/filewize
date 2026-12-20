CREATE TABLE agent_dispatches (
    dispatch_id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES agent_tasks(task_id),
    tenant_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    role text NOT NULL,
    invocation_id uuid NOT NULL,
    principal jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    UNIQUE (tenant_id, workload_id, invocation_id)
);

CREATE TABLE agent_authority_replies (
    message_id uuid PRIMARY KEY,
    dispatch_id uuid NOT NULL REFERENCES agent_dispatches(dispatch_id),
    request_hash text NOT NULL,
    payload jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    published_at timestamptz
);

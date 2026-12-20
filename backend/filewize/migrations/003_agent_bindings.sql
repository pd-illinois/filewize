CREATE TABLE agent_chains (
    chain_id uuid PRIMARY KEY,
    case_id uuid NOT NULL UNIQUE REFERENCES cases(case_id),
    tenant_id uuid NOT NULL,
    examiner_id uuid NOT NULL,
    command_id uuid NOT NULL,
    inputs jsonb NOT NULL,
    limits jsonb NOT NULL,
    used jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked boolean NOT NULL DEFAULT false
);
CREATE TABLE agent_tasks (
    task_id uuid PRIMARY KEY,
    chain_id uuid NOT NULL REFERENCES agent_chains(chain_id),
    case_id uuid NOT NULL REFERENCES cases(case_id),
    role text NOT NULL,
    actor_id uuid NOT NULL,
    payload jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('ready','active','completed','revoked')),
    lease_id uuid,
    lease_until timestamptz,
    tool_credits integer NOT NULL DEFAULT 0,
    recheck_credits integer NOT NULL DEFAULT 0,
    UNIQUE (chain_id, role)
);
CREATE TABLE agent_contexts (
    tenant_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    role text NOT NULL,
    conversation_hash text NOT NULL,
    task_id uuid NOT NULL REFERENCES agent_tasks(task_id),
    PRIMARY KEY (tenant_id, actor_id, role, conversation_hash)
);
CREATE TABLE agent_invocations (
    tenant_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    invocation_hash text NOT NULL,
    task_id uuid NOT NULL REFERENCES agent_tasks(task_id),
    lease_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, workload_id, invocation_hash)
);
CREATE TABLE agent_reservations (
    reservation_id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES agent_tasks(task_id),
    lease_id uuid NOT NULL,
    charge_hash text NOT NULL
);
CREATE TABLE agent_operations (
    operation_id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES agent_tasks(task_id),
    action_hash text NOT NULL,
    observation jsonb NOT NULL
);
CREATE TABLE agent_completions (
    result_id uuid PRIMARY KEY,
    task_id uuid NOT NULL UNIQUE REFERENCES agent_tasks(task_id),
    payload_hash text NOT NULL,
    payload jsonb NOT NULL
);
CREATE TABLE agent_handoffs (
    handoff_id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES agent_tasks(task_id),
    payload jsonb NOT NULL
);
CREATE TABLE agent_binding_outbox (
    event_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    task_id uuid NOT NULL REFERENCES agent_tasks(task_id),
    examiner_id uuid NOT NULL,
    kind text NOT NULL,
    reference uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    acknowledged_at timestamptz
);
CREATE TABLE agent_recovery_tasks (
    recovery_id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES agent_tasks(task_id),
    examiner_id uuid NOT NULL,
    reason text NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE TABLE agent_admission_failures (
    failure_id uuid PRIMARY KEY,
    owner_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    invocation_hash text NOT NULL,
    reason text NOT NULL,
    occurred_at timestamptz NOT NULL
);

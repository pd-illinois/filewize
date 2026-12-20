-- No historical claims, work, identities or permissions are backfilled.
CREATE TABLE colleague_requests (
    request_id uuid PRIMARY KEY,
    intent_hash text NOT NULL,
    actor_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    work_id uuid REFERENCES agent_delivery_work(work_id),
    caller_kind text NOT NULL CHECK (caller_kind IN ('examiner_activity','hired_transport')),
    created_at timestamptz NOT NULL
);
CREATE TABLE colleague_replies (
    request_id uuid PRIMARY KEY,
    payload jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    published_at timestamptz
);
CREATE TABLE colleague_triggers (
    work_id uuid PRIMARY KEY REFERENCES agent_delivery_work(work_id),
    requested_at timestamptz NOT NULL,
    source text NOT NULL CHECK (source IN ('submission','command','reconciliation')),
    actor_id uuid NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','attempted','blocked')),
    outcome text
);
CREATE TABLE colleague_status_outbox (
    event_id uuid PRIMARY KEY REFERENCES agent_delivery_events(event_id),
    work_id uuid NOT NULL REFERENCES agent_delivery_work(work_id),
    examiner_id uuid NOT NULL,
    status text NOT NULL,
    reason text NOT NULL,
    executor_id uuid,
    created_at timestamptz NOT NULL,
    send_state text NOT NULL DEFAULT 'pending'
        CHECK (send_state IN ('pending','sending','uncertain','sent','blocked')),
    provider_id text,
    attempts integer NOT NULL DEFAULT 0,
    sending_at timestamptz,
    send_token uuid,
    next_attempt_at timestamptz,
    delivery_reason text
);
CREATE TABLE colleague_effects (
    request_id uuid PRIMARY KEY,
    work_id uuid NOT NULL REFERENCES agent_delivery_work(work_id),
    effect_kind text NOT NULL CHECK (effect_kind IN ('word','planner','meeting')),
    workload_id uuid NOT NULL,
    agent_user_id uuid NOT NULL,
    manager_id uuid NOT NULL,
    case_version integer NOT NULL,
    intent_hash text NOT NULL,
    state text NOT NULL CHECK (state IN ('reserved','uncertain','partial','completed','blocked')),
    provider_id text,
    metadata jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE TABLE colleague_reconciliation (
    workload_id uuid PRIMARY KEY,
    examiner_id uuid NOT NULL,
    cursor_time timestamptz,
    cursor_work_id uuid,
    updated_at timestamptz NOT NULL,
    CHECK ((cursor_time IS NULL) = (cursor_work_id IS NULL))
);
CREATE TABLE colleague_meeting_occurrences (
    occurrence_key uuid PRIMARY KEY,
    work_id uuid NOT NULL REFERENCES agent_delivery_work(work_id),
    meeting_id text NOT NULL,
    occurrence_id text NOT NULL,
    call_id uuid NOT NULL,
    intent_id uuid,
    started boolean NOT NULL DEFAULT false,
    ended boolean NOT NULL DEFAULT false,
    transcript_ready boolean NOT NULL DEFAULT false,
    transcript_state text NOT NULL DEFAULT 'waiting'
        CHECK (transcript_state IN ('waiting','pending','available','unavailable','incomplete','blocked')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz,
    lease_token uuid,
    lease_until timestamptz,
    UNIQUE(work_id,meeting_id,call_id,intent_id)
);
CREATE TABLE colleague_meeting_events (
    event_key uuid PRIMARY KEY,
    occurrence_key uuid NOT NULL REFERENCES colleague_meeting_occurrences(occurrence_key),
    payload_hash text NOT NULL,
    kind text NOT NULL,
    occurred_at timestamptz NOT NULL,
    issuer_id uuid
);
CREATE INDEX colleague_status_pending ON colleague_status_outbox(examiner_id,created_at,event_id)
    WHERE send_state IN ('pending','sending','uncertain');
CREATE TABLE colleague_action_intents (
    request_id uuid PRIMARY KEY,
    work_id uuid NOT NULL REFERENCES agent_delivery_work(work_id),
    case_id uuid NOT NULL REFERENCES cases(case_id),
    tenant_id uuid NOT NULL,
    manager_id uuid NOT NULL,
    agent_user_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    case_version integer NOT NULL,
    input_digest text NOT NULL,
    policy_hash text NOT NULL,
    request_digest text NOT NULL,
    intent jsonb NOT NULL,
    principal jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL
);
ALTER TABLE colleague_meeting_occurrences ADD FOREIGN KEY(intent_id)
    REFERENCES colleague_action_intents(request_id);

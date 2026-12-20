CREATE TABLE supervisor_project (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    project_id uuid NOT NULL UNIQUE
);
CREATE TABLE supervisor_commands (
    request_id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES supervisor_project(project_id),
    intent_hash text NOT NULL,
    outcome jsonb NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE TABLE supervisor_escalations (
    escalation_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    requester_id uuid NOT NULL,
    supervisor_id uuid,
    status text NOT NULL CHECK (status IN ('requested','under_review','returned','resolved')),
    version integer NOT NULL CHECK (version > 0),
    reason_code text NOT NULL,
    question text NOT NULL,
    guidance text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE UNIQUE INDEX supervisor_one_open_escalation ON supervisor_escalations(case_id)
    WHERE status IN ('requested','under_review');
CREATE TABLE supervisor_history (
    event_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    actor_id uuid NOT NULL,
    actor_role text NOT NULL CHECK (actor_role IN ('Supervisor','Examiner')),
    action text NOT NULL,
    reason_code text NOT NULL,
    reason text NOT NULL,
    previous_examiner_id uuid,
    examiner_id uuid,
    occurred_at timestamptz NOT NULL
);
CREATE TABLE supervisor_assignments (
    case_id uuid PRIMARY KEY REFERENCES cases(case_id),
    request_id uuid NOT NULL UNIQUE,
    previous_examiner_id uuid NOT NULL,
    examiner_id uuid NOT NULL,
    record_version integer NOT NULL,
    changed_at timestamptz NOT NULL
);

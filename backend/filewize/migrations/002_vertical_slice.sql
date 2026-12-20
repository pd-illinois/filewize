ALTER TABLE cases DROP CONSTRAINT cases_state_check;
ALTER TABLE cases ADD CONSTRAINT cases_state_check CHECK (state IN
    ('Submitted','Assessing','AwaitingTaxpayer','NeedsExaminerReview',
     'DecisionRecorded','ExecutionPending','HoldReleased','Held'));
ALTER TABLE cases ADD COLUMN controls jsonb NOT NULL DEFAULT
    '{"holds":["identity"],"duplicate_check":"unavailable","simulation_enabled":false}';
ALTER TABLE case_events DROP CONSTRAINT case_events_actor_kind_check;
ALTER TABLE case_events ADD CONSTRAINT case_events_actor_kind_check CHECK (actor_kind IN
    ('taxpayer','workflow_transport','examiner_gateway'));

CREATE TABLE snapshot_requests (
    request_id uuid PRIMARY KEY REFERENCES inbox(message_id),
    case_id uuid NOT NULL REFERENCES cases(case_id),
    record_version integer NOT NULL,
    sha256 text NOT NULL
);
CREATE TABLE examiner_decisions (
    decision_id uuid PRIMARY KEY REFERENCES inbox(message_id),
    case_id uuid NOT NULL REFERENCES cases(case_id),
    actor_id uuid NOT NULL,
    action text NOT NULL,
    rationale text NOT NULL,
    record_version integer NOT NULL
);
CREATE TABLE operations (
    operation_id uuid PRIMARY KEY,
    case_id uuid NOT NULL UNIQUE REFERENCES cases(case_id),
    command_id uuid NOT NULL,
    authorization_payload jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('authorized','confirmed')),
    receipt_id uuid,
    last_reconciled_at timestamptz,
    confirmed_at timestamptz
);

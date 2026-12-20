CREATE TABLE examiner_roster (
    examiner_id uuid PRIMARY KEY,
    verified_at timestamptz NOT NULL,
    eligible boolean NOT NULL,
    source text NOT NULL CHECK (source = 'entra_role_assignment')
);
CREATE TABLE examiner_assignment_cursor (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    position bigint NOT NULL DEFAULT 0
);
INSERT INTO examiner_assignment_cursor VALUES (true, 0);

CREATE TABLE examiner_submission_outbox (
    event_id uuid PRIMARY KEY,
    case_id uuid NOT NULL UNIQUE REFERENCES cases(case_id),
    examiner_id uuid NOT NULL,
    artifact jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    published_at timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    last_error text
);

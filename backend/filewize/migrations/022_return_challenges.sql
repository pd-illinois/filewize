-- Additive. Durable state for return-specific challenges so every replica sees one state.
-- Only a keyed hash of the token is stored, never the token. The case foreign key means a
-- challenge cannot exist for an unknown case.
CREATE TABLE return_challenges (
    challenge_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    return_ref text NOT NULL CHECK (return_ref ~ '^[A-Za-z0-9_-]{1,64}$'),
    evidence_version integer NOT NULL CHECK (evidence_version > 0),
    idempotency_key text NOT NULL UNIQUE CHECK (idempotency_key ~ '^[A-Za-z0-9_-]{8,128}$'),
    token_hash text NOT NULL,
    status text NOT NULL CHECK (status IN
        ('incomplete','passed','failed','expired','cancelled','assisted_required')),
    attempts_used integer NOT NULL CHECK (attempts_used >= 0),
    last_attempt_at timestamptz,
    reasons jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    completed_at timestamptz
);
CREATE INDEX return_challenges_binding ON return_challenges(case_id, return_ref);

-- No foreign key on case_id: an audit write must never wait on, or be undone with, a case lock.
CREATE TABLE return_challenge_audit (
    event_id uuid PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    action text NOT NULL,
    actor text NOT NULL,
    case_id uuid NOT NULL,
    challenge_id uuid NOT NULL,
    return_ref text NOT NULL,
    evidence_version integer NOT NULL,
    outcome text NOT NULL,
    reason_codes jsonb NOT NULL
);
CREATE INDEX return_challenge_audit_case ON return_challenge_audit(case_id, occurred_at);

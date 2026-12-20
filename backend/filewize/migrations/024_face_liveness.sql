-- Additive. Durable state for the demo face-liveness proofing step so every replica sees one
-- state. No image, face template or browser auth token is stored: only the Face session id
-- (an opaque reference, not a credential), the transaction nonce and agent-safe statuses.
CREATE TABLE face_proofing_transactions (
    transaction_ref text PRIMARY KEY CHECK (transaction_ref ~ '^idv_[A-Za-z0-9_-]{8,64}$'),
    case_id uuid NOT NULL REFERENCES cases(case_id),
    evidence_version integer NOT NULL CHECK (evidence_version > 0),
    nonce text NOT NULL,
    face_session_id text NOT NULL CHECK (face_session_id ~ '^[0-9a-fA-F-]{36}$'),
    status text NOT NULL CHECK (status IN
        ('pending','verified','failed','review_required','expired','cancelled')),
    reasons jsonb NOT NULL,
    assertion_digest text CHECK (assertion_digest ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX face_proofing_transactions_case ON face_proofing_transactions(case_id, created_at);
-- At most one live attempt per case, whatever the replica.
CREATE UNIQUE INDEX face_proofing_one_pending ON face_proofing_transactions(case_id)
    WHERE status = 'pending';

-- Append-only record that the taxpayer agreed to the biometric step for this case.
CREATE TABLE biometric_consents (
    consent_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    consent_version text NOT NULL CHECK (consent_version ~ '^[A-Za-z0-9._-]{1,40}$'),
    actor text NOT NULL,
    granted_at timestamptz NOT NULL,
    UNIQUE (case_id, consent_version)
);

-- No foreign key on case_id: an audit write must never wait on, or be undone with, a case lock.
CREATE TABLE face_proofing_audit (
    event_id uuid PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    action text NOT NULL,
    actor text NOT NULL,
    case_id uuid NOT NULL,
    transaction_ref text,
    outcome text NOT NULL,
    reason_codes jsonb NOT NULL
);
CREATE INDEX face_proofing_audit_case ON face_proofing_audit(case_id, occurred_at);

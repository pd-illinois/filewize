-- Additive; no history is backfilled. Agent-safe verification results only: opaque references,
-- statuses and reason codes. Never raw images, extracted ID values, provider assertions or
-- challenge tokens. Rows are append-only by convention: a changed result is a new row.
CREATE TABLE verification_results (
    record_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    kind text NOT NULL CHECK (kind IN
        ('identity_proofing','return_challenge','document_tampering','document_extraction')),
    evidence_version integer NOT NULL CHECK (evidence_version > 0),
    payload jsonb NOT NULL,
    payload_sha256 text NOT NULL,
    recorded_at timestamptz NOT NULL
);
CREATE INDEX verification_results_latest ON verification_results(case_id, kind, recorded_at DESC);

-- No foreign key on case_id: an audit write must never wait on, or be undone with, a case lock.
CREATE TABLE release_eligibility_audit (
    event_id uuid PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    action text NOT NULL CHECK (action IN
        ('release_eligibility_evaluated','release_eligibility_rechecked',
         'release_eligibility_unavailable')),
    actor text NOT NULL,
    case_id uuid NOT NULL,
    decision_id uuid NOT NULL,
    outcome text NOT NULL,
    policy_version text NOT NULL,
    reason_codes jsonb NOT NULL,
    simulation boolean NOT NULL
);
CREATE INDEX release_eligibility_audit_case ON release_eligibility_audit(case_id, occurred_at);

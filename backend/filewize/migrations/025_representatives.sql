-- Additive. Demo "filing for someone else" path: a tax professional files on a taxpayer's behalf.
-- A representative attestation or a taxpayer-issued code is never identity proof; it only
-- records who is acting and routes the case to examiner review.

-- Taxpayer-issued, short-lived, single-use authorization codes. Only a keyed hash is stored.
CREATE TABLE representative_authorizations (
    authorization_id uuid PRIMARY KEY,
    taxpayer_id uuid NOT NULL,
    code_hash text NOT NULL CHECK (code_hash ~ '^[0-9a-f]{64}$'),
    status text NOT NULL CHECK (status IN ('issued','redeemed','revoked','locked','expired')),
    attempts_used integer NOT NULL DEFAULT 0 CHECK (attempts_used >= 0),
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    redeemed_case_id uuid,
    redeemed_at timestamptz
);
-- A new code supersedes the previous one, so at most one is live per taxpayer.
CREATE UNIQUE INDEX representative_authorizations_one_issued
    ON representative_authorizations(taxpayer_id) WHERE status = 'issued';

-- Agent-safe route for the case. The release policy reads only ``route``.
CREATE TABLE case_representatives (
    case_id uuid PRIMARY KEY REFERENCES cases(case_id),
    route text NOT NULL CHECK (route IN ('taxpayer_authorized','attested_only')),
    preparer_name text NOT NULL CHECK (char_length(preparer_name) BETWEEN 1 AND 80),
    credential_ref text NOT NULL CHECK (credential_ref ~ '^[A-Za-z0-9-]{4,20}$'),
    attestation_version text NOT NULL CHECK (attestation_version ~ '^[A-Za-z0-9._-]{1,40}$'),
    authorization_id uuid,
    actor text NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

-- No foreign key on case_id: an audit write must never wait on, or be undone with, a case lock.
CREATE TABLE representative_audit (
    event_id uuid PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    action text NOT NULL,
    actor text NOT NULL,
    case_id uuid,
    authorization_id uuid,
    outcome text NOT NULL,
    reason_codes jsonb NOT NULL
);
CREATE INDEX representative_audit_case ON representative_audit(case_id, occurred_at);

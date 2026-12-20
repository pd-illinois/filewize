-- Additive. A face check that happens before a claim is filed. It is held here, bound to the
-- taxpayer, and copied onto the case inside the filing transaction (single use). The existing
-- case-bound face tables are untouched. No image, face template or browser token is stored.
CREATE TABLE face_proofing_drafts (
    draft_id uuid PRIMARY KEY,
    taxpayer_id uuid NOT NULL,
    consent_version text NOT NULL CHECK (consent_version ~ '^[A-Za-z0-9._-]{1,40}$'),
    consented_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    case_id uuid REFERENCES cases(case_id),
    CHECK ((consumed_at IS NULL) = (case_id IS NULL))
);
CREATE INDEX face_proofing_drafts_taxpayer ON face_proofing_drafts(taxpayer_id, created_at);

CREATE TABLE face_proofing_draft_attempts (
    transaction_ref text PRIMARY KEY CHECK (transaction_ref ~ '^idv_[A-Za-z0-9_-]{8,64}$'),
    draft_id uuid NOT NULL REFERENCES face_proofing_drafts(draft_id),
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
CREATE INDEX face_proofing_draft_attempts_draft ON face_proofing_draft_attempts(draft_id, created_at);
CREATE UNIQUE INDEX face_proofing_draft_one_pending ON face_proofing_draft_attempts(draft_id)
    WHERE status = 'pending';

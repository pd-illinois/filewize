-- Additive. One row per (auto-released case, channel). Rows are staged in the same transaction
-- that confirms the release and hold no content: the message is built from the persisted policy
-- decision and assessments when it is sent.
CREATE TABLE auto_release_notice_outbox (
    case_id uuid NOT NULL REFERENCES cases(case_id),
    channel text NOT NULL CHECK (channel IN ('teams','email')),
    created_at timestamptz NOT NULL,
    send_state text NOT NULL DEFAULT 'pending'
        CHECK (send_state IN ('pending','sending','uncertain','sent','blocked')),
    attempts integer NOT NULL DEFAULT 0,
    sending_at timestamptz,
    next_attempt_at timestamptz,
    delivery_reason text,
    PRIMARY KEY (case_id, channel)
);
CREATE INDEX auto_release_notice_pending ON auto_release_notice_outbox(created_at)
    WHERE send_state IN ('pending','sending');

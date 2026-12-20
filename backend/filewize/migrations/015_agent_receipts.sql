-- Additive. One row per first "accepted" delivery event; no history is backfilled.
CREATE TABLE agent_receipt_outbox (
    event_id uuid PRIMARY KEY REFERENCES agent_delivery_events(event_id),
    work_id uuid NOT NULL REFERENCES agent_delivery_work(work_id),
    role text NOT NULL CHECK (role IN ('FraudScoring','Verification')),
    created_at timestamptz NOT NULL,
    send_state text NOT NULL DEFAULT 'pending'
        CHECK (send_state IN ('pending','sending','uncertain','sent','blocked')),
    attempts integer NOT NULL DEFAULT 0,
    sending_at timestamptz,
    next_attempt_at timestamptz,
    delivery_reason text
);
CREATE INDEX agent_receipt_pending ON agent_receipt_outbox(created_at)
    WHERE send_state IN ('pending','sending');

-- Additive. Completion receipts reuse the receipt outbox; existing rows stay 'accepted'.
ALTER TABLE agent_receipt_outbox
    ADD COLUMN kind text NOT NULL DEFAULT 'accepted'
        CHECK (kind IN ('accepted','completed'));

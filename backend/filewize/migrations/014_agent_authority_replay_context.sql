ALTER TABLE agent_authority_replies
    ADD COLUMN replay_context jsonb,
    ADD COLUMN suppressed_at timestamptz,
    ADD COLUMN suppression_code text,
    ADD CONSTRAINT agent_authority_reply_suppression_consistent CHECK (
        (suppressed_at IS NULL AND suppression_code IS NULL)
        OR (suppressed_at IS NOT NULL AND suppression_code IS NOT NULL)
    );

-- Additive. Records which taxpayer action an AwaitingTaxpayer case is waiting for, so taxpayer
-- status answers can say "documents" or "identity verification" instead of a generic notice.
-- It is a closed code, never free text or a risk signal; no history is backfilled (NULL means
-- the reason was not recorded) and it is only meaningful while state = 'AwaitingTaxpayer'.
ALTER TABLE cases ADD COLUMN action_reason text
    CHECK (action_reason IN ('documents_required', 'proofing_required'));

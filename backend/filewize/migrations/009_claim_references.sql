ALTER TABLE cases ADD COLUMN claim_reference text;
ALTER TABLE cases ADD CONSTRAINT cases_claim_reference_unique UNIQUE (claim_reference);

CREATE FUNCTION assign_claim_reference() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    candidate text;
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.claim_reference IS NOT NULL THEN
        IF NEW.claim_reference IS DISTINCT FROM OLD.claim_reference THEN
            RAISE EXCEPTION 'claim_reference_is_immutable';
        END IF;
        RETURN NEW;
    END IF;
    LOOP
        candidate := 'FW-' || to_char(NEW.created_at AT TIME ZONE 'UTC', 'YYYY')
            || '-' || upper(substr(replace(gen_random_uuid()::text, '-', ''), 1, 8));
        PERFORM pg_advisory_xact_lock(hashtextextended('claim-reference:' || candidate, 0));
        EXIT WHEN NOT EXISTS (SELECT 1 FROM cases WHERE claim_reference = candidate);
    END LOOP;
    NEW.claim_reference := candidate;
    RETURN NEW;
END;
$$;

CREATE TRIGGER cases_claim_reference
BEFORE INSERT OR UPDATE OF claim_reference ON cases
FOR EACH ROW EXECUTE FUNCTION assign_claim_reference();

UPDATE cases SET claim_reference = NULL;
ALTER TABLE cases ALTER COLUMN claim_reference SET NOT NULL;
ALTER TABLE cases ADD CONSTRAINT cases_claim_reference_format
    CHECK (claim_reference ~ '^FW-[0-9]{4}-[A-F0-9]{8}$');

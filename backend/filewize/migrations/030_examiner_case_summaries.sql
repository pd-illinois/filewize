-- Examiner Assistant case summaries. Additive; nothing is backfilled. A summary is a generated
-- Word document holding statuses, reason codes, opaque references and workbench links only:
-- never ID numbers, dates of birth, addresses, extracted ID values, raw images or free text.
-- Rows are immutable; a later request for a changed case creates a new row.
CREATE TABLE examiner_case_summaries (
    summary_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    record_version integer NOT NULL CHECK (record_version > 0),
    package_id uuid NOT NULL,
    requested_by uuid NOT NULL,
    generated_by text NOT NULL,
    generated_at timestamptz NOT NULL,
    filename text NOT NULL CHECK (filename ~ '^[A-Za-z0-9._-]{1,120}$'),
    document_sha256 text NOT NULL CHECK (document_sha256 ~ '^[a-f0-9]{64}$'),
    document bytea NOT NULL CHECK (octet_length(document) BETWEEN 1 AND 1048576)
);
ALTER TABLE examiner_assistant_requests DROP CONSTRAINT examiner_assistant_requests_command_check;
ALTER TABLE examiner_assistant_requests ADD CONSTRAINT examiner_assistant_requests_command_check
    CHECK (command IN ('get_package','build_package','decision_status','build_summary'));
CREATE INDEX examiner_case_summaries_latest ON examiner_case_summaries(case_id, generated_at DESC);
CREATE TRIGGER examiner_case_summaries_immutable BEFORE UPDATE OR DELETE ON examiner_case_summaries
    FOR EACH ROW EXECUTE FUNCTION examiner_records_immutable();

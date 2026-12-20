-- Examiner evidence packages. Additive; nothing is backfilled. A package holds opaque
-- references, statuses and reason codes only: never raw images, extracted ID values,
-- provider assertions, challenge tokens or free text. Packages are immutable; a changed
-- case produces a new package_version. A recommendation is advisory and is not a decision.
CREATE TABLE examiner_packages (
    package_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    package_version integer NOT NULL CHECK (package_version > 0),
    record_version integer NOT NULL CHECK (record_version > 0),
    evidence_version integer NOT NULL CHECK (evidence_version > 0),
    policy_version text NOT NULL,
    decision_id uuid NOT NULL,
    outcome text NOT NULL CHECK (outcome IN
        ('eligible_for_release_review','keep_on_hold','manual_review_required',
         'verification_incomplete')),
    recommendation text NOT NULL CHECK (recommendation IN
        ('recommend_release_review','recommend_retain_hold','needs_more_evidence')),
    status text NOT NULL CHECK (status IN ('ready','incomplete')),
    simulation boolean NOT NULL,
    content jsonb NOT NULL,
    content_sha256 text NOT NULL,
    assembled_by text NOT NULL,
    assembled_at timestamptz NOT NULL,
    UNIQUE (case_id, package_version),
    UNIQUE (case_id, content_sha256)
);
CREATE INDEX examiner_packages_latest ON examiner_packages(case_id, package_version DESC);

CREATE FUNCTION examiner_records_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'examiner package records are immutable';
END $$;
CREATE TRIGGER examiner_packages_immutable BEFORE UPDATE OR DELETE ON examiner_packages
    FOR EACH ROW EXECUTE FUNCTION examiner_records_immutable();

-- Append-only audit; no foreign keys so history is independent of the case and package rows.
CREATE TABLE examiner_package_audit (
    event_id uuid PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    action text NOT NULL CHECK (action IN ('package_assembled','package_reused')),
    actor text NOT NULL,
    case_id uuid NOT NULL,
    package_id uuid NOT NULL,
    recommendation text NOT NULL,
    policy_version text NOT NULL
);
CREATE INDEX examiner_package_audit_case ON examiner_package_audit(case_id, occurred_at);
CREATE TRIGGER examiner_package_audit_immutable BEFORE UPDATE OR DELETE ON examiner_package_audit
    FOR EACH ROW EXECUTE FUNCTION examiner_records_immutable();

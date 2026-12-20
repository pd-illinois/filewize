-- Binds an examiner's decision request to the exact evidence package they reviewed.
-- The binding is immutable: a retried request_id must match it exactly. Rows hold ids and
-- opaque codes only. The decision itself is still staged and executed by the existing
-- examiner-decision workflow; these rows never authorize a release.
CREATE TABLE examiner_package_decisions (
    request_id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES cases(case_id),
    package_id uuid NOT NULL REFERENCES examiner_packages(package_id),
    actor_id uuid NOT NULL,
    expected_record_version integer NOT NULL CHECK (expected_record_version > 0),
    action text NOT NULL CHECK (action IN ('release_hold_simulated','retain_hold')),
    rationale text NOT NULL CHECK (rationale IN
        ('reviewed_synthetic_evidence','additional_review_required')),
    requested_at timestamptz NOT NULL
);
CREATE INDEX examiner_package_decisions_case ON examiner_package_decisions(case_id, requested_at);
CREATE TRIGGER examiner_package_decisions_immutable
    BEFORE UPDATE OR DELETE ON examiner_package_decisions
    FOR EACH ROW EXECUTE FUNCTION examiner_records_immutable();

-- Append-only; no foreign keys so history is independent of the case and package rows.
CREATE TABLE examiner_decision_audit (
    event_id uuid PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    action text NOT NULL CHECK (action IN
        ('decision_requested','decision_staged','decision_rejected')),
    actor_id uuid NOT NULL,
    case_id uuid NOT NULL,
    package_id uuid NOT NULL,
    request_id uuid NOT NULL,
    decision_action text NOT NULL,
    outcome_code text NOT NULL CHECK (outcome_code ~ '^[a-z0-9_]{1,64}$')
);
CREATE INDEX examiner_decision_audit_request ON examiner_decision_audit(request_id, occurred_at);
CREATE TRIGGER examiner_decision_audit_immutable
    BEFORE UPDATE OR DELETE ON examiner_decision_audit
    FOR EACH ROW EXECUTE FUNCTION examiner_records_immutable();

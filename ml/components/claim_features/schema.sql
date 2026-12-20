PRAGMA foreign_keys = ON;

CREATE TABLE sources (
    source_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('published_aggregate', 'generated_scenario', 'observed')),
    admission TEXT NOT NULL CHECK (admission IN ('admitted', 'pending', 'blocked', 'unavailable')),
    release TEXT NOT NULL,
    reference TEXT NOT NULL
) STRICT;

CREATE TABLE entities (
    entity_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources
) STRICT;

CREATE TABLE filings (
    claim_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    entity_id TEXT NOT NULL REFERENCES entities,
    source_id TEXT NOT NULL REFERENCES sources,
    tax_year INTEGER NOT NULL CHECK (tax_year BETWEEN 1900 AND 2100),
    submitted_at TEXT NOT NULL,
    available_at TEXT NOT NULL CHECK (available_at >= submitted_at),
    scoring_at TEXT NOT NULL CHECK (scoring_at >= available_at),
    wages_cents INTEGER NOT NULL CHECK (wages_cents BETWEEN 0 AND 1000000000000),
    withholding_cents INTEGER NOT NULL CHECK (withholding_cents BETWEEN 0 AND 1000000000000),
    requested_refund_cents INTEGER NOT NULL CHECK (requested_refund_cents BETWEEN 0 AND 1000000000000),
    device_id TEXT,
    telemetry_coverage TEXT NOT NULL CHECK (telemetry_coverage IN ('complete', 'partial', 'unavailable')),
    scenario_family TEXT NOT NULL,
    hard_negative INTEGER NOT NULL CHECK (hard_negative IN (0, 1)),
    PRIMARY KEY (claim_id, version),
    UNIQUE (claim_id, version, entity_id)
) STRICT;

CREATE TABLE evidence (
    evidence_id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    entity_id TEXT NOT NULL,
    source_id TEXT NOT NULL REFERENCES sources,
    base_family_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('wage_statement', 'identity_document')),
    template_id TEXT NOT NULL,
    form_year INTEGER NOT NULL CHECK (form_year BETWEEN 1900 AND 2100),
    occurred_at TEXT NOT NULL,
    available_at TEXT NOT NULL CHECK (available_at >= occurred_at),
    extracted_wages_cents INTEGER CHECK (extracted_wages_cents BETWEEN 0 AND 1000000000000),
    capture_quality REAL CHECK (capture_quality BETWEEN 0 AND 1),
    FOREIGN KEY (claim_id, version, entity_id) REFERENCES filings (claim_id, version, entity_id)
) STRICT;

CREATE TABLE session_events (
    event_id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL REFERENCES entities,
    source_id TEXT NOT NULL REFERENCES sources,
    device_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('filing_submitted', 'session_started')),
    occurred_at TEXT NOT NULL,
    available_at TEXT NOT NULL CHECK (available_at >= occurred_at)
) STRICT;

CREATE TABLE history (
    history_id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL REFERENCES entities,
    source_id TEXT NOT NULL REFERENCES sources,
    occurred_at TEXT NOT NULL,
    available_at TEXT NOT NULL CHECK (available_at >= occurred_at),
    wages_cents INTEGER NOT NULL CHECK (wages_cents BETWEEN 0 AND 1000000000000),
    UNIQUE (entity_id, occurred_at)
) STRICT;

CREATE TABLE verification_attempts (
    attempt_id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    entity_id TEXT NOT NULL,
    source_id TEXT NOT NULL REFERENCES sources,
    provider_session_id TEXT NOT NULL,
    method TEXT NOT NULL CHECK (method = 'simulated_check'),
    assurance TEXT NOT NULL CHECK (assurance = 'not_assessed'),
    outcome TEXT NOT NULL CHECK (outcome IN ('passed', 'failed', 'unavailable')),
    occurred_at TEXT NOT NULL,
    available_at TEXT NOT NULL CHECK (available_at >= occurred_at),
    FOREIGN KEY (claim_id, version, entity_id) REFERENCES filings (claim_id, version, entity_id)
) STRICT;

CREATE TABLE outcomes (
    outcome_id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    entity_id TEXT NOT NULL,
    source_id TEXT NOT NULL REFERENCES sources,
    target_type TEXT NOT NULL CHECK (target_type IN (
        'tax_identity_fraud', 'document_alteration', 'identity_ownership'
    )),
    evidence_id TEXT REFERENCES evidence,
    value TEXT NOT NULL,
    label_basis TEXT NOT NULL CHECK (label_basis = 'scenario_author_intent'),
    occurred_at TEXT NOT NULL,
    available_at TEXT NOT NULL CHECK (available_at >= occurred_at),
    CHECK (
        (target_type = 'tax_identity_fraud' AND evidence_id IS NULL
            AND value IN ('fraud', 'legitimate', 'unknown'))
        OR (target_type = 'document_alteration' AND evidence_id IS NOT NULL
            AND value IN ('altered', 'unaltered', 'unknown'))
        OR (target_type = 'identity_ownership' AND evidence_id IS NULL AND value = 'unknown')
    ),
    FOREIGN KEY (claim_id, version, entity_id) REFERENCES filings (claim_id, version, entity_id)
) STRICT;

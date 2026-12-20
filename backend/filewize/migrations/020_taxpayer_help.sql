-- Taxpayer Help exchange. No historical data is backfilled and no free text is stored.
CREATE TABLE help_requests (
    request_id uuid PRIMARY KEY,
    intent_hash text NOT NULL,
    taxpayer_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    command text NOT NULL CHECK (command IN ('claim_status','verification_request','inquiry')),
    created_at timestamptz NOT NULL
);
CREATE TABLE help_replies (
    request_id uuid PRIMARY KEY REFERENCES help_requests(request_id),
    payload jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    published_at timestamptz
);
CREATE TABLE taxpayer_inquiries (
    inquiry_id uuid PRIMARY KEY,
    request_id uuid NOT NULL UNIQUE REFERENCES help_requests(request_id),
    case_id uuid NOT NULL REFERENCES cases(case_id),
    taxpayer_id uuid NOT NULL,
    examiner_id uuid NOT NULL,
    category text NOT NULL CHECK (category IN ('claim_status','verification_help','other')),
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
    created_at timestamptz NOT NULL
);
-- One open inquiry per case keeps repeated taxpayer chat from flooding the assigned examiner.
CREATE UNIQUE INDEX taxpayer_inquiries_one_open ON taxpayer_inquiries(case_id)
    WHERE status = 'open';

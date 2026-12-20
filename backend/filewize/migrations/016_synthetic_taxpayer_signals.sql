-- Synthetic-only behavioural signals for the Fraud Scoring tools. No real taxpayer, device
-- or identity data may be loaded here. The persona is a simulation input and must never be
-- returned to an agent, because it would leak the evaluation label.
CREATE TABLE synthetic_taxpayer_profiles (
    taxpayer_id uuid PRIMARY KEY,
    persona text NOT NULL CHECK (persona IN (
        'established_clean', 'new_filer', 'legit_moved', 'legit_shared_device',
        'legit_prior_verification_failure', 'suspicious_takeover')),
    seed bigint NOT NULL,
    dataset_version text NOT NULL CHECK (length(dataset_version) BETWEEN 1 AND 64),
    anchor_at timestamptz NOT NULL,
    assigned_at timestamptz NOT NULL
);

CREATE TABLE synthetic_history_events (
    event_id uuid PRIMARY KEY,
    taxpayer_id uuid NOT NULL
        REFERENCES synthetic_taxpayer_profiles(taxpayer_id) ON DELETE CASCADE,
    event_type text NOT NULL CHECK (event_type IN (
        'prior_filing', 'refund_destination_change', 'identity_info_change',
        'identity_mismatch', 'identity_verification_failure', 'fraud_confirmed')),
    occurred_at timestamptz NOT NULL,
    refund_cents integer CHECK (refund_cents >= 0),
    CHECK ((event_type = 'prior_filing') = (refund_cents IS NOT NULL))
);
CREATE INDEX synthetic_history_events_taxpayer
    ON synthetic_history_events(taxpayer_id, occurred_at DESC);

-- A shared device is modelled by several taxpayer ids holding sightings of one device_ref.
-- owner_taxpayer_id is the profile that generated the row, so a refresh cascades cleanly.
CREATE TABLE synthetic_device_sightings (
    sighting_id uuid PRIMARY KEY,
    owner_taxpayer_id uuid NOT NULL
        REFERENCES synthetic_taxpayer_profiles(taxpayer_id) ON DELETE CASCADE,
    taxpayer_id uuid NOT NULL,
    device_ref text NOT NULL CHECK (device_ref ~ '^dev-[0-9a-f]{16}$'),
    device_type text NOT NULL CHECK (device_type IN ('desktop', 'mobile', 'tablet', 'unknown')),
    first_seen_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL,
    reputation_score numeric(5, 2) CHECK (reputation_score BETWEEN 0 AND 100),
    CHECK (last_seen_at >= first_seen_at)
);
CREATE INDEX synthetic_device_sightings_taxpayer
    ON synthetic_device_sightings(taxpayer_id, first_seen_at DESC);
CREATE INDEX synthetic_device_sightings_device
    ON synthetic_device_sightings(device_ref, last_seen_at DESC);

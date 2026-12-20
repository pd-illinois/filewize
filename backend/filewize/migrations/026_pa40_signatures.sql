-- Additive. Append-only record of the taxpayer's demo signature on a generated PA-40 review.
-- A signature is a taxpayer attestation about the numbers shown; it is never identity proof.
CREATE TABLE pa40_signatures (
    signature_id uuid PRIMARY KEY,
    review_id uuid NOT NULL REFERENCES document_reviews(review_id),
    taxpayer_id uuid NOT NULL,
    method text NOT NULL CHECK (method IN ('drawn','typed')),
    signed_name text NOT NULL CHECK (char_length(signed_name) BETWEEN 2 AND 160),
    signature_image bytea CHECK (signature_image IS NULL OR octet_length(signature_image) <= 100000),
    image_sha256 text CHECK (image_sha256 IS NULL OR image_sha256 ~ '^[0-9a-f]{64}$'),
    binding_digest text NOT NULL CHECK (binding_digest ~ '^[0-9a-f]{64}$'),
    declaration_version text NOT NULL CHECK (declaration_version ~ '^[A-Za-z0-9._-]{1,40}$'),
    actor text NOT NULL,
    signed_at timestamptz NOT NULL,
    CHECK ((method = 'drawn') = (signature_image IS NOT NULL))
);
CREATE INDEX pa40_signatures_review ON pa40_signatures(review_id, signed_at DESC);

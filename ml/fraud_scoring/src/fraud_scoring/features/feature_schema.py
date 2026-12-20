"""Versioned model-input contract shared by training and inference."""

from dataclasses import dataclass

FEATURE_SCHEMA_VERSION = "tax-fraud-features-v1"
FILING_CHANNELS = ("online", "preparer", "paper", "unknown")
DEVICE_TYPES = ("desktop", "mobile", "tablet", "unknown")


@dataclass(frozen=True)
class FeatureDefinition:
    name: str
    data_type: str
    description: str
    missing_policy: str
    minimum: float | None = None
    maximum: float | None = None
    minimum_exclusive: bool = False


FEATURES = (
    FeatureDefinition("tax_year", "int16", "Return tax year.", "Required.", 1900, 2100),
    FeatureDefinition(
        "reported_income",
        "float64",
        "Reported synthetic income in dollars.",
        "Required; finite and positive.",
        0,
        minimum_exclusive=True,
    ),
    FeatureDefinition(
        "refund_requested",
        "float64",
        "Requested refund in dollars.",
        "Required; finite and non-negative.",
        0,
    ),
    FeatureDefinition(
        "refund_to_income_ratio",
        "float64",
        "Requested refund divided by reported income.",
        "Derived; requires positive income.",
        0,
    ),
    FeatureDefinition(
        "refund_change_percentage",
        "float64",
        "Percent change from the latest point-in-time prior refund.",
        "Zero sentinel when prior refund is absent or zero; see has_prior_refund.",
    ),
    FeatureDefinition(
        "has_prior_refund", "bool", "A non-zero prior refund is available.", "Always present."
    ),
    FeatureDefinition(
        "refund_destination_changed",
        "bool",
        "Current filing reports a changed refund destination.",
        "Required Boolean.",
    ),
    FeatureDefinition(
        "prior_filings_24h",
        "int32",
        "Prior same-taxpayer filings in the trailing 24 hours.",
        "Derived from prior events; zero when none is observed.",
        0,
    ),
    FeatureDefinition(
        "days_since_previous_filing",
        "float64",
        "Days since the latest prior same-taxpayer filing.",
        "Zero sentinel when no prior filing; see has_prior_filing.",
        0,
    ),
    FeatureDefinition("has_prior_filing", "bool", "A prior filing is observed.", "Always present."),
    FeatureDefinition(
        "historical_filing_count",
        "int32",
        "Count of prior same-taxpayer filing events.",
        "Derived from prior events; zero when none is observed.",
        0,
    ),
    FeatureDefinition(
        "device_first_seen_days",
        "float64",
        "Days since the device was first seen.",
        "Required; finite and non-negative.",
        0,
        36500,
    ),
    FeatureDefinition(
        "is_new_device",
        "bool",
        "Device first-seen age is at most 30 days.",
        "Derived from device_first_seen_days.",
    ),
    FeatureDefinition(
        "device_reputation_score",
        "float64",
        "Synthetic or verified upstream device score from 0 to 100.",
        "Zero sentinel when missing; see device_reputation_score_missing.",
        0,
        100,
    ),
    FeatureDefinition(
        "device_reputation_score_missing",
        "bool",
        "Device reputation score was not provided.",
        "Always present.",
    ),
    FeatureDefinition(
        "prior_device_other_taxpayer_count_30d",
        "int32",
        "Distinct other taxpayer groups on this device in the prior 30 days.",
        "Derived from events strictly before filing; zero when none is observed.",
        0,
    ),
    FeatureDefinition(
        "device_used_by_multiple_taxpayer_profiles",
        "bool",
        "At least one other taxpayer group used the device in the prior 30 days.",
        "Derived from prior device events, never whole-dataset counts.",
    ),
    FeatureDefinition(
        "telemetry_complete",
        "bool",
        "Caller attests that supplied historical telemetry is complete for this score.",
        "Required explicit Boolean; never inferred from an empty history.",
    ),
    FeatureDefinition(
        "identity_mismatch_flag",
        "bool",
        "Identity mismatch signal available at scoring time.",
        "Required Boolean.",
    ),
    FeatureDefinition(
        "historical_filing_match",
        "bool",
        "Current identity agrees with available prior filing information.",
        "Required Boolean.",
    ),
    FeatureDefinition(
        "identity_information_changed",
        "bool",
        "Identity information is reported as changed.",
        "Required Boolean.",
    ),
    FeatureDefinition(
        "prior_identity_verification_failure",
        "bool",
        "A prior identity-verification attempt failed.",
        "Required Boolean.",
    ),
    FeatureDefinition(
        "prior_fraud_confirmed",
        "bool",
        "A prior fraud outcome was confirmed before this filing.",
        "Required Boolean.",
    ),
    FeatureDefinition(
        "prior_year_filing_consistency",
        "float64",
        "Point-in-time prior-year filing consistency score.",
        "Zero sentinel when missing; see prior_year_filing_consistency_missing.",
        0,
        1,
    ),
    FeatureDefinition(
        "prior_year_filing_consistency_missing",
        "bool",
        "Prior-year consistency score was not provided.",
        "Always present.",
    ),
    *(
        FeatureDefinition(
            f"filing_channel__{category}",
            "uint8",
            f"One-hot filing channel: {category}.",
            "Missing categories map to unknown.",
            0,
            1,
        )
        for category in FILING_CHANNELS
    ),
    *(
        FeatureDefinition(
            f"device_type__{category}",
            "uint8",
            f"One-hot device type: {category}.",
            "Missing categories map to unknown.",
            0,
            1,
        )
        for category in DEVICE_TYPES
    ),
)
FEATURE_COLUMNS = tuple(feature.name for feature in FEATURES)
FEATURE_TYPES = {feature.name: feature.data_type for feature in FEATURES}

RAW_REQUIRED_COLUMNS = frozenset(
    {
        "return_id",
        "tax_year",
        "filing_timestamp",
        "reported_income",
        "refund_requested",
        "refund_destination_changed",
        "device_first_seen_days",
        "identity_mismatch_flag",
        "historical_filing_match",
        "identity_information_changed",
        "prior_identity_verification_failure",
        "prior_fraud_confirmed",
    }
)
IDENTITY_GROUP_COLUMNS = ("return_id", "taxpayer_group_id", "device_group_id")
HISTORY_EVENT_COLUMNS = (
    "event_id",
    "taxpayer_group_id",
    "device_group_id",
    "occurred_at",
    "available_at",
    "refund_requested",
)
FORBIDDEN_PREDICTOR_COLUMNS = frozenset(
    {
        "fraud_label",
        "scenario",
        "taxpayer_group_id",
        "device_group_id",
    }
)

import numpy as np
import pandas as pd
import pytest

from fraud_scoring.features.feature_engineering import (
    build_training_data,
    transform_features,
)
from fraud_scoring.features.feature_schema import (
    FEATURE_COLUMNS,
    FEATURE_SCHEMA_VERSION,
    FEATURE_TYPES,
)
from fraud_scoring.features.feature_validation import validate_group_separation


def _fixture():
    records = pd.DataFrame(
        [
            {
                "return_id": "return-1",
                "tax_year": 2024,
                "filing_timestamp": "2025-01-01T00:00:00Z",
                "filing_channel": "online",
                "reported_income": 50_000.0,
                "refund_requested": 1_000.0,
                "refund_to_income_ratio": 999.0,
                "refund_destination_changed": False,
                "refund_change_percentage": 999.0,
                "filing_velocity_24h": 99,
                "days_since_previous_filing": 999,
                "historical_filing_count": 999,
                "device_used_by_multiple_taxpayer_profiles": True,
                "is_new_device": False,
                "device_reputation_score": 90.0,
                "device_type": "desktop",
                "device_first_seen_days": 10,
                "identity_mismatch_flag": False,
                "historical_filing_match": True,
                "identity_information_changed": False,
                "prior_identity_verification_failure": False,
                "prior_fraud_confirmed": False,
                "prior_year_filing_consistency": 0.9,
                "fraud_label": 0,
            },
            {
                "return_id": "return-2",
                "tax_year": 2024,
                "filing_timestamp": "2025-01-01T12:00:00Z",
                "filing_channel": "preparer",
                "reported_income": 60_000.0,
                "refund_requested": 1_200.0,
                "refund_destination_changed": True,
                "device_reputation_score": None,
                "device_type": "mobile",
                "device_first_seen_days": 50,
                "identity_mismatch_flag": True,
                "historical_filing_match": False,
                "identity_information_changed": True,
                "prior_identity_verification_failure": False,
                "prior_fraud_confirmed": False,
                "prior_year_filing_consistency": None,
                "fraud_label": 1,
            },
            {
                "return_id": "return-3",
                "tax_year": 2024,
                "filing_timestamp": "2025-01-01T10:00:00Z",
                "filing_channel": None,
                "reported_income": 40_000.0,
                "refund_requested": 800.0,
                "refund_destination_changed": False,
                "device_reputation_score": 50.0,
                "device_type": None,
                "device_first_seen_days": 400,
                "identity_mismatch_flag": False,
                "historical_filing_match": True,
                "identity_information_changed": False,
                "prior_identity_verification_failure": False,
                "prior_fraud_confirmed": False,
                "prior_year_filing_consistency": 0.5,
                "fraud_label": 0,
            },
        ]
    )
    groups = pd.DataFrame(
        [
            ("return-1", "taxpayer-1", "device-1", "normal"),
            ("return-2", "taxpayer-1", "device-1", "normal"),
            ("return-3", "taxpayer-2", "device-1", "legitimate_unusual"),
        ],
        columns=["return_id", "taxpayer_group_id", "device_group_id", "scenario"],
    )
    return records, groups


def test_training_and_inference_share_exact_ordered_point_in_time_schema():
    records, groups = _fixture()
    features, labels = build_training_data(records, groups, telemetry_complete=True)

    assert tuple(features.columns) == FEATURE_COLUMNS
    assert {column: str(dtype) for column, dtype in features.dtypes.items()} == FEATURE_TYPES
    assert labels.tolist() == [0, 1, 0]
    later = features.iloc[1]
    assert later["refund_to_income_ratio"] == pytest.approx(0.02)
    assert later["refund_change_percentage"] == pytest.approx(20.0)
    assert later["prior_filings_24h"] == 1
    assert later["historical_filing_count"] == 1
    assert later["days_since_previous_filing"] == pytest.approx(0.5)
    assert later["prior_device_other_taxpayer_count_30d"] == 1
    assert later["device_used_by_multiple_taxpayer_profiles"]
    assert later["device_reputation_score_missing"]
    assert later["prior_year_filing_consistency_missing"]
    assert later["filing_channel__preparer"] == 1
    assert later["device_type__mobile"] == 1
    assert "fraud_label" not in features
    assert "scenario" not in features
    assert "device_group_id" not in features

    history = (
        records.drop(columns="fraud_label")
        .merge(groups[["return_id", "taxpayer_group_id", "device_group_id"]], on="return_id")
        .rename(columns={"return_id": "event_id", "filing_timestamp": "occurred_at"})
    )
    history["available_at"] = history["occurred_at"]
    history = history[
        [
            "event_id",
            "taxpayer_group_id",
            "device_group_id",
            "occurred_at",
            "available_at",
            "refund_requested",
        ]
    ]
    online = transform_features(
        records.iloc[[1]].drop(columns="fraud_label"),
        groups.iloc[[1]],
        telemetry_complete=True,
        history_events=history[history["event_id"] != "return-2"],
    )
    pd.testing.assert_frame_equal(features.iloc[[1]].reset_index(drop=True), online)
    assert FEATURE_SCHEMA_VERSION == "tax-fraud-features-v1"


def test_future_events_and_unavailable_events_do_not_change_prior_features():
    records, groups = _fixture()
    first_only = transform_features(
        records.iloc[[0]].drop(columns="fraud_label"),
        groups.iloc[[0]],
        telemetry_complete=True,
    )
    with_future = transform_features(
        records.iloc[[0, 1]].drop(columns="fraud_label"),
        groups.iloc[[0, 1]],
        telemetry_complete=True,
    )
    pd.testing.assert_frame_equal(first_only, with_future.iloc[[0]].reset_index(drop=True))

    current = records.iloc[[1]].drop(columns="fraud_label")
    current_groups = groups.iloc[[1]]
    history = pd.DataFrame(
        [
            (
                "late",
                "taxpayer-1",
                "device-1",
                "2025-01-01T10:00:00Z",
                "2025-01-01T13:00:00Z",
                500,
            ),
            (
                "same-time",
                "taxpayer-1",
                "device-1",
                "2025-01-01T12:00:00Z",
                "2025-01-01T12:00:00Z",
                500,
            ),
            (
                "prior",
                "taxpayer-1",
                "device-1",
                "2025-01-01T11:00:00Z",
                "2025-01-01T12:00:00Z",
                1000,
            ),
        ],
        columns=[
            "event_id",
            "taxpayer_group_id",
            "device_group_id",
            "occurred_at",
            "available_at",
            "refund_requested",
        ],
    )
    features = transform_features(
        current,
        current_groups,
        telemetry_complete=False,
        history_events=history,
    )
    assert features.iloc[0]["prior_filings_24h"] == 1
    assert features.iloc[0]["historical_filing_count"] == 1
    assert features.iloc[0]["telemetry_complete"] == np.bool_(False)
    assert features.iloc[0]["refund_change_percentage"] == pytest.approx(20.0)


def test_raw_precomputed_summary_fields_are_not_trusted():
    records, groups = _fixture()
    baseline = transform_features(
        records.drop(columns="fraud_label"), groups, telemetry_complete=True
    )
    for column, value in (
        ("refund_to_income_ratio", 12345),
        ("refund_change_percentage", -999),
        ("filing_velocity_24h", 999),
        ("days_since_previous_filing", 999),
        ("historical_filing_count", 999),
        ("device_used_by_multiple_taxpayer_profiles", False),
        ("is_new_device", False),
    ):
        records[column] = value
    actual = transform_features(
        records.drop(columns="fraud_label"), groups, telemetry_complete=True
    )
    pd.testing.assert_frame_equal(baseline, actual)


def test_missing_categories_and_optional_signals_have_explicit_encodings():
    records, groups = _fixture()
    features = transform_features(
        records.drop(columns="fraud_label"), groups, telemetry_complete=False
    )
    assert features.loc[2, "filing_channel__unknown"] == 1
    assert features.loc[2, "device_type__unknown"] == 1
    assert features.loc[1, "device_reputation_score"] == 0
    assert features.loc[1, "prior_year_filing_consistency"] == 0
    assert not features.loc[1, "telemetry_complete"]


@pytest.mark.parametrize(
    "corruption",
    [
        "negative_refund",
        "invalid_channel",
        "target_in_predictors",
        "mismatched_groups",
        "non_boolean_signal",
    ],
)
def test_invalid_or_leaking_inputs_are_rejected(corruption):
    records, groups = _fixture()
    records = records.drop(columns="fraud_label")
    if corruption == "negative_refund":
        records.loc[0, "refund_requested"] = -1
    elif corruption == "invalid_channel":
        records.loc[0, "filing_channel"] = "unrecognized"
    elif corruption == "target_in_predictors":
        records["fraud_label"] = 0
    elif corruption == "non_boolean_signal":
        records["identity_mismatch_flag"] = records["identity_mismatch_flag"].astype(object)
        records.loc[0, "identity_mismatch_flag"] = 1
    else:
        groups.loc[0, "device_group_id"] = None
    with pytest.raises(ValueError):
        transform_features(records, groups, telemetry_complete=True)


def test_group_separation_rejects_taxpayer_or_device_overlap():
    _, groups = _fixture()
    split_a = groups.iloc[:1]
    split_b = groups.iloc[1:].copy()
    with pytest.raises(ValueError, match="taxpayer_group_id"):
        validate_group_separation({"train": split_a, "test": split_b})
    split_b["taxpayer_group_id"] = "taxpayer-3"
    with pytest.raises(ValueError, match="device_group_id"):
        validate_group_separation({"train": split_a, "test": split_b})


def test_naive_timestamps_and_pre_available_history_are_rejected():
    records, groups = _fixture()
    records.loc[0, "filing_timestamp"] = "2025-01-01T00:00:00"
    with pytest.raises(ValueError, match="timezone-aware"):
        transform_features(
            records.drop(columns="fraud_label"),
            groups,
            telemetry_complete=True,
        )

    records, groups = _fixture()
    history = pd.DataFrame(
        [
            (
                "prior",
                "taxpayer-1",
                "device-1",
                "2025-01-01T10:00:00Z",
                "2025-01-01T09:00:00Z",
                1000,
            )
        ],
        columns=[
            "event_id",
            "taxpayer_group_id",
            "device_group_id",
            "occurred_at",
            "available_at",
            "refund_requested",
        ],
    )
    with pytest.raises(ValueError, match="cannot precede"):
        transform_features(
            records.iloc[[1]].drop(columns="fraud_label"),
            groups.iloc[[1]],
            telemetry_complete=True,
            history_events=history,
        )


def test_non_dataframe_history_and_empty_split_groups_are_rejected():
    records, groups = _fixture()
    predictors = records.drop(columns="fraud_label")
    with pytest.raises(ValueError, match="Group metadata must be"):
        transform_features(predictors, None, telemetry_complete=True)
    with pytest.raises(ValueError, match="History events must be"):
        transform_features(
            predictors,
            groups,
            telemetry_complete=True,
            history_events=[],
        )

    split = groups.iloc[:1].copy()
    split.loc[split.index[0], "taxpayer_group_id"] = None
    with pytest.raises(ValueError, match="must be present and nonempty"):
        validate_group_separation({"train": split})

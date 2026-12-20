"""Shared, point-in-time feature transformation for training and inference."""

import numpy as np
import pandas as pd

from fraud_scoring.features.feature_schema import FEATURE_COLUMNS
from fraud_scoring.features.feature_validation import (
    normalize_group_metadata,
    normalize_history_events,
    normalize_records,
)

HOUR_NS = 60 * 60 * 1_000_000_000
DAY_NS = 24 * HOUR_NS
DEVICE_LOOKBACK_NS = 30 * DAY_NS


def _event_index(events: pd.DataFrame, key: str) -> dict[str, tuple[np.ndarray, ...]]:
    ordered = events.sort_values(["occurred_at", "event_id"], kind="stable")
    columns = (
        ordered["occurred_at"].astype("datetime64[ns, UTC]").astype("int64").to_numpy(),
        ordered["available_at"].astype("datetime64[ns, UTC]").astype("int64").to_numpy(),
        ordered["refund_requested"].to_numpy(dtype="float64"),
        ordered["taxpayer_group_id"].astype(str).to_numpy(),
    )
    return {
        str(group_id): tuple(column[positions] for column in columns)
        for group_id, positions in ordered.groupby(key, sort=False).indices.items()
    }


def _history_features(
    current: pd.DataFrame,
    group_metadata: pd.DataFrame,
    history_events: pd.DataFrame | None,
) -> pd.DataFrame:
    joined = current.merge(
        group_metadata,
        on="return_id",
        how="left",
        validate="one_to_one",
        sort=False,
    )
    current_events = pd.DataFrame(
        {
            "event_id": joined["return_id"],
            "taxpayer_group_id": joined["taxpayer_group_id"],
            "device_group_id": joined["device_group_id"],
            "occurred_at": joined["_filing_timestamp"],
            "available_at": joined["_filing_timestamp"],
            "refund_requested": joined["refund_requested"],
        }
    )
    events = (
        normalize_history_events(history_events)
        if history_events is not None
        else pd.DataFrame(columns=current_events.columns)
    )
    events = pd.concat([events, current_events], ignore_index=True)
    if events["event_id"].duplicated().any():
        raise ValueError("Current and historical event IDs must be unique.")

    taxpayer_events = _event_index(events, "taxpayer_group_id")
    device_events = _event_index(events, "device_group_id")
    count_24h = np.zeros(len(joined), dtype="int32")
    days_since = np.zeros(len(joined), dtype="float64")
    has_prior = np.zeros(len(joined), dtype=bool)
    refund_change = np.zeros(len(joined), dtype="float64")
    has_prior_refund = np.zeros(len(joined), dtype=bool)
    device_other_taxpayers = np.zeros(len(joined), dtype="int32")
    cutoffs = joined["_filing_timestamp"].astype("datetime64[ns, UTC]").astype("int64").to_numpy()
    taxpayers = joined["taxpayer_group_id"].astype(str).to_numpy()
    devices = joined["device_group_id"].astype(str).to_numpy()
    refunds = joined["refund_requested"].to_numpy(dtype="float64")

    for row_index, (taxpayer, device, cutoff, current_refund) in enumerate(
        zip(taxpayers, devices, cutoffs, refunds, strict=True)
    ):
        taxpayer_history = taxpayer_events.get(taxpayer)
        if taxpayer_history is not None:
            occurred, available, historical_refunds, _ = taxpayer_history
            prior = np.flatnonzero((occurred < cutoff) & (available <= cutoff))
            if prior.size:
                has_prior[row_index] = True
                within_day = occurred[prior] >= cutoff - DAY_NS
                count_24h[row_index] = int(within_day.sum())
                latest = prior[np.argmax(occurred[prior])]
                days_since[row_index] = (cutoff - occurred[latest]) / DAY_NS
                previous_refund = historical_refunds[latest]
                if previous_refund > 0:
                    has_prior_refund[row_index] = True
                    refund_change[row_index] = (
                        (current_refund - previous_refund) / previous_refund
                    ) * 100

        device_history = device_events.get(device)
        if device_history is not None:
            occurred, available, _, historical_taxpayers = device_history
            recent = (
                (occurred < cutoff)
                & (occurred >= cutoff - DEVICE_LOOKBACK_NS)
                & (available <= cutoff)
                & (historical_taxpayers != taxpayer)
            )
            device_other_taxpayers[row_index] = len(set(historical_taxpayers[recent]))

    return pd.DataFrame(
        {
            "prior_filings_24h": count_24h,
            "days_since_previous_filing": days_since,
            "has_prior_filing": has_prior,
            "historical_filing_count": np.array(
                [
                    np.count_nonzero(
                        (taxpayer_events[taxpayer][0] < cutoff)
                        & (taxpayer_events[taxpayer][1] <= cutoff)
                    )
                    if taxpayer in taxpayer_events
                    else 0
                    for taxpayer, cutoff in zip(taxpayers, cutoffs, strict=True)
                ],
                dtype="int32",
            ),
            "refund_change_percentage": refund_change,
            "has_prior_refund": has_prior_refund,
            "prior_device_other_taxpayer_count_30d": device_other_taxpayers,
            "device_used_by_multiple_taxpayer_profiles": device_other_taxpayers > 0,
        }
    )


def transform_features(
    records: pd.DataFrame,
    group_metadata: pd.DataFrame,
    *,
    telemetry_complete: bool,
    history_events: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Transform raw filing rows into the single ordered model-input schema."""
    if not isinstance(telemetry_complete, (bool, np.bool_)):
        raise ValueError("telemetry_complete must be explicitly provided as a Boolean.")
    current = normalize_records(records)
    groups = normalize_group_metadata(group_metadata, current)
    historical = _history_features(current, groups, history_events)
    result = pd.DataFrame(
        {
            "tax_year": current["tax_year"].astype("int16"),
            "reported_income": current["reported_income"].astype("float64"),
            "refund_requested": current["refund_requested"].astype("float64"),
            "refund_to_income_ratio": (
                current["refund_requested"] / current["reported_income"]
            ).astype("float64"),
            "refund_change_percentage": historical["refund_change_percentage"],
            "has_prior_refund": historical["has_prior_refund"],
            "refund_destination_changed": current["refund_destination_changed"].astype(bool),
            "prior_filings_24h": historical["prior_filings_24h"].astype("int32"),
            "days_since_previous_filing": historical["days_since_previous_filing"].astype(
                "float64"
            ),
            "has_prior_filing": historical["has_prior_filing"],
            "historical_filing_count": historical["historical_filing_count"].astype("int32"),
            "device_first_seen_days": current["device_first_seen_days"].astype("float64"),
            "is_new_device": current["device_first_seen_days"].le(30),
            "device_reputation_score": current["device_reputation_score"]
            .fillna(0)
            .astype("float64"),
            "device_reputation_score_missing": current["device_reputation_score"].isna(),
            "prior_device_other_taxpayer_count_30d": historical[
                "prior_device_other_taxpayer_count_30d"
            ].astype("int32"),
            "device_used_by_multiple_taxpayer_profiles": historical[
                "device_used_by_multiple_taxpayer_profiles"
            ],
            "telemetry_complete": bool(telemetry_complete),
            "identity_mismatch_flag": current["identity_mismatch_flag"].astype(bool),
            "historical_filing_match": current["historical_filing_match"].astype(bool),
            "identity_information_changed": current["identity_information_changed"].astype(bool),
            "prior_identity_verification_failure": current[
                "prior_identity_verification_failure"
            ].astype(bool),
            "prior_fraud_confirmed": current["prior_fraud_confirmed"].astype(bool),
            "prior_year_filing_consistency": current["prior_year_filing_consistency"]
            .fillna(0)
            .astype("float64"),
            "prior_year_filing_consistency_missing": current[
                "prior_year_filing_consistency"
            ].isna(),
        }
    )
    for category in ("online", "preparer", "paper", "unknown"):
        result[f"filing_channel__{category}"] = (
            current["filing_channel"].eq(category).astype("uint8")
        )
    for category in ("desktop", "mobile", "tablet", "unknown"):
        result[f"device_type__{category}"] = current["device_type"].eq(category).astype("uint8")

    result = result.loc[:, FEATURE_COLUMNS].reset_index(drop=True)
    validate_feature_matrix(result)
    return result


def validate_feature_matrix(features: pd.DataFrame) -> None:
    if tuple(features.columns) != FEATURE_COLUMNS:
        raise ValueError("Feature matrix columns do not match the ordered feature schema.")
    if features.isna().any().any():
        raise ValueError("Feature matrix must not contain null values after normalization.")
    if not np.isfinite(features.select_dtypes(include=["number"]).to_numpy()).all():
        raise ValueError("Feature matrix must contain only finite numeric values.")


def build_training_data(
    records: pd.DataFrame,
    group_metadata: pd.DataFrame,
    *,
    telemetry_complete: bool,
    history_events: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.Series]:
    """Return the shared feature matrix and separate binary target."""
    if "fraud_label" not in records:
        raise ValueError("Training records must include fraud_label.")
    labels = pd.to_numeric(records["fraud_label"], errors="coerce")
    if labels.isna().any() or not labels.isin([0, 1]).all():
        raise ValueError("fraud_label must contain only binary 0/1 values.")
    features = transform_features(
        records.drop(columns=["fraud_label"]),
        group_metadata,
        telemetry_complete=telemetry_complete,
        history_events=history_events,
    )
    return features, labels.astype("int8").reset_index(drop=True)

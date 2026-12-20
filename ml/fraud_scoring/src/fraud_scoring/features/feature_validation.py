"""Strict input validation and grouping safeguards for the feature contract."""

import numpy as np
import pandas as pd

from fraud_scoring.features.feature_schema import (
    FORBIDDEN_PREDICTOR_COLUMNS,
    HISTORY_EVENT_COLUMNS,
    IDENTITY_GROUP_COLUMNS,
    RAW_REQUIRED_COLUMNS,
)

BOOLEAN_INPUT_COLUMNS = (
    "refund_destination_changed",
    "identity_mismatch_flag",
    "historical_filing_match",
    "identity_information_changed",
    "prior_identity_verification_failure",
    "prior_fraud_confirmed",
)
FILING_CHANNELS = frozenset({"online", "preparer", "paper", "unknown"})
DEVICE_TYPES = frozenset({"desktop", "mobile", "tablet", "unknown"})


def _is_timezone_aware(value: object) -> bool:
    try:
        timestamp = pd.Timestamp(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return timestamp.tzinfo is not None and timestamp.utcoffset() is not None


def _finite_numeric(
    values: pd.Series,
    name: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    allow_missing: bool = False,
) -> pd.Series:
    numeric = pd.to_numeric(values, errors="coerce").astype("float64")
    invalid = ~np.isfinite(numeric.to_numpy())
    if allow_missing:
        invalid &= numeric.notna().to_numpy()
    if invalid.any():
        raise ValueError(f"{name} must contain finite numeric values.")
    if not allow_missing and numeric.isna().any():
        raise ValueError(f"{name} is required.")
    if minimum is not None and (numeric.dropna() < minimum).any():
        raise ValueError(f"{name} must be at least {minimum}.")
    if maximum is not None and (numeric.dropna() > maximum).any():
        raise ValueError(f"{name} must be at most {maximum}.")
    return numeric


def normalize_records(records: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(records, pd.DataFrame) or records.empty:
        raise ValueError("Records must be a nonempty pandas DataFrame.")
    forbidden = FORBIDDEN_PREDICTOR_COLUMNS & set(records.columns)
    if forbidden:
        raise ValueError(
            "Remove target and grouping metadata before feature transformation: "
            + ", ".join(sorted(forbidden))
        )
    missing = RAW_REQUIRED_COLUMNS - set(records.columns)
    if missing:
        raise ValueError(f"Missing required input columns: {', '.join(sorted(missing))}")

    normalized = records.copy().reset_index(drop=True)
    ids = normalized["return_id"].astype("string").str.strip()
    if ids.isna().any() or ids.str.strip().eq("").any() or ids.duplicated().any():
        raise ValueError("return_id values must be nonempty and unique within the input batch.")
    normalized["return_id"] = ids

    tax_year = _finite_numeric(normalized["tax_year"], "tax_year", minimum=1900, maximum=2100)
    if not np.equal(tax_year, np.floor(tax_year)).all():
        raise ValueError("tax_year must contain whole years.")
    normalized["tax_year"] = tax_year.astype("int16")
    normalized["reported_income"] = _finite_numeric(
        normalized["reported_income"], "reported_income", minimum=np.finfo("float64").tiny
    )
    normalized["refund_requested"] = _finite_numeric(
        normalized["refund_requested"], "refund_requested", minimum=0
    )
    normalized["device_first_seen_days"] = _finite_numeric(
        normalized["device_first_seen_days"],
        "device_first_seen_days",
        minimum=0,
        maximum=36500,
    )

    if "device_reputation_score" not in normalized:
        normalized["device_reputation_score"] = np.nan
    normalized["device_reputation_score"] = _finite_numeric(
        normalized["device_reputation_score"],
        "device_reputation_score",
        minimum=0,
        maximum=100,
        allow_missing=True,
    )
    if "prior_year_filing_consistency" not in normalized:
        normalized["prior_year_filing_consistency"] = np.nan
    normalized["prior_year_filing_consistency"] = _finite_numeric(
        normalized["prior_year_filing_consistency"],
        "prior_year_filing_consistency",
        minimum=0,
        maximum=1,
        allow_missing=True,
    )

    for column in BOOLEAN_INPUT_COLUMNS:
        if not normalized[column].map(lambda value: isinstance(value, (bool, np.bool_))).all():
            raise ValueError(f"{column} must contain Boolean values.")

    for column, allowed in (
        ("filing_channel", FILING_CHANNELS),
        ("device_type", DEVICE_TYPES),
    ):
        if column not in normalized:
            normalized[column] = "unknown"
        values = normalized[column].astype("string").fillna("unknown").str.strip().str.lower()
        if not values.isin(allowed).all():
            raise ValueError(f"{column} contains an unsupported category.")
        normalized[column] = values

    if not normalized["filing_timestamp"].map(_is_timezone_aware).all():
        raise ValueError("filing_timestamp must contain valid timezone-aware timestamps.")
    timestamps = pd.to_datetime(normalized["filing_timestamp"], utc=True, errors="coerce")
    if timestamps.isna().any():
        raise ValueError("filing_timestamp must contain valid timezone-aware timestamps.")
    normalized["_filing_timestamp"] = timestamps
    return normalized


def normalize_group_metadata(metadata: pd.DataFrame, records: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(metadata, pd.DataFrame):
        raise ValueError("Group metadata must be a pandas DataFrame.")
    missing = set(IDENTITY_GROUP_COLUMNS) - set(metadata.columns)
    if missing:
        raise ValueError(f"Missing group metadata columns: {', '.join(sorted(missing))}")
    groups = metadata.loc[:, list(IDENTITY_GROUP_COLUMNS)].copy()
    groups["return_id"] = groups["return_id"].astype("string").str.strip()
    if groups["return_id"].isna().any() or groups["return_id"].duplicated().any():
        raise ValueError("Group metadata must have one nonempty row per return.")
    for column in ("taxpayer_group_id", "device_group_id"):
        groups[column] = groups[column].astype("string").str.strip()
        if groups[column].isna().any() or groups[column].str.strip().eq("").any():
            raise ValueError(f"{column} values must be present and nonempty.")
    if set(groups["return_id"]) != set(records["return_id"]):
        raise ValueError("Group metadata must match the input return IDs exactly.")
    return groups


def normalize_history_events(events: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(events, pd.DataFrame):
        raise ValueError("History events must be a pandas DataFrame.")
    missing = set(HISTORY_EVENT_COLUMNS) - set(events.columns)
    if missing:
        raise ValueError(f"Missing history event columns: {', '.join(sorted(missing))}")
    normalized = events.loc[:, list(HISTORY_EVENT_COLUMNS)].copy()
    for column in ("event_id", "taxpayer_group_id", "device_group_id"):
        normalized[column] = normalized[column].astype("string").str.strip()
        if normalized[column].isna().any() or normalized[column].str.strip().eq("").any():
            raise ValueError(f"History {column} values must be present and nonempty.")
    if normalized["event_id"].duplicated().any():
        raise ValueError("History event IDs must be unique.")
    for column in ("occurred_at", "available_at"):
        if not normalized[column].map(_is_timezone_aware).all():
            raise ValueError(f"History {column} values must be valid timezone-aware timestamps.")
        normalized[column] = pd.to_datetime(normalized[column], utc=True, errors="coerce")
        if normalized[column].isna().any():
            raise ValueError(f"History {column} values must be valid timezone-aware timestamps.")
    if (normalized["available_at"] < normalized["occurred_at"]).any():
        raise ValueError("History available_at cannot precede occurred_at.")
    normalized["refund_requested"] = _finite_numeric(
        normalized["refund_requested"], "history refund_requested", minimum=0
    )
    return normalized


def validate_group_separation(splits: dict[str, pd.DataFrame]) -> None:
    """Reject any taxpayer or device group shared across data partitions."""
    seen: dict[tuple[str, str], str] = {}
    for split_name, metadata in splits.items():
        if not isinstance(metadata, pd.DataFrame):
            raise ValueError(f"{split_name} group metadata must be a pandas DataFrame.")
        missing = set(IDENTITY_GROUP_COLUMNS) - set(metadata.columns)
        if missing:
            raise ValueError(
                f"{split_name} group metadata is missing: {', '.join(sorted(missing))}"
            )
        if metadata["return_id"].duplicated().any():
            raise ValueError(f"{split_name} contains duplicate return IDs.")
        for column in ("return_id", "taxpayer_group_id", "device_group_id"):
            values = metadata[column].astype("string").str.strip()
            if values.isna().any() or values.eq("").any():
                raise ValueError(f"{split_name} {column} values must be present and nonempty.")
            for value in values.unique():
                key = (column, str(value))
                previous = seen.setdefault(key, split_name)
                if previous != split_name:
                    raise ValueError(
                        f"{column} {value!r} appears in both {previous} and {split_name} splits."
                    )

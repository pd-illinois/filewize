"""Generate reproducible, scenario-authored tax-return demonstration data."""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from faker import Faker

OUTPUT_DIR = Path(__file__).resolve().parents[1] / "data" / "synthetic"
SCENARIOS = {
    "normal": (0, 0.12, 0.04, 0.05, 0.08),
    "legitimate_unusual": (0, 0.65, 0.12, 0.18, 0.18),
    "stolen_identity": (1, 0.70, 0.65, 0.65, 0.55),
    "organized_refund": (1, 0.48, 0.50, 0.70, 0.70),
    "account_takeover": (1, 0.65, 0.50, 0.70, 0.45),
}
BOOLEAN_COLUMNS = (
    "refund_destination_changed",
    "is_new_device",
    "device_used_by_multiple_taxpayer_profiles",
    "identity_mismatch_flag",
    "historical_filing_match",
    "identity_information_changed",
    "prior_identity_verification_failure",
    "prior_fraud_confirmed",
    "previous_refund_destination_match",
)
OUTPUT_FILES = (
    "seed_tax_returns.csv",
    "synthetic_tax_returns.csv",
    "synthetic_tax_returns.parquet",
    "synthetic_tax_groups.parquet",
    "synthetic_quality_report.json",
)
DATA_COLUMNS = frozenset(
    {
        "return_id",
        "tax_year",
        "filing_channel",
        "filing_timestamp",
        "filing_velocity_24h",
        "days_since_previous_filing",
        "reported_income",
        "refund_requested",
        "refund_to_income_ratio",
        "refund_change_percentage",
        *BOOLEAN_COLUMNS,
        "device_reputation_score",
        "device_type",
        "device_first_seen_days",
        "prior_year_filing_consistency",
        "historical_filing_count",
        "fraud_label",
    }
)
GROUP_COLUMNS = frozenset({"return_id", "taxpayer_group_id", "device_group_id", "scenario"})


def generate_dataset(
    rows: int = 100_000, fraud_fraction: float = 0.08, seed: int = 42
) -> tuple[pd.DataFrame, pd.DataFrame]:
    if rows < 2:
        raise ValueError("At least two records are required.")
    if not 0 < fraud_fraction < 1:
        raise ValueError("fraud_fraction must be strictly between 0 and 1.")
    if seed < 0:
        raise ValueError("seed must be non-negative.")
    fraud_count = round(rows * fraud_fraction)
    if not 0 < fraud_count < rows:
        raise ValueError("The chosen fraction must produce both target classes.")

    rng = np.random.default_rng(seed)
    fake = Faker()
    fake.seed_instance(seed)
    labels = np.zeros(rows, dtype=np.int8)
    labels[:fraud_count] = 1
    rng.shuffle(labels)
    scenarios = np.empty(rows, dtype=object)
    legitimate = labels == 0
    scenarios[legitimate] = rng.choice(
        ["normal", "legitimate_unusual"], legitimate.sum(), p=[0.8, 0.2]
    )
    scenarios[~legitimate] = rng.choice(
        ["stolen_identity", "organized_refund", "account_takeover"],
        (~legitimate).sum(),
        p=[0.4, 0.3, 0.3],
    )

    probability = np.array([SCENARIOS[scenario][1:] for scenario in scenarios])
    latent_behavior = rng.normal(0, 0.1, rows)
    probability = np.clip(probability + latent_behavior[:, None], 0.01, 0.99)
    new_device = rng.random(rows) < probability[:, 0]
    mismatch = rng.random(rows) < probability[:, 1]
    destination_changed = rng.random(rows) < probability[:, 2]
    identity_changed = rng.random(rows) < probability[:, 3]
    income = np.round(np.clip(rng.lognormal(10.85, 0.55, rows), 5_000, 500_000), 2)
    ratio = np.clip(rng.beta(2, 20, rows) + (rng.random(rows) < 0.08) * 0.25, 0, 0.8)
    refund = np.round(income * ratio, 2)
    ratio = np.round(refund / income, 6)

    # Each synthetic taxpayer has at most two returns; device groups may be shared.
    taxpayer_index = rng.permutation(np.arange(rows)) // 2
    taxpayer_count = (rows + 1) // 2
    taxpayer_device = np.arange(taxpayer_count)
    organized_taxpayer = np.zeros(taxpayer_count, dtype=bool)
    np.logical_or.at(organized_taxpayer, taxpayer_index, scenarios == "organized_refund")
    shared = rng.random(taxpayer_count) < np.where(organized_taxpayer, 0.75, 0.2)
    shared_pool = max(1, taxpayer_count // 40)
    taxpayer_device[shared] = taxpayer_count + rng.integers(0, shared_pool, shared.sum())
    device_index = taxpayer_device[taxpayer_index]
    groups = pd.DataFrame(
        {
            "return_id": [f"synthetic-return-{fake.uuid4()}" for _ in range(rows)],
            "taxpayer_group_id": [f"synthetic-taxpayer-{i:08d}" for i in taxpayer_index],
            "device_group_id": [f"synthetic-device-{i:08d}" for i in device_index],
            "scenario": scenarios,
        }
    )
    device_taxpayers = groups.groupby("device_group_id")["taxpayer_group_id"].transform("nunique")
    first_seen_days = np.where(new_device, rng.integers(0, 31, rows), rng.integers(31, 3001, rows))
    timestamps = pd.Timestamp("2025-01-01") + pd.to_timedelta(
        rng.integers(0, 365 * 24 * 60, rows), unit="min"
    )
    history_count = rng.integers(0, 15, rows)

    frame = pd.DataFrame(
        {
            "return_id": groups["return_id"],
            "tax_year": np.full(rows, 2024),
            "filing_channel": rng.choice(
                ["online", "preparer", "paper"], rows, p=[0.65, 0.25, 0.1]
            ),
            "filing_timestamp": timestamps.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "filing_velocity_24h": np.where(
                scenarios == "organized_refund", rng.integers(1, 9, rows), rng.integers(1, 4, rows)
            ),
            "days_since_previous_filing": rng.integers(30, 1800, rows),
            "reported_income": income,
            "refund_requested": refund,
            "refund_to_income_ratio": ratio,
            "refund_change_percentage": np.round(rng.uniform(-80, 200, rows), 2),
            "refund_destination_changed": destination_changed,
            "is_new_device": new_device,
            "device_used_by_multiple_taxpayer_profiles": (device_taxpayers > 1).to_numpy(),
            "device_reputation_score": np.round(rng.beta(5, 2, rows) * 100, 2),
            "device_type": rng.choice(["desktop", "mobile", "tablet"], rows, p=[0.5, 0.4, 0.1]),
            "device_first_seen_days": first_seen_days,
            "identity_mismatch_flag": mismatch,
            "historical_filing_match": rng.random(rows) >= probability[:, 1],
            "identity_information_changed": identity_changed,
            "prior_identity_verification_failure": rng.random(rows) < probability[:, 1] * 0.5,
            "prior_fraud_confirmed": rng.random(rows) < 0.01,
            "prior_year_filing_consistency": np.round(rng.beta(5, 2, rows), 3),
            "previous_refund_destination_match": ~destination_changed,
            "historical_filing_count": history_count,
            "fraud_label": labels,
        }
    )
    return frame, groups


def validate_dataset(frame: pd.DataFrame, groups: pd.DataFrame) -> dict:
    if set(frame.columns) != DATA_COLUMNS or set(groups.columns) != GROUP_COLUMNS:
        raise ValueError("Unexpected or missing dataset or group metadata columns.")
    errors = []
    if frame.empty or frame.isna().any().any() or groups.isna().any().any():
        errors.append("Dataset and group metadata must be nonempty and contain no nulls.")
    if frame["return_id"].duplicated().any() or groups["return_id"].duplicated().any():
        errors.append("Return IDs must be unique.")
    if set(frame["return_id"]) != set(groups["return_id"]):
        errors.append("Group metadata must match every return exactly once.")
    for column in ("return_id", "taxpayer_group_id", "device_group_id"):
        if not groups[column].astype(str).str.startswith("synthetic-").all():
            errors.append(f"{column} must use synthetic identifiers.")
    for column in BOOLEAN_COLUMNS:
        if not pd.api.types.is_bool_dtype(frame[column].dtype):
            errors.append(f"{column} must be Boolean.")
    ranges = {
        "tax_year": (2024, 2024),
        "filing_velocity_24h": (1, 8),
        "days_since_previous_filing": (30, 1799),
        "reported_income": (5_000, 500_000),
        "refund_requested": (0, 400_000),
        "refund_to_income_ratio": (0, 0.8),
        "refund_change_percentage": (-80, 200),
        "device_reputation_score": (0, 100),
        "device_first_seen_days": (0, 3000),
        "prior_year_filing_consistency": (0, 1),
        "historical_filing_count": (0, 14),
    }
    for column, (minimum, maximum) in ranges.items():
        if not frame[column].between(minimum, maximum).all():
            errors.append(f"{column} contains out-of-range values.")
    expected_ratio = frame["refund_requested"] / frame["reported_income"]
    if not np.allclose(frame["refund_to_income_ratio"], expected_ratio, atol=0.000001):
        errors.append("Refund-to-income ratios do not match the underlying values.")
    if not (frame["is_new_device"] == (frame["device_first_seen_days"] <= 30)).all():
        errors.append("New-device flags disagree with device age.")
    if not (
        frame["refund_destination_changed"] == ~frame["previous_refund_destination_match"]
    ).all():
        errors.append("Refund destination flags are inconsistent.")
    if not frame["filing_channel"].isin(["online", "preparer", "paper"]).all():
        errors.append("Invalid filing channel.")
    if not frame["device_type"].isin(["desktop", "mobile", "tablet"]).all():
        errors.append("Invalid device type.")
    if pd.to_datetime(frame["filing_timestamp"], utc=True, errors="coerce").isna().any():
        errors.append("Invalid filing timestamp.")
    if set(frame["fraud_label"]) != {0, 1}:
        errors.append("Both binary target classes must be present.")
    if not groups["scenario"].isin(SCENARIOS).all():
        errors.append("Invalid scenario.")
    merged = frame.merge(groups, on="return_id", validate="one_to_one")
    expected_labels = merged["scenario"].map(
        {scenario: values[0] for scenario, values in SCENARIOS.items()}
    )
    if not (merged["fraud_label"] == expected_labels).all():
        errors.append("Target labels do not match scenario author intent.")
    device_counts = merged.groupby("device_group_id")["taxpayer_group_id"].transform("nunique")
    if not (merged["device_used_by_multiple_taxpayer_profiles"] == (device_counts > 1)).all():
        errors.append("Shared-device flags do not match synthetic group metadata.")
    forbidden = {"scenario", "taxpayer_group_id", "device_group_id"}
    if forbidden & set(frame.columns):
        errors.append("Scenario and grouping identifiers must not be model predictors.")
    if errors:
        raise ValueError("; ".join(errors))
    return {
        "rows": len(frame),
        "class_counts": {str(k): int(v) for k, v in frame["fraud_label"].value_counts().items()},
        "fraud_fraction": float(frame["fraud_label"].mean()),
        "class_imbalance_ratio": float(
            frame["fraud_label"].value_counts().max() / frame["fraud_label"].value_counts().min()
        ),
        "scenario_counts": {str(k): int(v) for k, v in groups["scenario"].value_counts().items()},
        "null_count": int(frame.isna().sum().sum()),
        "distinct_taxpayer_groups": int(groups["taxpayer_group_id"].nunique()),
        "distinct_device_groups": int(groups["device_group_id"].nunique()),
        "feature_distributions": {
            "reported_income": frame["reported_income"].quantile([0.05, 0.5, 0.95]).tolist(),
            "refund_to_income_ratio": frame["refund_to_income_ratio"]
            .quantile([0.05, 0.5, 0.95])
            .tolist(),
            "device_type": frame["device_type"].value_counts(normalize=True).to_dict(),
        },
        "identity_mismatch_by_class": {
            str(k): float(v)
            for k, v in frame.groupby("fraud_label")["identity_mismatch_flag"].mean().items()
        },
        "income_refund_correlation": float(
            frame["reported_income"].corr(frame["refund_requested"])
        ),
    }


def generate_outputs(output_dir: Path, rows: int, fraud_fraction: float, seed: int) -> dict:
    existing = [name for name in OUTPUT_FILES if (output_dir / name).exists()]
    if existing:
        raise FileExistsError(f"Refusing to overwrite existing files: {', '.join(existing)}")
    frame, groups = generate_dataset(rows, fraud_fraction, seed)
    report = validate_dataset(frame, groups)
    seed_rows = min(
        rows,
        max(10_000, int(np.ceil(1 / fraud_fraction)), int(np.ceil(1 / (1 - fraud_fraction)))),
    )
    seed_frame, seed_groups = generate_dataset(seed_rows, fraud_fraction, seed + 1)
    seed_report = validate_dataset(seed_frame, seed_groups)
    report.update(
        {
            "seed": seed,
            "requested_fraud_fraction": fraud_fraction,
            "seed_data_summary": seed_report,
            "method": "Independent Faker/NumPy scenario draws; no SDV model was fitted.",
            "limitations": [
                "The class mix and label definitions are authored demo assumptions.",
                "Neither class prevalence nor feature relationships describe real tax fraud.",
                "Scenario and group metadata must never be model predictors.",
                "Comparison with the seed describes generator consistency, not real-world quality.",
            ],
        }
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    seed_frame.to_csv(output_dir / "seed_tax_returns.csv", index=False, mode="x")
    frame.to_csv(output_dir / "synthetic_tax_returns.csv", index=False, mode="x")
    with (output_dir / "synthetic_tax_returns.parquet").open("xb") as file:
        frame.to_parquet(file, index=False)
    with (output_dir / "synthetic_tax_groups.parquet").open("xb") as file:
        groups.to_parquet(file, index=False)
    with (output_dir / "synthetic_quality_report.json").open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--fraud-fraction", type=float, default=0.08)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    args = parser.parse_args(argv)
    try:
        report = generate_outputs(args.output_dir, args.rows, args.fraud_fraction, args.seed)
    except (ValueError, FileExistsError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

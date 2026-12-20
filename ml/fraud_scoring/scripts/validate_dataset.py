"""Validate a generated synthetic dataset and its separate group metadata."""

import argparse
import json
from pathlib import Path

import pandas as pd
from ml.fraud_scoring.scripts.generate_synthetic_tax_data import OUTPUT_DIR, validate_dataset


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=OUTPUT_DIR / "synthetic_tax_returns.parquet",
    )
    parser.add_argument(
        "--groups",
        type=Path,
        default=OUTPUT_DIR / "synthetic_tax_groups.parquet",
    )
    args = parser.parse_args(argv)
    try:
        if args.dataset.suffix.lower() == ".csv":
            frame = pd.read_csv(args.dataset)
        elif args.dataset.suffix.lower() == ".parquet":
            frame = pd.read_parquet(args.dataset)
        else:
            raise ValueError("Dataset must be a CSV or Parquet file.")
        groups = pd.read_parquet(args.groups)
        report = validate_dataset(frame, groups)
        print(json.dumps(report, indent=2, allow_nan=False))
    except (ValueError, OSError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

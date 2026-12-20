"""Train the local synthetic reference model and prepare grouped AutoML inputs."""

import argparse
import json
from pathlib import Path

import pandas as pd
from ml.fraud_scoring.scripts.generate_synthetic_tax_data import validate_dataset

from fraud_scoring.training.local_training import run_local_training

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_DATA = PROJECT_ROOT / "data" / "synthetic"
DEFAULT_OUTPUT = PROJECT_ROOT / "outputs" / "phase5_local"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--records", type=Path, default=SYNTHETIC_DATA / "synthetic_tax_returns.parquet"
    )
    parser.add_argument(
        "--groups", type=Path, default=SYNTHETIC_DATA / "synthetic_tax_groups.parquet"
    )
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--random-state", type=int, default=42)
    args = parser.parse_args(argv)
    if not args.records.is_file() or not args.groups.is_file():
        parser.error(
            "Synthetic inputs are missing; generate and validate them first with "
            "ml.fraud_scoring.scripts.generate_synthetic_tax_data."
        )

    records = pd.read_parquet(args.records)
    groups = pd.read_parquet(args.groups)
    try:
        source_report = validate_dataset(records, groups)
        evaluation = run_local_training(
            records,
            groups,
            args.output_dir,
            random_state=args.random_state,
        )
    except (ValueError, FileExistsError, OSError) as error:
        parser.error(str(error))

    print(
        json.dumps(
            {
                "source_rows": source_report["rows"],
                "output_directory": str(args.output_dir),
                "selected_validation_threshold": evaluation["selected_threshold"],
                "test_metrics": evaluation["test"],
                "data_scope": evaluation["data_scope"],
            },
            indent=2,
            allow_nan=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

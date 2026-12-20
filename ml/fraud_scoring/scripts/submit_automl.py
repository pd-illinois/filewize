"""Prepare or explicitly submit the synthetic-only Azure ML AutoML experiment."""

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path

from fraud_scoring.features.feature_schema import FEATURE_COLUMNS
from fraud_scoring.training.local_training import _mltable_definition

DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "outputs" / "phase5_local"
REQUIRED_ENVIRONMENT = (
    "FRAUD_SCORING_AML_SUBSCRIPTION_ID",
    "FRAUD_SCORING_AML_RESOURCE_GROUP",
    "FRAUD_SCORING_AML_WORKSPACE_NAME",
)


def _validate_local_splits(output_directory: Path, *, require_explicit_types: bool = True) -> dict:
    manifest_path = output_directory / "split_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"{manifest_path} is missing; run train_local_model before AutoML.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("data_scope") != "synthetic_demo_only":
        raise ValueError("Azure AutoML submission is restricted to synthetic demo data.")
    if manifest.get("feature_schema_version") != "tax-fraud-features-v1":
        raise ValueError("Training splits do not match the reviewed feature schema.")
    if set(manifest.get("split_sha256", {})) != {"train", "validation", "test"} or set(
        manifest.get("mltable_sha256", {})
    ) != {"train", "validation", "test"}:
        raise ValueError("Training split manifest is missing integrity hashes.")
    for split_name in ("train", "validation", "test"):
        split_directory = output_directory / "splits" / split_name
        mltable_path = split_directory / "MLTable"
        data_path = split_directory / "data.csv"
        if not mltable_path.is_file() or not data_path.is_file():
            raise FileNotFoundError(f"Missing local MLTable input for {split_name}.")
        if (
            hashlib.sha256(data_path.read_bytes()).hexdigest()
            != manifest["split_sha256"][split_name]
        ):
            raise ValueError(f"{split_name} data changed after the local training run.")
        if (
            hashlib.sha256(mltable_path.read_bytes()).hexdigest()
            != manifest["mltable_sha256"][split_name]
        ):
            raise ValueError(f"{split_name} MLTable changed after the local training run.")
        if require_explicit_types and mltable_path.read_text(encoding="utf-8") != (
            _mltable_definition()
        ):
            raise ValueError(
                f"{split_name} MLTable does not use the current explicit feature schema; "
                "regenerate local training outputs before submission."
            )
        with data_path.open(newline="", encoding="utf-8") as file:
            columns = next(csv.reader(file))
        if columns != [*FEATURE_COLUMNS, "fraud_label"]:
            raise ValueError(f"{split_name} input contains unexpected model columns.")
    return manifest


def build_automl_job(output_directory: Path, *, compute: str, experiment_name: str):
    """Build the Azure ML AutoML job locally without authenticating or submitting it."""
    try:
        from azure.ai.ml import Input, automl
        from azure.ai.ml.constants import AssetTypes
    except ImportError as error:
        raise SystemExit(
            "Install the optional Azure ML dependencies with "
            "`uv sync --project ml/fraud_scoring --extra azureml`."
        ) from error

    split_root = Path(output_directory).resolve() / "splits"
    job = automl.classification(
        compute=compute,
        experiment_name=experiment_name,
        training_data=Input(
            type=AssetTypes.MLTABLE,
            path=str(split_root / "train"),
        ),
        validation_data=Input(
            type=AssetTypes.MLTABLE,
            path=str(split_root / "validation"),
        ),
        test_data=Input(
            type=AssetTypes.MLTABLE,
            path=str(split_root / "test"),
        ),
        target_column_name="fraud_label",
        primary_metric="AUC_weighted",
        enable_model_explainability=True,
        tags={
            "data_scope": "synthetic_demo_only",
            "feature_schema": "tax-fraud-features-v1",
            "group_split": "connected_taxpayer_device_components",
        },
    )
    job.set_training(
        enable_vote_ensemble=False,
        enable_stack_ensemble=False,
    )
    job.set_limits(
        timeout_minutes=120,
        trial_timeout_minutes=15,
        max_trials=10,
        enable_early_termination=True,
    )
    return job


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--compute", help="Existing Azure ML compute target; never provisioned here."
    )
    parser.add_argument("--experiment-name", default="fraud-scoring-synthetic-v1")
    parser.add_argument(
        "--submit", action="store_true", help="Submit the job and upload its inputs."
    )
    parser.add_argument(
        "--confirm-cloud-compute",
        action="store_true",
        help="Explicitly approve use of Azure compute for this AutoML run.",
    )
    parser.add_argument(
        "--confirm-synthetic-data-upload",
        action="store_true",
        help="Explicitly approve uploading the synthetic train/validation/test files.",
    )
    args = parser.parse_args(argv)
    try:
        manifest = _validate_local_splits(args.output_dir)
    except (FileNotFoundError, ValueError) as error:
        parser.error(str(error))

    if not args.submit:
        print(
            json.dumps(
                {
                    "submitted": False,
                    "data_scope": manifest["data_scope"],
                    "feature_schema_version": manifest["feature_schema_version"],
                    "inputs": ["train", "validation", "test"],
                    "submission_requires": [
                        "--submit",
                        "--confirm-cloud-compute",
                        "--confirm-synthetic-data-upload",
                        "--compute",
                    ],
                    "workspace_environment": list(REQUIRED_ENVIRONMENT),
                },
                indent=2,
            )
        )
        return 0

    if not args.confirm_cloud_compute or not args.confirm_synthetic_data_upload:
        parser.error(
            "Submission requires --confirm-cloud-compute and "
            "--confirm-synthetic-data-upload in addition to --submit."
        )
    if not args.compute:
        parser.error("--compute must name an existing Azure ML compute target.")
    missing_environment = [name for name in REQUIRED_ENVIRONMENT if not os.getenv(name)]
    if missing_environment:
        parser.error(
            "Set Azure ML workspace environment variables: " + ", ".join(missing_environment)
        )

    try:
        from azure.ai.ml import MLClient
        from azure.identity import DefaultAzureCredential
    except ImportError as error:
        raise SystemExit(
            "Install the optional Azure ML dependencies with "
            "`uv sync --project ml/fraud_scoring --extra azureml`."
        ) from error

    job = build_automl_job(
        args.output_dir,
        compute=args.compute,
        experiment_name=args.experiment_name,
    )
    ml_client = MLClient(
        credential=DefaultAzureCredential(),
        subscription_id=os.environ[REQUIRED_ENVIRONMENT[0]],
        resource_group_name=os.environ[REQUIRED_ENVIRONMENT[1]],
        workspace_name=os.environ[REQUIRED_ENVIRONMENT[2]],
    )
    submitted = ml_client.jobs.create_or_update(job)
    print(
        json.dumps(
            {
                "submitted": True,
                "job_name": submitted.name,
                "status": submitted.status,
                "experiment_name": args.experiment_name,
                "compute": args.compute,
                "data_scope": manifest["data_scope"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

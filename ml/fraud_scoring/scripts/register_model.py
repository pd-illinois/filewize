"""Register the local synthetic reference model after explicit Azure approval."""

import argparse
import hashlib
import json
import os
from pathlib import Path

from ml.fraud_scoring.scripts.submit_automl import REQUIRED_ENVIRONMENT

from fraud_scoring.features.feature_schema import FEATURE_SCHEMA_VERSION

DEFAULT_MODEL = Path(__file__).resolve().parents[1] / "outputs" / "phase5_local" / "model"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--model-name", default="fraud-scoring-synthetic-reference")
    parser.add_argument(
        "--confirm-azure-registration",
        action="store_true",
        help="Explicitly approve uploading this model artifact to Azure ML.",
    )
    args = parser.parse_args(argv)
    manifest_path = args.model_dir / "model_manifest.json"
    if not manifest_path.is_file() or not (args.model_dir / "model.joblib").is_file():
        parser.error("A local model artifact and model_manifest.json are required.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest.get("data_scope") != "synthetic_demo_only"
        or manifest.get("feature_schema_version") != FEATURE_SCHEMA_VERSION
    ):
        parser.error("Only the reviewed synthetic model schema can be registered.")
    if hashlib.sha256((args.model_dir / "model.joblib").read_bytes()).hexdigest() != manifest.get(
        "artifact_sha256"
    ):
        parser.error("The model artifact does not match its training manifest.")
    if not args.confirm_azure_registration:
        parser.error("Azure model upload requires the explicit --confirm-azure-registration flag.")
    missing_environment = [name for name in REQUIRED_ENVIRONMENT if not os.getenv(name)]
    if missing_environment:
        parser.error(
            "Set Azure ML workspace environment variables: " + ", ".join(missing_environment)
        )

    try:
        from azure.ai.ml import MLClient
        from azure.ai.ml.constants import AssetTypes
        from azure.ai.ml.entities import Model
        from azure.identity import DefaultAzureCredential
    except ImportError as error:
        raise SystemExit(
            "Install the optional Azure ML dependencies with "
            "`uv sync --project ml/fraud_scoring --extra azureml`."
        ) from error

    ml_client = MLClient(
        credential=DefaultAzureCredential(),
        subscription_id=os.environ[REQUIRED_ENVIRONMENT[0]],
        resource_group_name=os.environ[REQUIRED_ENVIRONMENT[1]],
        workspace_name=os.environ[REQUIRED_ENVIRONMENT[2]],
    )
    registered = ml_client.models.create_or_update(
        Model(
            name=args.model_name,
            path=str(args.model_dir.resolve()),
            type=AssetTypes.CUSTOM_MODEL,
            description=(
                "Local scikit-learn reference model trained only on synthetic "
                "tax-return scenarios; not validated for real-world use."
            ),
            tags={
                "data_scope": "synthetic_demo_only",
                "feature_schema": manifest["feature_schema_version"],
                "local_reference_model": "true",
            },
        )
    )
    print(
        json.dumps(
            {
                "name": registered.name,
                "version": registered.version,
                "id": registered.id,
                "data_scope": "synthetic_demo_only",
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

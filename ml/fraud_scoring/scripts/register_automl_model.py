"""Register an evaluated synthetic AutoML model after explicit Azure approval."""

import argparse
import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path

from ml.fraud_scoring.scripts.evaluate_automl_model import (
    _input_signature_warnings,
    _model_file_hashes,
)
from ml.fraud_scoring.scripts.submit_automl import REQUIRED_ENVIRONMENT, _validate_local_splits

from fraud_scoring.features.feature_schema import FEATURE_SCHEMA_VERSION

MODEL_ARTIFACT_PATH = "outputs/mlflow-model"
THRESHOLD_SELECTION = "maximum_validation_f1_tie_break_higher_threshold"


def _validate_candidate(model_directory: Path, evaluation_file: Path, split_directory: Path):
    from mlflow.models import Model as MLflowModel

    report = json.loads(evaluation_file.read_text(encoding="utf-8"))
    if (
        report.get("data_scope") != "synthetic_demo_only"
        or report.get("feature_schema_version") != FEATURE_SCHEMA_VERSION
        or report.get("input_signature_warnings") != []
    ):
        raise ValueError("The evaluation must identify a compatible synthetic-only model.")
    for key in ("job_name", "best_child_run_id"):
        value = report.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
            raise ValueError(f"The evaluation has an invalid {key}.")
    if report.get("threshold_selection") != THRESHOLD_SELECTION:
        raise ValueError("The threshold must be selected from validation data.")
    threshold = report.get("selected_threshold")
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
        or not 0 <= threshold <= 1
    ):
        raise ValueError("The selected probability threshold must be between zero and one.")
    for split_name in ("validation", "test"):
        metrics = report.get(split_name)
        if not isinstance(metrics, dict) or metrics.get("threshold") != threshold:
            raise ValueError(f"The {split_name} metrics do not use the selected threshold.")
    for split_name, metric_name in (
        ("validation", "roc_auc"),
        ("test", "roc_auc"),
        ("test", "f1"),
    ):
        metric = report[split_name].get(metric_name)
        if (
            isinstance(metric, bool)
            or not isinstance(metric, (int, float))
            or not math.isfinite(metric)
            or not 0 <= metric <= 1
        ):
            raise ValueError(f"The evaluation must contain a valid {split_name} {metric_name}.")

    manifest = _validate_local_splits(split_directory)
    if report.get("split_sha256") != manifest["split_sha256"]:
        raise ValueError("The evaluation does not match the supplied training splits.")
    hashes = report.get("model_artifact_sha256")
    if not isinstance(hashes, dict) or not hashes or hashes != _model_file_hashes(model_directory):
        raise ValueError("The model files do not match the evaluated artifact hashes.")
    if "MLmodel" not in hashes:
        raise ValueError("The evaluated MLflow model metadata is missing.")
    metadata = MLflowModel.load(str(model_directory))
    if (
        metadata.run_id != report["best_child_run_id"]
        or metadata.artifact_path != MODEL_ARTIFACT_PATH
    ):
        raise ValueError("The MLflow model metadata does not match the evaluated child run.")
    if _input_signature_warnings(metadata.get_input_schema()):
        raise ValueError("The MLflow input signature does not match the feature contract.")
    serialized_model = metadata.flavors.get("sklearn", {}).get("pickled_model")
    if not isinstance(serialized_model, str) or serialized_model not in hashes:
        raise ValueError("The evaluated scikit-learn model artifact is missing.")
    return report, serialized_model


def _validate_tracking_lineage(parent, child, report: dict) -> None:
    if (
        parent.info.run_id != report["job_name"]
        or parent.info.status != "FINISHED"
        or parent.data.tags.get("automl_best_child_run_id") != report["best_child_run_id"]
        or child.info.run_id != report["best_child_run_id"]
        or child.info.status != "FINISHED"
        or child.data.tags.get("mlflow.parentRunId") != report["job_name"]
        or child.info.experiment_id != parent.info.experiment_id
    ):
        raise ValueError("The selected child is not the finished parent's best AutoML run.")
    cloud_auc = child.data.metrics.get("AUC_weighted")
    if not isinstance(cloud_auc, (int, float)) or not math.isclose(
        cloud_auc, report["validation"]["roc_auc"], rel_tol=0, abs_tol=1e-8
    ):
        raise ValueError("The local validation ROC AUC does not match the Azure child run.")


def _build_model(report: dict, serialized_model: str, evaluation_file: Path, *, name, version):
    from azure.ai.ml.constants import AssetTypes
    from azure.ai.ml.entities import Model

    properties = {
        "parent_job": report["job_name"],
        "best_child_run_id": report["best_child_run_id"],
        "selected_threshold": str(report["selected_threshold"]),
        "threshold_selection": report["threshold_selection"],
        "threshold_score": "sklearn_predict_proba_positive_class",
        "validation_roc_auc": str(report["validation"]["roc_auc"]),
        "test_roc_auc": str(report["test"]["roc_auc"]),
        "test_f1": str(report["test"]["f1"]),
        "evaluation_sha256": hashlib.sha256(evaluation_file.read_bytes()).hexdigest(),
        "mlmodel_sha256": report["model_artifact_sha256"]["MLmodel"],
        "serialized_model_sha256": report["model_artifact_sha256"][serialized_model],
    }
    properties.update(
        {f"{split}_sha256": digest for split, digest in report["split_sha256"].items()}
    )
    return Model(
        name=name,
        version=version,
        path=(
            f"azureml://jobs/{report['best_child_run_id']}/outputs/artifacts/"
            f"paths/{MODEL_ARTIFACT_PATH}/"
        ),
        type=AssetTypes.MLFLOW_MODEL,
        description=(
            "Azure ML AutoML model trained on synthetic tax-return scenarios only; "
            "not validated or approved for real-world decisions."
        ),
        tags={
            "data_scope": "synthetic_demo_only",
            "feature_schema": FEATURE_SCHEMA_VERSION,
            "model_kind": "automl",
        },
        properties=properties,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--evaluation-file", type=Path, required=True)
    parser.add_argument("--split-dir", type=Path, required=True)
    parser.add_argument("--model-name", default="fraud-scoring-synthetic-automl")
    parser.add_argument("--model-version", required=True)
    parser.add_argument(
        "--confirm-azure-registration",
        action="store_true",
        help="Explicitly approve registering this synthetic model in Azure ML.",
    )
    args = parser.parse_args(argv)
    if not args.confirm_azure_registration:
        parser.error("Azure model registration requires --confirm-azure-registration.")
    missing_environment = [name for name in REQUIRED_ENVIRONMENT if not os.getenv(name)]
    if missing_environment:
        parser.error(
            "Set Azure ML workspace environment variables: " + ", ".join(missing_environment)
        )

    try:
        import mlflow
        from azure.ai.ml import MLClient
        from azure.core.exceptions import ResourceNotFoundError
        from azure.identity import DefaultAzureCredential
        from mlflow.tracking import MlflowClient
    except ModuleNotFoundError as error:
        if error.name not in {"azure", "azure.ai", "azure.ai.ml", "azure.identity", "mlflow"}:
            raise
        raise SystemExit(
            "Install the optional Azure ML dependencies with "
            "`uv sync --project ml/fraud_scoring --extra azureml`."
        ) from error

    try:
        report, serialized_model = _validate_candidate(
            args.model_dir, args.evaluation_file, args.split_dir
        )
    except (FileNotFoundError, ValueError) as error:
        parser.error(str(error))
    model = _build_model(
        report,
        serialized_model,
        args.evaluation_file,
        name=args.model_name,
        version=args.model_version,
    )
    client = MLClient(
        credential=DefaultAzureCredential(),
        subscription_id=os.environ[REQUIRED_ENVIRONMENT[0]],
        resource_group_name=os.environ[REQUIRED_ENVIRONMENT[1]],
        workspace_name=os.environ[REQUIRED_ENVIRONMENT[2]],
    )
    try:
        client.models.get(name=args.model_name, version=args.model_version)
    except ResourceNotFoundError:
        pass
    else:
        raise FileExistsError(
            f"Model {args.model_name}:{args.model_version} already exists; choose a new version."
        )

    job = client.jobs.get(report["job_name"])
    status = getattr(job.status, "value", job.status)
    if (
        status != "Completed"
        or (job.tags or {}).get("data_scope") != "synthetic_demo_only"
        or (job.tags or {}).get("feature_schema") != FEATURE_SCHEMA_VERSION
    ):
        raise ValueError("The Azure job is not a completed, compatible synthetic-only run.")
    mlflow.set_tracking_uri(client.workspaces.get(client.workspace_name).mlflow_tracking_uri)
    tracking = MlflowClient()
    parent = tracking.get_run(report["job_name"])
    child = tracking.get_run(report["best_child_run_id"])
    _validate_tracking_lineage(parent, child, report)
    with tempfile.TemporaryDirectory(prefix="fraud-automl-cloud-model-") as directory:
        downloaded = mlflow.artifacts.download_artifacts(
            artifact_uri=f"{child.info.artifact_uri.rstrip('/')}/{MODEL_ARTIFACT_PATH}",
            dst_path=directory,
        )
        if _model_file_hashes(Path(downloaded)) != report["model_artifact_sha256"]:
            raise ValueError("The Azure job artifact does not match the evaluated model.")

    registered = client.models.create_or_update(model)
    print(
        json.dumps(
            {
                "registered": True,
                "name": registered.name,
                "version": registered.version,
                "id": registered.id,
                "verification": "in_progress",
            }
        ),
        flush=True,
    )
    actual = client.models.get(name=registered.name, version=registered.version)
    if (
        actual.type != model.type
        or any((actual.tags or {}).get(key) != value for key, value in model.tags.items())
        or any(
            (actual.properties or {}).get(key) != value for key, value in model.properties.items()
        )
    ):
        raise RuntimeError("The registered model's type or metadata did not verify.")
    with tempfile.TemporaryDirectory(prefix="fraud-automl-registered-model-") as directory:
        client.models.download(
            name=registered.name, version=registered.version, download_path=directory
        )
        metadata_files = list(Path(directory).rglob("MLmodel"))
        if len(metadata_files) != 1 or (
            _model_file_hashes(metadata_files[0].parent) != report["model_artifact_sha256"]
        ):
            raise RuntimeError("The registered model files did not match the evaluated model.")
    print(
        json.dumps(
            {
                "registered": True,
                "verified": True,
                "name": actual.name,
                "version": actual.version,
                "selected_threshold": report["selected_threshold"],
                "data_scope": report["data_scope"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

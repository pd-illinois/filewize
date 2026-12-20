"""Compare a deployed Azure ML endpoint with the locally evaluated model."""

import argparse
import hashlib
import json
import math
import os
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
from ml.fraud_scoring.scripts.evaluate_automl_model import _model_file_hashes
from ml.fraud_scoring.scripts.submit_automl import REQUIRED_ENVIRONMENT

from fraud_scoring.features.feature_schema import FEATURE_COLUMNS
from fraud_scoring.inference.score import _positive_probabilities


def compare_probabilities(
    local: np.ndarray,
    online: np.ndarray,
    *,
    threshold: float,
    absolute_tolerance: float,
) -> dict:
    """Return bounded parity metrics or reject materially different scores."""
    local = np.asarray(local, dtype=np.float64)
    online = np.asarray(online, dtype=np.float64)
    if local.ndim != 1 or online.shape != local.shape or local.size == 0:
        raise ValueError("Local and online probability arrays must have the same nonempty shape.")
    if (
        not np.isfinite(local).all()
        or not np.isfinite(online).all()
        or ((local < 0) | (local > 1)).any()
        or ((online < 0) | (online > 1)).any()
    ):
        raise ValueError("Local and online probabilities must be finite values from zero to one.")
    if not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError("The selected threshold must be between zero and one.")
    if not math.isfinite(absolute_tolerance) or absolute_tolerance < 0:
        raise ValueError("The absolute tolerance must be a non-negative finite value.")
    maximum_difference = float(np.max(np.abs(local - online)))
    decision_matches = np.asarray(local >= threshold) == np.asarray(online >= threshold)
    result = {
        "sample_count": int(local.size),
        "maximum_absolute_probability_difference": maximum_difference,
        "threshold": threshold,
        "threshold_decisions_matched": int(decision_matches.sum()),
    }
    if maximum_difference > absolute_tolerance or not decision_matches.all():
        raise ValueError(
            "Online inference does not match local probabilities within tolerance "
            "and threshold decisions."
        )
    return result


def _validated_request(split_directory: Path, evaluation_file: Path, sample_size: int):
    report = json.loads(evaluation_file.read_text(encoding="utf-8"))
    if report.get("data_scope") != "synthetic_demo_only":
        raise ValueError("Online parity checks are restricted to synthetic demo data.")
    manifest_path = split_directory / "split_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest.get("data_scope") != "synthetic_demo_only"
        or report.get("split_sha256") != manifest.get("split_sha256")
        or not isinstance(manifest.get("split_sha256"), dict)
        or "test" not in manifest["split_sha256"]
    ):
        raise ValueError("The evaluation and local split manifest do not match.")
    data_path = split_directory / "splits" / "test" / "data.csv"
    if hashlib.sha256(data_path.read_bytes()).hexdigest() != manifest["split_sha256"]["test"]:
        raise ValueError("The held-out test data changed after evaluation.")
    if (
        report.get("feature_schema_version") != "tax-fraud-features-v1"
        or manifest.get("feature_schema_version") != "tax-fraud-features-v1"
    ):
        raise ValueError("The held-out test data does not match the reviewed feature schema.")
    test = pd.read_csv(data_path)
    if tuple(test.columns) != (*FEATURE_COLUMNS, "fraud_label"):
        raise ValueError("The held-out test data has unexpected model columns.")
    if report.get("threshold_selection") != "maximum_validation_f1_tie_break_higher_threshold":
        raise ValueError("The evaluation does not contain the reviewed threshold policy.")
    threshold = report.get("selected_threshold")
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
        or not 0 <= threshold <= 1
    ):
        raise ValueError("The evaluation has an invalid threshold.")
    frame = test.sample(n=min(sample_size, len(test)), random_state=42).loc[:, FEATURE_COLUMNS]
    return report, frame, float(threshold)


def _request_payload(frame: pd.DataFrame) -> dict:
    return {"data": json.loads(frame.to_json(orient="records", double_precision=15))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--evaluation-file", type=Path, required=True)
    parser.add_argument("--split-dir", type=Path, required=True)
    parser.add_argument("--endpoint-name", default="fw-fraud-scoring-synthetic")
    parser.add_argument("--deployment-name", default="blue")
    parser.add_argument("--model-name", default="fraud-scoring-synthetic-automl")
    parser.add_argument("--model-version", default="1")
    parser.add_argument("--sample-size", type=int, default=32)
    parser.add_argument("--absolute-tolerance", type=float, default=1e-6)
    parser.add_argument(
        "--confirm-online-call",
        action="store_true",
        help="Explicitly approve sending synthetic test records to the live endpoint.",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.sample_size <= 256:
        parser.error("--sample-size must be between 1 and 256.")
    if not args.confirm_online_call:
        parser.error("Live endpoint invocation requires --confirm-online-call.")
    missing_environment = [name for name in REQUIRED_ENVIRONMENT if not os.getenv(name)]
    if missing_environment:
        parser.error(
            "Set Azure ML workspace environment variables: " + ", ".join(missing_environment)
        )

    try:
        report, frame, threshold = _validated_request(
            args.split_dir, args.evaluation_file, args.sample_size
        )
    except (FileNotFoundError, KeyError, ValueError) as error:
        parser.error(str(error))
    expected_hashes = report.get("model_artifact_sha256")
    if (
        not isinstance(expected_hashes, dict)
        or _model_file_hashes(args.model_dir) != expected_hashes
    ):
        parser.error("The local model does not match the evaluated artifact hashes.")

    try:
        import mlflow.sklearn
        from azure.ai.ml import MLClient
        from azure.identity import DefaultAzureCredential
    except ModuleNotFoundError as error:
        if error.name not in {"mlflow", "mlflow.sklearn", "azure", "azure.ai", "azure.identity"}:
            raise
        raise SystemExit(
            "Install the optional Azure ML dependencies with "
            "`uv sync --project ml/fraud_scoring --extra azureml`."
        ) from error

    model = mlflow.sklearn.load_model(str(args.model_dir))
    local_probabilities = _positive_probabilities(model, frame)
    request_payload = _request_payload(frame)
    credential = DefaultAzureCredential()
    client = MLClient(
        credential=credential,
        subscription_id=os.environ[REQUIRED_ENVIRONMENT[0]],
        resource_group_name=os.environ[REQUIRED_ENVIRONMENT[1]],
        workspace_name=os.environ[REQUIRED_ENVIRONMENT[2]],
    )
    endpoint = client.online_endpoints.get(args.endpoint_name)
    if (
        getattr(endpoint, "auth_mode", None) != "aad_token"
        or getattr(endpoint, "provisioning_state", None) != "Succeeded"
    ):
        raise ValueError("The endpoint must use Microsoft Entra ID token authentication.")
    deployment = client.online_deployments.get(args.deployment_name, args.endpoint_name)
    registered_model = client.models.get(args.model_name, args.model_version)
    deployed_model = str(deployment.model)
    model_properties = registered_model.properties or {}
    model_tags = registered_model.tags or {}
    if (
        model_tags.get("data_scope") != "synthetic_demo_only"
        or model_tags.get("feature_schema") != "tax-fraud-features-v1"
        or model_properties.get("selected_threshold") != str(threshold)
        or model_properties.get("evaluation_sha256")
        != hashlib.sha256(args.evaluation_file.read_bytes()).hexdigest()
    ):
        raise ValueError("The registered model metadata does not match the evaluation.")
    if deployed_model not in {
        registered_model.id,
        f"{args.model_name}:{args.model_version}",
        f"azureml:{args.model_name}:{args.model_version}",
    }:
        raise ValueError(
            "The selected endpoint deployment does not use the evaluated model version."
        )
    if getattr(deployment, "provisioning_state", None) != "Succeeded":
        raise ValueError("The selected endpoint deployment is not ready.")

    with tempfile.TemporaryDirectory(prefix="fraud-scoring-online-parity-") as directory:
        request_file = Path(directory) / "request.json"
        request_file.write_text(json.dumps(request_payload), encoding="utf-8")
        response_text = client.online_endpoints.invoke(
            args.endpoint_name,
            deployment_name=args.deployment_name,
            request_file=str(request_file),
        )
    response = json.loads(response_text)
    online_probabilities = np.asarray(response.get("probabilities"), dtype=np.float64)
    result = compare_probabilities(
        local_probabilities,
        online_probabilities,
        threshold=threshold,
        absolute_tolerance=args.absolute_tolerance,
    )
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

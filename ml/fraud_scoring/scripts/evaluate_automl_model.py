"""Evaluate a downloaded synthetic Azure ML AutoML model without cloud writes."""

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

import pandas as pd
from ml.fraud_scoring.scripts.submit_automl import DEFAULT_OUTPUT, _validate_local_splits
from sklearn.inspection import permutation_importance
from sklearn.metrics import average_precision_score

from fraud_scoring.features.feature_schema import FEATURE_COLUMNS, FEATURE_TYPES
from fraud_scoring.training.local_training import (
    _positive_probabilities,
    evaluate_predictions,
    select_f1_threshold,
)

DEFAULT_REPORT = Path(__file__).resolve().parents[1] / "outputs" / "phase5_automl"


def _model_file_hashes(model_directory: Path) -> dict[str, str]:
    hashes = {}
    for path in sorted(model_directory.rglob("*")):
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as file:
                for block in iter(lambda: file.read(1024 * 1024), b""):
                    digest.update(block)
            hashes[path.relative_to(model_directory).as_posix()] = digest.hexdigest()
    return hashes


def _average_precision(model, features, labels) -> float:
    return float(average_precision_score(labels, _positive_probabilities(model, features)))


def _input_signature_warnings(schema) -> list[str]:
    if schema is None:
        return ["The MLflow input signature is unavailable; feature types were not verified."]
    if schema.is_tensor_spec():
        return [
            "The MLflow input signature is tensor-based; named feature types were not verified."
        ]

    signature_columns = [column.name for column in schema.inputs]
    warnings = []
    if signature_columns != list(FEATURE_COLUMNS):
        warnings.append("The MLflow signature's feature names or order differ from the contract.")

    compatible_types = {
        "bool": {"boolean"},
        "int16": {"integer", "long"},
        "int32": {"integer", "long"},
        "uint8": {"integer", "long"},
        "float64": {"double"},
    }
    for column in schema.inputs:
        if column.name not in FEATURE_TYPES:
            continue
        expected = FEATURE_TYPES[column.name]
        if expected not in compatible_types:
            raise ValueError(f"Unsupported feature type for signature comparison: {expected}")
        actual = getattr(column.type, "name", str(column.type))
        if actual not in compatible_types[expected]:
            warnings.append(
                f"Feature `{column.name}` has MLflow type `{actual}`; "
                f"the feature contract requires `{expected}`."
            )
    return warnings


def evaluate_automl_model(
    model,
    split_directory: Path,
    output_directory: Path,
    *,
    job_name: str,
    best_child_run_id: str,
    model_hashes: dict[str, str],
    input_signature_warnings: list[str] | None = None,
) -> dict:
    """Evaluate on the validation and held-out splits and write review artifacts."""
    split_directory = Path(split_directory)
    output_directory = Path(output_directory)
    if output_directory.exists():
        raise FileExistsError(f"Refusing to overwrite existing output: {output_directory}")
    manifest = _validate_local_splits(split_directory, require_explicit_types=False)

    validation = pd.read_csv(split_directory / "splits" / "validation" / "data.csv")
    test = pd.read_csv(split_directory / "splits" / "test" / "data.csv")
    validation_labels = validation.pop("fraud_label")
    test_labels = test.pop("fraud_label")

    validation_probabilities = _positive_probabilities(model, validation)
    threshold = select_f1_threshold(validation_labels, validation_probabilities)
    validation_metrics = evaluate_predictions(
        validation_labels, validation_probabilities, threshold=threshold
    )
    test_metrics = evaluate_predictions(
        test_labels, _positive_probabilities(model, test), threshold=threshold
    )
    importance = permutation_importance(
        model,
        validation,
        validation_labels,
        scoring=_average_precision,
        n_repeats=3,
        random_state=42,
        n_jobs=1,
    )
    importance_frame = pd.DataFrame(
        {
            "feature": FEATURE_COLUMNS,
            "importance_mean_average_precision_decrease": importance.importances_mean,
            "importance_std": importance.importances_std,
        }
    ).sort_values("importance_mean_average_precision_decrease", ascending=False)
    signature_warnings = (
        input_signature_warnings
        if input_signature_warnings is not None
        else ["The MLflow input signature was not checked."]
    )
    evaluation = {
        "job_name": job_name,
        "best_child_run_id": best_child_run_id,
        "model_artifact_sha256": model_hashes,
        "split_sha256": manifest["split_sha256"],
        "feature_schema_version": manifest["feature_schema_version"],
        "input_signature_warnings": signature_warnings,
        "data_scope": "synthetic_demo_only",
        "threshold_selection": "maximum_validation_f1_tie_break_higher_threshold",
        "selected_threshold": threshold,
        "validation": validation_metrics,
        "test": test_metrics,
        "permutation_importance": {
            "method": "validation average precision, 3 repeats",
            "features": importance_frame.to_dict(orient="records"),
        },
    }
    signature_summary = (
        "\n".join(f"- {warning}" for warning in signature_warnings)
        if signature_warnings
        else "The MLflow input signature matches the declared feature names and types."
    )
    model_card = f"""# Model card: Azure ML AutoML synthetic classification

## Status and data

Experimental model for fabricated tax-return scenarios only. It is not
approved for taxpayer decisions or production use. Labels and class mix are
authored synthetic assumptions, not observed fraud or population prevalence.

- Azure ML job: `{job_name}`; best child run: `{best_child_run_id}`.
- Model and split hashes are recorded in `evaluation.json`. The job identifiers
  and downloaded model are supplied by the operator.
- Features: `{manifest["feature_schema_version"]}`. Taxpayer and device groups
  are separated across the training, validation, and test splits.
- Telemetry completeness is marked false; scores are not calibrated.

## Input signature

{signature_summary}

## Evaluation

The threshold `{threshold:.6f}` maximizes F1 on validation data, with ties
favoring the higher threshold. Test data is held out from threshold selection.
AutoML also uses validation data for model selection, so validation metrics
are not independent. Permutation importance uses validation average precision.

| Metric | Validation | Test |
|---|---:|---:|
| Precision | {validation_metrics["precision"]:.4f} | {test_metrics["precision"]:.4f} |
| Recall | {validation_metrics["recall"]:.4f} | {test_metrics["recall"]:.4f} |
| F1 | {validation_metrics["f1"]:.4f} | {test_metrics["f1"]:.4f} |
| ROC AUC | {validation_metrics["roc_auc"]:.4f} | {test_metrics["roc_auc"]:.4f} |
| AP | {validation_metrics["average_precision"]:.4f} | {test_metrics["average_precision"]:.4f} |
| Brier score | {validation_metrics["brier_score"]:.4f} | {test_metrics["brier_score"]:.4f} |

No real tax-return outcomes were used. Fairness, calibration, robustness,
drift, operational latency, human review outcomes, and production suitability
have not been established.
"""

    output_directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f".{output_directory.name}.tmp-", dir=output_directory.parent
    ) as temporary_directory:
        staging = Path(temporary_directory)
        (staging / "evaluation.json").write_text(
            json.dumps(evaluation, indent=2, allow_nan=False) + "\n", encoding="utf-8"
        )
        importance_frame.to_csv(staging / "feature_importance.csv", index=False)
        (staging / "model_card.md").write_text(model_card, encoding="utf-8")
        os.replace(staging, output_directory)
    return evaluation


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--job-name", required=True)
    parser.add_argument("--best-child-run-id", required=True)
    parser.add_argument("--split-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args(argv)
    if not (args.model_dir / "MLmodel").is_file():
        parser.error("--model-dir must be a downloaded MLflow model directory.")
    if args.output_dir.exists():
        parser.error(f"Refusing to overwrite existing output: {args.output_dir}")
    try:
        _validate_local_splits(args.split_dir, require_explicit_types=False)
    except (FileNotFoundError, ValueError) as error:
        parser.error(str(error))

    try:
        import mlflow.sklearn
    except ModuleNotFoundError as error:
        if error.name not in {"mlflow", "mlflow.sklearn"}:
            raise
        raise SystemExit(
            "Install MLflow in the model-compatible evaluation environment. For the project "
            "environment, use `uv sync --project ml/fraud_scoring --extra azureml`."
        ) from error

    model_hashes = _model_file_hashes(args.model_dir)
    signature = mlflow.models.Model.load(str(args.model_dir)).get_input_schema()
    model = mlflow.sklearn.load_model(str(args.model_dir))
    evaluation = evaluate_automl_model(
        model,
        args.split_dir,
        args.output_dir,
        job_name=args.job_name,
        best_child_run_id=args.best_child_run_id,
        model_hashes=model_hashes,
        input_signature_warnings=_input_signature_warnings(signature),
    )
    print(
        json.dumps(
            {
                "output_directory": str(args.output_dir),
                "selected_validation_threshold": evaluation["selected_threshold"],
                "test_metrics": evaluation["test"],
                "data_scope": evaluation["data_scope"],
                "input_signature_warnings": evaluation["input_signature_warnings"],
            },
            indent=2,
            allow_nan=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

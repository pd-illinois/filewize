"""Local training, threshold selection, evaluation, and artifact preparation."""

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.inspection import permutation_importance
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    confusion_matrix,
    f1_score,
    precision_recall_curve,
    precision_score,
    recall_score,
    roc_auc_score,
)

from fraud_scoring.features.feature_schema import (
    FEATURE_COLUMNS,
    FEATURE_SCHEMA_VERSION,
    FEATURE_TYPES,
)
from fraud_scoring.training.splitting import prepare_grouped_splits

MODEL_NAME = "fraud-scoring-synthetic-reference"
MODEL_VERSION = "1"
MODEL_PARAMETERS = {
    "class_weight": "balanced",
    "learning_rate": 0.08,
    "l2_regularization": 1.0,
    "max_iter": 120,
    "max_leaf_nodes": 31,
    "min_samples_leaf": 40,
    "random_state": 42,
}
SCENARIO_LABELS = {
    "normal": 0,
    "legitimate_unusual": 0,
    "stolen_identity": 1,
    "organized_refund": 1,
    "account_takeover": 1,
}


def _validate_synthetic_training_data(
    records: pd.DataFrame,
    group_metadata: pd.DataFrame,
) -> None:
    required_groups = {"return_id", "taxpayer_group_id", "device_group_id", "scenario"}
    if not isinstance(group_metadata, pd.DataFrame) or not required_groups.issubset(
        group_metadata.columns
    ):
        raise ValueError("Synthetic training requires separate scenario and group metadata.")
    if not {"return_id", "fraud_label"}.issubset(records.columns):
        raise ValueError("Synthetic training records must include return_id and fraud_label.")
    joined = records[["return_id", "fraud_label"]].merge(
        group_metadata[["return_id", "scenario"]],
        on="return_id",
        how="outer",
        validate="one_to_one",
        indicator=True,
    )
    if not joined["_merge"].eq("both").all():
        raise ValueError("Synthetic scenario metadata must match every training row exactly.")
    expected_labels = joined["scenario"].map(SCENARIO_LABELS)
    labels = pd.to_numeric(joined["fraud_label"], errors="coerce")
    if expected_labels.isna().any() or labels.isna().any() or not labels.eq(expected_labels).all():
        raise ValueError("Synthetic labels must match the authored scenario mapping.")
    for column, prefix in (
        ("return_id", "synthetic-return-"),
        ("taxpayer_group_id", "synthetic-taxpayer-"),
        ("device_group_id", "synthetic-device-"),
    ):
        if not group_metadata[column].astype("string").str.startswith(prefix).all():
            raise ValueError(f"{column} must contain synthetic identifiers.")


def select_f1_threshold(labels: pd.Series, probabilities: np.ndarray) -> float:
    """Choose the maximum-F1 threshold on validation data; break ties upward."""
    truth = np.asarray(labels, dtype=np.int8)
    if set(np.unique(truth)) != {0, 1}:
        raise ValueError("Threshold selection requires both binary target classes.")
    if (
        probabilities.ndim != 1
        or len(probabilities) != len(truth)
        or not np.isfinite(probabilities).all()
        or ((probabilities < 0) | (probabilities > 1)).any()
    ):
        raise ValueError("Predicted probabilities must be finite values in [0, 1].")
    precisions, recalls, thresholds = precision_recall_curve(truth, probabilities)
    if thresholds.size == 0:
        raise ValueError("Validation probabilities do not provide a threshold candidate.")
    denominators = precisions[:-1] + recalls[:-1]
    f1_values = np.divide(
        2 * precisions[:-1] * recalls[:-1],
        denominators,
        out=np.zeros_like(denominators),
        where=denominators > 0,
    )
    best_indices = np.flatnonzero(f1_values == f1_values.max())
    return float(thresholds[best_indices[-1]])


def evaluate_predictions(
    labels: pd.Series,
    probabilities: np.ndarray,
    *,
    threshold: float,
) -> dict[str, Any]:
    truth = np.asarray(labels, dtype=np.int8)
    if set(np.unique(truth)) != {0, 1}:
        raise ValueError("Evaluation requires both binary target classes.")
    if not np.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError("threshold must be a finite value in [0, 1].")
    if (
        probabilities.ndim != 1
        or len(probabilities) != len(truth)
        or not np.isfinite(probabilities).all()
        or ((probabilities < 0) | (probabilities > 1)).any()
    ):
        raise ValueError("Predicted probabilities must be finite values in [0, 1].")

    predictions = probabilities >= threshold
    matrix = confusion_matrix(truth, predictions, labels=[0, 1])
    return {
        "threshold": float(threshold),
        "precision": float(precision_score(truth, predictions, zero_division=0)),
        "recall": float(recall_score(truth, predictions, zero_division=0)),
        "f1": float(f1_score(truth, predictions, zero_division=0)),
        "roc_auc": float(roc_auc_score(truth, probabilities)),
        "average_precision": float(average_precision_score(truth, probabilities)),
        "brier_score": float(brier_score_loss(truth, probabilities)),
        "confusion_matrix": {
            "labels": [0, 1],
            "rows_actual_columns_predicted": matrix.tolist(),
        },
        "sample_count": int(len(truth)),
        "positive_count": int(truth.sum()),
    }


def _positive_probabilities(model, features: pd.DataFrame) -> np.ndarray:
    classes = list(model.classes_)
    if 1 not in classes:
        raise ValueError("Trained classifier does not expose the positive class.")
    probabilities = np.asarray(model.predict_proba(features))
    if probabilities.shape != (len(features), len(classes)):
        raise ValueError("Model probability output does not match its classes and input rows.")
    probabilities = probabilities[:, classes.index(1)]
    if not np.isfinite(probabilities).all():
        raise ValueError("Model produced non-finite probability scores.")
    return probabilities


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _mltable_definition() -> str:
    mltable_types = {
        "bool": "boolean",
        "int16": "int",
        "int32": "int",
        "uint8": "int",
        "float64": "float",
    }
    columns_by_type: dict[str, list[str]] = {"int": [], "float": [], "boolean": []}
    for column in FEATURE_COLUMNS:
        feature_type = FEATURE_TYPES[column]
        if feature_type not in mltable_types:
            raise ValueError(f"Unsupported MLTable feature type: {feature_type}")
        columns_by_type[mltable_types[feature_type]].append(column)
    columns_by_type["int"].append("fraud_label")

    return f"""$schema: https://azuremlschemas.azureedge.net/latest/MLTable.schema.json
type: mltable
paths:
  - file: ./data.csv
transformations:
  - read_delimited:
      delimiter: ','
      encoding: utf8
      header: all_files_same_headers
      empty_as_string: false
      include_path_column: false
      infer_column_types: false
  - convert_column_types:
      - columns: {json.dumps(columns_by_type["int"])}
        column_type: int
      - columns: {json.dumps(columns_by_type["float"])}
        column_type: float
      - columns: {json.dumps(columns_by_type["boolean"])}
        column_type:
          boolean:
            mismatch_as: error
            true_values: ["True"]
            false_values: ["False"]
"""


def _write_mltable_split(
    split_directory: Path,
    features: pd.DataFrame,
    labels: pd.Series,
) -> None:
    mltable_definition = _mltable_definition()
    split_directory.mkdir(parents=True)
    data = features.copy()
    data["fraud_label"] = labels.to_numpy(dtype=np.int8)
    data.to_csv(split_directory / "data.csv", index=False)
    (split_directory / "MLTable").write_text(mltable_definition, encoding="utf-8")


def _model_card(
    *,
    dataset_rows: int,
    split_counts: dict[str, dict[str, int]],
    threshold: float,
    validation_metrics: dict[str, Any],
    test_metrics: dict[str, Any],
) -> str:
    return f"""# Model card: {MODEL_NAME}

## Status and intended use

Experimental local reference model for validating the Phase 5 training and
evaluation workflow on fabricated tax-return scenarios only. It is not
approved for taxpayer decisions, production use, or real-world fraud claims.
This scikit-learn baseline is not an Azure ML AutoML model.

## Data and target

- Dataset: {dataset_rows:,} synthetic rows generated by the Faker/NumPy pipeline.
- Target: `fraud_label`, authored from synthetic scenario labels.
- Scope: synthetic demonstration data; labels, class mix, and feature
  relationships are not evidence of real fraud prevalence or performance.
- Features: `{FEATURE_SCHEMA_VERSION}`; IDs, scenario names, and group metadata
  are excluded from predictors.
- Telemetry completeness is marked false; the generated snapshots do not
  represent complete histories.

## Method

- Estimator: `HistGradientBoostingClassifier`, class-weight balanced.
- Split: connected taxpayer/device groups, with approximate 60% train, 20%
  validation, and 20% test partitions.
- Threshold: selected only on validation data by maximum F1; ties use the
  higher threshold. The test set is not used for model selection.
- Model scores are not calibrated probabilities.

## Results

Validation threshold: `{threshold:.6f}`

| Metric | Validation | Test |
|---|---:|---:|
| Precision | {validation_metrics["precision"]:.4f} | {test_metrics["precision"]:.4f} |
| Recall | {validation_metrics["recall"]:.4f} | {test_metrics["recall"]:.4f} |
| F1 | {validation_metrics["f1"]:.4f} | {test_metrics["f1"]:.4f} |
| ROC AUC | {validation_metrics["roc_auc"]:.4f} | {test_metrics["roc_auc"]:.4f} |
| AP | {validation_metrics["average_precision"]:.4f} | {test_metrics["average_precision"]:.4f} |
| Brier score | {validation_metrics["brier_score"]:.4f} | {test_metrics["brier_score"]:.4f} |

Partition counts: `{json.dumps(split_counts, sort_keys=True)}`

## Limitations and evaluation gaps

No real tax-return data or observed fraud outcomes were used. Fairness,
calibration, robustness, concept drift, operational latency, human review
outcomes, and production suitability have not been evaluated. These metrics
describe only this synthetic experiment and must not be generalized.
"""


def run_local_training(
    records: pd.DataFrame,
    group_metadata: pd.DataFrame,
    output_directory: Path,
    *,
    validation_fraction: float = 0.2,
    test_fraction: float = 0.2,
    random_state: int = 42,
) -> dict[str, Any]:
    """Train a local reference model and write splits plus review artifacts."""
    output_directory = Path(output_directory)
    if output_directory.exists():
        raise FileExistsError(f"Refusing to overwrite existing output: {output_directory}")
    output_directory.parent.mkdir(parents=True, exist_ok=True)
    _validate_synthetic_training_data(records, group_metadata)

    splits = prepare_grouped_splits(
        records,
        group_metadata,
        validation_fraction=validation_fraction,
        test_fraction=test_fraction,
        random_state=random_state,
        telemetry_complete=False,
    )
    train_features, train_labels = splits["train"]
    validation_features, validation_labels = splits["validation"]
    test_features, test_labels = splits["test"]
    model = HistGradientBoostingClassifier(**(MODEL_PARAMETERS | {"random_state": random_state}))
    model.fit(train_features, train_labels)

    validation_probabilities = _positive_probabilities(model, validation_features)
    threshold = select_f1_threshold(validation_labels, validation_probabilities)
    validation_metrics = evaluate_predictions(
        validation_labels,
        validation_probabilities,
        threshold=threshold,
    )
    test_probabilities = _positive_probabilities(model, test_features)
    test_metrics = evaluate_predictions(test_labels, test_probabilities, threshold=threshold)
    importance = permutation_importance(
        model,
        validation_features,
        validation_labels,
        scoring="average_precision",
        n_repeats=3,
        random_state=random_state,
        n_jobs=1,
    )
    importance_frame = pd.DataFrame(
        {
            "feature": FEATURE_COLUMNS,
            "importance_mean_average_precision_decrease": importance.importances_mean,
            "importance_std": importance.importances_std,
        }
    ).sort_values("importance_mean_average_precision_decrease", ascending=False)

    split_counts = {
        name: {
            "rows": int(len(labels)),
            "positive": int(labels.sum()),
            "negative": int(len(labels) - labels.sum()),
        }
        for name, (_, labels) in splits.items()
    }
    evaluation = {
        "model_name": MODEL_NAME,
        "model_version": MODEL_VERSION,
        "estimator": "HistGradientBoostingClassifier",
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "feature_columns": list(FEATURE_COLUMNS),
        "data_scope": "synthetic_demo_only",
        "threshold_selection": "maximum_validation_f1_tie_break_higher_threshold",
        "selected_threshold": threshold,
        "validation": validation_metrics,
        "test": test_metrics,
        "split_counts": split_counts,
        "model_parameters": MODEL_PARAMETERS | {"random_state": random_state},
        "permutation_importance": {
            "method": "validation average precision, 3 repeats",
            "features": importance_frame.to_dict(orient="records"),
        },
    }

    with tempfile.TemporaryDirectory(
        prefix=f".{output_directory.name}.tmp-",
        dir=output_directory.parent,
    ) as temporary_directory:
        staging = Path(temporary_directory)
        split_root = staging / "splits"
        split_hashes = {}
        mltable_hashes = {}
        for name, (features, labels) in splits.items():
            split_directory = split_root / name
            _write_mltable_split(split_directory, features, labels)
            split_hashes[name] = hashlib.sha256(
                (split_directory / "data.csv").read_bytes()
            ).hexdigest()
            mltable_hashes[name] = hashlib.sha256(
                (split_directory / "MLTable").read_bytes()
            ).hexdigest()
        _write_json(
            staging / "split_manifest.json",
            {
                "data_scope": "synthetic_demo_only",
                "target_column": "fraud_label",
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "feature_columns": list(FEATURE_COLUMNS),
                "grouping_policy": "connected components of taxpayer and device IDs",
                "fractions": {
                    "train": 1 - validation_fraction - test_fraction,
                    "validation": validation_fraction,
                    "test": test_fraction,
                },
                "random_state": random_state,
                "telemetry_complete": False,
                "group_metadata_in_model_inputs": False,
                "split_sha256": split_hashes,
                "mltable_sha256": mltable_hashes,
            },
        )
        model_directory = staging / "model"
        model_directory.mkdir()
        joblib.dump(model, model_directory / "model.joblib", compress=3)
        _write_json(
            model_directory / "threshold.json",
            {
                "threshold": threshold,
                "selection_method": evaluation["threshold_selection"],
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
            },
        )
        _write_json(
            model_directory / "model_manifest.json",
            {
                "name": MODEL_NAME,
                "version": MODEL_VERSION,
                "artifact": "model.joblib",
                "artifact_type": "scikit-learn HistGradientBoostingClassifier",
                "data_scope": "synthetic_demo_only",
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "feature_columns": list(FEATURE_COLUMNS),
                "feature_types": FEATURE_TYPES,
                "threshold_file": "threshold.json",
                "artifact_sha256": hashlib.sha256(
                    (model_directory / "model.joblib").read_bytes()
                ).hexdigest(),
            },
        )
        report_directory = staging / "reports"
        report_directory.mkdir()
        _write_json(report_directory / "evaluation.json", evaluation)
        importance_frame.to_csv(report_directory / "feature_importance.csv", index=False)
        (report_directory / "model_card.md").write_text(
            _model_card(
                dataset_rows=sum(counts["rows"] for counts in split_counts.values()),
                split_counts=split_counts,
                threshold=threshold,
                validation_metrics=validation_metrics,
                test_metrics=test_metrics,
            ),
            encoding="utf-8",
        )
        os.replace(staging, output_directory)

    return evaluation

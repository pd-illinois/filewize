"""Azure ML managed online endpoint scorer for the synthetic AutoML model."""

import importlib
import importlib.util
import json
import os
import sys
from pathlib import Path

if not __package__:
    # Azure ML loads this file directly rather than importing its package.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

if importlib.util.find_spec("onnx") is not None:
    importlib.import_module("onnx")

import numpy as np
import pandas as pd

from fraud_scoring.features.feature_schema import FEATURE_COLUMNS, FEATURE_TYPES, FEATURES

_model = None
_PYTHON_TYPES = {
    "bool": bool,
    "int16": int,
    "int32": int,
    "uint8": int,
    "float64": (int, float),
}
_PANDAS_TYPES = {
    "bool": "bool",
    "int16": "int16",
    "int32": "int32",
    "uint8": "uint8",
    "float64": "float64",
}


def _model_directory(root: str) -> Path:
    directory = Path(root)
    if (directory / "MLmodel").is_file():
        return directory
    nested = directory / "mlflow-model"
    if (nested / "MLmodel").is_file():
        return nested
    raise FileNotFoundError("The registered MLflow model artifact is missing MLmodel.")


def _signature_warnings(schema) -> list[str]:
    if schema is None or schema.is_tensor_spec():
        return ["The model must have a named input signature matching the feature contract."]
    if [column.name for column in schema.inputs] != list(FEATURE_COLUMNS):
        return ["The model input names or order do not match the feature contract."]
    compatible_types = {
        "bool": {"boolean"},
        "int16": {"integer", "long"},
        "int32": {"integer", "long"},
        "uint8": {"integer", "long"},
        "float64": {"double"},
    }
    return [
        f"Feature `{column.name}` has an incompatible MLflow type."
        for column in schema.inputs
        if getattr(column.type, "name", str(column.type))
        not in compatible_types[FEATURE_TYPES[column.name]]
    ]


def init() -> None:
    """Load and verify the mounted MLflow model."""
    global _model

    model_root = os.getenv("AZUREML_MODEL_DIR")
    if not model_root:
        raise RuntimeError("AZUREML_MODEL_DIR is required to load the registered model.")
    model_directory = _model_directory(model_root)
    from mlflow.models import Model as MLflowModel
    from mlflow.sklearn import load_model

    metadata = MLflowModel.load(str(model_directory))
    warnings = _signature_warnings(metadata.get_input_schema())
    if warnings:
        raise ValueError(" ".join(warnings))
    model = load_model(str(model_directory))
    classes = np.asarray(getattr(model, "classes_", []))
    if np.count_nonzero(classes == 1) != 1 or not callable(getattr(model, "predict_proba", None)):
        raise ValueError("The registered classifier must expose positive-class probabilities.")
    _model = model


def _feature_frame(payload) -> pd.DataFrame:
    if not isinstance(payload, dict) or set(payload) != {"data"}:
        raise ValueError("Request JSON must contain exactly one `data` list.")
    rows = payload["data"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("`data` must be a nonempty list of feature objects.")
    if len(rows) > 256:
        raise ValueError("A scoring request cannot contain more than 256 rows.")

    feature_definitions = {feature.name: feature for feature in FEATURES}
    for row_index, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != set(FEATURE_COLUMNS):
            raise ValueError(f"Row {row_index} must contain exactly the versioned feature columns.")
        for name, value in row.items():
            definition = feature_definitions[name]
            expected_type = _PYTHON_TYPES[definition.data_type]
            if definition.data_type == "bool" and type(value) is not bool:
                raise ValueError(f"Row {row_index} feature `{name}` must be a Boolean.")
            if definition.data_type != "bool" and (
                isinstance(value, bool) or not isinstance(value, expected_type)
            ):
                raise ValueError(f"Row {row_index} feature `{name}` has an invalid type.")
            if definition.data_type != "bool" and not np.isfinite(value):
                raise ValueError(f"Row {row_index} feature `{name}` must be finite.")
            if definition.data_type in {"int16", "int32", "uint8"}:
                limits = np.iinfo(definition.data_type)
                if value < limits.min or value > limits.max:
                    raise ValueError(f"Row {row_index} feature `{name}` is outside its data type.")
            if definition.minimum is not None and (
                value <= definition.minimum
                if definition.minimum_exclusive
                else value < definition.minimum
            ):
                comparator = "greater than" if definition.minimum_exclusive else "at least"
                raise ValueError(
                    f"Row {row_index} feature `{name}` must be {comparator} {definition.minimum}."
                )
            if definition.maximum is not None and value > definition.maximum:
                raise ValueError(
                    f"Row {row_index} feature `{name}` must be at most {definition.maximum}."
                )

        for group in (
            tuple(f"filing_channel__{name}" for name in ("online", "preparer", "paper", "unknown")),
            tuple(f"device_type__{name}" for name in ("desktop", "mobile", "tablet", "unknown")),
        ):
            if sum(row[name] for name in group) != 1:
                raise ValueError(
                    f"Row {row_index} one-hot features must contain exactly one value."
                )
        if row["prior_filings_24h"] > row["historical_filing_count"]:
            raise ValueError(f"Row {row_index} has more 24-hour filings than historical filings.")
        if row["has_prior_filing"] != (row["historical_filing_count"] > 0):
            raise ValueError(f"Row {row_index} prior-filing flag conflicts with its count.")
        if row["device_used_by_multiple_taxpayer_profiles"] != (
            row["prior_device_other_taxpayer_count_30d"] > 0
        ):
            raise ValueError(f"Row {row_index} device-sharing flag conflicts with its count.")
        if row["is_new_device"] != (row["device_first_seen_days"] <= 30):
            raise ValueError(f"Row {row_index} new-device flag conflicts with device age.")
        expected_ratio = row["refund_requested"] / row["reported_income"]
        if not np.isclose(row["refund_to_income_ratio"], expected_ratio, rtol=1e-9, atol=1e-12):
            raise ValueError(f"Row {row_index} refund-to-income ratio is inconsistent.")

    frame = pd.DataFrame.from_records(rows, columns=FEATURE_COLUMNS)
    column_types = {name: _PANDAS_TYPES[FEATURE_TYPES[name]] for name in FEATURE_COLUMNS}
    return frame.astype(column_types)


def _positive_probabilities(model, frame: pd.DataFrame) -> np.ndarray:
    classes = np.asarray(model.classes_)
    positive = np.flatnonzero(classes == 1)
    if positive.size != 1:
        raise ValueError("The model must contain exactly one positive class labeled 1.")
    probabilities = np.asarray(model.predict_proba(frame), dtype=np.float64)
    if probabilities.shape != (len(frame), len(classes)):
        raise ValueError("The model returned an invalid probability matrix shape.")
    scores = probabilities[:, positive[0]]
    if not np.isfinite(scores).all() or ((scores < 0) | (scores > 1)).any():
        raise ValueError("The model returned invalid positive-class probabilities.")
    return scores


def run(raw_data):
    """Return positive-class probabilities; risk policy is applied by the caller."""
    if _model is None:
        raise RuntimeError("The registered model has not been initialized.")
    if isinstance(raw_data, (str, bytes, bytearray)):
        raw_data = json.loads(raw_data)
    frame = _feature_frame(raw_data)
    return {"probabilities": _positive_probabilities(_model, frame).tolist()}

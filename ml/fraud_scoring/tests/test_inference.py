import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from ml.fraud_scoring.scripts.compare_online_inference import (
    _request_payload,
    compare_probabilities,
)
from ml.fraud_scoring.scripts.compare_online_inference import (
    main as compare_online_main,
)

from fraud_scoring.features.feature_schema import FEATURE_COLUMNS, FEATURE_TYPES
from fraud_scoring.inference import score


def valid_feature_row():
    row = {name: False if FEATURE_TYPES[name] == "bool" else 0 for name in FEATURE_COLUMNS}
    row.update(
        {
            "tax_year": 2025,
            "reported_income": 1000.0,
            "refund_requested": 200.0,
            "refund_to_income_ratio": 0.2,
            "device_first_seen_days": 45.0,
            "is_new_device": False,
            "filing_channel__online": 1,
            "device_type__desktop": 1,
        }
    )
    return row


class ProbabilityModel:
    classes_ = np.array([0, 1])

    def predict_proba(self, frame):
        assert tuple(frame.columns) == FEATURE_COLUMNS
        assert frame["prior_filings_24h"].dtype == np.dtype("int32")
        return np.tile([0.75, 0.25], (len(frame), 1))


def test_entry_script_loads_without_project_on_pythonpath(tmp_path):
    entry = Path(score.__file__).resolve()
    script = (
        "import importlib.util, sys; "
        "spec = importlib.util.spec_from_file_location('entry_module', sys.argv[1]); "
        "module = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(module); "
        "assert callable(module.init) and callable(module.run)"
    )
    subprocess.run([sys.executable, "-I", "-c", script, str(entry)], cwd=tmp_path, check=True)


@pytest.mark.parametrize("nested", [False, True])
def test_model_directory_accepts_direct_and_azure_mount_layout(tmp_path, nested):
    model_dir = tmp_path / "mlflow-model" if nested else tmp_path
    model_dir.mkdir(exist_ok=True)
    (model_dir / "MLmodel").write_text("test", encoding="utf-8")
    assert score._model_directory(str(tmp_path)) == model_dir


def test_model_directory_rejects_missing_artifact(tmp_path):
    with pytest.raises(FileNotFoundError, match="missing MLmodel"):
        score._model_directory(str(tmp_path))


def test_scorer_validates_feature_contract_and_returns_positive_probabilities(monkeypatch):
    monkeypatch.setattr(score, "_model", ProbabilityModel())
    row = valid_feature_row()

    assert score.run({"data": [row, row]}) == {"probabilities": [0.25, 0.25]}


def test_scorer_accepts_http_json_body_and_rejects_malformed_json(monkeypatch):
    monkeypatch.setattr(score, "_model", ProbabilityModel())

    assert score.run(json.dumps({"data": [valid_feature_row()]})) == {"probabilities": [0.25]}
    with pytest.raises(json.JSONDecodeError):
        score.run("{")


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda row: row.pop("reported_income"), "exactly the versioned feature columns"),
        (lambda row: row.update(unknown_feature=1), "exactly the versioned feature columns"),
        (lambda row: row.update(telemetry_complete=1), "must be a Boolean"),
        (lambda row: row.update(tax_year=True), "invalid type"),
        (lambda row: row.update(reported_income=float("inf")), "must be finite"),
        (lambda row: row.update(reported_income=0.0), "must be greater than"),
        (lambda row: row.update(filing_channel__paper=1), "one-hot features"),
        (lambda row: row.update(refund_to_income_ratio=0.3), "ratio is inconsistent"),
        (lambda row: row.update(historical_filing_count=1), "prior-filing flag conflicts"),
    ],
)
def test_scorer_rejects_malformed_feature_rows(monkeypatch, mutate, message):
    monkeypatch.setattr(score, "_model", ProbabilityModel())
    row = valid_feature_row()
    mutate(row)

    with pytest.raises(ValueError, match=message):
        score.run({"data": [row]})


def test_scorer_fails_closed_when_model_is_unavailable(monkeypatch):
    monkeypatch.setattr(score, "_model", None)

    with pytest.raises(RuntimeError, match="not been initialized"):
        score.run({"data": [valid_feature_row()]})


def test_scorer_rejects_invalid_probability_output(monkeypatch):
    class InvalidModel(ProbabilityModel):
        def predict_proba(self, frame):
            return np.tile([0.75, float("nan")], (len(frame), 1))

    monkeypatch.setattr(score, "_model", InvalidModel())
    with pytest.raises(ValueError, match="invalid positive-class probabilities"):
        score.run({"data": [valid_feature_row()]})


def test_local_online_probability_comparison_checks_scores_and_decisions():
    report = compare_probabilities(
        np.array([0.2, 0.6]),
        np.array([0.2000001, 0.5999999]),
        threshold=0.31,
        absolute_tolerance=1e-6,
    )
    assert report["sample_count"] == 2
    assert report["maximum_absolute_probability_difference"] == pytest.approx(1e-7)
    assert report["threshold_decisions_matched"] == 2

    with pytest.raises(ValueError, match="does not match"):
        compare_probabilities(
            np.array([0.309, 0.6]),
            np.array([0.311, 0.6]),
            threshold=0.31,
            absolute_tolerance=0.01,
        )
    with pytest.raises(ValueError, match="same nonempty shape"):
        compare_probabilities(
            np.array([0.2]),
            np.array([]),
            threshold=0.31,
            absolute_tolerance=1e-6,
        )


def test_online_payload_preserves_precision_for_feature_validation():
    row = valid_feature_row()
    row["refund_requested"] = 12.34567895
    row["refund_to_income_ratio"] = row["refund_requested"] / row["reported_income"]

    payload = _request_payload(pd.DataFrame([row]))
    frame = score._feature_frame(payload)

    assert frame["refund_to_income_ratio"].iloc[0] == pytest.approx(row["refund_to_income_ratio"])


def test_online_comparison_requires_explicit_live_call_approval(tmp_path):
    with pytest.raises(SystemExit) as error:
        compare_online_main(
            [
                "--model-dir",
                str(tmp_path),
                "--evaluation-file",
                str(tmp_path / "evaluation.json"),
                "--split-dir",
                str(tmp_path),
                "--endpoint-name",
                "example",
            ]
        )
    assert error.value.code == 2


def test_managed_endpoint_definitions_parse_and_serialize():
    azure_ml = pytest.importorskip("azure.ai.ml")
    root = Path(__file__).resolve().parents[1]
    endpoint = azure_ml.load_online_endpoint(
        str(root / "infrastructure" / "azureml" / "online-endpoint.yml")
    )
    deployment = azure_ml.load_online_deployment(
        str(root / "infrastructure" / "azureml" / "online-deployment.yml")
    )

    assert endpoint.auth_mode == "aad_token"
    assert endpoint.public_network_access == "enabled"
    assert deployment.endpoint_name == endpoint.name
    assert deployment.model == "fraud-scoring-synthetic-automl:1"
    assert deployment.instance_count == 1
    endpoint._to_rest_online_endpoint(location="northcentralus")
    deployment._to_rest_object(location="northcentralus")

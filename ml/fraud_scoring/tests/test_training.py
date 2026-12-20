import builtins
import hashlib
import json
from types import SimpleNamespace

import joblib
import ml.fraud_scoring.scripts.register_automl_model as automl_registration
import numpy as np
import pandas as pd
import pytest
from ml.fraud_scoring.scripts.evaluate_automl_model import (
    _input_signature_warnings,
    evaluate_automl_model,
)
from ml.fraud_scoring.scripts.evaluate_automl_model import main as evaluate_automl_main
from ml.fraud_scoring.scripts.generate_synthetic_tax_data import generate_dataset
from ml.fraud_scoring.scripts.register_model import main as register_model_main
from ml.fraud_scoring.scripts.submit_automl import (
    _validate_local_splits,
    build_automl_job,
)
from ml.fraud_scoring.scripts.submit_automl import (
    main as submit_automl_main,
)

from fraud_scoring.features.feature_schema import FEATURE_COLUMNS, FEATURE_TYPES
from fraud_scoring.training.local_training import (
    _positive_probabilities,
    _write_mltable_split,
    evaluate_predictions,
    run_local_training,
    select_f1_threshold,
)
from fraud_scoring.training.splitting import (
    _connected_components,
    prepare_grouped_splits,
)


def test_connected_components_join_every_shared_taxpayer_or_device():
    groups = pd.DataFrame(
        [
            ("return-1", "taxpayer-1", "device-1"),
            ("return-2", "taxpayer-2", "device-1"),
            ("return-3", "taxpayer-2", "device-2"),
            ("return-4", "taxpayer-3", "device-3"),
        ],
        columns=["return_id", "taxpayer_group_id", "device_group_id"],
    )
    components = _connected_components(groups)
    assert components[0] == components[1] == components[2]
    assert components[3] != components[0]


def test_group_splits_keep_taxpayer_and_device_components_disjoint():
    records, groups = generate_dataset(rows=2_000, fraud_fraction=0.08, seed=13)
    shuffled_groups = groups.sample(frac=1, random_state=21).reset_index(drop=True)
    splits = prepare_grouped_splits(records, shuffled_groups, random_state=29)

    assert tuple(splits) == ("train", "validation", "test")
    for features, labels in splits.values():
        assert tuple(features.columns) == FEATURE_COLUMNS
        assert labels.nunique() == 2
        assert len(features) == len(labels)


def test_validation_threshold_and_metrics_are_computed_from_scores():
    labels = pd.Series([0, 0, 1, 1], dtype="int8")
    probabilities = np.array([0.1, 0.4, 0.6, 0.8])
    threshold = select_f1_threshold(labels, probabilities)
    assert threshold == pytest.approx(0.6)

    metrics = evaluate_predictions(labels, probabilities, threshold=threshold)
    assert metrics["precision"] == 1
    assert metrics["recall"] == 1
    assert metrics["f1"] == 1
    assert metrics["confusion_matrix"]["rows_actual_columns_predicted"] == [[2, 0], [0, 2]]


def test_positive_probabilities_accept_dataframe_output_in_class_order():
    class DataFrameModel:
        classes_ = [1, 0]

        def predict_proba(self, features):
            return pd.DataFrame([[0.8, 0.2], [0.3, 0.7]], columns=self.classes_)

    probabilities = _positive_probabilities(DataFrameModel(), pd.DataFrame({"value": [1, 2]}))
    np.testing.assert_allclose(probabilities, [0.8, 0.3])

    with pytest.raises(ValueError, match="does not match"):
        _positive_probabilities(DataFrameModel(), pd.DataFrame({"value": [1]}))


def test_mltable_preserves_numeric_counts_and_boolean_flags(tmp_path):
    yaml = pytest.importorskip("yaml")
    values = {column: False if FEATURE_TYPES[column] == "bool" else 0 for column in FEATURE_COLUMNS}
    values["prior_filings_24h"] = 2
    values["historical_filing_count"] = 3
    split = tmp_path / "split"
    _write_mltable_split(split, pd.DataFrame([values]), pd.Series([1]))

    table = yaml.safe_load((split / "MLTable").read_text(encoding="utf-8"))
    assert table["transformations"][0]["read_delimited"]["infer_column_types"] is False
    typed_columns = {
        column: conversion["column_type"]
        for conversion in table["transformations"][1]["convert_column_types"]
        for column in conversion["columns"]
    }
    assert typed_columns["prior_filings_24h"] == "int"
    assert typed_columns["historical_filing_count"] == "int"
    assert typed_columns["filing_channel__online"] == "int"
    assert typed_columns["fraud_label"] == "int"
    assert "boolean" in typed_columns["identity_mismatch_flag"]
    assert typed_columns["reported_income"] == "float"
    assert set(typed_columns) == {*FEATURE_COLUMNS, "fraud_label"}


def test_automl_signature_warns_when_numeric_count_is_inferred_as_boolean():
    schema_module = pytest.importorskip("mlflow.types.schema")
    signature_types = {
        "bool": "boolean",
        "int16": "long",
        "int32": "long",
        "uint8": "long",
        "float64": "double",
    }
    columns = [
        schema_module.ColSpec(signature_types[FEATURE_TYPES[name]], name)
        for name in FEATURE_COLUMNS
    ]
    assert _input_signature_warnings(schema_module.Schema(columns)) == []
    count_index = FEATURE_COLUMNS.index("prior_filings_24h")
    columns[count_index] = schema_module.ColSpec("boolean", "prior_filings_24h")

    warnings = _input_signature_warnings(schema_module.Schema(columns))
    assert len(warnings) == 1
    assert "prior_filings_24h" in warnings[0]
    assert "boolean" in warnings[0]
    assert "unavailable" in _input_signature_warnings(None)[0]


def test_local_training_writes_held_out_metrics_feature_importance_and_model_card(tmp_path):
    records, groups = generate_dataset(rows=2_000, fraud_fraction=0.08, seed=31)
    output = tmp_path / "training-run"
    result = run_local_training(records, groups, output, random_state=17)

    assert result["data_scope"] == "synthetic_demo_only"
    assert result["threshold_selection"] == "maximum_validation_f1_tie_break_higher_threshold"
    assert set(result["split_counts"]) == {"train", "validation", "test"}
    assert result["test"]["sample_count"] == result["split_counts"]["test"]["rows"]
    assert (output / "model" / "model.joblib").is_file()
    assert (output / "model" / "threshold.json").is_file()
    assert (output / "reports" / "evaluation.json").is_file()
    assert (output / "reports" / "feature_importance.csv").is_file()
    card = (output / "reports" / "model_card.md").read_text(encoding="utf-8")
    assert "not an Azure ML AutoML model" in card
    assert "fabricated tax-return scenarios only" in card

    reference_model = joblib.load(output / "model" / "model.joblib")
    automl_output = tmp_path / "automl-evaluation"
    automl_evaluation = evaluate_automl_model(
        reference_model,
        output,
        automl_output,
        job_name="test-job",
        best_child_run_id="test-child",
        model_hashes={"model.pkl": "test-hash"},
    )
    assert automl_evaluation["selected_threshold"] == pytest.approx(result["selected_threshold"])
    assert automl_evaluation["test"]["sample_count"] == result["test"]["sample_count"]
    assert len(automl_evaluation["permutation_importance"]["features"]) == len(FEATURE_COLUMNS)
    assert "not approved for taxpayer decisions" in (automl_output / "model_card.md").read_text(
        encoding="utf-8"
    ).replace("\n", " ")
    with pytest.raises(FileExistsError):
        evaluate_automl_model(
            reference_model,
            output,
            automl_output,
            job_name="test-job",
            best_child_run_id="test-child",
            model_hashes={"model.pkl": "test-hash"},
        )

    training_file = pd.read_csv(output / "splits" / "train" / "data.csv")
    assert tuple(training_file.columns) == (*FEATURE_COLUMNS, "fraud_label")
    assert "taxpayer_group_id" not in training_file
    manifest = json.loads((output / "split_manifest.json").read_text(encoding="utf-8"))
    assert manifest["group_metadata_in_model_inputs"] is False
    assert manifest["telemetry_complete"] is False

    with pytest.raises(FileExistsError):
        run_local_training(records, groups, output, random_state=17)


def test_azure_submission_and_model_registration_require_explicit_confirmation(tmp_path, capsys):
    records, groups = generate_dataset(rows=1_000, fraud_fraction=0.08, seed=61)
    output = tmp_path / "training-run"
    run_local_training(records, groups, output, random_state=17)

    assert submit_automl_main(["--output-dir", str(output)]) == 0
    with pytest.raises(SystemExit) as submit_error:
        submit_automl_main(["--output-dir", str(output), "--submit"])
    assert submit_error.value.code == 2

    with pytest.raises(SystemExit) as registration_error:
        register_model_main(["--model-dir", str(output / "model")])
    assert registration_error.value.code == 2

    manifest_path = output / "split_manifest.json"
    original_manifest = manifest_path.read_bytes()
    table_path = output / "splits" / "train" / "MLTable"
    original_table = table_path.read_bytes()
    table_path.write_bytes(
        original_table.replace(b"infer_column_types: false", b"infer_column_types: true")
    )
    manifest = json.loads(original_manifest)
    manifest["mltable_sha256"]["train"] = hashlib.sha256(table_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert _validate_local_splits(output, require_explicit_types=False)
    with pytest.raises(SystemExit) as legacy_schema_error:
        submit_automl_main(["--output-dir", str(output)])
    assert legacy_schema_error.value.code == 2
    assert "explicit feature schema" in capsys.readouterr().err
    table_path.write_bytes(original_table)
    manifest_path.write_bytes(original_manifest)

    split_file = output / "splits" / "train" / "data.csv"
    split_file.write_bytes(split_file.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="changed after"):
        _validate_local_splits(output)


def test_automl_sdk_job_builds_locally_with_ensemble_settings(tmp_path):
    pytest.importorskip("azure.ai.ml")
    for split_name in ("train", "validation", "test"):
        split_directory = tmp_path / "splits" / split_name
        split_directory.mkdir(parents=True)
        (split_directory / "MLTable").write_text("paths: []\n", encoding="utf-8")

    job = build_automl_job(
        tmp_path,
        compute="existing-compute",
        experiment_name="offline-preflight",
    )

    assert job.task_type.value == "Classification"
    assert job.compute == "existing-compute"
    assert job.training.enable_vote_ensemble is False
    assert job.training.enable_stack_ensemble is False
    assert job.limits.timeout_minutes == 120
    assert job.limits.trial_timeout_minutes == 15
    assert job.limits.max_trials == 10
    assert job.limits.enable_early_termination is True
    job._to_rest_object()


def test_automl_evaluation_cli_loads_a_local_mlflow_model(tmp_path, monkeypatch):
    mlflow_sklearn = pytest.importorskip("mlflow.sklearn")
    records, groups = generate_dataset(rows=1_000, fraud_fraction=0.08, seed=23)
    splits = tmp_path / "training-run"
    run_local_training(records, groups, splits, random_state=17)
    model = joblib.load(splits / "model" / "model.joblib")
    model_directory = tmp_path / "mlflow-model"
    mlflow_sklearn.save_model(
        model,
        str(model_directory),
        pip_requirements=["scikit-learn"],
        serialization_format=mlflow_sklearn.SERIALIZATION_FORMAT_CLOUDPICKLE,
    )
    report = tmp_path / "report"

    assert (
        evaluate_automl_main(
            [
                "--model-dir",
                str(model_directory),
                "--split-dir",
                str(splits),
                "--output-dir",
                str(report),
                "--job-name",
                "test-job",
                "--best-child-run-id",
                "test-child",
            ]
        )
        == 0
    )
    evaluation = json.loads((report / "evaluation.json").read_text(encoding="utf-8"))
    assert evaluation["job_name"] == "test-job"
    assert (
        evaluation["model_artifact_sha256"]["MLmodel"]
        == hashlib.sha256((model_directory / "MLmodel").read_bytes()).hexdigest()
    )
    assert "unavailable" in evaluation["input_signature_warnings"][0]
    assert evaluation["test"]["threshold"] == evaluation["selected_threshold"]

    original_import = builtins.__import__

    def missing_transitive_dependency(name, *args, **kwargs):
        if name == "mlflow.sklearn":
            raise ModuleNotFoundError("missing pkg_resources", name="pkg_resources")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_transitive_dependency)
    with pytest.raises(ModuleNotFoundError, match="missing pkg_resources"):
        evaluate_automl_main(
            [
                "--model-dir",
                str(model_directory),
                "--split-dir",
                str(splits),
                "--output-dir",
                str(tmp_path / "second-report"),
                "--job-name",
                "test-job",
                "--best-child-run-id",
                "test-child",
            ]
        )


def test_automl_registration_checks_artifact_and_threshold_integrity(tmp_path, monkeypatch):
    models = pytest.importorskip("mlflow.models")
    schema = pytest.importorskip("mlflow.types.schema")
    pytest.importorskip("azure.ai.ml")
    types = {
        "bool": "boolean",
        "int16": "long",
        "int32": "long",
        "uint8": "long",
        "float64": "double",
    }
    columns = [schema.ColSpec(types[FEATURE_TYPES[name]], name) for name in FEATURE_COLUMNS]
    model_directory = tmp_path / "model"
    model_directory.mkdir()
    models.Model(
        run_id="child",
        artifact_path="outputs/mlflow-model",
        flavors={"sklearn": {"pickled_model": "model.pkl"}},
        signature=models.ModelSignature(inputs=schema.Schema(columns)),
    ).save(str(model_directory / "MLmodel"))
    (model_directory / "model.pkl").write_bytes(b"synthetic model")
    split_hashes = {name: name + "-hash" for name in ("train", "validation", "test")}
    monkeypatch.setattr(
        automl_registration,
        "_validate_local_splits",
        lambda *_args, **_kwargs: {"split_sha256": split_hashes},
    )
    report = {
        "data_scope": "synthetic_demo_only",
        "feature_schema_version": "tax-fraud-features-v1",
        "input_signature_warnings": [],
        "job_name": "parent",
        "best_child_run_id": "child",
        "threshold_selection": automl_registration.THRESHOLD_SELECTION,
        "selected_threshold": 0.31,
        "validation": {"threshold": 0.31, "roc_auc": 0.95},
        "test": {"threshold": 0.31, "roc_auc": 0.94, "f1": 0.66},
        "model_artifact_sha256": automl_registration._model_file_hashes(model_directory),
        "split_sha256": split_hashes,
    }
    evaluation_file = tmp_path / "evaluation.json"
    evaluation_file.write_text(json.dumps(report), encoding="utf-8")
    validated, serialized_model = automl_registration._validate_candidate(
        model_directory, evaluation_file, tmp_path
    )
    azure_model = automl_registration._build_model(
        validated, serialized_model, evaluation_file, name="synthetic", version="1"
    )
    assert azure_model.path == "azureml://jobs/child/outputs/artifacts/paths/outputs/mlflow-model/"
    assert azure_model.properties["selected_threshold"] == "0.31"
    assert azure_model.properties["best_child_run_id"] == "child"
    azure_model._to_rest_object()

    (model_directory / "model.pkl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="artifact hashes"):
        automl_registration._validate_candidate(model_directory, evaluation_file, tmp_path)
    (model_directory / "model.pkl").write_bytes(b"synthetic model")
    report["test"]["threshold"] = 0.5
    evaluation_file.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError, match="selected threshold"):
        automl_registration._validate_candidate(model_directory, evaluation_file, tmp_path)
    report["test"]["threshold"] = 0.31
    report["test"]["f1"] = None
    evaluation_file.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError, match="test f1"):
        automl_registration._validate_candidate(model_directory, evaluation_file, tmp_path)

    report["test"]["f1"] = 0.66
    count_index = FEATURE_COLUMNS.index("prior_filings_24h")
    columns[count_index] = schema.ColSpec("boolean", "prior_filings_24h")
    models.Model(
        run_id="child",
        artifact_path="outputs/mlflow-model",
        flavors={"sklearn": {"pickled_model": "model.pkl"}},
        signature=models.ModelSignature(inputs=schema.Schema(columns)),
    ).save(str(model_directory / "MLmodel"))
    report["model_artifact_sha256"] = automl_registration._model_file_hashes(model_directory)
    evaluation_file.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError, match="input signature"):
        automl_registration._validate_candidate(model_directory, evaluation_file, tmp_path)


def test_automl_registration_requires_approval_and_verified_best_child(tmp_path):
    with pytest.raises(SystemExit) as error:
        automl_registration.main(
            [
                "--model-dir",
                str(tmp_path),
                "--evaluation-file",
                str(tmp_path / "evaluation.json"),
                "--split-dir",
                str(tmp_path),
                "--model-version",
                "1",
            ]
        )
    assert error.value.code == 2

    report = {
        "job_name": "parent",
        "best_child_run_id": "child",
        "validation": {"roc_auc": 0.95},
    }
    parent = SimpleNamespace(
        info=SimpleNamespace(run_id="parent", status="FINISHED", experiment_id="experiment"),
        data=SimpleNamespace(tags={"automl_best_child_run_id": "child"}),
    )
    child = SimpleNamespace(
        info=SimpleNamespace(run_id="child", status="FINISHED", experiment_id="experiment"),
        data=SimpleNamespace(tags={"mlflow.parentRunId": "parent"}, metrics={"AUC_weighted": 0.95}),
    )
    automl_registration._validate_tracking_lineage(parent, child, report)
    child.data.tags["mlflow.parentRunId"] = "different-parent"
    with pytest.raises(ValueError, match="best AutoML run"):
        automl_registration._validate_tracking_lineage(parent, child, report)
    child.data.tags["mlflow.parentRunId"] = "parent"
    child.data.metrics["AUC_weighted"] = 0.90
    with pytest.raises(ValueError, match="validation ROC AUC"):
        automl_registration._validate_tracking_lineage(parent, child, report)


def test_local_training_rejects_synthetic_label_scenario_mismatch(tmp_path):
    records, groups = generate_dataset(rows=1_000, fraud_fraction=0.08, seed=71)
    groups.loc[0, "scenario"] = "normal" if records.loc[0, "fraud_label"] else "stolen_identity"

    with pytest.raises(ValueError, match="authored scenario mapping"):
        run_local_training(records, groups, tmp_path / "training-run")

import json

import numpy as np
import pandas as pd
import pytest
from ml.fraud_scoring.scripts.generate_synthetic_tax_data import (
    generate_dataset,
    generate_outputs,
    validate_dataset,
)


def test_synthetic_generation_is_reproducible_and_has_overlapping_classes():
    frame, groups = generate_dataset(2_000, 0.08, 42)
    repeat, repeated_groups = generate_dataset(2_000, 0.08, 42)
    pd.testing.assert_frame_equal(frame, repeat)
    pd.testing.assert_frame_equal(groups, repeated_groups)
    report = validate_dataset(frame, groups)
    assert report["class_counts"] == {"0": 1840, "1": 160}
    for label in (0, 1):
        assert set(frame.loc[frame["fraud_label"] == label, "identity_mismatch_flag"]) == {
            True,
            False,
        }
    assert "scenario" not in frame.columns
    assert groups["taxpayer_group_id"].duplicated().any()
    assert groups["device_group_id"].duplicated().any()


@pytest.mark.parametrize(
    ("rows", "fraction", "seed"),
    [(1, 0.08, 42), (10, 0, 42), (10, 1, 42), (10, 0.001, 42), (10, 0.1, -1)],
)
def test_invalid_configuration_is_rejected(rows, fraction, seed):
    with pytest.raises(ValueError):
        generate_dataset(rows, fraction, seed)


@pytest.mark.parametrize(
    "corruption",
    ["ratio", "duplicate", "boolean", "scenario", "device_group", "target_leak"],
)
def test_validation_rejects_bad_data(corruption):
    frame, groups = generate_dataset(200, 0.1, 42)
    if corruption == "ratio":
        frame.loc[0, "refund_to_income_ratio"] = 0.79
    elif corruption == "duplicate":
        frame.loc[0, "return_id"] = frame.loc[1, "return_id"]
    elif corruption == "boolean":
        frame["is_new_device"] = frame["is_new_device"].astype(int)
    elif corruption == "scenario":
        groups.loc[0, "scenario"] = "not-a-scenario"
    elif corruption == "target_leak":
        frame["fraud_label_copy"] = frame["fraud_label"]
    else:
        groups.loc[0, "device_group_id"] = "real-device"
    with pytest.raises(ValueError):
        validate_dataset(frame, groups)


def test_outputs_round_trip_and_refuse_overwrite(tmp_path):
    report = generate_outputs(tmp_path, 200, 0.1, 42)
    assert report["rows"] == 200
    frame = pd.read_parquet(tmp_path / "synthetic_tax_returns.parquet")
    csv = pd.read_csv(tmp_path / "synthetic_tax_returns.csv")
    groups = pd.read_parquet(tmp_path / "synthetic_tax_groups.parquet")
    assert len(frame) == len(csv) == len(groups) == 200
    assert np.allclose(frame["refund_requested"], csv["refund_requested"])
    assert json.loads((tmp_path / "synthetic_quality_report.json").read_text())["rows"] == 200
    validate_dataset(frame, groups)
    before = (tmp_path / "synthetic_tax_returns.parquet").read_bytes()
    with pytest.raises(FileExistsError):
        generate_outputs(tmp_path, 200, 0.1, 42)
    assert (tmp_path / "synthetic_tax_returns.parquet").read_bytes() == before

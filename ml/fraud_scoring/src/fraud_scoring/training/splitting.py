"""Leakage-aware feature splits for model training and evaluation."""

import numpy as np
import pandas as pd
from sklearn.model_selection import GroupShuffleSplit

from fraud_scoring.features.feature_engineering import build_training_data
from fraud_scoring.features.feature_validation import (
    normalize_group_metadata,
    normalize_records,
    validate_group_separation,
)


def _connected_components(metadata: pd.DataFrame) -> np.ndarray:
    parents: dict[tuple[str, str], tuple[str, str]] = {}

    def find(node: tuple[str, str]) -> tuple[str, str]:
        parents.setdefault(node, node)
        if parents[node] != node:
            parents[node] = find(parents[node])
        return parents[node]

    def union(left: tuple[str, str], right: tuple[str, str]) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parents[right_root] = left_root

    taxpayer_ids = metadata["taxpayer_group_id"].astype(str).to_numpy()
    device_ids = metadata["device_group_id"].astype(str).to_numpy()
    for taxpayer_id, device_id in zip(taxpayer_ids, device_ids, strict=True):
        union(("taxpayer", taxpayer_id), ("device", device_id))

    component_numbers: dict[tuple[str, str], int] = {}
    components = np.empty(len(metadata), dtype=np.int64)
    for index, taxpayer_id in enumerate(taxpayer_ids):
        root = find(("taxpayer", taxpayer_id))
        components[index] = component_numbers.setdefault(root, len(component_numbers))
    return components


def _split_indices(
    labels: pd.Series,
    components: np.ndarray,
    *,
    validation_fraction: float,
    test_fraction: float,
    random_state: int,
) -> dict[str, np.ndarray]:
    if not 0 < validation_fraction < 1 or not 0 < test_fraction < 1:
        raise ValueError("Validation and test fractions must be between 0 and 1.")
    if validation_fraction + test_fraction >= 1:
        raise ValueError("Validation and test fractions must sum to less than 1.")

    all_indices = np.arange(len(labels))
    train_validation, test = next(
        GroupShuffleSplit(n_splits=1, test_size=test_fraction, random_state=random_state).split(
            all_indices, labels, groups=components
        )
    )
    train_validation_indices = all_indices[train_validation]
    test_indices = all_indices[test]
    validation_relative = validation_fraction / (1 - test_fraction)
    train, validation = next(
        GroupShuffleSplit(
            n_splits=1,
            test_size=validation_relative,
            random_state=random_state + 1,
        ).split(
            train_validation_indices,
            labels.iloc[train_validation_indices],
            groups=components[train_validation_indices],
        )
    )
    return {
        "train": np.sort(train_validation_indices[train]),
        "validation": np.sort(train_validation_indices[validation]),
        "test": np.sort(test_indices),
    }


def prepare_grouped_splits(
    records: pd.DataFrame,
    group_metadata: pd.DataFrame,
    *,
    validation_fraction: float = 0.2,
    test_fraction: float = 0.2,
    random_state: int = 42,
    telemetry_complete: bool = False,
) -> dict[str, tuple[pd.DataFrame, pd.Series]]:
    """Split connected taxpayer/device groups before deriving model features."""
    if not isinstance(records, pd.DataFrame) or "fraud_label" not in records:
        raise ValueError("Training records must be a DataFrame containing fraud_label.")
    raw_features = normalize_records(records.drop(columns=["fraud_label"]))
    groups = normalize_group_metadata(group_metadata, raw_features)
    groups = raw_features[["return_id"]].merge(
        groups, on="return_id", how="left", validate="one_to_one", sort=False
    )
    labels = pd.to_numeric(records["fraud_label"], errors="coerce").reset_index(drop=True)
    if labels.isna().any() or not labels.isin([0, 1]).all():
        raise ValueError("fraud_label must contain only binary 0/1 values.")
    if labels.nunique() != 2:
        raise ValueError("Training data must contain both fraud_label classes.")

    components = _connected_components(groups)
    indices = _split_indices(
        labels,
        components,
        validation_fraction=validation_fraction,
        test_fraction=test_fraction,
        random_state=random_state,
    )
    split_groups = {
        name: groups.iloc[partition_indices].reset_index(drop=True)
        for name, partition_indices in indices.items()
    }
    validate_group_separation(split_groups)

    splits = {}
    for name, partition_indices in indices.items():
        if labels.iloc[partition_indices].nunique() != 2:
            raise ValueError(f"{name} split does not contain both target classes.")
        partition_records = records.iloc[partition_indices].reset_index(drop=True)
        partition_metadata = groups.iloc[partition_indices].reset_index(drop=True)
        splits[name] = build_training_data(
            partition_records,
            partition_metadata,
            telemetry_complete=telemetry_complete,
        )
    return splits

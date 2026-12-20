import csv

import pytest

from verification.document_tampering import (
    CLASS_NAMES,
    Classification,
    DecisionThresholds,
    decide,
)
from verification.document_tampering.dataset import assert_family_disjoint, read_split
from verification.document_tampering.metrics import (
    average_precision,
    binary_outcomes,
    confusion_matrix,
    per_class_metrics,
    select_thresholds,
    wilson_interval,
)

T = DecisionThresholds(accept_max=0.10, flag_min=0.80)


def probs(p_authentic, manip="fraud3_face_replacement"):
    out = {name: 0.0 for name in CLASS_NAMES}
    out["positive"] = p_authentic
    out[manip] = 1 - p_authentic
    return out


def test_confident_manipulation_is_flagged_with_indicator():
    result = decide(probs(0.02), T, model_version="v")
    assert result.classification is Classification.MANIPULATED
    assert result.review_recommended
    assert result.tampering_indicators[0].category == "portrait_substitution"


def test_clean_result_is_not_called_authentic_and_not_reviewed():
    result = decide(probs(0.97), T, model_version="v")
    assert result.classification is Classification.NO_MANIPULATION_DETECTED
    assert not result.review_recommended
    assert "genuine" in result.scope_note


def test_middle_scores_are_inconclusive_and_reviewed():
    result = decide(probs(0.55), T, model_version="v")
    assert result.classification is Classification.INCONCLUSIVE
    assert result.review_recommended


def test_quality_flag_forces_inconclusive_even_for_clean_scores():
    result = decide(probs(0.99), T, model_version="v", quality_flags=["image_too_blurry"])
    assert result.classification is Classification.INCONCLUSIVE
    assert result.quality_flags == ["image_too_blurry"]


@pytest.mark.parametrize(
    "bad",
    [
        {"positive": 1.0},
        {**{n: 0.2 for n in CLASS_NAMES}, "positive": 0.5},
        {**{n: 0.2 for n in CLASS_NAMES}, "positive": float("nan")},
        {**{n: 0.0 for n in CLASS_NAMES}, "positive": 1.5},
    ],
)
def test_invalid_probabilities_are_rejected(bad):
    with pytest.raises(ValueError):
        decide(bad, T, model_version="v")


def test_threshold_ordering_is_validated():
    with pytest.raises(ValueError):
        DecisionThresholds(accept_max=0.9, flag_min=0.1)


def test_confusion_and_per_class_metrics():
    labels = ["a", "b"]
    matrix = confusion_matrix(["a", "a", "b", "b"], ["a", "b", "b", "b"], labels)
    assert matrix == [[1, 1], [0, 2]]
    metrics = per_class_metrics(matrix, labels)
    assert metrics["a"]["precision"] == 1.0 and metrics["a"]["recall"] == 0.5
    assert metrics["b"]["precision"] == pytest.approx(2 / 3)


def test_average_precision_perfect_and_worst_ordering():
    assert average_precision([True, True, False, False], [0.9, 0.8, 0.2, 0.1]) == 1.0
    assert average_precision([False, False, True, True], [0.9, 0.8, 0.2, 0.1]) < 0.5
    assert average_precision([False, False], [0.1, 0.2]) == 0.0


def test_wilson_interval_bounds():
    low, high = wilson_interval(0, 100)
    assert low == 0.0 and 0.0 < high < 0.05
    assert wilson_interval(0, 0) == (0.0, 1.0)


def test_threshold_selection_meets_targets_on_validation_data():
    manipulated = [False] * 100 + [True] * 100
    scores = [i / 1000 for i in range(100)] + [0.5 + i / 250 for i in range(100)]
    thresholds = select_thresholds(manipulated, scores)
    outcomes = binary_outcomes(manipulated, scores, thresholds)
    assert outcomes["false_acceptance_rate"] <= 0.01
    assert outcomes["false_rejection_rate"] <= 0.05
    assert thresholds.accept_max <= thresholds.flag_min


def test_threshold_selection_needs_both_populations():
    with pytest.raises(ValueError):
        select_thresholds([True, True], [0.9, 0.8])


def _write_split(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["relative_path", "class", "family_id_sha256", "sha256", "split"])
        writer.writerows(rows)


def test_test_split_requires_explicit_opt_in(tmp_path):
    split = tmp_path / "split.csv"
    _write_split(split, [["positive/a.png", "positive", "f1", "h", "test"]])
    with pytest.raises(PermissionError):
        read_split(split, ("test",))
    assert len(read_split(split, ("test",), allow_test=True)) == 1


def test_family_leakage_across_splits_is_detected(tmp_path):
    split = tmp_path / "split.csv"
    _write_split(
        split,
        [
            ["positive/a.png", "positive", "f1", "h", "train"],
            ["fraud4_combined/a.png", "fraud4_combined", "f1", "h", "validation"],
        ],
    )
    with pytest.raises(ValueError):
        assert_family_disjoint(read_split(split, ("train", "validation")))


def test_unknown_class_is_rejected(tmp_path):
    split = tmp_path / "split.csv"
    _write_split(split, [["x/a.png", "mystery", "f1", "h", "train"]])
    with pytest.raises(ValueError):
        read_split(split, ("train",))

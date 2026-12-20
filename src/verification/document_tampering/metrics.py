"""Dependency-free evaluation metrics (so they run in the base environment and in tests)."""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections.abc import Sequence

from .decision import DecisionThresholds


def confusion_matrix(
    y_true: Sequence[str], y_pred: Sequence[str], labels: Sequence[str]
) -> list[list[int]]:
    """Rows are true labels, columns are predicted labels."""
    if len(y_true) != len(y_pred):
        raise ValueError("y_true and y_pred must be the same length")
    index = {label: i for i, label in enumerate(labels)}
    matrix = [[0] * len(labels) for _ in labels]
    for truth, predicted in zip(y_true, y_pred, strict=True):
        matrix[index[truth]][index[predicted]] += 1
    return matrix


def per_class_metrics(matrix: list[list[int]], labels: Sequence[str]) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for i, label in enumerate(labels):
        tp = matrix[i][i]
        support = sum(matrix[i])
        predicted = sum(row[i] for row in matrix)
        precision = tp / predicted if predicted else 0.0
        recall = tp / support if support else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        result[label] = {
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "support": support,
        }
    return result


def average_precision(is_positive: Sequence[bool], scores: Sequence[float]) -> float:
    """Step-wise average precision (area under the precision-recall curve)."""
    positives = sum(is_positive)
    if positives == 0:
        return 0.0
    ranked = sorted(zip(scores, is_positive, strict=True), key=lambda pair: -pair[0])
    tp = 0
    ap = 0.0
    i = 0
    while i < len(ranked):
        j = i
        while j < len(ranked) and ranked[j][0] == ranked[i][0]:
            j += 1
        group_tp = sum(1 for _, positive in ranked[i:j] if positive)
        tp += group_tp
        precision = tp / j
        ap += precision * group_tp / positives
        i = j
    return ap


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    if total == 0:
        return (0.0, 1.0)
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def select_thresholds(
    is_manipulated: Sequence[bool],
    p_manipulated: Sequence[float],
    *,
    max_false_acceptance: float = 0.01,
    max_false_flag: float = 0.05,
) -> DecisionThresholds:
    """Choose thresholds on validation data only.

    accept_max is the largest score at which the share of manipulated documents that would be
    accepted stays within max_false_acceptance. flag_min is the smallest score at which the
    share of authentic documents flagged stays within max_false_flag.
    """
    manipulated = sorted(p for p, m in zip(p_manipulated, is_manipulated, strict=True) if m)
    authentic = sorted(p for p, m in zip(p_manipulated, is_manipulated, strict=True) if not m)
    if not manipulated or not authentic:
        raise ValueError("threshold selection needs both authentic and manipulated examples")

    candidates = sorted(set(p_manipulated))
    accept_max = 0.0
    for t in candidates:
        if bisect_right(manipulated, t) / len(manipulated) <= max_false_acceptance:
            accept_max = t
        else:
            break

    flag_min = 1.0
    for t in candidates:
        if (len(authentic) - bisect_left(authentic, t)) / len(authentic) <= max_false_flag:
            flag_min = t
            break
    return DecisionThresholds(accept_max=accept_max, flag_min=max(flag_min, accept_max))


def binary_outcomes(
    is_manipulated: Sequence[bool],
    p_manipulated: Sequence[float],
    thresholds: DecisionThresholds,
) -> dict:
    """Three-way outcome rates. False acceptance = manipulated document not flagged or held."""
    counts = {
        "manipulated": {"accepted": 0, "inconclusive": 0, "flagged": 0},
        "authentic": {"accepted": 0, "inconclusive": 0, "flagged": 0},
    }
    for manipulated, p in zip(is_manipulated, p_manipulated, strict=True):
        if p >= thresholds.flag_min:
            outcome = "flagged"
        elif p <= thresholds.accept_max:
            outcome = "accepted"
        else:
            outcome = "inconclusive"
        counts["manipulated" if manipulated else "authentic"][outcome] += 1

    n_manipulated = sum(counts["manipulated"].values())
    n_authentic = sum(counts["authentic"].values())
    far = counts["manipulated"]["accepted"]
    frr = counts["authentic"]["flagged"]
    return {
        "counts": counts,
        "false_acceptance_rate": far / n_manipulated if n_manipulated else None,
        "false_acceptance_ci95": wilson_interval(far, n_manipulated),
        "false_rejection_rate": frr / n_authentic if n_authentic else None,
        "false_rejection_ci95": wilson_interval(frr, n_authentic),
        "inconclusive_rate": (
            (counts["manipulated"]["inconclusive"] + counts["authentic"]["inconclusive"])
            / (n_manipulated + n_authentic)
            if n_manipulated + n_authentic
            else None
        ),
        "manipulated_detection_rate": (
            counts["manipulated"]["flagged"] / n_manipulated if n_manipulated else None
        ),
    }

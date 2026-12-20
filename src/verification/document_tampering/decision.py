"""Deterministic mapping from model scores to a service outcome.

The model emits per-class probabilities; this module turns them into one of three outcomes.
Anything the model is unsure about, or any input-quality problem, becomes INCONCLUSIVE and
is routed for review. Only a confident, clean "no manipulation" result is not flagged, and
even that is not evidence of authenticity.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .schema import (
    AUTHENTIC_CLASS,
    CATEGORY_LABELS,
    CLASS_NAMES,
    Classification,
    TamperingIndicator,
    TamperingResult,
)

INDICATOR_FLOOR = 0.10


@dataclass(frozen=True)
class DecisionThresholds:
    """p_manipulated <= accept_max -> no manipulation detected;
    p_manipulated >= flag_min -> manipulated; anything between -> inconclusive."""

    accept_max: float
    flag_min: float

    def __post_init__(self) -> None:
        if not (0.0 <= self.accept_max <= self.flag_min <= 1.0):
            raise ValueError("thresholds must satisfy 0 <= accept_max <= flag_min <= 1")


def _validated_scores(probabilities: dict[str, float]) -> dict[str, float]:
    if set(probabilities) != set(CLASS_NAMES):
        raise ValueError("probabilities must contain exactly the model class names")
    if any(not math.isfinite(v) or v < 0.0 or v > 1.0 + 1e-6 for v in probabilities.values()):
        raise ValueError("probabilities must be finite values in [0, 1]")
    total = sum(probabilities.values())
    if abs(total - 1.0) > 1e-3:
        raise ValueError("probabilities must sum to 1")
    return {name: min(1.0, probabilities[name]) for name in CLASS_NAMES}


def decide(
    probabilities: dict[str, float],
    thresholds: DecisionThresholds,
    *,
    model_version: str,
    quality_flags: tuple[str, ...] | list[str] = (),
) -> TamperingResult:
    scores = _validated_scores(probabilities)
    p_authentic = scores[AUTHENTIC_CLASS]
    p_manipulated = 1.0 - p_authentic

    if quality_flags:
        classification = Classification.INCONCLUSIVE
    elif p_manipulated >= thresholds.flag_min:
        classification = Classification.MANIPULATED
    elif p_manipulated <= thresholds.accept_max:
        classification = Classification.NO_MANIPULATION_DETECTED
    else:
        classification = Classification.INCONCLUSIVE

    indicators = sorted(
        (
            TamperingIndicator(category=CATEGORY_LABELS[name], score=round(scores[name], 6))
            for name in CLASS_NAMES
            if name != AUTHENTIC_CLASS and scores[name] >= INDICATOR_FLOOR
        ),
        key=lambda item: item.score,
        reverse=True,
    )
    return TamperingResult(
        classification=classification,
        class_scores={CATEGORY_LABELS[name]: round(scores[name], 6) for name in CLASS_NAMES},
        tampering_indicators=indicators,
        confidence=round(max(p_authentic, p_manipulated), 6),
        model_version=model_version,
        review_recommended=classification is not Classification.NO_MANIPULATION_DETECTED,
        quality_flags=list(quality_flags),
    )

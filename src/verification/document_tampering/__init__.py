"""Document-tampering assessment for synthetic ID images (Phase 4).

This package answers one narrow question: does an image show signs of the synthetic
manipulations present in the IDNet research data? It is not text extraction (Phase 3), not
identity proofing, and not proof that a document is genuine.
"""

from .decision import DecisionThresholds, decide
from .schema import (
    CATEGORY_LABELS,
    CLASS_NAMES,
    SCOPE_NOTE,
    Classification,
    TamperingIndicator,
    TamperingResult,
)

__all__ = [
    "CATEGORY_LABELS",
    "CLASS_NAMES",
    "SCOPE_NOTE",
    "Classification",
    "DecisionThresholds",
    "TamperingIndicator",
    "TamperingResult",
    "decide",
]

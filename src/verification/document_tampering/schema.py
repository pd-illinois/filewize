"""Typed output contract for the document-tampering service."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

# Folder names in the IDNet PA shard, in the order used for model outputs.
CLASS_NAMES: tuple[str, ...] = (
    "positive",
    "fraud1_copy_and_move",
    "fraud2_face_morphing",
    "fraud3_face_replacement",
    "fraud4_combined",
)

AUTHENTIC_CLASS = CLASS_NAMES[0]

# Names used in service output and documentation.
CATEGORY_LABELS: dict[str, str] = {
    "positive": "authentic_synthetic",
    "fraud1_copy_and_move": "text_field_replacement",
    "fraud2_face_morphing": "face_morphing",
    "fraud3_face_replacement": "portrait_substitution",
    "fraud4_combined": "mixed_manipulation",
}

SCOPE_NOTE = (
    "Assesses synthetic-manipulation artefacts only. It does not establish that a document "
    "is genuine, that its content is correct, or that the applicant owns the identity. "
    "Trained on synthetic IDNet Pennsylvania images; real-document performance is unmeasured."
)


class Classification(StrEnum):
    # Deliberately not "AUTHENTIC": a low tampering score is not proof of authenticity.
    NO_MANIPULATION_DETECTED = "NO_MANIPULATION_DETECTED"
    MANIPULATED = "MANIPULATED"
    INCONCLUSIVE = "INCONCLUSIVE"


class TamperingIndicator(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: str
    score: float = Field(ge=0.0, le=1.0)


class TamperingResult(BaseModel):
    """Agent-safe result: scores and flags only, never image content."""

    model_config = ConfigDict(frozen=True)

    classification: Classification
    class_scores: dict[str, float]
    tampering_indicators: list[TamperingIndicator]
    confidence: float = Field(ge=0.0, le=1.0)
    model_version: str
    review_recommended: bool
    quality_flags: list[str] = Field(default_factory=list)
    scope_note: str = SCOPE_NOTE

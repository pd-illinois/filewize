import base64
import json

import pytest

from verification.document_tampering.inference import score
from verification.document_tampering.schema import Classification, TamperingResult


class _RecordingAssessor:
    def __init__(self) -> None:
        self.seen: list[bytes] = []

    def assess(self, image_bytes: bytes) -> TamperingResult:
        self.seen.append(image_bytes)
        return TamperingResult(
            classification=Classification.INCONCLUSIVE,
            class_scores={},
            tampering_indicators=[],
            confidence=0.0,
            model_version="test-1",
            review_recommended=True,
            quality_flags=["unreadable_image"],
        )


@pytest.fixture
def assessor(monkeypatch):
    fake = _RecordingAssessor()
    monkeypatch.setattr(score, "_assessor", fake)
    return fake


def test_valid_payload_is_decoded_and_scored(assessor):
    body = json.dumps({"image_b64": base64.b64encode(b"\x89PNG-bytes").decode()})
    result = score.run(body)
    assert assessor.seen == [b"\x89PNG-bytes"]
    assert result["classification"] == "INCONCLUSIVE"
    assert "image_b64" not in result


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        json.dumps({}),
        json.dumps({"image_b64": 5}),
        json.dumps({"image_b64": "!!"}),
    ],
)
def test_malformed_input_reaches_the_assessor_as_empty_bytes(assessor, raw):
    score.run(raw)
    assert assessor.seen == [b""]


def test_oversized_payload_is_not_decoded(assessor):
    score.run(json.dumps({"image_b64": "A" * (score.MAX_IMAGE_BYTES * 2)}))
    assert assessor.seen == [b""]


def test_uninitialised_scorer_fails_instead_of_passing(monkeypatch):
    monkeypatch.setattr(score, "_assessor", None)
    with pytest.raises(RuntimeError):
        score.run("{}")

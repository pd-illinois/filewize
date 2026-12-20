"""Azure ML managed online endpoint scorer for the synthetic document-tampering model.

Request:  {"image_b64": "<base64 image bytes>"}
Response: a TamperingResult (scores and flags only; the image is never echoed or logged).
Unreadable, oversized or malformed input is INCONCLUSIVE, never a pass.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import sys
from pathlib import Path

if not __package__:
    # Azure ML loads this file directly rather than importing its package.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from verification.document_tampering.model import MAX_IMAGE_BYTES, TamperingAssessor

_assessor: TamperingAssessor | None = None


def _model_directory(root: str) -> Path:
    base = Path(root)
    for candidate in (base, base / "model", *sorted(p for p in base.glob("*") if p.is_dir())):
        if (candidate / "model_card.json").is_file():
            return candidate
    raise FileNotFoundError("model_card.json not found in the registered model artifact")


def init() -> None:
    global _assessor
    _assessor = TamperingAssessor(_model_directory(os.environ["AZUREML_MODEL_DIR"]))


def _decode(payload: object) -> bytes:
    if not isinstance(payload, dict) or not isinstance(payload.get("image_b64"), str):
        return b""
    encoded = payload["image_b64"]
    if len(encoded) > (MAX_IMAGE_BYTES * 4) // 3 + 8:
        return b""
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return b""


def run(raw_data: str) -> dict:
    if _assessor is None:
        raise RuntimeError("model not initialised")
    try:
        payload = json.loads(raw_data)
    except (TypeError, ValueError):
        payload = None
    # assess() treats empty or undecodable bytes as INCONCLUSIVE ("unreadable_image").
    return _assessor.assess(_decode(payload)).model_dump(mode="json")

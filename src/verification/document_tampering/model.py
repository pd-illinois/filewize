"""Model loading and inference. torch / sklearn / PIL are imported lazily so the pure-Python
parts of this package (schema, decision, metrics) work without them."""

from __future__ import annotations

import io
import json
from pathlib import Path

from .decision import DecisionThresholds, decide
from .quality import QualityConfig, quality_flags
from .schema import CATEGORY_LABELS, CLASS_NAMES, Classification, TamperingResult

IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)
DEFAULT_INPUT_SIZE = (384, 240)  # width, height
MAX_IMAGE_BYTES = 15 * 1024 * 1024


def resize_to_array(image, size: tuple[int, int]):
    """PIL image -> uint8 HxWx3 array at the model input size."""
    import numpy as np
    from PIL import Image

    return np.asarray(image.convert("RGB").resize(size, Image.Resampling.BILINEAR), dtype=np.uint8)


def build_network(arch: str, pretrained: bool):
    import torch.nn as nn
    from torchvision import models

    if arch == "resnet18":
        weights = models.ResNet18_Weights.IMAGENET1K_V1 if pretrained else None
        net = models.resnet18(weights=weights)
        net.fc = nn.Linear(net.fc.in_features, len(CLASS_NAMES))
    elif arch == "mobilenet_v3_small":
        weights = models.MobileNet_V3_Small_Weights.IMAGENET1K_V1 if pretrained else None
        net = models.mobilenet_v3_small(weights=weights)
        net.classifier[-1] = nn.Linear(net.classifier[-1].in_features, len(CLASS_NAMES))
    else:
        raise ValueError(f"unsupported architecture: {arch}")
    return net


class TamperingAssessor:
    """Loads a trained model directory (model_card.json + weights) and scores images."""

    def __init__(self, model_dir: str | Path):
        self.model_dir = Path(model_dir)
        self.card = json.loads((self.model_dir / "model_card.json").read_text(encoding="utf-8"))
        if tuple(self.card["class_names"]) != CLASS_NAMES:
            raise ValueError("model class names do not match the service contract")
        self.kind: str = self.card["kind"]
        self.model_version: str = self.card["model_version"]
        self.thresholds = DecisionThresholds(**self.card["thresholds"])
        self.quality = QualityConfig(**self.card.get("quality", {}))
        self.input_size = tuple(self.card.get("input_size", DEFAULT_INPUT_SIZE))
        self._net = None
        self._sk = None
        if self.kind == "cnn":
            import torch

            net = build_network(self.card["arch"], pretrained=False)
            state = torch.load(self.model_dir / "model.pt", map_location="cpu", weights_only=True)
            net.load_state_dict(state)
            net.eval()
            self._net = net
        elif self.kind == "baseline":
            import joblib

            self._sk = joblib.load(self.model_dir / "model.joblib")
        else:
            raise ValueError(f"unknown model kind: {self.kind}")

    def proba_from_arrays(self, arrays, batch_size: int = 64):
        """CNN only. arrays: uint8 N x H x W x 3 at the model input size -> N x classes."""
        import numpy as np
        import torch

        mean = torch.tensor(IMAGENET_MEAN).view(1, 3, 1, 1)
        std = torch.tensor(IMAGENET_STD).view(1, 3, 1, 1)
        out = []
        with torch.no_grad():
            for start in range(0, len(arrays), batch_size):
                x = torch.from_numpy(arrays[start : start + batch_size]).permute(0, 3, 1, 2)
                logits = self._net((x.float() / 255.0 - mean) / std)
                out.append(torch.softmax(logits, dim=1).numpy())
        return np.concatenate(out)

    def proba_from_features(self, features):
        """Baseline only. features: N x D -> N x classes."""
        return self._sk.predict_proba(features)

    def predict_proba_batch(self, images) -> list[dict[str, float]]:
        """images: list of PIL images -> one {class_name: probability} dict each."""
        import numpy as np

        if self.kind == "cnn":
            arrays = np.stack([resize_to_array(img, self.input_size) for img in images])
            probs = self.proba_from_arrays(arrays)
        else:
            from .features import extract_features

            probs = self.proba_from_features(np.stack([extract_features(i) for i in images]))
        return [dict(zip(CLASS_NAMES, map(float, row), strict=True)) for row in probs]

    def assess_image(self, image) -> TamperingResult:
        flags = quality_flags(image, self.quality)
        probabilities = self.predict_proba_batch([image])[0]
        return decide(
            probabilities, self.thresholds, model_version=self.model_version, quality_flags=flags
        )

    def assess(self, image_bytes: bytes) -> TamperingResult:
        """Fail-safe entry point: unreadable or oversized input is INCONCLUSIVE, not an error
        that could be misread as a pass."""
        try:
            if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
                return self._inconclusive("unreadable_image")
            from PIL import Image

            image = Image.open(io.BytesIO(image_bytes))
            image.load()
            return self.assess_image(image)
        except Exception:  # noqa: BLE001 - any decode/inference fault must fail closed
            return self._inconclusive("unreadable_image")

    def _inconclusive(self, flag: str) -> TamperingResult:
        uniform = round(1.0 / len(CLASS_NAMES), 6)
        return TamperingResult(
            classification=Classification.INCONCLUSIVE,
            class_scores={CATEGORY_LABELS[name]: uniform for name in CLASS_NAMES},
            tampering_indicators=[],
            confidence=0.0,
            model_version=self.model_version,
            review_recommended=True,
            quality_flags=[flag],
        )

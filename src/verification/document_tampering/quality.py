"""Input-quality gate. Any flag forces an INCONCLUSIVE outcome (never a silent pass)."""

from __future__ import annotations

from dataclasses import dataclass

# Reference size of the IDNet PA images (1011 x 637).
EXPECTED_ASPECT = 1011 / 637


@dataclass(frozen=True)
class QualityConfig:
    min_width: int = 600
    max_width: int = 4000
    aspect_tolerance: float = 0.15
    # Calibrated from the training images by the training script and stored in the model card.
    min_laplacian_variance: float = 0.0


def laplacian_variance(gray) -> float:
    """Variance of a 4-neighbour Laplacian; low values indicate blur. gray: 2-D float array."""
    import numpy as np

    g = np.asarray(gray, dtype=np.float64)
    lap = -4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:]
    return float(lap.var())


def quality_flags(image, config: QualityConfig) -> list[str]:
    """image: PIL.Image. Returns flag names; an empty list means the image is usable."""
    import numpy as np

    flags: list[str] = []
    width, height = image.size
    if width < config.min_width:
        flags.append("resolution_too_low")
    if width > config.max_width:
        flags.append("resolution_too_high")
    if height == 0 or abs(width / height - EXPECTED_ASPECT) > config.aspect_tolerance:
        flags.append("unexpected_aspect_ratio")
    if config.min_laplacian_variance > 0:
        gray = np.asarray(image.convert("L"), dtype=np.float64)
        if laplacian_variance(gray) < config.min_laplacian_variance:
            flags.append("image_too_blurry")
    return flags

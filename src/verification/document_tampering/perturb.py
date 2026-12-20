"""Image perturbations for robustness evaluation (blur, rotation, lighting, compression)."""

from __future__ import annotations

import io
from collections.abc import Callable


def _blur(sigma: float):
    def apply(image):
        from PIL import ImageFilter

        return image.filter(ImageFilter.GaussianBlur(radius=sigma))

    return apply


def _rotate(degrees: float):
    def apply(image):
        from PIL import Image

        return image.rotate(
            degrees, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=(255, 255, 255)
        )

    return apply


def _brightness(factor: float):
    def apply(image):
        from PIL import ImageEnhance

        return ImageEnhance.Brightness(image).enhance(factor)

    return apply


def _contrast(factor: float):
    def apply(image):
        from PIL import ImageEnhance

        return ImageEnhance.Contrast(image).enhance(factor)

    return apply


def _jpeg(quality: int):
    def apply(image):
        from PIL import Image

        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=quality)
        buffer.seek(0)
        return Image.open(buffer).convert("RGB")

    return apply


def _resample(scale: float):
    def apply(image):
        from PIL import Image

        w, h = image.size
        small = image.resize(
            (max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.BILINEAR
        )
        return small.resize((w, h), Image.Resampling.BILINEAR)

    return apply


PERTURBATIONS: dict[str, Callable] = {
    "blur_sigma_1": _blur(1.0),
    "blur_sigma_2": _blur(2.0),
    "blur_sigma_3": _blur(3.0),
    "rotate_minus_5": _rotate(-5.0),
    "rotate_minus_2": _rotate(-2.0),
    "rotate_plus_2": _rotate(2.0),
    "rotate_plus_5": _rotate(5.0),
    "brightness_0.6": _brightness(0.6),
    "brightness_1.4": _brightness(1.4),
    "contrast_0.6": _contrast(0.6),
    "contrast_1.4": _contrast(1.4),
    "jpeg_q90": _jpeg(90),
    "jpeg_q70": _jpeg(70),
    "jpeg_q50": _jpeg(50),
    "downscale_0.5": _resample(0.5),
    "downscale_0.35": _resample(0.35),
}

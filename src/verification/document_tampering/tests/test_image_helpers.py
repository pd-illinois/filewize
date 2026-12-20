import io

import pytest

np = pytest.importorskip("numpy")
PIL_Image = pytest.importorskip("PIL.Image")

from verification.document_tampering.features import extract_features  # noqa: E402
from verification.document_tampering.perturb import PERTURBATIONS  # noqa: E402
from verification.document_tampering.quality import QualityConfig, quality_flags  # noqa: E402


def _image(width=1011, height=637, seed=0):
    rng = np.random.default_rng(seed)
    return PIL_Image.fromarray(rng.integers(0, 256, (height, width, 3), dtype=np.uint8))


def test_every_perturbation_preserves_size_and_mode():
    image = _image(400, 250)
    for name, apply in PERTURBATIONS.items():
        out = apply(image)
        assert out.size == image.size, name
        assert out.mode == "RGB", name


def test_features_have_fixed_length_and_are_finite():
    a, b = extract_features(_image(seed=1)), extract_features(_image(800, 500, seed=2))
    assert a.shape == b.shape
    assert np.isfinite(a).all()


def test_quality_gate_flags_small_odd_and_blurry_images():
    config = QualityConfig(min_laplacian_variance=50.0)
    assert quality_flags(_image(), config) == []
    assert "resolution_too_low" in quality_flags(_image(300, 190), config)
    assert "unexpected_aspect_ratio" in quality_flags(_image(1000, 1000), config)
    flat = PIL_Image.new("RGB", (1011, 637), (200, 200, 200))
    assert "image_too_blurry" in quality_flags(flat, config)


def test_quality_gate_survives_png_roundtrip():
    buffer = io.BytesIO()
    _image().save(buffer, format="PNG")
    buffer.seek(0)
    assert quality_flags(PIL_Image.open(buffer), QualityConfig()) == []

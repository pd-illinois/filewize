"""Parallel image loading used by training and evaluation (requires PIL and numpy)."""

from __future__ import annotations

from multiprocessing import Pool
from pathlib import Path

from .model import resize_to_array
from .quality import laplacian_variance


def _open(path: str):
    from PIL import Image

    image = Image.open(path)
    image.load()
    return image


def _resized_worker(args):
    path, size, perturbation = args
    import numpy as np

    from .perturb import PERTURBATIONS

    image = _open(path).convert("RGB")
    if perturbation:
        image = PERTURBATIONS[perturbation](image)
    lap = laplacian_variance(np.asarray(image.convert("L"), dtype=np.float64))
    return resize_to_array(image, size), lap


def _features_worker(args):
    path, perturbation = args
    import numpy as np

    from .features import extract_features
    from .perturb import PERTURBATIONS

    image = _open(path).convert("RGB")
    if perturbation:
        image = PERTURBATIONS[perturbation](image)
    lap = laplacian_variance(np.asarray(image.convert("L"), dtype=np.float64))
    return extract_features(image), lap


def load_resized(root: str | Path, relative_paths, size, *, processes=8, perturbation=None):
    """Returns (uint8 array N x H x W x 3, laplacian variances)."""
    import numpy as np

    jobs = [(str(Path(root) / p), size, perturbation) for p in relative_paths]
    with Pool(processes) as pool:
        results = pool.map(_resized_worker, jobs, chunksize=8)
    return np.stack([r[0] for r in results]), np.array([r[1] for r in results])


def load_features(root: str | Path, relative_paths, *, processes=8, perturbation=None):
    import numpy as np

    jobs = [(str(Path(root) / p), perturbation) for p in relative_paths]
    with Pool(processes) as pool:
        results = pool.map(_features_worker, jobs, chunksize=8)
    return np.stack([r[0] for r in results]), np.array([r[1] for r in results])

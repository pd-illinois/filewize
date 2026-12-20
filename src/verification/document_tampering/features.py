"""Hand-built forensic features for the non-neural baseline classifier.

High-pass noise residuals and JPEG-recompression (error-level) residuals, summarised on a
coarse grid. No file-size, metadata or filename features: those would let a model learn how
the dataset was generated rather than what manipulation looks like.
"""

from __future__ import annotations

import io

GRID_COLS = 6
GRID_ROWS = 4
ELA_QUALITY = 90
WORK_SIZE = (768, 484)


def _grid_stats(array, funcs):
    import numpy as np

    h, w = array.shape[:2]
    out = []
    for r in range(GRID_ROWS):
        for c in range(GRID_COLS):
            cell = array[
                r * h // GRID_ROWS : (r + 1) * h // GRID_ROWS,
                c * w // GRID_COLS : (c + 1) * w // GRID_COLS,
            ]
            out.extend(float(f(cell)) for f in funcs)
    return np.array(out, dtype=np.float32)


def _box_blur(gray):
    import numpy as np

    padded = np.pad(gray, 1, mode="edge")
    acc = np.zeros_like(gray)
    for dy in range(3):
        for dx in range(3):
            acc += padded[dy : dy + gray.shape[0], dx : dx + gray.shape[1]]
    return acc / 9.0


def extract_features(image):
    """image: PIL.Image -> 1-D float32 feature vector."""
    import numpy as np
    from PIL import Image

    rgb = image.convert("RGB").resize(WORK_SIZE, Image.Resampling.BILINEAR)
    arr = np.asarray(rgb, dtype=np.float32)
    gray = arr.mean(axis=2)

    residual = gray - _box_blur(gray)
    buffer = io.BytesIO()
    rgb.save(buffer, format="JPEG", quality=ELA_QUALITY)
    buffer.seek(0)
    recompressed = np.asarray(Image.open(buffer).convert("RGB"), dtype=np.float32)
    ela = np.abs(arr - recompressed).mean(axis=2)
    chroma = np.abs(arr[:, :, 0] - arr[:, :, 1]) + np.abs(arr[:, :, 1] - arr[:, :, 2])
    chroma_res = chroma - _box_blur(chroma)

    def kurt(cell):
        centred = cell - cell.mean()
        var = (centred**2).mean()
        return (centred**4).mean() / (var**2 + 1e-9)

    parts = [
        _grid_stats(residual, (np.std, lambda x: np.abs(x).mean(), kurt)),
        _grid_stats(ela, (np.mean, np.std)),
        _grid_stats(chroma_res, (np.std,)),
        np.array(
            [residual.std(), np.abs(residual).mean(), ela.mean(), ela.std(), chroma_res.std()],
            dtype=np.float32,
        ),
    ]
    return np.concatenate(parts)

"""Regression: CDSE tile rendering used an ImageData keyword that rio-tiler no longer accepts."""
from __future__ import annotations

import numpy as np

from app.services import copernicus_geosave_service as service


def _stack():
    data = np.full((3, 256, 256), 1500, dtype="uint16")
    mask = np.full((256, 256), 255, dtype="uint8")
    mask[:64, :64] = 0
    return data, mask


def test_render_png_returns_png_with_transparent_nodata():
    data, mask = _stack()
    png = service._render_png(data, mask)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    from io import BytesIO
    from PIL import Image
    alpha = np.asarray(Image.open(BytesIO(png)).convert("RGBA"))[:, :, 3]
    assert alpha[0, 0] == 0 and alpha[200, 200] == 255


def test_render_png_without_mask_is_fully_opaque():
    data, _ = _stack()
    from io import BytesIO
    from PIL import Image
    alpha = np.asarray(Image.open(BytesIO(service._render_png(data, None))).convert("RGBA"))[:, :, 3]
    assert int(alpha.min()) == 255

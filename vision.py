# SPDX-License-Identifier: Apache-2.0
"""Render a referenced region in the serve container. Coordinates start at top left."""
import base64
import io
import math
from pathlib import PurePosixPath

from PIL import Image, UnidentifiedImageError
import pypdfium2 as pdfium


def _box(box, width, height):
    x0, y0, x1, y1 = box or (0, 0, width, height)
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ValueError(f"bbox must lie inside {width} × {height}")
    return x0, y0, x1, y1


def render_crop(raw, path, bbox=None, page=1, dpi=144):
    """Return location text and a typed image, never textual Base64."""
    if not 36 <= dpi <= 300:
        raise ValueError("dpi must be in 36..300")
    if PurePosixPath(path).suffix.lower() == ".pdf":
        try:
            with pdfium.PdfDocument(raw) as document:
                if not 1 <= page <= len(document):
                    raise ValueError(f"page must be in 1..{len(document)}")
                sheet = document[page - 1]
                width, height = sheet.get_size()
                box = _box(bbox, width, height)
                x0, y0, x1, y1 = box
                scale = min(dpi / 72, 2000 / max(x1 - x0, y1 - y0))
                bitmap = sheet.render(scale=scale, crop=(x0, height-y1, width-x1, y0))
                crop = bitmap.to_pil().convert("RGB")
                bitmap.close()
        except pdfium.PdfiumError as exc:
            raise ValueError(f"Cannot render PDF: {exc}") from exc
        units = "PDF points"
    else:
        try:
            with Image.open(io.BytesIO(raw)) as original:
                if page != 1:
                    raise ValueError("raster image page must be 1")
                box = _box(bbox, *original.size)
                crop = original.crop((math.floor(box[0]), math.floor(box[1]),
                                      math.ceil(box[2]), math.ceil(box[3]))).convert("RGB")
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
            raise ValueError(f"Cannot decode raster image: {exc}") from exc
        crop.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
        units = "pixels"
    encoded = io.BytesIO()
    crop.save(encoded, "JPEG", quality=90)
    locator = f"{path}, page {page}, top-left bbox {list(box)} {units}, rendered {crop.size}"
    return locator, {"mime_type": "image/jpeg", "data": base64.b64encode(encoded.getvalue()).decode("ascii")}

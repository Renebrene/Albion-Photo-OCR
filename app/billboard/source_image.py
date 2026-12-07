"""Decode an original once and cut derived regions from the same image.

The billboard pipeline needs the full-resolution original for several
artifacts: the billboard crop, the crop used by the vision model, and (later)
the zone below the billboard where the construction number plate lives.
Decoding a 24 MP JPEG is expensive, so the source is decoded once per photo
and every crop is cut from that in-memory RGB image.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from PIL import Image


def load_source_image(source_path: str | Path) -> Image.Image:
    """Decode an original to RGB, tolerating truncated JPEGs.

    ``decode_rgb`` uses libjpeg-turbo, which reads files Pillow rejects. When
    it is unavailable the regular Pillow decoder is the fallback.
    """

    from app.preview.turbo_decode import decode_rgb

    image = decode_rgb(source_path)

    if image is not None:
        return image

    try:
        image = Image.open(source_path)

        if getattr(image, "n_frames", 1) > 1:
            image.seek(0)

        return image.convert("RGB")
    except Exception as exc:  # noqa: BLE001 - единый текст ошибки для пайплайна
        raise ValueError("source image is unreadable") from exc


def crop_image_region(
    image: Image.Image,
    region: dict,
    output_path: str | Path,
    *,
    quality: int = 95,
) -> tuple[int, int]:
    """Cut one bbox from an already decoded image and publish it atomically.

    Returns ``(width, height)``. The caller owns ``image`` and must close it.
    """

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    handle, temp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.tmp-",
        dir=output_path.parent,
    )
    os.close(handle)

    temp_path = Path(temp_name)

    try:
        width, height = image.size

        x1 = min(max(0, int(region["bbox_x"])), width - 1)
        y1 = min(max(0, int(region["bbox_y"])), height - 1)
        x2 = min(width, x1 + max(1, int(region["bbox_w"])))
        y2 = min(height, y1 + max(1, int(region["bbox_h"])))

        crop = image.crop((x1, y1, x2, y2))
        crop.save(temp_path, format="JPEG", quality=quality)
        crop.close()

        with Image.open(temp_path) as check:
            check.load()
            crop_width, crop_height = check.size

        if crop_width < 1 or crop_height < 1:
            raise ValueError("crop is empty")

        os.replace(temp_path, output_path)

    except Exception:
        temp_path.unlink(missing_ok=True)
        raise

    return crop_width, crop_height


def plate_zone_bbox(
    region: dict,
    image_width: int,
    image_height: int,
    *,
    margin_down: float = 0.35,
    margin_up: float = 0.12,
    margin_x: float = 0.15,
) -> dict | None:
    """Area around the billboard where the construction plate is mounted.

    The plate hangs at the bottom edge and can overlap the detected bbox by a
    few percent, so the zone starts slightly inside the billboard. The same
    geometry is used by the probe and, later, by the production OCR stage.
    """

    x = int(region["bbox_x"])
    y = int(region["bbox_y"])
    width = int(region["bbox_w"])
    height = int(region["bbox_h"])

    x1 = max(0, x - int(round(width * margin_x)))
    x2 = min(image_width, x + width + int(round(width * margin_x)))
    y1 = max(0, y + height - int(round(height * margin_up)))
    y2 = min(image_height, y + height + int(round(height * margin_down)))

    if x2 <= x1 or y2 <= y1:
        return None

    return {
        "bbox_x": x1,
        "bbox_y": y1,
        "bbox_w": x2 - x1,
        "bbox_h": y2 - y1,
    }


def crop_plate_zone(
    image: Image.Image,
    region: dict,
    output_path: str | Path,
    *,
    quality: int = 95,
    margin_down: float = 0.35,
    margin_up: float = 0.12,
    margin_x: float = 0.15,
) -> tuple[int, int] | None:
    """Cut the plate zone from an already decoded image."""

    zone = plate_zone_bbox(
        region,
        image.width,
        image.height,
        margin_down=margin_down,
        margin_up=margin_up,
        margin_x=margin_x,
    )

    if zone is None:
        return None

    return crop_image_region(image, zone, output_path, quality=quality)

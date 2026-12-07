"""
Zero-shot billboard detector (YOLO-World) with a size filter.

Detection runs on a downscaled copy (small billboards are still found, and the
copy is cheap); every bbox is mapped back to ORIGINAL image coordinates. The
crop itself is always cut from the original at full resolution by the
pipeline, so small banner text survives.

The model is loaded once per worker process. One photo may contain several
side-by-side billboards: after IoU dedup the largest box is always kept, and
additional boxes are kept only when their area is at least
``second_ratio`` of the largest (default 0.35). Tiny background signs and
half-detections are ignored by that threshold.
"""

from __future__ import annotations

from pathlib import Path

from app.billboard.config import resolve_settings

IOU_DEDUP = 0.6

_MODELS: dict[tuple[tuple[str, ...], str], object] = {}


def iou(a: dict, b: dict) -> float:
    """Intersection over union for two region dicts (original coordinates)."""

    ax, ay, aw, ah = a["bbox_x"], a["bbox_y"], a["bbox_w"], a["bbox_h"]
    bx, by, bw, bh = b["bbox_x"], b["bbox_y"], b["bbox_w"], b["bbox_h"]

    x1, y1 = max(ax, bx), max(ay, by)
    x2, y2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)

    if x2 <= x1 or y2 <= y1:
        return 0.0

    inter = (x2 - x1) * (y2 - y1)
    union = aw * ah + bw * bh - inter

    return inter / union if union else 0.0


def dedup(regions: list[dict], *, threshold: float = IOU_DEDUP) -> list[dict]:
    """Drop duplicate boxes of the same target, best score first."""

    survivors: list[dict] = []

    for region in sorted(regions, key=lambda item: -item["score"]):
        if all(iou(region, kept) <= threshold for kept in survivors):
            survivors.append(region)

    return survivors


def _area(region: dict) -> float:
    return float(region["bbox_w"]) * float(region["bbox_h"])


def pick_largest(regions: list[dict]) -> dict | None:
    """The billboard is a single large object: keep the biggest box."""

    if not regions:
        return None

    return max(regions, key=_area)


def select_billboards(
    regions: list[dict],
    *,
    second_ratio: float = 0.35,
    max_regions: int = 2,
) -> list[dict]:
    """
    Keep the largest box plus comparable ones, biggest first.

    A photo can show two panels of equal size side by side; cropping only the
    largest silently loses the second advertiser. Boxes smaller than
    ``second_ratio`` of the largest are treated as background noise.
    Duplicates (IoU > 0.6) are removed first.
    """

    kept = dedup(regions)

    if not kept:
        return []

    kept.sort(key=_area, reverse=True)
    largest = _area(kept[0])
    threshold = largest * min(max(float(second_ratio), 0.0), 1.0)
    limit = max(1, int(max_regions))

    selected = [
        region for region in kept
        if _area(region) >= threshold
    ][:limit]

    return selected


def pad_bbox(
    region: dict,
    *,
    ratio: float,
    image_width: int,
    image_height: int,
) -> dict:
    """Grow a bbox by *ratio* of its size, clamped to the image bounds."""

    if ratio <= 0:
        return region

    pad_x = int(round(region["bbox_w"] * ratio))
    pad_y = int(round(region["bbox_h"] * ratio))

    x1 = max(0, region["bbox_x"] - pad_x)
    y1 = max(0, region["bbox_y"] - pad_y)
    x2 = min(image_width, region["bbox_x"] + region["bbox_w"] + pad_x)
    y2 = min(image_height, region["bbox_y"] + region["bbox_h"] + pad_y)

    return {
        **region,
        "bbox_x": x1,
        "bbox_y": y1,
        "bbox_w": max(1, x2 - x1),
        "bbox_h": max(1, y2 - y1),
    }


def _load_model(classes: tuple[str, ...], model_name: str):
    """Load (once per process) YOLO-World with the requested classes."""

    model_path = Path(model_name)

    # An existing local checkpoint is preferred; otherwise Ultralytics resolves
    # the bare name (and downloads it on first use).
    source = str(model_path) if model_path.is_file() else model_path.name

    key = (tuple(str(item) for item in classes), source)
    cached = _MODELS.get(key)

    if cached is not None:
        return cached

    from ultralytics import YOLOWorld

    model = YOLOWorld(source)
    model.set_classes(list(classes))

    _MODELS[key] = model

    return model


def _as_bgr(image):
    """PIL image or numpy array -> contiguous BGR array for Ultralytics."""

    import cv2
    import numpy as np

    if hasattr(image, "convert"):
        rgb = image if image.mode == "RGB" else image.convert("RGB")
        return cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)

    array = np.asarray(image)

    if array.ndim == 2:
        return cv2.cvtColor(array, cv2.COLOR_GRAY2BGR)

    if array.ndim == 3 and array.shape[2] == 4:
        return cv2.cvtColor(array, cv2.COLOR_RGBA2BGR)

    return np.ascontiguousarray(array)


def detect_billboards(
    image_path: str | Path,
    *,
    config: dict | None = None,
    image=None,
) -> list[dict]:
    """
    Detect billboards on one photo, largest first.

    Pass ``image`` (PIL RGB or numpy BGR) when the caller already decoded the
    original, so detection does not decode it again.

    Returns region dicts with bbox in ORIGINAL coordinates (possibly empty).
    One large billboard, or several comparable ones, may be returned. The
    photo is never modified.
    """

    import cv2
    import numpy as np

    cfg = config or resolve_settings()

    if image is None:
        image = cv2.imread(str(image_path))

        if image is None:
            # Truncated JPEGs are rejected by OpenCV but decoded by
            # libjpeg-turbo (grey tail); the same file already has a preview,
            # so crops must not be the reason the photo stays without regions.
            from app.preview.turbo_decode import decode_rgb

            fallback = decode_rgb(image_path)

            if fallback is not None:
                image = cv2.cvtColor(
                    np.ascontiguousarray(np.asarray(fallback)),
                    cv2.COLOR_RGB2BGR,
                )
    else:
        image = _as_bgr(image)

    if image is None:
        raise ValueError("source image is unreadable")

    orig_height, orig_width = image.shape[:2]
    scale = min(1.0, cfg["max_side"] / max(orig_width, orig_height))

    if scale < 1.0:
        image = cv2.resize(
            image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA
        )

    model = _load_model(cfg["classes"], cfg["model"])
    results = model.predict(image, conf=cfg["score"], verbose=False)

    regions: list[dict] = []

    for box in results[0].boxes:
        x1, y1, x2, y2 = (float(value) for value in box.xyxy[0])
        width, height = x2 - x1, y2 - y1

        if width <= 0 or height <= 0:
            continue

        regions.append(
            {
                "bbox_x": round(x1 / scale),
                "bbox_y": round(y1 / scale),
                "bbox_w": round(width / scale),
                "bbox_h": round(height / scale),
                "score": round(float(box.conf), 4),
                "label": str(results[0].names[int(box.cls)]),
            }
        )

    selected = select_billboards(
        regions,
        second_ratio=cfg.get("second_ratio", 0.35),
        max_regions=cfg.get("max_regions", 2),
    )

    return [
        pad_bbox(
            region,
            ratio=cfg["padding"],
            image_width=orig_width,
            image_height=orig_height,
        )
        for region in selected
    ]


def detect_billboard(
    image_path: str | Path,
    *,
    config: dict | None = None,
) -> dict | None:
    """The largest billboard only (backward-compatible wrapper)."""

    regions = detect_billboards(image_path, config=config)

    return regions[0] if regions else None

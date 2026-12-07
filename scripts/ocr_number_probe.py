#!/usr/bin/env python3
"""Probe construction-number plates below billboards.

The script is deliberately outside the production pipeline: it only reads the
database and original photos, then writes a JSONL report. No rows are changed.

For every billboard region it cuts a "plate zone" from the ORIGINAL (the
billboard bbox expanded down), looks for light rectangular candidates and
tries to read the number with one or two OCR backends:

  * paddle — PaddleOCR, CPU, fast but weak on low-contrast scene text;
  * qwen   — vision model through Ollama, slower, usually better on blurry
             plates.

Variants:

  * cv     — find light rectangles, OCR each candidate;
  * strip  — OCR the whole zone under the billboard;
  * edges  — OCR the left and right ends of the zone, where the plate is
             mounted; the centre (often a phone/address sign) is dropped.

The number is NOT matched to an address yet: the goal is to measure how often
the plate is found and how well the number is read.

Typical run (December 2026, the default period):

    set -a; source ~/.config/scene-fingerprint.env; set +a
    .venv/bin/python scripts/ocr_number_probe.py --limit 50

Add `--variants cv` to try the light-rectangle detector, or `--backend
paddle` for a fast CPU-only pass.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
from collections import Counter, defaultdict
from itertools import groupby
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageEnhance, ImageOps

REPO_ROOT = Path(__file__).resolve().parents[1]

LONG_NUMBER = r"\d{2}-\d{2}-\d{3,4}-\d{4}"
NUMBER_RE = re.compile(
    rf"(?i)разр\.?\s*№?\s*[оo]?\s*({LONG_NUMBER}|\d{{2,6}})\s*([а-яa-z]?)"
)
ANY_NUMBER_RE = re.compile(
    rf"(?i)№\s*[оo]?\s*({LONG_NUMBER}|\d{{2,6}})\s*([а-яa-z]?)"
)
FALLBACK_RE = re.compile(r"\b(\d{3,6})\b")
DIGIT_GAP_RE = re.compile(r"(?<=\d)[ \t]+(?=\d)")
PHONE_OR_DATE_RE = re.compile(r"\d{1,4}[- ]\d{2}[- ]\d{2}")


def _looks_like_permit(text: str) -> bool:
    """Reject phone/date lines that the model mistakes for a permit plate."""

    if not text:
        return False

    # Long state-format permit numbers (61-21-002-2025) look like phones but
    # are the real thing; accept them before the phone heuristic.
    if re.search(LONG_NUMBER, text):
        return True

    if PHONE_OR_DATE_RE.search(text):
        return False

    low = text.lower()
    return "разр" in low or "№" in text or re.search(r"\bno\b", low) is not None

QWEN_PROMPT = (
    "Ты читаешь номерной знак конструкции — табличку «Разр. № …», которая "
    "висит под рекламным щитом, обычно слева или справа. Прочитай номер с "
    "таблички. Верни строго JSON с ключами: number — только цифры номера "
    "(строка), suffix — буква после номера или null, text — вся прочитанная "
    "строка с таблички или null. "
    "Если таблички с номером на изображении нет или номер не читается, верни "
    '{"number": null, "suffix": null, "text": null}. '
    "Не придумывай номер. Не считай номером разрешения телефон, номер дома "
    "или цифры с других надписей."
)


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


def fetch_regions(
    date_from: str,
    date_to: str,
    limit: int,
    photo_ids: list[str],
    *,
    random_order: bool = False,
) -> list[tuple]:
    if not os.getenv("INGEST_DB_PASSWORD"):
        raise SystemExit(
            "INGEST_DB_PASSWORD не задан. Выполните:\n"
            "  set -a; source ~/.config/scene-fingerprint.env; set +a"
        )

    from app.ingest.database import get_connection

    sql = """
        SELECT r.photo_id, r.region_id,
               r.bbox_x, r.bbox_y, r.bbox_w, r.bbox_h,
               p.source_path, p.width, p.height,
               COALESCE(r.photo_taken_at, p.taken_at) AS taken_at
        FROM photo_regions r
        JOIN photos p USING (photo_id)
        WHERE r.kind = 'billboard'
          AND COALESCE(r.photo_taken_at, p.taken_at) >= %s
          AND COALESCE(r.photo_taken_at, p.taken_at) < %s
    """
    params: list = [date_from, date_to]

    if photo_ids:
        sql += " AND r.photo_id = ANY(%s)"
        params.append(photo_ids)

    sql += (
        # md5 keeps a photo's regions adjacent (one decode per photo) while
        # randomising which photos enter the sample.
        " ORDER BY md5(p.photo_id), r.region_id LIMIT %s"
        if random_order
        else " ORDER BY p.photo_id, r.region_id LIMIT %s"
    )
    params.append(limit)

    with get_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# ---------------------------------------------------------------------------
# Geometry and candidates
# ---------------------------------------------------------------------------


def plate_zone(
    region: tuple,
    image_width: int,
    image_height: int,
    *,
    margin_down: float,
    margin_up: float,
    margin_x: float,
) -> dict | None:
    from app.billboard.source_image import plate_zone_bbox

    x, y, w, h = (int(value) for value in region)

    return plate_zone_bbox(
        {"bbox_x": x, "bbox_y": y, "bbox_w": w, "bbox_h": h},
        image_width,
        image_height,
        margin_down=margin_down,
        margin_up=margin_up,
        margin_x=margin_x,
    )


def _iou(a: tuple, b: tuple) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b

    x1, y1 = max(ax, bx), max(ay, by)
    x2, y2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)

    if x2 <= x1 or y2 <= y1:
        return 0.0

    inter = (x2 - x1) * (y2 - y1)
    union = aw * ah + bw * bh - inter
    return inter / union if union else 0.0


def find_plate_candidates(
    zone_rgb: np.ndarray,
    *,
    max_candidates: int,
) -> list[dict]:
    """Light rectangles near the top of the plate zone, best first."""

    gray = cv2.cvtColor(zone_rgb, cv2.COLOR_RGB2GRAY)
    height, width = gray.shape[:2]
    zone_area = float(width * height)
    raw: list[dict] = []

    for threshold in (90, 110, 130, 150):
        _, mask = cv2.threshold(gray, threshold, 255, cv2.THRESH_BINARY)
        mask = cv2.morphologyEx(
            mask, cv2.MORPH_CLOSE, np.ones((3, 25), np.uint8)
        )
        contours, _ = cv2.findContours(
            mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )

        for contour in contours:
            x, y, bw, bh = cv2.boundingRect(contour)

            if bw < 80 or bh < 16:
                continue

            aspect = bw / bh

            if not 2.0 <= aspect <= 12.0:
                continue

            area = float(bw * bh)

            if area < 1200 or area > zone_area * 0.25:
                continue

            # The plate hangs from the billboard frame, i.e. near the top
            # of this zone. A candidate in the bottom half is usually road
            # or building texture.
            if y > height * 0.75:
                continue

            roi = gray[y : y + bh, x : x + bw]
            brightness = float(roi.mean())
            contrast = float(roi.std())

            if brightness < 70 or contrast < 8:
                continue

            rect_area = float(bw * bh)
            solidity = cv2.contourArea(contour) / rect_area if rect_area else 0.0

            if solidity < 0.45:
                continue

            # Prefer bright, wide, rectangular plates close to the billboard.
            score = (
                (brightness / 255.0) * 0.30
                + (1.0 - min(abs(aspect - 5.0) / 10.0, 1.0)) * 0.25
                + (1.0 - min(y / (height * 0.75), 1.0)) * 0.25
                + min(max(solidity, 0.0), 1.0) * 0.20
            )
            raw.append(
                {
                    "bbox": (x, y, bw, bh),
                    "score": round(score, 4),
                    "brightness": round(brightness, 1),
                    "contrast": round(contrast, 1),
                    "aspect": round(aspect, 2),
                    "solidity": round(solidity, 2),
                    "threshold": threshold,
                }
            )

    # Deduplicate boxes found at different thresholds.
    raw.sort(key=lambda item: -item["score"])
    kept: list[dict] = []

    for item in raw:
        if all(_iou(item["bbox"], other["bbox"]) <= 0.5 for other in kept):
            kept.append(item)

    return kept[:max_candidates]


# ---------------------------------------------------------------------------
# OCR backends
# ---------------------------------------------------------------------------


class PaddleBackend:
    name = "paddle"

    def __init__(self, *, use_gpu: bool = False) -> None:
        import warnings

        warnings.filterwarnings("ignore")

        from paddleocr import PaddleOCR

        self._ocr = PaddleOCR(
            use_gpu=bool(use_gpu),
            use_angle_cls=True,
            lang="ru",
            show_log=False,
        )

    def read(self, image: Image.Image, *, det: bool = True) -> list[dict]:
        """Return [{text, score, bbox}] for one crop."""

        handle, name = tempfile.mkstemp(suffix=".png")
        os.close(handle)
        path = Path(name)

        try:
            image.save(path)
            result = self._ocr.ocr(str(path), det=det, rec=True, cls=True)
        finally:
            path.unlink(missing_ok=True)

        return _parse_paddle_result(result, det=det)


def _parse_paddle_result(result, *, det: bool) -> list[dict]:
    if not result or not result[0]:
        return []

    lines = result[0]

    if not det:
        # Recognition-only output: [('text', score)] or ('text', score).
        if isinstance(lines, tuple) and len(lines) == 2:
            lines = [lines]
        elif isinstance(lines, list) and lines and isinstance(lines[0], str):
            lines = [lines]

        parsed = []
        for item in lines:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                parsed.append(
                    {"text": str(item[0]), "score": float(item[1]), "bbox": None}
                )
        return parsed

    parsed = []
    for line in lines:
        if not isinstance(line, (list, tuple)) or len(line) < 2:
            continue
        box, payload = line[0], line[1]
        if not isinstance(payload, (list, tuple)) or len(payload) < 2:
            continue

        xs = [point[0] for point in box]
        ys = [point[1] for point in box]
        parsed.append(
            {
                "text": str(payload[0]),
                "score": float(payload[1]),
                "bbox": (
                    int(min(xs)),
                    int(min(ys)),
                    int(max(xs) - min(xs)),
                    int(max(ys) - min(ys)),
                ),
            }
        )
    return parsed


class QwenBackend:
    name = "qwen"

    def __init__(
        self,
        model: str,
        url: str,
        timeout: float,
        num_gpu: int | None = None,
    ) -> None:
        self.model = model
        self.url = url.rstrip("/")
        self.timeout = timeout
        # num_gpu=0 → инференс на CPU; num_gpu=-1 → весь граф на GPU;
        # None — устройство выбирает сам сервер Ollama.
        self.num_gpu = num_gpu

    def read(self, image: Image.Image, *, det: bool = True) -> list[dict]:
        # Upscale small plates: the model loses digits below ~40 px height.
        if image.height < 96:
            factor = max(2, 96 // max(1, image.height))
            image = image.resize(
                (image.width * factor, image.height * factor), Image.LANCZOS
            )

        handle, name = tempfile.mkstemp(suffix=".jpg")
        os.close(handle)
        path = Path(name)

        try:
            image.convert("RGB").save(path, quality=95)
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        finally:
            path.unlink(missing_ok=True)

        body = json.dumps(
            {
                "model": self.model,
                "messages": [
                    {
                        "role": "user",
                        "content": QWEN_PROMPT,
                        "images": [encoded],
                    }
                ],
                "stream": False,
                "format": "json",
                "think": False,
                "keep_alive": "5m",
                "options": {
                    "temperature": 0,
                    "num_predict": 60,
                    **(
                        {"num_gpu": int(self.num_gpu)}
                        if self.num_gpu is not None
                        else {}
                    ),
                },
            }
        ).encode("utf-8")

        request = urllib.request.Request(
            f"{self.url}/api/chat",
            data=body,
            headers={"Content-Type": "application/json"},
        )

        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.load(response)
        except Exception as exc:  # noqa: BLE001 - backend may be down
            return [{"text": f"ERROR: {exc}", "score": 0.0, "bbox": None}]

        message = payload.get("message") or {}
        content = str(message.get("content") or message.get("thinking") or "")
        data = _parse_json_object(content)

        if not data:
            return [{"text": content[:200], "score": 0.0, "bbox": None}]

        number = str(data.get("number") or "").strip()
        suffix = str(data.get("suffix") or "").strip()
        text = str(data.get("text") or "").strip()

        # The model sometimes puts a phone number or a fragment into
        # "number"; only a permit-shaped value is accepted.
        if not (
            re.fullmatch(r"\d{2,6}", number)
            or re.fullmatch(LONG_NUMBER, number)
        ):
            number = ""

        if not re.fullmatch(r"[A-Za-zА-Яа-я]", suffix):
            suffix = ""

        return [
            {
                "text": text or f"Разр. № {number} {suffix}".strip(),
                "score": 1.0 if number else 0.0,
                "bbox": None,
                "number": number or None,
                "suffix": suffix or None,
            }
        ]


class QwenOpenAIBackend:
    """OpenAI-compatible (cloud/local /v1) vision backend for plate numbering.

    Тот же промпт и JSON-формат, что у QwenBackend, но POST /v1/chat/completions.
    """

    name = "qwen-openai"

    def __init__(self, model: str, base_url: str, api_key: str, timeout: float) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def read(self, image: Image.Image, *, det: bool = True) -> list[dict]:
        if image.height < 96:
            factor = max(2, 96 // max(1, image.height))
            image = image.resize(
                (image.width * factor, image.height * factor), Image.LANCZOS
            )

        handle, name = tempfile.mkstemp(suffix=".jpg")
        os.close(handle)
        path = Path(name)

        try:
            image.convert("RGB").save(path, quality=95)
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        finally:
            path.unlink(missing_ok=True)

        body = json.dumps(
            {
                "model": self.model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": QWEN_PROMPT},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/jpeg;base64,{encoded}"
                                },
                            },
                        ],
                    }
                ],
                "temperature": 0,
                "max_tokens": 60,
                "response_format": {"type": "json_object"},
            }
        ).encode("utf-8")

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            headers=headers,
        )

        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.load(response)
        except Exception as exc:  # noqa: BLE001 - backend may be down
            return [{"text": f"ERROR: {exc}", "score": 0.0, "bbox": None}]

        choices = payload.get("choices") or []
        message = (choices[0].get("message") if choices else {}) or {}
        content = str(message.get("content") or "")
        data = _parse_json_object(content)

        if not data:
            return [{"text": content[:200], "score": 0.0, "bbox": None}]

        number = str(data.get("number") or "").strip()
        suffix = str(data.get("suffix") or "").strip()
        text = str(data.get("text") or "").strip()

        if not (
            re.fullmatch(r"\d{2,6}", number)
            or re.fullmatch(LONG_NUMBER, number)
        ):
            number = ""

        if not re.fullmatch(r"[A-Za-zА-Яа-я]", suffix):
            suffix = ""

        return [
            {
                "text": text or f"Разр. № {number} {suffix}".strip(),
                "score": 1.0 if number else 0.0,
                "bbox": None,
                "number": number or None,
                "suffix": suffix or None,
            }
        ]


def _parse_json_object(text: str) -> dict | None:
    text = text.strip()

    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        pass

    match = re.search(r"\{.*\}", text, flags=re.S)

    if not match:
        return None

    try:
        value = json.loads(match.group(0))
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# Parsing and scoring
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    text = text.replace("№", " № ").replace("N", "№").replace("No", "№")
    text = DIGIT_GAP_RE.sub("", text)
    return text


def extract_number(text: str) -> tuple[str | None, str | None]:
    """Return (number, suffix) from OCR text."""

    if not text:
        return None, None

    normalized = normalize_text(text)

    for pattern in (NUMBER_RE, ANY_NUMBER_RE):
        match = pattern.search(normalized)
        if match:
            return match.group(1), (match.group(2) or "").strip() or None

    if "разр" in normalized.lower() or "№" in normalized:
        match = FALLBACK_RE.search(normalized)
        if match:
            return match.group(1), None

    return None, None


def choose_best(rows: list[dict]) -> dict | None:
    """Highest-confidence row that yielded a number; else best raw text."""

    with_number = [row for row in rows if row.get("number")]

    if with_number:
        return max(
            with_number,
            key=lambda row: (
                float(row.get("confidence") or 0.0),
                float(row.get("candidate_score") or 0.0),
            ),
        )

    if rows:
        return max(rows, key=lambda row: float(row.get("confidence") or 0.0))

    return None


# ---------------------------------------------------------------------------
# Per-region probe
# ---------------------------------------------------------------------------


def probe_region(
    image: Image.Image,
    row: tuple,
    *,
    variants: list[str],
    backends: list,
    args,
    output_dir: Path,
) -> list[dict]:
    photo_id, region_id, x, y, w, h, source_path, width, height, taken_at = row
    image_width, image_height = image.size
    zone = plate_zone(
        (x, y, w, h),
        image_width,
        image_height,
        margin_down=args.margin_down,
        margin_up=args.margin_up,
        margin_x=args.margin_x,
    )

    if zone is None:
        return []

    zone_image = image.crop(
        (
            zone["bbox_x"],
            zone["bbox_y"],
            zone["bbox_x"] + zone["bbox_w"],
            zone["bbox_y"] + zone["bbox_h"],
        )
    )
    zone_rgb = np.asarray(zone_image.convert("RGB"))
    zone_dump = output_dir / "crops" / f"{photo_id}_{region_id}_zone.jpg"

    if args.dump_crops:
        zone_dump.parent.mkdir(parents=True, exist_ok=True)
        zone_image.save(zone_dump, quality=95)

    results: list[dict] = []

    base = {
        "photo_id": photo_id,
        "region_id": region_id,
        "taken_at": str(taken_at),
        "source_path": source_path,
        "billboard_bbox": [int(x), int(y), int(w), int(h)],
        "zone_bbox": [
            zone["bbox_x"],
            zone["bbox_y"],
            zone["bbox_w"],
            zone["bbox_h"],
        ],
        "zone_path": str(zone_dump) if args.dump_crops else None,
    }

    if "strip" in variants:
        results.extend(
            _variant_strip(
                zone_image,
                base,
                backends=backends,
                args=args,
                output_dir=output_dir,
            )
        )

    if "cv" in variants:
        results.extend(
            _variant_cv(
                zone_image,
                zone_rgb,
                base,
                backends=backends,
                args=args,
                output_dir=output_dir,
            )
        )

    if "edges" in variants:
        results.extend(
            _variant_edges(
                zone_image,
                base,
                backends=backends,
                args=args,
            )
        )

    zone_image.close()
    return results


def _variant_strip(
    zone_image: Image.Image,
    base: dict,
    *,
    backends: list,
    args,
    output_dir: Path,
) -> list[dict]:
    """OCR the whole expanded strip and look for «Разр. № …» in its text."""

    image = zone_image

    if image.width > args.strip_max_width:
        ratio = args.strip_max_width / image.width
        image = image.resize(
            (args.strip_max_width, max(1, int(image.height * ratio))),
            Image.LANCZOS,
        )

    return _ocr_variant(image, base, "strip", backends=backends)


def _variant_edges(
    zone_image: Image.Image,
    base: dict,
    *,
    backends: list,
    args,
) -> list[dict]:
    """OCR the two ends of the zone; drop the centre with phone/address signs.

    The permit plate is mounted at the left or right edge of the billboard,
    while the middle often carries the owner's phone number. Cropping the
    ends also keeps the plate at its native resolution instead of shrinking
    a 2–3 m wide strip to fit the model.
    """

    width, height = zone_image.size
    edge_width = min(width, max(1, int(round(width * args.edge_fraction))))
    gap = max(8, int(round(height * 0.1)))

    composite = Image.new(
        "RGB", (edge_width * 2 + gap, height), (24, 24, 24)
    )
    composite.paste(zone_image.crop((0, 0, edge_width, height)), (0, 0))
    composite.paste(
        zone_image.crop((width - edge_width, 0, width, height)),
        (edge_width + gap, 0),
    )

    return _ocr_variant(composite, base, "edges", backends=backends)


def _ocr_variant(
    image: Image.Image,
    base: dict,
    variant: str,
    *,
    backends: list,
) -> list[dict]:
    """Run every backend on one prepared image and parse the first number."""

    results = []

    for backend in backends:
        started = time.perf_counter()
        lines = backend.read(image, det=True)
        elapsed = (time.perf_counter() - started) * 1000.0
        number, suffix = None, None
        raw_text = ""
        confidence = 0.0

        for line in lines:
            text = str(line.get("text") or "")
            candidate_number, candidate_suffix = extract_number(text)

            if candidate_number and _looks_like_permit(text):
                number = candidate_number
                suffix = candidate_suffix
                raw_text = text
                confidence = float(line.get("score") or 0.0)
                break

            # Qwen may already return a parsed number in JSON.
            if line.get("number") and _looks_like_permit(text) and not number:
                number = str(line["number"])
                suffix = line.get("suffix")
                raw_text = text
                confidence = float(line.get("score") or 0.0)
                break

            if not raw_text and text.strip():
                raw_text = text
                confidence = float(line.get("score") or 0.0)

        results.append(
            {
                **base,
                "variant": variant,
                "backend": backend.name,
                "number": number,
                "suffix": suffix,
                "raw_text": raw_text,
                "confidence": round(confidence, 4),
                "candidate_bbox": None,
                "candidate_score": None,
                "time_ms": round(elapsed, 1),
                "lines": lines,
            }
        )

    return results


def _variant_cv(
    zone_image: Image.Image,
    zone_rgb: np.ndarray,
    base: dict,
    *,
    backends: list,
    args,
    output_dir: Path,
) -> list[dict]:
    """Find light rectangles, OCR each, keep the best number."""

    candidates = find_plate_candidates(
        zone_rgb, max_candidates=args.max_candidates
    )
    results = []

    for candidate_index, candidate in enumerate(candidates):
        bx, by, bw, bh = candidate["bbox"]
        pad_x = max(2, int(round(bw * 0.05)))
        pad_y = max(2, int(round(bh * 0.15)))
        x1 = max(0, bx - pad_x)
        y1 = max(0, by - pad_y)
        x2 = min(zone_image.width, bx + bw + pad_x)
        y2 = min(zone_image.height, by + bh + pad_y)

        crop = zone_image.crop((x1, y1, x2, y2))

        if crop.height < 64:
            factor = max(2, 64 // max(1, crop.height))
            crop = crop.resize(
                (crop.width * factor, crop.height * factor), Image.LANCZOS
            )

        # Low-contrast plates benefit from a little help; do not threshold,
        # it destroys thin digits.
        crop = ImageOps.autocontrast(crop.convert("RGB"), cutoff=1)
        crop = ImageEnhance.Contrast(crop).enhance(1.8)

        candidate_path = (
            output_dir
            / "crops"
            / f"{base['photo_id']}_{base['region_id']}_cand{candidate_index}.jpg"
        )

        if args.dump_crops:
            candidate_path.parent.mkdir(parents=True, exist_ok=True)
            crop.save(candidate_path, quality=95)

        for backend in backends:
            started = time.perf_counter()
            lines = backend.read(crop, det=True)
            elapsed = (time.perf_counter() - started) * 1000.0
            number, suffix = None, None
            raw_text = ""
            confidence = 0.0

            for line in lines:
                text = str(line.get("text") or "")
                candidate_number, candidate_suffix = extract_number(text)

                if candidate_number and _looks_like_permit(text):
                    number = candidate_number
                    suffix = candidate_suffix
                    raw_text = text
                    confidence = float(line.get("score") or 0.0)
                    break

                # Qwen may already return a parsed number in JSON.
                if line.get("number") and _looks_like_permit(text) and not number:
                    number = str(line["number"])
                    suffix = line.get("suffix")
                    raw_text = text
                    confidence = float(line.get("score") or 0.0)
                    break

                if not raw_text and text.strip():
                    raw_text = text
                    confidence = float(line.get("score") or 0.0)

            results.append(
                {
                    **base,
                    "variant": "cv",
                    "backend": backend.name,
                    "number": number,
                    "suffix": suffix,
                    "raw_text": raw_text,
                    "confidence": round(confidence, 4),
                    "candidate_bbox": [int(bx), int(by), int(bw), int(bh)],
                    "candidate_score": candidate["score"],
                    "candidate_index": candidate_index,
                    "candidate_path": (
                        str(candidate_path) if args.dump_crops else None
                    ),
                    "time_ms": round(elapsed, 1),
                    "lines": lines,
                }
            )

    # Best row per backend; the summary will aggregate them.
    return results


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _consensus(results_path: Path) -> dict:
    """Compare strip and edges per region; agreement is the trusted number."""

    by_region: dict[tuple[str, int], dict] = defaultdict(dict)

    for line in results_path.read_text(encoding="utf-8").splitlines():
        item = json.loads(line)
        by_region[(item["photo_id"], item["region_id"])][item["variant"]] = item

    counts = Counter(
        {
            "agree": 0,
            "disagree": 0,
            "strip_only": 0,
            "edges_only": 0,
            "neither": 0,
        }
    )
    consensus_numbers: Counter[str] = Counter()

    for variants in by_region.values():
        strip = variants.get("strip") or {}
        edges = variants.get("edges") or {}
        strip_number = strip.get("number")
        edges_number = edges.get("number")

        if strip_number and edges_number:
            if strip_number == edges_number:
                counts["agree"] += 1
                consensus_numbers[strip_number] += 1
            else:
                counts["disagree"] += 1
        elif strip_number:
            counts["strip_only"] += 1
        elif edges_number:
            counts["edges_only"] += 1
        else:
            counts["neither"] += 1

    counts["regions"] = len(by_region)
    return {
        **dict(counts),
        "numbers": dict(consensus_numbers.most_common(30)),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Прогон поиска табличек с номером под щитом."
    )
    parser.add_argument("--date-from", default="2026-12-01")
    parser.add_argument("--date-to", default="2027-01-01")
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="число billboard-регионов (не фото)",
    )
    parser.add_argument(
        "--random",
        action="store_true",
        help="случайная выборка регионов внутри периода (по умолчанию по photo_id)",
    )
    parser.add_argument(
        "--photo-id",
        action="append",
        default=[],
        help="ограничить прогон одним или несколькими photo_id",
    )
    parser.add_argument(
        "--variants",
        default="strip,edges",
        help="cv, strip, edges или их комбинация через запятую",
    )
    parser.add_argument(
        "--backend",
        default="qwen",
        choices=["paddle", "qwen", "both"],
        help="paddle, qwen или both (qwen точнее, paddle быстрее)",
    )
    parser.add_argument("--qwen-model", default="qwen3-vl:4b-instruct")
    parser.add_argument(
        "--qwen-url",
        default=os.getenv("OLLAMA_URL", "http://127.0.0.1:11434"),
    )
    parser.add_argument("--qwen-timeout", type=float, default=120.0)
    parser.add_argument("--margin-down", type=float, default=0.35)
    parser.add_argument("--margin-up", type=float, default=0.12)
    parser.add_argument("--margin-x", type=float, default=0.15)
    parser.add_argument("--max-candidates", type=int, default=5)
    parser.add_argument("--strip-max-width", type=int, default=2400)
    parser.add_argument(
        "--edge-fraction",
        type=float,
        default=0.42,
        help="доля ширины зоны, отдаваемая левому и правому краю (edges)",
    )
    parser.add_argument(
        "--output",
        default=str(REPO_ROOT / "data/experiments/ocr_number_probe"),
    )
    parser.add_argument(
        "--dump-crops",
        action="store_true",
        help="сохранять зону и кандидатов для ручного просмотра",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    variants = [item.strip() for item in args.variants.split(",") if item.strip()]
    unknown = set(variants) - {"cv", "strip", "edges"}

    if unknown:
        raise SystemExit(f"unknown variants: {sorted(unknown)}")

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    backends: list = []

    if args.backend in {"paddle", "both"}:
        backends.append(PaddleBackend())

    if args.backend in {"qwen", "both"}:
        backends.append(
            QwenBackend(
                args.qwen_model, args.qwen_url, args.qwen_timeout
            )
        )

    rows = fetch_regions(
        args.date_from,
        args.date_to,
        args.limit,
        args.photo_id,
        random_order=args.random,
    )

    if not rows:
        print("Нет billboard-регионов за указанный период.", file=sys.stderr)
        return 1

    from app.billboard.source_image import load_source_image

    results_path = output_dir / "results.jsonl"
    summary: dict[str, dict] = defaultdict(
        lambda: {
            "regions": 0,
            "numbers": 0,
            "empty": 0,
            "time_ms": 0.0,
            "confidence": 0.0,
        }
    )
    numbers: Counter[str] = Counter()
    processed = 0
    errors = 0

    with results_path.open("w", encoding="utf-8") as stream:
        for photo_id, group in groupby(rows, key=lambda item: item[0]):
            group_rows = list(group)

            try:
                image = load_source_image(group_rows[0][6])
            except Exception as exc:  # noqa: BLE001
                errors += 1
                print(f"[skip] {photo_id}: {exc}", file=sys.stderr)
                continue

            try:
                for row in group_rows:
                    try:
                        region_results = probe_region(
                            image,
                            row,
                            variants=variants,
                            backends=backends,
                            args=args,
                            output_dir=output_dir,
                        )
                    except Exception as exc:  # noqa: BLE001
                        errors += 1
                        print(
                            f"[error] {row[0]}/{row[1]}: {exc}",
                            file=sys.stderr,
                        )
                        continue

                    best_by_key: dict[tuple[str, str], dict] = {}

                    for item in region_results:
                        stream.write(json.dumps(item, ensure_ascii=False) + "\n")
                        key = (item["variant"], item["backend"])
                        current = best_by_key.get(key)

                        if current is None or (
                            item.get("number") and not current.get("number")
                        ) or (
                            item.get("number")
                            and current.get("number")
                            and float(item.get("confidence") or 0)
                            > float(current.get("confidence") or 0)
                        ):
                            best_by_key[key] = item

                    for (variant, backend_name), item in best_by_key.items():
                        key = f"{variant}+{backend_name}"
                        bucket = summary[key]
                        bucket["regions"] += 1

                        if item.get("number"):
                            bucket["numbers"] += 1
                            numbers[item["number"]] += 1
                        else:
                            bucket["empty"] += 1

                        bucket["time_ms"] += float(item.get("time_ms") or 0)
                        bucket["confidence"] += float(
                            item.get("confidence") or 0
                        )

                    processed += 1

                    if processed % 10 == 0:
                        print(
                            f"обработано {processed}/{len(rows)} регионов",
                            flush=True,
                        )
            finally:
                image.close()

    summary_path = output_dir / "summary.json"
    plain_summary = {}

    for key, bucket in sorted(summary.items()):
        regions = max(1, bucket["regions"])
        plain_summary[key] = {
            **bucket,
            "avg_time_ms": round(bucket["time_ms"] / regions, 1),
            "avg_confidence": round(bucket["confidence"] / regions, 4),
        }

    consensus = _consensus(results_path)

    summary_path.write_text(
        json.dumps(
            {
                "date_from": args.date_from,
                "date_to": args.date_to,
                "variants": variants,
                "backend": args.backend,
                "regions": len(rows),
                "processed": processed,
                "errors": errors,
                "summary": plain_summary,
                "numbers": dict(numbers.most_common(30)),
                "consensus": consensus,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print()
    print(f"Регионов: {len(rows)}, обработано: {processed}, ошибок: {errors}")
    print(f"Результаты: {results_path}")
    print(f"Сводка:     {summary_path}")

    for key, bucket in plain_summary.items():
        rate = bucket["numbers"] / max(1, bucket["regions"]) * 100.0
        print(
            f"  {key:16s} номер найден: {bucket['numbers']:4d}/"
            f"{bucket['regions']:4d} ({rate:5.1f}%), "
            f"среднее {bucket['avg_time_ms']:7.1f} мс"
        )

    if consensus["regions"] and "strip" in variants and "edges" in variants:
        both = consensus["agree"] + consensus["disagree"]
        rate = consensus["agree"] / max(1, both) * 100.0
        print(
            "  consensus:     согласие strip/edges "
            f"{consensus['agree']}/{both} ({rate:4.1f}%), "
            f"только strip {consensus.get('strip_only', 0)}, "
            f"только edges {consensus.get('edges_only', 0)}, "
            f"нет номера {consensus.get('neither', 0)}"
        )

    if numbers:
        print("Частые номера:", dict(numbers.most_common(10)))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

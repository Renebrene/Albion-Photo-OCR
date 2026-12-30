"""
Этап распознавания номера таблички «Разр. № …» под рекламным щитом.

Читает номер по уже нарисованной зоне (plate zone) из оригинала и сохраняет
результат в ``public.photo_regions.plate_*``. Этап не обязателен: без включения
(``ocr_number_enabled``) ничего не читается, а Гибрид работает без номера.

Модели и варианты настраиваются в ``app.billboard.ocr_config``; GPU — опция
(``ocr_number_gpu``), процесс — через отдельные worker-задачи (``OCR_NUMBER``),
параллелизм — через несколько процессов/потоков.
"""

from __future__ import annotations

import os
import time
from collections import Counter
from collections.abc import Collection
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
from PIL import Image, ImageEnhance, ImageOps

from app.billboard import database as billboard_db
from app.billboard import ocr_config
from app.billboard.source_image import (
    load_source_image,
    plate_zone_bbox,
)
from app.core.errors import redact_absolute_paths
from app.ingest.database import get_registered_photo
from scripts.ocr_number_probe import (
    PaddleBackend,
    QwenBackend,
    QwenOpenAIBackend,
    _variant_cv,
    _variant_edges,
    _variant_strip,
    choose_best,
)

OCR_JOB_CHUNK = 100
DEFAULT_STRIP_MAX_WIDTH = 2400
DEFAULT_EDGE_FRACTION = 0.42
DEFAULT_MAX_CANDIDATES = 5
VALID_VARIANTS = ("strip", "edges", "cv")

# Второй (глубокий) проход для фото, где основной OCR не определил номер.
# Основной проход читает только зону под найденным щитом; если нужный щит
# детектор не нашёл (или табличка на соседнем щите), номер остаётся пустым.
# Доп. проход режет верхнюю часть кадра на перекрывающиеся вертикальные
# полосы и читает «Разр. № …» по всему кадру. Номер принимается только при
# согласии полос (или большинстве после третьей, центральной полосы).
DEEP_SCAN_TOP_FRACTION = 0.68
DEEP_SCAN_TILES = (
    ("left", 0.00, 0.56),
    ("right", 0.44, 1.00),
)
DEEP_SCAN_TIEBREAKER = ("middle", 0.29, 0.71)
DEEP_SCAN_TIEBREAKER_TOP_FRACTION = 0.62
DEEP_SCAN_TIEBREAKER_MAX_WIDTH = 2000
DEEP_SCAN_MAX_DIGITS = 5

# Правая тёмная плашка под щитом: «Разр. № …» часто стоит справа от
# телефона. Основной strip/edges может не прочитать её; правый кроп читаем
# отдельно в двух режимах яркости без уменьшения/апскейла.
RIGHT_PLAQUE_LEFT_FRACTION = 0.55
RIGHT_PLAQUE_ENHANCE_MODES = ("off", "auto")

# Тёмный кроп таблички плохо читается моделью. `auto` включает подготовку
# только для тёмных кадров (средняя яркость ниже порога), `always` — для всех.
AUTO_ENHANCE_MEAN = 110.0
DARK_ENHANCE_MEAN = 60.0


def enhance_zone(image: Image.Image, mode: str = "auto") -> Image.Image:
    """
    Высветление, баланс белого и контраст кропа таблички перед OCR.

    Возвращает исходник, если режим `off` или (`auto` и кадр не тёмный):
    лишняя обработка светлых кадров только добавляет шум. Баланс белого —
    «серый мир» (средние каналов выравниваются), затем автоуровни, гамма для
    очень тёмных кадров, контраст и резкость.
    """

    mode = str(mode or "auto").lower()

    if mode not in {"auto", "always"}:
        return image

    rgb = np.asarray(image.convert("RGB")).astype(np.float32)
    mean = float(rgb.mean())

    if mode == "auto" and mean >= AUTO_ENHANCE_MEAN:
        return image

    channel_means = rgb.reshape(-1, 3).mean(axis=0)
    target = float(channel_means.mean())
    gains = target / np.maximum(channel_means, 1e-6)
    balanced = np.clip(rgb * gains, 0, 255).astype(np.uint8)

    out = Image.fromarray(balanced)
    out = ImageOps.autocontrast(out, cutoff=1)

    if mean < DARK_ENHANCE_MEAN:
        gamma = 0.75 if mean < 30 else 0.85
        lut = [min(255, int(((value / 255) ** gamma) * 255)) for value in range(256)]
        out = out.point(lut * 3)

    out = ImageEnhance.Contrast(out).enhance(1.15)
    out = ImageEnhance.Sharpness(out).enhance(1.2)
    return out


_BACKEND_CACHE: dict[tuple[str, bool, int, str | None], list] = {}


def _backend_list(
    backend: str,
    *,
    gpu: bool,
    workers: int = 1,
    model: str | None = None,
    provider: str | None = None,
) -> list:
    """Поднимает бэкенды: qwen | paddle | both (лениво, как в стенде).

    Кэш живёт в процессе-воркере: `ProcessPoolExecutor` переиспользует
    процесс для десятков фото, и пересоздание Paddle/Qwen на каждый кадр
    заново загружало бы модель. Ключ включает backend/device/model/workers,
    поэтому смена настроек в том же процессе не отдаёт старый объект.
    """

    provider_name = (
        str(provider or "").strip().lower()
        or ocr_config.resolve_ocr_provider()
    )
    key = (str(backend), bool(gpu), int(workers or 1), model, provider_name)
    cached = _BACKEND_CACHE.get(key)

    if cached is not None:
        return cached

    backends: list = []

    if backend in {"qwen", "both"}:
        config = ocr_config.resolve_backend_config(
            backend, gpu=gpu, workers=workers, model=model
        )
        timeout = float(os.getenv("OCR_NUMBER_QWEN_TIMEOUT") or "120")

        if provider_name == "openai":
            # OpenAI-compatible (cloud/local /v1): Base URL и токен — из
            # настроек Нумерации; если там пусто, используются значения QWEN.
            base_url = ocr_config.resolve_ocr_base_url().strip().rstrip("/")
            api_key = ocr_config.resolve_ocr_api_key()
            backends.append(
                QwenOpenAIBackend(
                    model=str(config["qwen"]["model"]),
                    base_url=base_url,
                    api_key=api_key,
                    timeout=timeout,
                )
            )
        else:
            backends.append(
                QwenBackend(
                    model=str(config["qwen"]["model"]),
                    url=str(config["qwen"]["url"]),
                    timeout=timeout,
                    # `device=cpu` → Ollama CPU-инференс; `device=gpu` →
                    # весь граф на GPU (чисто GPU-процесс; CPU+GPU-разделение
                    # `both` исключено). Флаг пробрасываем в per-request
                    # `options.num_gpu`, чтобы CPU/GPU реально
                    # использовались, а не решались только сервером Ollama.
                    num_gpu=-1 if bool(config["qwen"].get("gpu")) else 0,
                )
            )

    if backend in {"paddle", "both"}:
        backends.append(PaddleBackend(use_gpu=gpu))

    _BACKEND_CACHE[key] = backends
    return backends


def _ocr_args(strip_max_width: int, edge_fraction: float, max_candidates: int) -> Any:
    return SimpleNamespace(
        strip_max_width=strip_max_width,
        edge_fraction=edge_fraction,
        max_candidates=max_candidates,
        # Стенд умеет сохранять кропы кандидатов; этапу они не нужны.
        dump_crops=False,
    )


def read_plate(
    zone_image: Image.Image,
    region: dict,
    *,
    variants: list[str],
    backends: list,
    strip_max_width: int = DEFAULT_STRIP_MAX_WIDTH,
    edge_fraction: float = DEFAULT_EDGE_FRACTION,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    output_dir: Path | None = None,
) -> list[dict]:
    """Запускает выбранные варианты OCR по зоне и возвращает сырые результаты.

    Альтернативные варианты (``edges``/``cv``) — только догонка: если
    основной вариант (``strip``) уже нашёл номер, второй проход не нужен.
    """

    zone_rgb = np.asarray(zone_image.convert("RGB"))
    base = {
        "photo_id": str(region.get("photo_id") or ""),
        "region_id": region.get("region_id"),
        "taken_at": region.get("taken_at"),
        "source_path": region.get("source_path") or region.get("crop_path"),
        "billboard_bbox": [
            int(region.get("bbox_x") or 0),
            int(region.get("bbox_y") or 0),
            int(region.get("bbox_w") or 0),
            int(region.get("bbox_h") or 0),
        ],
        "zone_bbox": [
            int(region.get("bbox_x") or 0),
            int(region.get("bbox_y") or 0),
            int(region.get("bbox_w") or 0),
            int(region.get("bbox_h") or 0),
        ],
        "zone_path": str(output_dir) if output_dir else None,
    }
    args = _ocr_args(strip_max_width, edge_fraction, max_candidates)

    results: list[dict] = []

    if "strip" in variants:
        results.extend(
            _variant_strip(
                zone_image,
                base,
                backends=backends,
                args=args,
                output_dir=output_dir or Path("/tmp"),
            )
        )

    # Если основной вариант уже нашёл номер, альтернативные (edges/cv) не
    # запускаем: они нужны только как догонка. Вышестоящие фоллбэки
    # (полный billboard-кроп, правая плашка) срабатывают по итогу
    # read_region_result.
    if any(row.get("number") for row in results):
        return results

    if "edges" in variants:
        results.extend(_variant_edges(zone_image, base, backends=backends, args=args))

    if "cv" in variants:
        results.extend(
            _variant_cv(
                zone_image,
                zone_rgb,
                base,
                backends=backends,
                args=args,
                output_dir=output_dir or Path("/tmp"),
            )
        )

    return results


def read_region_result(
    results: list[dict],
    known_plates: Collection[str] | None = None,
) -> dict:
    """Сводка по вариантам: найден номер, консенсус и статус."""

    rows = list(results or [])
    number_rows = [row for row in rows if row.get("number")]
    had_error = any(
        str(row.get("text") or "").startswith("ERROR") for row in rows
    )

    number = None
    suffix = None
    text = None
    confidence = 0.0
    status = "FAILED" if had_error else "REVIEW"

    if number_rows:
        best = choose_best(number_rows)
        if best is None:
            status = "FAILED"
        else:
            number = best.get("number")
            suffix = best.get("suffix")
            text = best.get("raw_text") or best.get("text")
            confidence = float(best.get("confidence") or 0.0)
            status = "DONE"
    else:
        # Нет прочитанного номера: это пустой результат (не DONE-номер).
        # Сохраняем как REVIEW, чтобы фото ушло на повторный прогон.
        status = "FAILED" if had_error else "REVIEW"
        text = ""
        for row in rows:
            candidate = str(row.get("text") or "")
            if candidate and not candidate.startswith("ERROR"):
                text = candidate
                confidence = float(row.get("confidence") or 0.0)
                break

    numbers = {str(row["number"]) for row in rows if row.get("number")}

    if len(numbers) > 1:
        # Варианты расходятся. Если ровно один прочитанный номер есть в
        # справочнике адресов — это и есть номер щита (OCR-мусор вроде
        # 127/27 против зарегистрированного 22 отбрасываем). Иначе REVIEW:
        # Hybrid читает только DONE, а REVIEW остаётся для ручной проверки.
        registered = (
            [
                candidate
                for candidate in sorted(numbers)
                if str(candidate) in known_plates
            ]
            if known_plates is not None
            else []
        )
        if len(registered) == 1:
            chosen_number = registered[0]
            matching = [
                row
                for row in rows
                if str(row.get("number") or "") == chosen_number
            ]
            best = choose_best(matching)
            if best is not None:
                number = str(best.get("number"))
                suffix = best.get("suffix")
                text = best.get("raw_text") or best.get("text")
                confidence = float(best.get("confidence") or 0.0)
                status = "DONE"
            else:
                status = "REVIEW"
                number = None
                suffix = None
                confidence = 0.0
        else:
            status = "REVIEW"
            number = None
            suffix = None
            confidence = 0.0

    return {
        "status": status,
        "number": number,
        "suffix": suffix,
        "text": text,
        "confidence": round(confidence, 4),
        "variants": sorted(
            {str(row.get("variant")) for row in rows if row.get("variant")}
        ),
        "backends": sorted(
            {str(row.get("backend")) for row in rows if row.get("backend")}
        ),
        "numbers": sorted(numbers),
    }


def _read_right_plaque(
    zone_image: Image.Image,
    region: dict,
    *,
    backends: list,
    strip_max_width: int = DEFAULT_STRIP_MAX_WIDTH,
    edge_fraction: float = DEFAULT_EDGE_FRACTION,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
) -> list[dict]:
    """Fallback чтения правой тёмной плашки под щитом.

    Правая часть зоны (от 0.55 ширины) читается отдельно в двух режимах
    яркости: без обработки (off) и с авто-подготовкой тёмного кадра (auto).
    Кроп не апскейлится и не уменьшается внутри strip-варианта.
    """

    width, height = zone_image.size
    left = max(0, int(round(width * RIGHT_PLAQUE_LEFT_FRACTION)))
    if width - left < 2:
        return []

    right_rows: list[dict] = []

    for mode in RIGHT_PLAQUE_ENHANCE_MODES:
        crop = zone_image.crop((left, 0, width, height)).convert("RGB")
        try:
            if mode != "off":
                prepared = enhance_zone(crop, mode)
                if prepared is not crop:
                    crop.close()
                    crop = prepared
            rows = read_plate(
                crop,
                region,
                variants=["strip"],
                backends=backends,
                strip_max_width=max(int(strip_max_width), crop.width),
                edge_fraction=edge_fraction,
                max_candidates=max_candidates,
            )
        finally:
            crop.close()

        for row in rows:
            if row.get("number"):
                tagged = dict(row)
                tagged["variant"] = f"right_{mode}"
                right_rows.append(tagged)

    return right_rows


def _needs_right_plaque_fallback(
    outcome: dict,
    known_plates: Collection[str] | None,
) -> bool:
    """Нужно ли дочитывать правую плашку после основного прохода."""

    if outcome.get("status") != "DONE":
        return True

    number = outcome.get("number")
    if not number:
        return True

    if known_plates and str(number) not in known_plates:
        return True

    return False


def _deep_base(region: dict) -> dict:
    return {
        "photo_id": str(region.get("photo_id") or ""),
        "region_id": region.get("region_id"),
        "taken_at": region.get("taken_at"),
        "source_path": region.get("source_path") or region.get("crop_path"),
        "billboard_bbox": [
            int(region.get("bbox_x") or 0),
            int(region.get("bbox_y") or 0),
            int(region.get("bbox_w") or 0),
            int(region.get("bbox_h") or 0),
        ],
        "zone_bbox": [
            int(region.get("bbox_x") or 0),
            int(region.get("bbox_y") or 0),
            int(region.get("bbox_w") or 0),
            int(region.get("bbox_h") or 0),
        ],
        "zone_path": None,
    }


def _deep_tile_box(
    image: Image.Image,
    x_from: float,
    x_to: float,
    *,
    top_fraction: float = DEEP_SCAN_TOP_FRACTION,
) -> tuple[int, int, int, int]:
    width, height = image.size
    return (
        max(0, int(width * x_from)),
        0,
        min(width, max(1, int(width * x_to))),
        min(height, max(1, int(height * top_fraction))),
    )


def _valid_deep_row(row: dict | None) -> dict | None:
    """Отсеять телефон/дату и явный OCR-мусор (номеров длиннее 5 цифр нет)."""

    if not row or not row.get("number"):
        return None

    digits = "".join(ch for ch in str(row["number"]) if ch.isdigit())

    if not (2 <= len(digits) <= DEEP_SCAN_MAX_DIGITS):
        return None

    return row


def _read_deep_tile(
    image: Image.Image,
    region: dict,
    *,
    x_from: float,
    x_to: float,
    backends: list,
    strip_max_width: int,
    edge_fraction: float,
    max_candidates: int,
    enhance: str,
    top_fraction: float = DEEP_SCAN_TOP_FRACTION,
) -> dict | None:
    tile = image.crop(_deep_tile_box(image, x_from, x_to, top_fraction=top_fraction))

    try:
        if enhance != "off":
            prepared = enhance_zone(tile, enhance)
            if prepared is not tile:
                tile.close()
                tile = prepared

        rows = _variant_strip(
            tile,
            _deep_base(region),
            backends=backends,
            args=_ocr_args(strip_max_width, edge_fraction, max_candidates),
            output_dir=Path("/tmp"),
        )
    finally:
        tile.close()

    valid = [row for row in rows if _valid_deep_row(row)]
    return choose_best(valid) if valid else None


def deep_scan_plate(
    image: Image.Image,
    region: dict,
    *,
    backends: list,
    strip_max_width: int = DEFAULT_STRIP_MAX_WIDTH,
    edge_fraction: float = DEFAULT_EDGE_FRACTION,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    enhance: str = "auto",
) -> dict:
    """Искать номер таблички по верхней части всего кадра (вне зон щитов).

    Полосы перекрываются, поэтому один и тот же щит обычно попадает в две
    полосы. Итог принимается, если все найденные полосы дали один номер; при
    расхождении запускается центральная полоса-тайбрейкер, и нужен перевес
    большинства. Иначе возвращаем пустой номер (лучше не присвоить, чем
    ошибиться).
    """

    found: list[tuple[str, float, float, dict]] = []

    for name, x_from, x_to in DEEP_SCAN_TILES:
        row = _read_deep_tile(
            image,
            region,
            x_from=x_from,
            x_to=x_to,
            backends=backends,
            strip_max_width=strip_max_width,
            edge_fraction=edge_fraction,
            max_candidates=max_candidates,
            enhance=enhance,
        )
        if row is not None:
            found.append((name, x_from, x_to, row))

    counts = Counter(str(row["number"]) for _, _, _, row in found)

    tiebreaker_row = None

    if len(counts) > 1:
        name, x_from, x_to = DEEP_SCAN_TIEBREAKER
        tiebreaker_row = _read_deep_tile(
            image,
            region,
            x_from=x_from,
            x_to=x_to,
            backends=backends,
            strip_max_width=min(strip_max_width, DEEP_SCAN_TIEBREAKER_MAX_WIDTH),
            edge_fraction=edge_fraction,
            max_candidates=max_candidates,
            enhance=enhance,
            top_fraction=DEEP_SCAN_TIEBREAKER_TOP_FRACTION,
        )
        if tiebreaker_row is not None:
            found.append((name, x_from, x_to, tiebreaker_row))
            counts[str(tiebreaker_row["number"])] += 1

    accepted: str | None = None

    if len(counts) == 1:
        accepted = next(iter(counts))
    elif counts:
        ranked = counts.most_common()
        if (
            ranked[0][1] >= 2
            and (len(ranked) == 1 or ranked[0][1] > ranked[1][1])
        ):
            accepted = ranked[0][0]
        # Тайбрейкер — только дополнительный голос: если он не создал
        # большинства (третий номер при 1:1), результат остаётся REVIEW.

    if accepted is None:
        return {
            "status": "REVIEW" if len(counts) > 1 else "NONE",
            "number": None,
            "suffix": None,
            "text": None,
            "confidence": 0.0,
            "numbers": sorted(counts),
            "tile": None,
        }

    winning = next(item for item in found if str(item[3]["number"]) == accepted)
    row = winning[3]

    return {
        "status": "DONE",
        "number": accepted,
        "suffix": row.get("suffix"),
        "text": row.get("raw_text") or row.get("text"),
        "confidence": round(float(row.get("confidence") or 0.0), 4),
        "numbers": sorted(counts),
        "tile": (winning[1], winning[2]),
    }


def process_photo_deep(
    photo_id: str,
    *,
    backends: list,
    strip_max_width: int = DEFAULT_STRIP_MAX_WIDTH,
    edge_fraction: float = DEFAULT_EDGE_FRACTION,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    enhance: str = "auto",
) -> dict:
    """Второй проход OCR для фото без прочитанного номера.

    Читает верхнюю часть исходника полосами, находит «Разр. № …» и сохраняет
    номер в существующий billboard-регион. Если кропа/региона щита нет
    (детектор не нашёл), сканирует полный кадр и при найденном номере создаёт
    синтетический billboard-регион, чтобы номер попал в photo_plate/view.
    """

    record = get_registered_photo(photo_id)

    if record is None:
        return {
            "photo_id": photo_id,
            "status": "FAILED",
            "error": f"photo not found: {photo_id}",
        }

    try:
        regions = billboard_db.get_billboard_regions(photo_id)
    except Exception as exc:  # noqa: BLE001
        return {
            "photo_id": photo_id,
            "status": "FAILED",
            "error": redact_absolute_paths(str(exc)),
        }

    if any(
        region.get("plate_status") == "DONE" and region.get("plate_number")
        for region in regions
    ):
        return {"photo_id": photo_id, "status": "SKIPPED", "regions": []}

    # После сохранения последнего номера REVIEW-регион тоже может хранить
    # plate_number, поэтому целимся в первый billboard-регион, а не в
    # «первый без номера»: иначе создался бы лишний synthetic-регион.
    target = regions[0] if regions else None
    started = time.perf_counter()
    source_image = load_source_image(record.source_path)

    try:
        scan_region = target or {
            "photo_id": photo_id,
            "region_id": None,
            "bbox_x": 0,
            "bbox_y": 0,
            "bbox_w": source_image.width,
            "bbox_h": source_image.height,
            "taken_at": getattr(record, "taken_at", None),
            "source_path": getattr(record, "source_path", None),
        }
        result = deep_scan_plate(
            source_image,
            scan_region,
            backends=backends,
            strip_max_width=strip_max_width,
            edge_fraction=edge_fraction,
            max_candidates=max_candidates,
            enhance=enhance,
        )

        if not result.get("number"):
            # Второй проход тоже дал пусто: фиксируем null-результат, чтобы
            # грид сразу видел отсутствие номера, а не старое значение.
            if target and target.get("region_id"):
                billboard_db.save_plate_result(
                    int(target["region_id"]),
                    status="REVIEW",
                    number=None,
                    suffix=None,
                    text=None,
                    confidence=0.0,
                    variants=["strip", "deep"],
                    crop_path=None,
                    model=backends[0].name if backends else None,
                    time_sec=time.perf_counter() - started,
                )
            return {
                "photo_id": photo_id,
                "status": "REVIEW",
                "regions": (
                    [{"region_id": int(target["region_id"]), "status": "REVIEW", "number": None}]
                    if target and target.get("region_id")
                    else []
                ),
                "deep_status": result.get("status"),
            }

        plate_crop_path = None
        tile_box = _deep_tile_box(source_image, *(result.get("tile") or (0.0, 1.0)))

        try:
            from app.billboard.config import CROPS_ROOT

            tile = source_image.crop(tile_box)
            try:
                if enhance != "off":
                    prepared = enhance_zone(tile, enhance)
                    if prepared is not tile:
                        tile.close()
                        tile = prepared
                suffix = int(target["region_id"]) if target and target.get("region_id") else "full"
                path = (
                    Path(CROPS_ROOT)
                    / str(photo_id)
                    / f"plate_{suffix}_deep.jpg"
                )
                path.parent.mkdir(parents=True, exist_ok=True)
                tile.save(path, format="JPEG", quality=95)
                plate_crop_path = str(path)
            finally:
                tile.close()
        except Exception:
            plate_crop_path = None

        region_id = int(target["region_id"]) if target and target.get("region_id") else None
        if region_id is None:
            region_id = billboard_db.insert_synthetic_plate_region(
                photo_id,
                bbox_x=tile_box[0],
                bbox_y=tile_box[1],
                bbox_w=max(1, tile_box[2] - tile_box[0]),
                bbox_h=max(1, tile_box[3] - tile_box[1]),
                detector="deep_scan_fullframe",
                crop_path=plate_crop_path or "",
                crop_width=max(1, tile_box[2] - tile_box[0]),
                crop_height=max(1, tile_box[3] - tile_box[1]),
                photo_taken_at=getattr(record, "taken_at", None),
            )

        elapsed = time.perf_counter() - started
        billboard_db.save_plate_result(
            int(region_id),
            status="DONE",
            number=result["number"],
            suffix=result.get("suffix"),
            text=result.get("text"),
            confidence=result.get("confidence"),
            variants=["strip", "deep"],
            crop_path=plate_crop_path,
            model=backends[0].name if backends else None,
            time_sec=elapsed,
        )
        return {
            "photo_id": photo_id,
            "status": "DONE",
            "regions": [
                {
                    "region_id": int(region_id),
                    "status": "DONE",
                    "number": result["number"],
                }
            ],
        }
    finally:
        source_image.close()


def process_photo(
    photo_id: str,
    *,
    variants: list[str],
    backends: list,
    strip_max_width: int = DEFAULT_STRIP_MAX_WIDTH,
    edge_fraction: float = DEFAULT_EDGE_FRACTION,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    enhance: str = "auto",
) -> dict:
    """OCR по billboard-регионам фото; сохраняет результат в БД."""

    record = get_registered_photo(photo_id)

    if record is None:
        return {"photo_id": photo_id, "status": "FAILED", "error": f"photo not found: {photo_id}"}

    source_image = load_source_image(record.source_path)

    try:
        regions = billboard_db.get_billboard_regions(photo_id)
    except Exception as exc:  # noqa: BLE001 - без детекции нечего читать
        source_image.close()
        return {"photo_id": photo_id, "status": "FAILED", "error": redact_absolute_paths(str(exc))}

    outcomes: list[dict] = []

    try:
        try:
            known_plates = billboard_db.get_known_plate_numbers()
        except Exception:  # noqa: BLE001 - без справочника конфликт остаётся REVIEW
            known_plates = None

        for region in regions or []:
            region_id = int(region["region_id"])

            billboard_db.mark_plate_running(region_id)

            zone = plate_zone_bbox(
                region,
                source_image.width,
                source_image.height,
                margin_down=0.35,
                margin_up=0.12,
                margin_x=0.15,
            )

            if zone is None:
                billboard_db.save_plate_result(
                    region_id,
                    status="SKIPPED",
                    error="plate zone is empty",
                )
                outcomes.append({"region_id": region_id, "status": "SKIPPED"})
                continue

            # OCR читает из памяти. Кроп на диск сохраняем для отладки, но не
            # удаляем сразу: удаление/перезапись в горячем цикле лишнее, а файл
            # полезен пару дней для разбора спорных случаев (чистится отдельно).
            started = time.perf_counter()

            zone_image = source_image.crop(
                (
                    int(zone["bbox_x"]),
                    int(zone["bbox_y"]),
                    int(zone["bbox_x"]) + int(zone["bbox_w"]),
                    int(zone["bbox_y"]) + int(zone["bbox_h"]),
                )
            ).convert("RGB")

            plate_crop_path = None
            try:
                from app.billboard.config import CROPS_ROOT

                crops_root = Path(CROPS_ROOT)
                plate_crop_path = crops_root / str(photo_id) / f"plate_{region_id}.jpg"
                plate_crop_path.parent.mkdir(parents=True, exist_ok=True)
                zone_image.save(plate_crop_path, format="JPEG", quality=95)
            except Exception:
                # Кроп для отладки необязателен: OCR всё равно идёт из памяти.
                plate_crop_path = None

            try:
                zone_image = enhance_zone(zone_image, enhance)

                results = read_plate(
                    zone_image,
                    region,
                    variants=variants,
                    backends=backends,
                    strip_max_width=strip_max_width,
                    edge_fraction=edge_fraction,
                    max_candidates=max_candidates,
                )

                # Запасной проход по ВСЕМУ щиту. Обычно номер живёт под
                # билбордом, но он может быть напечатан внутри щита, у краёв,
                # а не под ним. Если полоса под щитом ничего не дала, читаем
                # полный billboard-кроп теми же вариантами; никакие номера из
                # первого прохода при этом не затираются (попадаем сюда только
                # когда номера нет).
                if not any(row.get("number") for row in results):
                    billboard_image = source_image.crop(
                        (
                            int(region["bbox_x"]),
                            int(region["bbox_y"]),
                            int(region["bbox_x"]) + int(region["bbox_w"]),
                            int(region["bbox_y"]) + int(region["bbox_h"]),
                        )
                    ).convert("RGB")
                    try:
                        billboard_image = enhance_zone(billboard_image, enhance)
                        full_results = read_plate(
                            billboard_image,
                            region,
                            variants=variants,
                            backends=backends,
                            strip_max_width=strip_max_width,
                            edge_fraction=edge_fraction,
                            max_candidates=max_candidates,
                        )
                        if any(row.get("number") for row in full_results):
                            results = list(results) + list(full_results)
                    finally:
                        billboard_image.close()

                # Догонка нераспознанных: если основной вариант (обычно strip)
                # ничего не дал, пробуем альтернативный вариант (edges/strip).
                if not any(row.get("number") for row in results):
                    fallback_variants = [
                        v for v in ("edges", "strip") if v not in set(variants)
                    ]
                    if fallback_variants:
                        fallback_results = read_plate(
                            zone_image,
                            region,
                            variants=fallback_variants,
                            backends=backends,
                            strip_max_width=strip_max_width,
                            edge_fraction=edge_fraction,
                            max_candidates=max_candidates,
                        )
                        if not any(row.get("number") for row in fallback_results):
                            billboard_image = source_image.crop(
                                (
                                    int(region["bbox_x"]),
                                    int(region["bbox_y"]),
                                    int(region["bbox_x"]) + int(region["bbox_w"]),
                                    int(region["bbox_y"]) + int(region["bbox_h"]),
                                )
                            ).convert("RGB")
                            try:
                                billboard_image = enhance_zone(billboard_image, enhance)
                                extra = read_plate(
                                    billboard_image,
                                    region,
                                    variants=fallback_variants,
                                    backends=backends,
                                    strip_max_width=strip_max_width,
                                    edge_fraction=edge_fraction,
                                    max_candidates=max_candidates,
                                )
                                if any(row.get("number") for row in extra):
                                    fallback_results = list(fallback_results) + list(extra)
                            finally:
                                billboard_image.close()
                        if any(row.get("number") for row in fallback_results):
                            results = list(results) + list(fallback_results)

                outcome = read_region_result(
                    results, known_plates=known_plates
                )

                if _needs_right_plaque_fallback(outcome, known_plates):
                    raw_zone = source_image.crop(
                        (
                            int(zone["bbox_x"]),
                            int(zone["bbox_y"]),
                            int(zone["bbox_x"]) + int(zone["bbox_w"]),
                            int(zone["bbox_y"]) + int(zone["bbox_h"]),
                        )
                    ).convert("RGB")
                    try:
                        right_results = _read_right_plaque(
                            raw_zone,
                            region,
                            backends=backends,
                            strip_max_width=strip_max_width,
                            edge_fraction=edge_fraction,
                            max_candidates=max_candidates,
                        )
                    finally:
                        raw_zone.close()

                    if right_results:
                        results = list(results) + list(right_results)
                        outcome = read_region_result(
                            results, known_plates=known_plates
                        )

                elapsed = time.perf_counter() - started

                billboard_db.save_plate_result(
                    region_id,
                    status=outcome["status"],
                    number=outcome["number"],
                    suffix=outcome["suffix"],
                    text=outcome["text"],
                    confidence=outcome["confidence"],
                    variants=outcome["variants"],
                    crop_path=str(plate_crop_path) if plate_crop_path is not None else None,
                    model=backends[0].name if backends else None,
                    time_sec=elapsed,
                )
            finally:
                zone_image.close()

            outcomes.append({"region_id": region_id, **outcome})
    finally:
        source_image.close()

    return {"photo_id": photo_id, "status": "DONE", "regions": outcomes}


def _process_photo_single(
    photo_id: str,
    *,
    variants: list[str],
    backends: list,
    strip_max_width: int,
    edge_fraction: float,
    max_candidates: int,
    enhance: str = "auto",
    deep: bool = False,
) -> dict:
    """process_photo + per-photo fail-soft (один битый кадр не валит пачку)."""

    started = time.perf_counter()

    try:
        if deep:
            outcome = process_photo_deep(
                photo_id,
                backends=backends,
                strip_max_width=strip_max_width,
                edge_fraction=edge_fraction,
                max_candidates=max_candidates,
                enhance=enhance,
            )
        else:
            outcome = process_photo(
                photo_id,
                variants=variants,
                backends=backends,
                strip_max_width=strip_max_width,
                edge_fraction=edge_fraction,
                max_candidates=max_candidates,
                enhance=enhance,
            )
    except Exception as exc:  # noqa: BLE001 - OCR не должен ронять прогон
        outcome = {
            "photo_id": photo_id,
            "status": "FAILED",
            "error": redact_absolute_paths(str(exc)),
            "regions": [],
        }

    outcome["elapsed_sec"] = time.perf_counter() - started
    return outcome


def _process_photo_pool(
    photo_id: str,
    *,
    variants: list[str],
    backend_name: str,
    gpu: bool,
    workers: int,
    strip_max_width: int,
    edge_fraction: float,
    max_candidates: int,
    model: str | None = None,
    enhance: str = "auto",
    deep: bool = False,
) -> dict:
    """Задача отдельного CPU-процесса (ProcessPoolExecutor): бэкенды — внутри."""

    backends = _backend_list(backend_name, gpu=gpu, workers=workers, model=model)

    return _process_photo_single(
        photo_id,
        variants=variants,
        backends=backends,
        strip_max_width=strip_max_width,
        edge_fraction=edge_fraction,
        max_candidates=max_candidates,
        enhance=enhance,
        deep=deep,
    )


def _control(closure: Any, done: int, total: int, stage: str) -> None:
    if closure is None:
        return
    try:
        closure(done, total, stage)
    except Exception:  # noqa: BLE001 - пауза/отмена не должны ломать OCR
        raise


def select_photo_ids(
    *,
    mode: str = "off",
    run: dict | None = None,
    address_ids: list[int] | None = None,
) -> list[str]:
    """
    Выбор фото для OCR по режиму.

    * ``off`` — ничего (этап выключен).
    * ``all`` — billboard-фото в окне прогона.
    * ``disputed`` — «спорные» кадры: гибрид уже сменил адрес или уверенность
      ниже порога; поскольку Нумерация идёт после Дино и до Гибрида,
      засчитываем также последний неопределённый вердикт Дино
      (AMBIGUOUS/NO_MATCH, низкий запас dino_margin).
    * ``addresses`` — фото последнего адреса из выбранного пула; без пула —
      пусто.

    Возвращает отсортированный список photo_id; без ``run`` — без окна.
    """

    mode_name = str(mode).lower()

    if mode_name not in {"all", "disputed", "addresses"}:
        return []

    if mode_name == "addresses" and not address_ids:
        # Режим по пулу без выбранных адресов — пусто, а не «всё подряд».
        return []

    where: list[str] = [
        "EXISTS ("
        "  SELECT 1 FROM public.photo_regions AS pr"
        "  WHERE pr.photo_id = p.photo_id AND pr.kind = 'billboard'"
        ")"
    ]
    params: list[Any] = []

    if run is not None:
        manifest = run.get("manifest") or {}
        period: list[str] = []

        # Окно прогона — по дате РЕГИСТРАЦИИ (p.created_at), как в
        # `_cutoff_clause` у остальных стадий, а не по дате съёмки. Иначе
        # новые фото без EXIF (`taken_at IS NULL`, например скриншоты или
        # перекодированные копии) молча выпадали из OCR: COALESCE(...) давал
        # NULL, сравнение — false. Заодно не тянем старый корпус, у которого
        # дата съёмки попала в окно, но зарегистрирован он раньше.
        photo_since = manifest.get("photo_since")
        if photo_since:
            period.append("p.created_at > %s::timestamp")
            params.append(str(photo_since))

        photo_cutoff = manifest.get("photo_cutoff")
        if photo_cutoff:
            period.append("p.created_at <= %s::timestamp")
            params.append(str(photo_cutoff))

        if period:
            where.append(" AND ".join(period))

    if mode_name == "disputed":
        # Гибрид (прошлый прогон) — сменил адрес или уверенность низкая …
        # Берём последний DONE-результат: старый «спорный» прогон не должен
        # тянуть фото в OCR навсегда.
        disputed_hybrid = (
            "EXISTS ("
            "  SELECT 1 FROM public.hybrid_results AS h"
            "  WHERE h.photo_id = p.photo_id AND h.status = 'DONE'"
            "    AND (h.hybrid_changed OR h.hybrid_margin < 0.015)"
            "    AND h.hybrid_run_id = ("
            "      SELECT max(h2.hybrid_run_id) FROM public.hybrid_results AS h2"
            "      WHERE h2.photo_id = p.photo_id AND h2.status = 'DONE'"
            "    )"
            ")"
        )
        # … либо последний Дино-вердикт неопределён. На стадии «Нумерация»
        # (после Дино, до Гибрида) hybrid_results этого прогона ещё нет.
        disputed_dino = (
            "EXISTS ("
            "  SELECT 1 FROM public.dino_runs AS dr"
            "  WHERE dr.photo_id = p.photo_id AND dr.status = 'DONE'"
            "    AND (dr.dino_confidence IN ('AMBIGUOUS', 'NO_MATCH')"
            "         OR dr.dino_margin < 0.015)"
            "    AND dr.run_id = ("
            "      SELECT max(d2.run_id) FROM public.dino_runs AS d2"
            "      WHERE d2.photo_id = p.photo_id AND d2.status = 'DONE'"
            "    )"
            ")"
        )
        where.append(f"({disputed_hybrid} OR {disputed_dino})")
    elif mode_name == "addresses":
        # Адрес может быть известен либо вердиктом Гибрида, либо последним
        # DINO-прогоном: на стадии «Нумерация» (после Дино, до Гибрида)
        # hybrid_results ещё может не быть, а пул адресов уже выбран.
        # Только последний DONE-результат: старый прогон не должен тянуть
        # фото в чужой адресный пул.
        where.append(
            "EXISTS ("
            "  SELECT 1 FROM public.address_fingerprints AS af"
            "  WHERE af.active AND af.address_id = ANY(%s)"
            "    AND ("
            "      EXISTS ("
            "        SELECT 1 FROM public.hybrid_results AS h"
            "        WHERE h.photo_id = p.photo_id AND h.status = 'DONE'"
            "          AND h.hybrid_final_id = af.fingerprint_id"
            "          AND h.hybrid_run_id = ("
            "            SELECT max(h2.hybrid_run_id) FROM public.hybrid_results AS h2"
            "            WHERE h2.photo_id = p.photo_id AND h2.status = 'DONE'"
            "          )"
            "      )"
            "      OR EXISTS ("
            "        SELECT 1 FROM public.dino_runs AS dr"
            "        WHERE dr.photo_id = p.photo_id AND dr.status = 'DONE'"
            "          AND dr.dino_best_id = af.fingerprint_id"
            "          AND dr.run_id = ("
            "            SELECT max(d2.run_id) FROM public.dino_runs AS d2"
            "            WHERE d2.photo_id = p.photo_id AND d2.status = 'DONE'"
            "          )"
            "      )"
            "    )"
            ")"
        )
        params.append(list(address_ids or []))

    where_sql = " WHERE " + " AND ".join(where)

    sql = (
        "SELECT DISTINCT p.photo_id "
        "FROM public.photos AS p "
        "JOIN public.photo_regions AS pr"
        "  ON pr.photo_id = p.photo_id AND pr.kind = 'billboard' "
        f"{where_sql} ORDER BY p.photo_id"
    )

    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(sql, params)

            return [str(row[0]) for row in cur.fetchall()]


def merge_numbering_pool(
    photo_ids: list[str],
    *,
    run: dict | None = None,
    numbering_ids: list[int] | None = None,
) -> list[str]:
    """
    Добавить к выборке фото адресов «только по нумерации».

    Пул нумерации читается независимо от режима этапа: даже при ``off``/``disputed``
    выбранные адреса должны получить номер, иначе номер→адрес-маппинг не сработает.
    """

    if not numbering_ids:
        return photo_ids

    extra = select_photo_ids(
        mode="addresses",
        run=run,
        address_ids=list(numbering_ids),
    )

    return sorted(set(photo_ids) | set(extra))


def select_photos_without_region(run: dict | None = None) -> list[str]:
    """
    Фото окна прогона без billboard-региона — кандидаты deep-скана.

    Основная выборка ``select_photo_ids`` такие фото не берёт (ей нужен
    billboard-регион). К моменту deep-добора детектор для них уже отработал
    (барьер ``_ocr_detect_barrier``), щит не найден; ``process_photo_deep``
    просканирует весь кадр и при найденном номере создаст synthetic-регион.
    """

    where: list[str] = [
        "NOT EXISTS ("
        "  SELECT 1 FROM public.photo_regions AS pr"
        "  WHERE pr.photo_id = p.photo_id AND pr.kind = 'billboard'"
        ")"
    ]
    params: list[Any] = []

    manifest = (run or {}).get("manifest") or {}
    photo_since = manifest.get("photo_since")
    if photo_since:
        where.append("p.created_at > %s::timestamp")
        params.append(str(photo_since))
    photo_cutoff = manifest.get("photo_cutoff")
    if photo_cutoff:
        where.append("p.created_at <= %s::timestamp")
        params.append(str(photo_cutoff))

    sql = (
        "SELECT p.photo_id "
        "FROM public.photos AS p "
        "WHERE " + " AND ".join(where) + " "
        "ORDER BY p.photo_id"
    )

    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(sql, params)
            return [str(row[0]) for row in cur.fetchall()]


def select_new_photos(photo_ids: list[str]) -> list[str]:
    """
    Только фото без успешного результата OCR (без известного DONE-номера).

    Флаг ``scan_only_new``: повторный прогон не трогает уже прочитанные
    таблички, а сканирует только «новые» кадры. Известным считается
    DONE-номер, зарегистрированный в ``address_directory``: шумовой
    незарегистрированный номер (например «127») не должен навсегда
    исключать фото из автоматического перечитывания.
    """

    if not photo_ids:
        return []

    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id
                FROM public.photos AS p
                WHERE p.photo_id = ANY(%s::text[])
                  AND NOT EXISTS (
                      SELECT 1
                      FROM public.photo_regions AS pr
                      JOIN public.address_directory AS ad
                        ON ad.active
                       AND ad.number IS NOT NULL
                       AND btrim(ad.number) = btrim(pr.plate_number)
                      WHERE pr.photo_id = p.photo_id
                        AND pr.kind = 'billboard'
                        AND pr.plate_status = 'DONE'
                        AND pr.plate_number IS NOT NULL
                  )
                """,
                (photo_ids,),
            )
            rows = cur.fetchall()

    found = {str(row[0]) for row in rows}
    return [str(photo_id) for photo_id in photo_ids if str(photo_id) in found]


def filter_photos_without_number(photo_ids: list[str]) -> list[str]:
    """Фото из списка, у которых после основного прохода нет DONE-номера."""

    if not photo_ids:
        return []

    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id
                FROM public.photos AS p
                WHERE p.photo_id = ANY(%s::text[])
                  AND NOT EXISTS (
                      SELECT 1
                      FROM public.photo_regions AS pr
                      WHERE pr.photo_id = p.photo_id
                        AND pr.kind = 'billboard'
                        AND pr.plate_status = 'DONE'
                        AND pr.plate_number IS NOT NULL
                  )
                """,
                (list(photo_ids),),
            )
            rows = cur.fetchall()

    found = {str(row[0]) for row in rows}
    return [str(photo_id) for photo_id in photo_ids if str(photo_id) in found]


def chunk_device(
    device: str, index: int, gpu_ratio: float = 0.5, total: int | None = None
) -> dict:
    """
    Устройство одной пачки.

    `cpu`/`gpu` — всё на одно устройство. `both` — первые `gpu_ratio` пачек на
    GPU, остальные на CPU. `gpu_ratio=0.75` отдаёт 75% на GPU. Если `total`
    не передан, используется простое чередование по `gpu_ratio`.
    """

    if device == "both":
        ratio = max(0.0, min(1.0, float(gpu_ratio or 0.0)))

        if total is not None:
            gpu_count = int(round(max(0, total) * ratio))
            chosen = "gpu" if index < gpu_count else "cpu"
        else:
            # Отдельный вызов без общего числа пачек: старое 50/50.
            chosen = "gpu" if index % 2 == 0 else "cpu"
    elif device in {"cpu", "gpu"}:
        chosen = device
    else:
        chosen = "cpu"

    return {"device": chosen, "gpu": chosen == "gpu"}


def run(
    payload: dict,
    *,
    control: Any = None,
) -> dict:
    """
    OCR_NUMBER job: photo_ids (или выборка по режиму) → номера → БД.

    Возвращает сводку: processed, numbers_found, statuses.
    """

    settings = ocr_config.resolve_settings()
    mode = str(payload.get("mode") or settings.get("mode") or "off")

    photo_ids = [str(photo_id) for photo_id in (payload.get("photo_ids") or [])]

    if not bool(settings.get("enabled")):
        return {
            "photo_id": None,
            "mode": mode,
            "enabled": False,
            "processed": 0,
            "numbers_found": 0,
            "statuses": {},
        }

    if mode == "off" and not photo_ids:
        return {
            "photo_id": None,
            "mode": mode,
            "enabled": False,
            "processed": 0,
            "numbers_found": 0,
            "statuses": {},
        }

    if not photo_ids:
        photo_ids = select_photo_ids(
            mode=mode,
            address_ids=list(payload.get("address_ids") or settings.get("address_ids") or []),
        )

    total = len(photo_ids)
    processed = 0
    numbers_found = 0
    statuses: dict[str, Any] = {}

    variants = [
        str(variant)
        for variant in (
            payload.get("variants") or settings.get("variants") or ["strip", "edges"]
        )
        if str(variant) in VALID_VARIANTS
    ]
    backend_name = str(payload.get("backend") or settings.get("backend") or "qwen")
    if backend_name not in {"qwen", "paddle", "both"}:
        backend_name = "qwen"
    provider_name = str(payload.get("provider") or "").strip().lower() or None
    model_name = (
        str(payload.get("model") or "").strip()
        or (
            ocr_config.resolve_ocr_model()
            if hasattr(ocr_config, "resolve_ocr_model")
            else ""
        )
        or None
    )
    enhance = str(
        payload.get("enhance") or settings.get("enhance") or "auto"
    ).lower()
    if enhance not in {"off", "auto", "always"}:
        enhance = "auto"
    device = str(payload.get("device") or settings.get("device") or "cpu").lower()
    if device == "both":
        # Нумерация — чисто GPU-процесс; CPU+GPU-разделение исключено.
        device = "gpu"
    if device not in {"cpu", "gpu"}:
        device = "cpu"
    gpu = device in {"gpu", "both"}
    workers = int(
        payload.get("workers") or settings.get("workers") or ocr_config.resolve_workers()
    )

    numbering_only = bool(
        payload.get("numbering_only_enabled")
        if payload.get("numbering_only_enabled") is not None
        else settings.get("numbering_only_enabled")
    )
    numbering_ids = [
        int(item)
        for item in (
            payload.get("numbering_only_address_ids")
            or settings.get("numbering_only_address_ids")
            or []
        )
        if str(item).strip().isdigit()
    ]

    strip_max_width = int(payload.get("strip_max_width") or DEFAULT_STRIP_MAX_WIDTH)
    edge_fraction = float(payload.get("edge_fraction") or DEFAULT_EDGE_FRACTION)
    max_candidates = int(payload.get("max_candidates") or DEFAULT_MAX_CANDIDATES)

    # Отдельное задание второго прохода (его ставит стадия OCR после основных
    # job-ов): обрабатываем переданные фото только глубоким сканом.
    deep_only = bool(payload.get("deep_only"))
    # Второй проход после основного: для фото без DONE-номера читаем верхнюю
    # часть всего кадра полосами (нужный щит мог не попасть в детектор).
    # В старых тестовых словарях настройки ключа нет — тогда не включаем.
    deep_retry = (not deep_only) and bool(
        payload.get("deep_scan")
        if payload.get("deep_scan") is not None
        else settings.get("deep_scan")
    )
    progress_label = "ocr_number_deep" if deep_only else "ocr_number"

    # CPU-параллелизм: несколько процессов на CPU. По умолчанию `workers` —
    # половина ядер; 1 — последовательно. GPU-часть (Ollama/Paddle) сама
    # распределяется, процессы не множим. Сопоставление с адресами делает
    # родительский процесс, чтобы override не конфликтовал между воркерами.
    use_cpu_pool = (not gpu) and workers > 1 and len(photo_ids) > 1

    run_started = time.perf_counter()
    mapped = 0

    if use_cpu_pool:
        from concurrent.futures import ProcessPoolExecutor

        outcomes: list[dict] = []

        with ProcessPoolExecutor(max_workers=max(1, workers)) as executor:
            futures = [
                executor.submit(
                    _process_photo_pool,
                    photo_id,
                    variants=variants,
                    backend_name=backend_name,
                    gpu=False,
                    workers=workers,
                    model=model_name,
                    strip_max_width=strip_max_width,
                    edge_fraction=edge_fraction,
                    max_candidates=max_candidates,
                    enhance=enhance,
                    deep=deep_only,
                )
                for photo_id in photo_ids
            ]

            for future in futures:
                try:
                    outcomes.append(future.result())
                except Exception as exc:  # noqa: BLE001 - fail-soft
                    outcomes.append(
                        {"photo_id": None, "status": "FAILED",
                         "error": redact_absolute_paths(str(exc)), "regions": []}
                    )

                processed += 1
                _control(control, processed, total, progress_label)

        # Порядок восстанавливаем по исходному списку для стабильного вывода.
        by_photo = {outcome.get("photo_id"): outcome for outcome in outcomes}
        ordered = [by_photo.get(photo_id, {"photo_id": photo_id, "status": "FAILED", "regions": []})
                   for photo_id in photo_ids]
    else:
        backends = _backend_list(
            backend_name,
            gpu=gpu,
            workers=workers,
            model=model_name,
            provider=provider_name,
        )
        ordered = []

        for photo_id in photo_ids:
            ordered.append(
                _process_photo_single(
                    photo_id,
                    variants=variants,
                    backends=backends,
                    strip_max_width=strip_max_width,
                    edge_fraction=edge_fraction,
                    max_candidates=max_candidates,
                    enhance=enhance,
                    deep=deep_only,
                )
            )
            processed += 1
            _control(control, processed, total, progress_label)

    deep_processed = 0
    deep_total = 0

    if deep_retry:
        try:
            retry_ids = filter_photos_without_number(photo_ids)
        except Exception:  # noqa: BLE001 - без БД-фильтра просто пропускаем добор
            retry_ids = []

        if retry_ids:
            deep_total = len(retry_ids)
            deep_backends = _backend_list(
                backend_name,
                gpu=gpu,
                workers=workers,
                model=model_name,
                provider=provider_name,
            )
            deep_outcomes = []

            for photo_id in retry_ids:
                deep_outcomes.append(
                    _process_photo_single(
                        photo_id,
                        variants=variants,
                        backends=deep_backends,
                        strip_max_width=strip_max_width,
                        edge_fraction=edge_fraction,
                        max_candidates=max_candidates,
                        enhance=enhance,
                        deep=True,
                    )
                )
                deep_processed += 1
                _control(
                    control,
                    processed + deep_processed,
                    total + deep_total,
                    "ocr_number_deep",
                )

            photo_ids = list(photo_ids) + list(retry_ids)
            ordered = list(ordered) + deep_outcomes

    for photo_id, outcome in zip(photo_ids, ordered):
        photo_id = str(outcome.get("photo_id") or photo_id)

        if outcome.get("status") == "DONE" and outcome.get("regions"):
            numbers_found += sum(
                1 for region in outcome.get("regions") if region.get("number")
            )

            # Нумерация без Дино/Гибрида: номер → номер адреса из выбранного
            # пула → ручной override. Существующую правку не трогаем.
            if numbering_only and numbering_ids:
                # Сначала номера, уверенно прочитанные (confidence > 0 и/или
                # правый кроп), затем остальные: шумный read с confidence 0
                # не должен опережать уверенный номер только по порядку
                # региона. Номер вне указанного пула нумерации пропускается.
                def _region_rank(region: dict) -> tuple:
                    confidence = region.get("confidence")
                    try:
                        confidence = float(confidence or 0.0)
                    except (TypeError, ValueError):
                        confidence = 0.0
                    bbox = region.get("bbox") or ()
                    right_edge = 0.0
                    if len(bbox) >= 4:
                        try:
                            right_edge = float(bbox[0]) + float(bbox[2])
                        except (TypeError, ValueError):
                            right_edge = 0.0
                    return (
                        1 if confidence > 0 else 0,
                        confidence,
                        right_edge,
                    )

                region_numbers = {}
                for region in outcome["regions"]:
                    number = region.get("number")
                    if not number:
                        continue
                    key = str(number)
                    rank = _region_rank(region)
                    if key not in region_numbers or rank > region_numbers[key]:
                        region_numbers[key] = rank

                for number in sorted(
                    region_numbers, key=lambda item: region_numbers[item], reverse=True
                ):
                    address_id = billboard_db.map_number_to_address(
                        number, numbering_ids
                    )
                    if address_id is not None and billboard_db.set_numbering_override(
                        photo_id, address_id, plate_number=number
                    ):
                        mapped += 1
                        break

        statuses[photo_id] = {
            "status": outcome.get("status"),
            "error": outcome.get("error"),
        }

    return {
        "photo_id": None,
        "mode": mode,
        "enabled": True,
        "processed": processed,
        "deep_processed": deep_processed,
        "deep_total": deep_total,
        "numbers_found": numbers_found,
        "numbering_mapped": mapped,
        "statuses": statuses,
        "total": total,
        "elapsed_sec": round(time.perf_counter() - run_started, 4),
    }

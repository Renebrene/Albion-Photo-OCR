"""Алгоритм обработки пилонов (сити-формат) отдельным слоем.

Цепочка (см. README.md):
  детект рамки -> тип по aspect -> полоса с номером -> Qwen OCR ->
  номер + директория -> слепки по граням (конструкция/грань) -> LOO-оценка.

Все тяжёлые зависимости (YOLO, Ollama, DINO) переиспользуются из основного
проекта импортами; собственная логика — тонкая и тестируется без моделей.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

# Портретная рамка (h/w) — семейство сити-формата. На пилонах 07,12 аспект
# 1.36-2.33; ландшафтные щиты/призматроны/видеоэкраны заметно ниже 1.
PORTRAIT_ASPECT_MIN = 1.25

_NUMBER_RE = re.compile(r"№\s*(\d{2,6})\s*([A-Za-zА-Яа-я])?")


def classify_family(bbox_w: int, bbox_h: int) -> str:
    """Тип конструкции по аспекту рамки: pylon | flat.

    Метка YOLO для типа не используется (пилоны детектятся то как
    'digital billboard screen', то как 'advertising screen').
    """

    if bbox_w <= 0 or bbox_h <= 0:
        return "flat"
    return "pylon" if bbox_h / bbox_w >= PORTRAIT_ASPECT_MIN else "flat"


def band_box(
    img_w: int,
    img_h: int,
    bbox: tuple[int, int, int, int],
    *,
    top_frac: float = 0.86,
    down_frac: float = 0.04,
    side_frac: float = 0.08,
) -> tuple[int, int, int, int]:
    """Прямоугольник полосы с номером: низ рамы, расширен вниз и по бокам.

    Номер вида «№ 12345 М» белым по чёрному живёт в нижней полосе рамы;
    расширение по бокам страхует от обрезки первых цифр краем bbox
    (наблюдалось на папке 02), вниз — от нижней границы детекта.
    """

    x, y, w, h = bbox
    x0 = max(0, int(x - w * side_frac))
    x1 = min(img_w, int(x + w * (1 + side_frac)))
    y0 = max(0, int(y + h * top_frac))
    y1 = min(img_h, int(y + h * (1 + down_frac)))
    return x0, y0, x1, y1


def extract_number(number_field: str | None, text: str | None) -> str:
    """Номер из ответа Qwen: сначала поле, иначе извлечение «№…» из текста.

    Модель нередко пишет номер с суффиксом одним полем («2194M») или только
    полной строкой («№ 2194M "СкайЛайн" т 320-30-20») — валидатор чистых
    цифр такой ответ отбрасывал, хотя текст прочитан верно.
    """

    if number_field and re.fullmatch(r"\d{2,6}", str(number_field).strip()):
        return str(number_field).strip()
    match = _NUMBER_RE.search(text or "")
    return match.group(1) if match else ""


def extract_suffix(number_field: str | None, text: str | None) -> str:
    match = _NUMBER_RE.search(text or "")
    if match and match.group(2):
        return match.group(2)
    suffix = str(number_field or "")
    return suffix if re.fullmatch(r"[A-Za-zА-Яа-я]", suffix) else ""


def majority_number(reads: list[str]) -> str:
    """Мажоритарный номер по чтениям одной конструкции (пустые отбрасываются)."""

    votes = Counter(n for n in reads if n)
    return votes.most_common(1)[0][0] if votes else ""


def fingerprint_id(number: str, side: str, slot: int) -> str:
    """Имя слепка грани по аналогии с экранами: Pylon<номер>_<сторона><грань>."""

    return f"Pylon{number}_{str(side).upper()}{int(slot)}"


def directory_faces(conn, number: str) -> list[dict]:
    """Строки директории конструкции по номеру (только чтение).

    Один номер разрешения у сити-формата обычно даёт 10 адресов граней
    (A1-A5, B1-B5). conn — соединение с продакшн-БД (только SELECT).
    """

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT address_id, legal_address, format, active
            FROM public.address_directory
            WHERE number = %s
            ORDER BY address_id
            """,
            (number,),
        )
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def bottom_band_luminance(crop) -> float:
    """Средняя яркость нижней полосы кропа (подтверждающий признак пилона)."""

    width, height = crop.size
    strip = crop.crop((0, int(height * 0.9), width, height)).resize((1, 1))
    return float(strip.convert("L").getpixel((0, 0)))

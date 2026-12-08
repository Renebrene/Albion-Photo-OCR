#!/usr/bin/env python
"""
Оценка сортировки без QWEN: насколько автоматика попадает в правильный адрес.

Для большого корпуса, где файлы подписаны названием, похожим на юридический
адрес («40 лет Победы 154 А (10).JPG»), можно проверить **только**
INSPECT → DINO → HYBRID, не тратя время на QWEN: адрес фото даёт гибрид, а
эталон известен из имени файла.

Скрипт только читает и отвечает на вопросы:

- сколько фото распознано верно, сколько отнесено к другому адресу;
- сколько попало в «Требуют проверки» (слабое совпадение или почти равный
  выбор) — это ожидаемая защита, а не ошибка;
- у каких адресов вообще нет активного слепка: такие фото распознать нечем,
  и они не должны считаться ошибкой модели.

    .venv/bin/python scripts/evaluate_sorting.py
    .venv/bin/python scripts/evaluate_sorting.py --folder "/mnt/photos/тест"
    .venv/bin/python scripts/evaluate_sorting.py --json --limit 5000

Правила сопоставления имени файла с адресом: имя нормализуется так же, как в
«Уточнении» (регистр, пробелы, пунктуация, юридические формы, латиница и
кириллица), затем ищется самый длинный адрес, с которого начинается имя файла.
Фото, в имени которого адрес не найден, в оценку не входят — их эталон
неизвестен.
"""

from __future__ import annotations

import argparse
import json
import sys
import re
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api import repository  # noqa: E402
from app.hybrid import config as hybrid_config  # noqa: E402
from app.ingest.database import get_connection  # noqa: E402
from app.refine.logic import _HOMOGLYPHS, skeleton  # noqa: E402

# Имена адресов для читаемого отчёта заполняет load_addresses().
ADDRESS_NAMES: dict[int, str] = {}

# Адреса, у которых есть активный слепок.  При неоднозначном пересечении
# (одна и та же улица с разными сторонами A/B) предпочитаем тот адрес,
# который вообще можно предсказать.
COVERED_ADDRESSES: set[int] = set()

# Точечные соответствия, которые нельзя вывести из названия автоматически.
# Порядок важен: проверяются до обычного префиксного поиска.
_FILENAME_ADDRESS_ALIASES = (
    (("шеболдаева", "риижт"), "Шеболдаева 8"),
    (("королева", "мост"), "Королева возле моста"),
    (("вавилова", "технологический"), "Технологический"),
    # Разби́рение неподписанных имён, подтверждено владельцем 17.11.2026:
    # «Таганрогская ул. 1572, А» — это Таганрогская 157; «на СЖМ» — сторона
    # «А на квадро»; «ленина_ЖД» — Ленина 217 / ЖД; «Комарвоа» — опечатка
    # «Комарова 13»; «левый/правый» при Вагулевского — стороны Стачки /
    # Вагулевского.
    (("таганрогская", "1572"), "Таганрогская 157"),
    # 28.11.2026: «на СЖМ» у Космонавтов 42 — это отдельный экран «на
    # Северный», а не 14-16 А на квадро. Раньше широкий алиас забирал
    # подписи 42/СЖМ у экрана 180 и оставлял его без подписанных кадров.
    (("космонавтов", "42", "сжм"), "Космонавтов 42 А на Северный"),
    (("космонавтов", "14", "16", "сжм"), "Космонавтов 14-16 А на квадро"),
    (("космонавтов", "14а", "16а", "сжм"), "Космонавтов 14-16 А на квадро"),
    (("ленина", "жд"), "Ленина 217 / ЖД"),
    (("комарвоа",), "Комарова 13"),
    (("вагулевского", "левый"), "Вагулевского (левый)"),
    (("вагулевского", "правый"), "Вагулевского (правый)"),
    # 17.11.2026, продолжение: «Космонавтов 14 в центр» и весь «14-16» —
    # это Космонавтов 14а; отдельные позиции стороны выделяются своими
    # словами, поэтому их алиасы стоят раньше общего «14-16». Порядок
    # важен: проверяются до обычного префиксного поиска.
    (("космонавтов", "квадро"), "Космонавтов 14-16 А на квадро"),
    # «14А-16А … в сторону центра» и «14-16 в центр» — это экран 175,
    # а не 14а (173). Без этих алиасов у экрана 175 не оставалось ни одной
    # подписи, хотя слепок и подписанные кадры есть.
    (("космонавтов", "14а", "16а", "центра"), "Космонавтов 14-16 Б в центр"),
    (("космонавтов", "14", "16", "центр"), "Космонавтов 14-16 Б в центр"),
    (("космонавтов", "14", "16"), "Космонавтов 14а"),
    (("космонавтов", "14", "центр"), "Космонавтов 14а"),
    (("космонавтов", "42", "центр"), "Космонавтов 42 Б в центр"),
    # 28.11.2026: «Комарова Добровольского А» — это «Ком./Добр. Поз. 3»;
    # сторона в имени файла обязательна, иначе сюда попала бы и Б-сторона.
    (("комарова", "добровольского"), "Ком./Добр. Поз. 3", "a"),
    # 06.12.2026: B-записи «Комарова 13 В- Космонавтов, B» и
    # «Шолохова пр-кт 127/1, B» оказались ошибкой называния и слиты в A.
    # Для Шолоховой «пр-кт» и «/1» в имени файла не дают префиксного
    # совпадения с «Шолохова 127», поэтому сопоставление точечное.
    (("комарова", "13"), "Комарова 13"),
    (("шолохова", "127"), "Шолохова 127"),
)
ALIAS_ADDRESS_IDS: dict[tuple[str, ...], int] = {}

_SIDE_RE = re.compile(
    r"(?:^|[\s,./\-])([abаб])(?=\s|$|[\(\*])",
    re.IGNORECASE,
)


def _side(value: object) -> str | None:
    """Сторона A/B, если она явно указана отдельной буквой."""

    text = str(value or "").lower().replace("ё", "е")
    matches = _SIDE_RE.findall(text)
    if not matches:
        return None
    side = matches[-1]
    return {"а": "a", "б": "b"}.get(side, side)


def _alias_match(
    filename: str,
    addresses: list[tuple[int, str]],
) -> int | None:
    known = {address_id for address_id, _normalized in addresses}
    file_tokens = set(_address_tokens(filename))

    for entry in _FILENAME_ADDRESS_ALIASES:
        tokens, _name = entry[0], entry[1]
        # Третий элемент — ожидаемая сторона A/B: позволяет развести
        # «Комарова Добровольского А» и «… Б» при одном наборе слов.
        expected_side = entry[2] if len(entry) > 2 else None

        address_id = ALIAS_ADDRESS_IDS.get(tokens)
        if address_id is None or address_id not in known:
            continue
        if expected_side and _side(filename) != expected_side:
            continue
        if all(token in file_tokens for token in tokens):
            return address_id

    return None

# Служебные слова, которые не помогают отличить один адрес от другого.
_ADDRESS_STOPWORDS = {
    "ул",
    "улица",
    "пр",
    "пркт",
    "проспект",
    "кт",
    "пл",
    "площадь",
    "пер",
    "переулок",
    "д",
    "дом",
    "стр",
    "корп",
    "к",
    "на",
    "и",
    "в",
    "во",
    "литер",
}

_ADDRESS_TOKEN_RE = re.compile(r"[a-zа-я0-9]+")


def _address_tokens(value: object) -> list[str]:
    """Значимые слова адреса/имени файла без служебных сокращений."""

    text = str(value or "").lower().replace("ё", "е").translate(_HOMOGLYPHS)
    return [
        word
        for word in _ADDRESS_TOKEN_RE.findall(text)
        if len(word) >= 2 and word not in _ADDRESS_STOPWORDS
    ]


# Латиница в токенах адреса («ул. 1572») и расширения файлов не помогают
# сопоставлять улицы: числа есть не в каждом имени файла, расширение — вообще
# не часть адреса. Пересечения улиц сравниваются без них.
_FILE_EXTENSION_TOKENS = {"jpg", "jpeg", "png", "webp", "tif", "tiff", "bmp"}


def _street_tokens(tokens: list[str]) -> set[str]:
    """Токены-улицы: без чисел (номеров домов) и расширений файлов."""

    return {
        token
        for token in tokens
        if not token.isdigit() and token not in _FILE_EXTENSION_TOKENS
    }


def _intersection_match(
    filename: str,
    addresses: list[tuple[int, str]],
) -> int | None:
    """Сопоставление пересечений улиц без учёта порядка слов.

    «Вавилова ул. - Дачная ул.» должно находить адрес «Дачная / Вавилова»,
    а «Стачки пр-кт - Зорге ул.» — «Зорге / Стачки».  Обычный префиксный
    поиск этого не умеет: части адреса идут в другом порядке.
    """

    file_tokens = _address_tokens(filename)
    if len(file_tokens) < 2:
        return None
    # Числа и расширение не участвуют: в адресе может быть номер дома,
    # которого нет в имени файла («Ашхабадский / Ленина 44»), а в имени —
    # индекс копии или «.JPG», которых нет в адресе.
    file_set = _street_tokens(file_tokens)
    file_side = _side(filename)

    matches: list[tuple[tuple[int, int, int, int, int], int]] = []

    for address_id, normalized in addresses:
        raw = ADDRESS_NAMES.get(address_id) or ""
        address_tokens = _address_tokens(raw) or _address_tokens(normalized)
        address_set = _street_tokens(address_tokens)
        if len(address_set) < 1:
            continue

        if file_set <= address_set or address_set <= file_set:
            matched = len(file_set & address_set)
            # «Пересечение» требует минимум две общих улицы: одиночная улица
            # без номера не отличает адреса одной улицы — это работа
            # префиксного поиска, а не угадывание.
            if matched < 2:
                continue
            address_side = _side(raw or normalized)
            if file_side and address_side:
                side_score = 2 if file_side == address_side else 0
            else:
                side_score = 1
            matches.append(
                (
                    (
                        matched,
                        int(address_id in COVERED_ADDRESSES),
                        side_score,
                        len(address_set),
                        len(normalized),
                    ),
                    address_id,
                )
            )

    if not matches:
        return None

    matches.sort(reverse=True)

    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return None

    return matches[0][1]


def load_addresses() -> list[tuple[int, str]]:
    """Активные адреса: (address_id, нормализованное имя)."""

    global COVERED_ADDRESSES

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT address_id, simple_address, legal_address
                FROM public.address_directory
                WHERE active
                """
            )
            rows = cur.fetchall()

    result = []

    for address_id, simple, legal in rows:
        name = skeleton(simple or legal or "")

        if name:
            result.append((int(address_id), name))

        ADDRESS_NAMES[int(address_id)] = (simple or legal or "").strip()

    ALIAS_ADDRESS_IDS.clear()
    by_name = {
        display.strip().lower(): address_id
        for address_id, display in ADDRESS_NAMES.items()
    }
    for entry in _FILENAME_ADDRESS_ALIASES:
        tokens, name = entry[0], entry[1]
        address_id = by_name.get(name.strip().lower())
        if address_id is not None:
            ALIAS_ADDRESS_IDS[tokens] = address_id

    try:
        COVERED_ADDRESSES = set(fingerprint_addresses().values())
    except Exception:  # noqa: BLE001 - evaluation can run without DB fingerprints
        COVERED_ADDRESSES = set()

    return result


def _prefix_candidates(
    name: str,
    addresses: list[tuple[int, str]],
) -> list[tuple[int, int]]:
    """Префиксные совпадения: [(длина совпавшей части, address_id)]."""

    candidates: list[tuple[int, int]] = []

    for address_id, normalized in addresses:
        if not normalized or len(normalized) < 4:
            continue

        if name.startswith(normalized):
            candidates.append((len(normalized), address_id))
        elif normalized.startswith(name) and len(name) >= 5:
            candidates.append((len(name), address_id))

    return candidates


def expected_address(filename: str, addresses: list[tuple[int, str]]) -> int | None:
    """
    Адрес по имени файла: самый длинный однозначный вариант.

    Имена бывают сокращёнными: «буденновский (1).JPG» при адресе
    «Буденновский / Нансена», «Комарова13_11.JPG» при «Комарова 13».
    Поэтому имя и адрес сравниваются в обе стороны, но короткая сторона
    должна быть не короче 5 символов, а при двух равных вариантах адрес не
    угадывается — фото просто не входит в оценку.
    """

    # «буденновский (1)», «Комарова13_11», «Зорге46_02»: хвостовой номер —
    # это индекс копии, а не часть адреса.
    stem = re.sub(r"[\s_\-]*\(?\d{1,4}\)?$", "", Path(filename).stem)
    name = skeleton(stem or Path(filename).stem)

    if len(name) < 4:
        return None

    alias = _alias_match(filename, addresses)
    if alias is not None:
        return alias

    candidates = _prefix_candidates(name, addresses)

    if not candidates:
        # «Сальский 31 А», «Ленина 125 А»: конечная одиночная буква — это
        # сторона съёмки, а не часть номера дома. Повторяем поиск без неё.
        stripped = re.sub(r"[абab]$", "", name)
        if stripped != name and len(stripped) >= 5:
            candidates = _prefix_candidates(stripped, addresses)

    if candidates:
        candidates.sort(reverse=True)

        if not (
            len(candidates) > 1
            and candidates[0][0] == candidates[1][0]
        ):
            return candidates[0][1]

    # Префиксный поиск не сработал: пробуем пересечение улиц в любом порядке.
    return _intersection_match(filename, addresses)


def load_photos(
    folder: str | None,
    limit: int | None,
    low_score: float | None = None,
    min_margin: float | None = None,
):
    address_sql = repository._address_sql("p", low_score, min_margin)
    margin_sql = repository._latest_margin_sql("p")
    confidence_sql = repository._latest_confidence_sql("p")

    where = "TRUE"
    params: list[object] = []

    if folder:
        where = "p.source_path LIKE %s"
        params.append(f"{folder.rstrip('/')}%")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT p.photo_id, p.filename,
                       {address_sql} AS fingerprint,
                       {margin_sql} AS margin,
                       {confidence_sql} AS confidence
                FROM public.photos AS p
                WHERE {where}
                ORDER BY p.photo_id
                """ + ("LIMIT %s" if limit else ""),
                params + ([limit] if limit else []),
            )
            return cur.fetchall()


def fingerprint_addresses() -> dict[str, int]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT af.fingerprint_id, af.address_id
                FROM public.address_fingerprints AS af
                JOIN public.fingerprints AS f
                  ON f.fingerprint_id = af.fingerprint_id AND f.active
                WHERE af.active
                """
            )
            return {row[0]: int(row[1]) for row in cur.fetchall()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Оценить сортировку без QWEN")
    parser.add_argument("--folder", default=None, help="только фото из этой папки")
    parser.add_argument("--limit", type=int, default=0, help="не больше N фото")
    parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    parser.add_argument(
        "--show", type=int, default=10, help="сколько ошибок показать (по умолчанию 10)"
    )
    parser.add_argument(
        "--low-score", type=float, default=None,
        help="оценить при таком пороге сходства (по умолчанию — из настроек)",
    )
    parser.add_argument(
        "--min-margin", type=float, default=None,
        help="оценить при таком пороге отрыва (по умолчанию — из настроек)",
    )
    args = parser.parse_args(argv)

    addresses = load_addresses()
    fp_to_address = fingerprint_addresses()
    photos = load_photos(
        args.folder, args.limit or None, args.low_score, args.min_margin
    )

    low = hybrid_config.low_score() if args.low_score is None else args.low_score
    margin = hybrid_config.min_margin() if args.min_margin is None else args.min_margin

    stats = defaultdict(int)
    wrong_samples: list[dict] = []
    labelled_addresses: set[int] = set()

    for photo_id, filename, fingerprint, photo_margin, confidence in photos:
        expected = expected_address(filename, addresses)

        if expected is None:
            stats["no_label"] += 1
            continue

        stats["labelled"] += 1
        labelled_addresses.add(expected)

        if fingerprint is None:
            # Адреса нет: либо слабое совпадение, либо нет вердикта — фото
            # ждёт проверки, а не отнесено неверно.
            if confidence is not None or photo_margin is not None:
                stats["review"] += 1
            else:
                stats["no_verdict"] += 1
            continue

        predicted = fp_to_address.get(fingerprint)

        if predicted is None:
            stats["unmapped_fingerprint"] += 1
            continue

        if predicted == expected:
            stats["correct"] += 1
        else:
            stats["wrong"] += 1
            if len(wrong_samples) < args.show:
                wrong_samples.append(
                    {
                        "photo_id": photo_id,
                        "filename": filename,
                        "expected_address": expected,
                        "expected_name": ADDRESS_NAMES.get(expected, ""),
                        "predicted_address": predicted,
                        "predicted_name": ADDRESS_NAMES.get(predicted, ""),
                        "confidence": round(float(confidence), 3) if confidence is not None else None,
                        "margin": round(float(photo_margin), 5) if photo_margin is not None else None,
                    }
                )

    # Адреса из эталона, у которых нет активного слепка: их распознать нечем,
    # и ошибкой модели это не является.
    covered = set(fp_to_address.values())
    uncovered = sorted(labelled_addresses - covered)

    report = {
        "low_score": low,
        "min_margin": margin,
        "photos": len(photos),
        "labelled": stats["labelled"],
        "correct": stats["correct"],
        "wrong": stats["wrong"],
        "review": stats["review"],
        "no_verdict": stats["no_verdict"],
        "unmapped_fingerprint": stats["unmapped_fingerprint"],
        "no_label": stats["no_label"],
        "accuracy": (
            round(stats["correct"] / stats["labelled"], 4) if stats["labelled"] else None
        ),
        "addresses_with_fingerprint": len(covered),
        "wrong_samples": wrong_samples,
        "uncovered_addresses": uncovered,
        "uncovered_names": [ADDRESS_NAMES.get(item, "") for item in uncovered],
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"фото в выборке: {len(photos)}")
    print(f"  с известным адресом по имени файла: {stats['labelled']}")
    print(f"    верно:              {stats['correct']}")
    print(f"    другой адрес:       {stats['wrong']}")
    print(f"    в «Требуют проверки»: {stats['review']}  (слабое совпадение)")
    print(f"    без вердикта:       {stats['no_verdict']}")
    print(f"    слепок без адреса:  {stats['unmapped_fingerprint']}")
    print(f"  без адреса в имени:   {stats['no_label']}")
    if report["accuracy"] is not None:
        print(f"\nточность среди распознанных в адрес: {100 * report['accuracy']:.1f} %")
    print(f"пороги: сходство ≥ {low}, отрыв ≥ {margin}")

    if uncovered:
        print(f"\nадресов из эталона без активного слепка: {len(uncovered)}")
        for address_id in uncovered[:10]:
            print(f"  {address_id}: {ADDRESS_NAMES.get(address_id, '')}")

    if wrong_samples:
        print("\nошибки:")
        for sample in wrong_samples:
            print(
                f"  {sample['filename']}: ожидался «{sample['expected_name']}», "
                f"получен «{sample['predicted_name']}» "
                f"(сходство {sample['confidence']}, отрыв {sample['margin']})"
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

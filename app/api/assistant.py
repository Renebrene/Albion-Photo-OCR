"""
AI photo report: "Собери фотоотчет …" in the search bar.

Dry-run for now: the trigger phrase is detected deterministically, the local
QWEN model fills a strict JSON plan (client / period / …), and the ordinary
photo search collects the matches. Nothing is zipped and nothing is written:
the job result is the plan plus the found photo ids.

The model only plans. Search, date arithmetic and (later) the archive are
plain Python, so even a small QWEN (2B/4B) is enough: a malformed plan falls
back to the period parser and the raw query.

Inference happens in the worker (job_type AI_REPORT), never inside an HTTP
request handler.
"""

from __future__ import annotations

import calendar
import re
from datetime import date

from app.qwen.processor import chat_text

# Page size for cursor pagination while collecting every match (same universe
# as the grid: recognised photos only).
PAGE_SIZE = 1000
MAX_TOTAL = 100_000

# Ключевая фраза ИИ-режима: «Собери (мне) фотоотчет …».
_TRIGGER_RE = re.compile(
    r"\bсобер\w*\b.*\bфотоотч[её]т\b", re.IGNORECASE | re.DOTALL
)

_MONTH_RE = re.compile(
    r"\b(январ[ья]?|феврал[ья]?|март[а]?|апрел[ья]?|ма[йя]|июн[ья]?|"
    r"июл[ья]?|август[а]?|сентябр[ья]?|октябр[ья]?|ноябр[ья]?|декабр[ья]?)\b",
    re.IGNORECASE,
)

# Порядок важен: «март» раньше «ма», иначе «март» стал бы маем.
_MONTH_STEMS: tuple[tuple[str, int], ...] = (
    ("январ", 1),
    ("феврал", 2),
    ("март", 3),
    ("апрел", 4),
    ("май", 5),
    ("мая", 5),
    ("июн", 6),
    ("июл", 7),
    ("август", 8),
    ("сентя", 9),
    ("октя", 10),
    ("нояб", 11),
    ("декаб", 12),
)

_FILTER_KEYS = ("q", "client", "brand", "tag", "category", "address")
_ACTIONS = ("photo_report", "similar_report", "plain_search")

# Слова, не различающие название при сравнении (как в подсказках фронтенда).
_STOP_TOKENS = frozenset(
    {"и", "а", "но", "или", "and", "or", "the", "a", "an", "of"}
)


def _term_key(value: str) -> str:
    """Нормализованный ключ названия: регистр, ё, пунктуация, союзы, буквы."""

    text = str(value or "").lower().replace("ё", "е")
    kept: list[str] = []

    # Одиночная буква-слово («Мегафон M») — шум. Но буква в дефисном
    # составе значима: «Мегафон-М» и «Мегафон» — разные названия.
    for word in text.split():
        tokens = re.findall(r"[a-zа-я0-9]+", word)
        if not tokens:
            continue
        has_inner_dash = any(ch in word for ch in "-–—")
        lone_letter = (
            len(tokens) == 1 and len(tokens[0]) == 1 and tokens[0].isalpha()
        )

        if lone_letter and not has_inner_dash:
            continue

        for token in tokens:
            if token in _STOP_TOKENS:
                continue
            kept.append(token)

    if kept:
        return " ".join(kept)

    return " ".join(re.findall(r"[a-zа-я0-9]+", text))


def _literal_key(value: str) -> tuple[str, ...]:
    """Все слова названия без пунктуации — для значимых одиночных букв."""

    text = str(value or "").lower().replace("ё", "е")

    return tuple(re.findall(r"[a-zа-я0-9]+", text))


def _dash_letters(value: str) -> set[str]:
    """Одиночные буквы внутри дефисных слов («-М», «-S»)."""

    text = str(value or "").lower().replace("ё", "е")
    letters: set[str] = set()

    for word in text.split():
        if not any(ch in word for ch in "-–—"):
            continue
        for token in re.findall(r"[a-zа-я0-9]+", word):
            if len(token) == 1 and token not in _STOP_TOKENS:
                letters.add(token)

    return letters


def _resolve_term(term: str) -> str:
    """
    Поднять опечатку к частому написанию: «вкусно и точно» → «Вкусно – и точка».

    Похожесть даёт список кандидатов (`repository.suggest_terms`), но
    решает частота: среди достаточно похожих вариантов побеждает самый
    частый. Единичная опечатка «Вкусно и Точно» не должна перекрыть бренд
    «Вкусно – и точка» со 114 фото.

    Сравнение идёт без пробелов («би лайн» ≈ «Билайн»), но с защитой
    значимых деталей: цифры и дефисные буквы должны совпадать, а если
    запрос начинается с отдельной буквы-слова («т банк»), выбирается
    кандидат, который её сохраняет («Т БАНК», а не «банк»).
    """

    from difflib import SequenceMatcher

    from app.api import repository

    try:
        items = repository.suggest_terms(str(term), limit=10)
    except Exception:  # noqa: BLE001 - уточнение не должно ломать отчёт
        return term

    if not items:
        return term

    target_key = _term_key(term)
    target_compact = target_key.replace(" ", "")
    target_tokens = set(target_key.split())
    literal_tokens = set(_literal_key(term))
    dropped_lone = {
        token
        for token in literal_tokens
        if len(token) == 1
        and token.isalpha()
        and token not in _STOP_TOKENS
        and token not in target_tokens
    }
    required_letters = _dash_letters(term)
    target_digits = {token for token in target_tokens if token.isdigit()}

    prepared: list[tuple[float, int, str, set[str]]] = []

    for item in items:
        candidate = str(item.get("value") or "")
        if not candidate:
            continue

        candidate_literal = set(_literal_key(candidate))
        candidate_key = _term_key(candidate)
        candidate_tokens = set(candidate_key.split())

        # Цифры значимы: «ТВ-канал 1» не должен становиться «ТВ-канал 5».
        if target_digits != {
            token for token in candidate_tokens if token.isdigit()
        }:
            continue

        # Дефисная одиночная буква значима в обе стороны: «Мегафон-М» ≠
        # «Мегафон», и общей запрос не должен уходить в модель с буквой.
        if not required_letters <= candidate_literal:
            continue

        if not _dash_letters(candidate) <= literal_tokens:
            continue

        ratio = SequenceMatcher(
            None, target_compact, candidate_key.replace(" ", "")
        ).ratio()
        prepared.append(
            (ratio, int(item.get("uses") or 0), candidate, candidate_literal)
        )

    # «Мегафон M» без дефиса — шумовая буква: сливаем с «МегаФон», если
    # поблизости нет кандидата, который её сохраняет. «т банк» находит
    # «Т БАНК» и не проваливается в общий тег «банк».
    if dropped_lone:
        preserving = [
            entry for entry in prepared if dropped_lone <= entry[3]
        ]

        if preserving:
            prepared = preserving

    # Слишком далёкие кандидаты не рассматриваются («би лайн» и «Биг Ланч»),
    # а редкая почти-опечатка не должна подменять запрос: для одноразовых
    # строк нужна почти точная похожесть.
    eligible = [
        entry
        for entry in prepared
        if entry[0] >= 0.8 and not (entry[1] < 2 and entry[0] < 0.95)
    ]

    if not eligible or max(entry[0] for entry in eligible) < 0.85:
        return term

    # Достаточно похожие: дальше решает частота, похожесть — тай-брейк.
    return max(eligible, key=lambda entry: (entry[1], entry[0]))[2]

PROMPT = (
    "Ты планировщик фотоотчёта по базе фотографий вывесок. Сегодня {today}. "
    "Преобразуй запрос в СТРОГИЙ JSON без пояснений: "
    '{{"action": "photo_report"|"similar_report"|"plain_search", '
    '"q": str|null, "client": str|null, "brand": str|null, '
    '"category": str|null, "address": str|null, '
    '"date_from": "YYYY-MM-DD"|null, "date_to": "YYYY-MM-DD"|null}}. '
    "Правила: название клиента на вывеске («яндекс лавка», «магнит») → client; "
    "улица и дом → address; тег/категория на фото → tag; "
    "«за декабрь» → первый и последний день ближайшего прошедшего декабря; "
    "«за 2025 год» → 2025-01-01..2025-12-31; "
    "похожие на приложенный файл → action similar_report. "
    "Заполняй только то, что явно следует из запроса, остальное null."
)


def is_report_query(query: str) -> bool:
    """The phrase that switches the search bar into the AI report mode."""

    return bool(_TRIGGER_RE.search(str(query or "")))


def _month_number(word: str) -> int | None:
    value = str(word or "").casefold()

    for stem, number in _MONTH_STEMS:
        if value.startswith(stem):
            return number

    return None


def _parse_period(query: str, today: date | None = None) -> tuple[str | None, str | None]:
    """
    Первый и последний день месяца, названного в запросе.

    Год: явный из запроса («декабрь 2025»), иначе ближайший прошедший месяц:
    если номер месяца больше текущего, берётся прошлый год («январь» в
    декабре 2026 → январь 2026), иначе текущий.
    """

    today = today or date.today()
    match = _MONTH_RE.search(str(query or ""))

    if match is None:
        return None, None

    month = _month_number(match.group(1))

    if month is None:
        return None, None

    year_match = re.search(r"\b(20\d{2})\b", str(query or ""))

    if year_match:
        year = int(year_match.group(1))
    else:
        # Ближайший прошедший месяц: в декабре 2026 «январь» — это январь
        # 2026, а «декабрь» — текущий декабрь 2026.
        year = today.year if month <= today.month else today.year - 1

    last_day = calendar.monthrange(year, month)[1]

    return (
        f"{year:04d}-{month:02d}-01",
        f"{year:04d}-{month:02d}-{last_day:02d}",
    )


def _clean_date(value) -> str | None:
    text = str(value or "").strip()

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None

    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _normalize_plan(
    data: dict, query: str, today: date | None = None
) -> dict:
    """Validate the model output and fill the period from the text."""

    if not isinstance(data, dict):
        data = {}

    today = today or date.today()

    action = str(data.get("action") or "").strip()

    if action not in _ACTIONS:
        action = "photo_report" if is_report_query(query) else "plain_search"

    plan: dict = {"action": action}

    for key in _FILTER_KEYS:
        value = data.get(key)

        if isinstance(value, str):
            value = value.strip()

        plan[key] = value or None

    date_from = _clean_date(data.get("date_from"))
    date_to = _clean_date(data.get("date_to"))

    if not date_from or not date_to:
        period_from, period_to = _parse_period(query, today)
        date_from = date_from or period_from
        date_to = date_to or period_to

    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from

    # Месяц, который ещё не наступил, относится к прошлому году: отчёт
    # «за январь» в декабре 2026 ищет январь 2026, а не пустой 2027.
    if date_from and date.fromisoformat(date_from) > today:
        try:
            shifted_from = date.fromisoformat(date_from).replace(
                year=date.fromisoformat(date_from).year - 1
            )
            shifted_to = (
                date.fromisoformat(date_to).replace(
                    year=date.fromisoformat(date_to).year - 1
                )
                if date_to
                else None
            )
        except ValueError:
            pass
        else:
            date_from = shifted_from.isoformat()
            date_to = shifted_to.isoformat() if shifted_to else None

    plan["date_from"] = date_from
    plan["date_to"] = date_to

    return plan


def build_plan(query: str, today: date | None = None) -> dict:
    """Ask the local QWEN to turn the phrase into the report plan."""

    from app.api.nl_search import _extract_json

    today = today or date.today()
    content = chat_text(
        f"{PROMPT.format(today=today.isoformat())}\n\nЗапрос: {query}"
    )

    try:
        data = _extract_json(content)
    except ValueError:
        data = {}

    return _normalize_plan(data, query, today)


def _filter_ids_by_period(
    photo_ids: list[str], date_from: str | None, date_to: str | None
) -> list[str]:
    """Keep only *photo_ids* shot inside the period (same universe as the grid)."""

    if not photo_ids or not (date_from or date_to):
        return list(photo_ids)

    from app.api import repository

    seen: dict[str, None] = {}
    cursor = None

    while True:
        items, next_cursor = repository.list_photos(
            limit=PAGE_SIZE,
            cursor=cursor,
            ids=list(photo_ids),
            date_from=date_from,
            date_to=date_to,
            date_mode="capture",
            recognized_only=True,
        )

        for item in items:
            seen.setdefault(item.photo_id, None)

        if next_cursor is None:
            break

        cursor = next_cursor

    return list(seen)


def run(
    query: str | None = None,
    *,
    media_path: str | None = None,
    client: str | None = None,
    brand: str | None = None,
    tag: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    dry_run: bool = True,
    progress=None,
) -> dict:
    """
    Plan the report and collect the matching photos.

    Two entry points:

    * ``query`` — the text phrase; the model plans client/period and the
      ordinary photo search runs;
    * ``media_path`` — an uploaded photo/video: the similar search runs first
      (``app/api/media_search.py``), then its matches are kept to the period
      taken from the grid's date filter.

    Dry-run (the only mode for now) returns
    ``{"mode", "plan", "photo_ids", "count", "truncated"}`` and builds no
    archive. ``progress(done, total, stage)`` is the worker's job control:
    it reports the stage and notices a cancellation.
    """

    from app.api import repository

    if not dry_run:
        raise ValueError("zip report is not implemented yet")

    if media_path:
        from app.api import media_search

        media = media_search.run(str(media_path), progress=progress)
        matched = [str(pid) for pid in media.get("photo_ids") or []]
        ids = _filter_ids_by_period(matched, date_from, date_to)

        return {
            "mode": "dry_run",
            "plan": {
                "action": "similar_report",
                "q": None,
                "client": None,
                "brand": None,
                "category": None,
                "address": None,
                "date_from": date_from,
                "date_to": date_to,
            },
            "qwen": media.get("qwen"),
            "photo_ids": ids,
            "count": len(ids),
            "truncated": bool(media.get("truncated")),
        }

    if progress:
        progress(0, 2, "план")

    plan = build_plan(str(query or ""))

    # Уточнение из окна отчёта: клиент/бренд/тег перекрывают план модели
    # (это явный выбор пользователя). Даты фильтра грида — только запасной
    # вариант: период, названный во фразе, важнее.
    if client:
        plan["client"] = client
    if brand:
        plan["brand"] = brand
    if tag:
        plan["tag"] = tag
    if date_from and not plan.get("date_from"):
        plan["date_from"] = date_from
    if date_to and not plan.get("date_to"):
        plan["date_to"] = date_to

    if progress:
        progress(1, 2, "поиск")

    terms = [
        _resolve_term(str(plan[key]))
        for key in _FILTER_KEYS
        if plan.get(key)
    ]

    # Отчёт «за декабрь» без клиента/бренда — это все распознанные фото
    # периода, а не поиск служебной фразы «собери фотоотчет за декабрь»
    # (такой запрос не совпадает ни с одним полем и давал 0 фото).
    # Если фильтров нет вообще, отчёт тоже показывает всю базу.
    search_terms: list[str | None] = terms if terms else [None]

    seen: dict[str, None] = {}
    truncated = False

    for term in search_terms:
        cursor = None

        while True:
            items, next_cursor = repository.list_photos(
                limit=PAGE_SIZE,
                cursor=cursor,
                query=term,
                date_from=plan.get("date_from"),
                date_to=plan.get("date_to"),
                date_mode="capture",
                recognized_only=True,
            )

            for item in items:
                seen.setdefault(item.photo_id, None)

                if len(seen) >= MAX_TOTAL:
                    truncated = True
                    break

            if len(seen) >= MAX_TOTAL or next_cursor is None:
                break

            cursor = next_cursor

    if progress:
        progress(2, 2, "готово")

    return {
        "mode": "dry_run",
        "plan": plan,
        "photo_ids": list(seen),
        "count": len(seen),
        "truncated": truncated,
    }

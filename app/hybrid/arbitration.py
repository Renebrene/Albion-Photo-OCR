"""
Этап «Арбитраж»: финальный вердикт по адресу после сочетания данных
HYBRID (Дино/Гибрид) и OCR-номера таблички.

Роль этапа — дать окончательное решение по каждому фото, учитывая всё:
приоритет номера таблички над вердиктом Гибрида, контекст серии и
«сырой» финальный выбор самого Гибрида.

Этап не делает новых прогонов: он читает уже готовые verdict'ы HYBRID
(``hybrid_results``) плюс номера, записанные OCR (``photo_plate`` через
``HybridWorkItem``), и проставляет финальный адрес.

Приоритет (правило, закреплённое аудитом 07.12.2026):

1. Номер таблички однозначно закреплён за владельцами и его слепок есть
   среди кандидатов Гибрида → финальный адрес = лучший слепок владельца
   (DINO уже мог выбрать сторону среди владельцев).
2. Номер закреплён за владельцами, но Гибрид выбрал чужой слепок → финальный
   адрес = лучший слепок владельца (номер переопределяет вердикт).
3. Номер не прочитан (нет владельцев) → финальный адрес = вердикт Гибрида,
   при наличии серии — подтверждение серии.
"""

from __future__ import annotations

from typing import Any

from app.hybrid.database import (
    HybridWorkItem,
    get_run_items,
)
from app.ingest.database import get_connection


FINAL_SOURCE_PLATE = "plate"
FINAL_SOURCE_HYBRID = "hybrid"
FINAL_SOURCE_SERIES = "series"
FINAL_SOURCE_NONE = "none"


def _candidate_scores(item: HybridWorkItem) -> dict[str, float]:
    scores: dict[str, float] = {}

    for candidate in item.candidates or []:
        candidate_id = candidate.get("id")
        if candidate_id is None:
            continue
        scores[str(candidate_id)] = float(candidate.get("score") or 0.0)

    return scores


def series_diagnostic(
    items: list[HybridWorkItem],
    finals: dict[str, str | None],
) -> dict[str, dict[str, Any]]:
    """
    Попутные проверки по сериям для арбитража.

    Сначала порядок смотрим так: **номер таблички + соседи** — если номер,
    адреса соседних кадров укладываются в устойчивую серию без сбоев, это плюс.
    Отдельно проверяем результаты Гибрида — серию адресов: она должна совпадать
    с консенсусом серии.

    Возвращает per-photo:

    * ``series_fp`` — победитель консенсуса серии (или None);
    * ``hybrid_series_match`` — verdict Гибрида совпадает с консенсусом;
    * ``series_clean`` — в серии нет расходящихся вердиктов;
    * ``plate_series_fit`` — номер + соседи в устойчивой серии, без сбоев;
    * ``plate_series_checked`` — для фото есть устойчивая платовая серия;
    * ``plate_series_conflict`` — прочитанный номер противоречит устойчивой
      серии соседей;
    * ``plate_series_number`` — мажоритарный номер в серии.
    """

    from collections import Counter
    from dataclasses import replace

    from app.hybrid import series as series_mod

    empty: dict[str, Any] = {
        "series_fp": None,
        "hybrid_series_match": None,
        "series_clean": None,
        "plate_series_fit": None,
        "plate_series_checked": None,
        "plate_series_conflict": None,
        "plate_series_number": None,
    }

    diagnostic: dict[str, dict[str, Any]] = {
        str(item.photo_id): dict(empty) for item in items
    }

    enriched = [
        replace(
            item,
            previous_final_id=(
                finals.get(str(item.photo_id))
                if finals.get(str(item.photo_id)) is not None
                else item.previous_final_id
            ),
        )
        for item in items
    ]

    usable = [
        item
        for item in enriched
        if series_mod._as_datetime(getattr(item, "taken_at", None))
        and getattr(item, "source_dir", None)
    ]

    if not usable:
        return diagnostic

    min_group = series_mod.DEFAULT_MIN_GROUP
    share = series_mod.DEFAULT_SHARE
    gap_seconds = series_mod.DEFAULT_GAP_SECONDS

    # --- Серия адресов по Гибриду: консенсус и «без сбоев» --------------------
    for group in series_mod._group(usable, series_mod._series_key, gap_seconds=gap_seconds):
        voters = [
            vote
            for item in group
            if (vote := series_mod._vote(item, "previous_final_id")) is not None
        ]

        counts = Counter(voters)

        winner = series_mod._winner(
            group, min_group=min_group, share=share, attr="previous_final_id"
        )

        series_clean = bool(winner) and len(counts) == 1

        for item in group:
            photo_id = str(item.photo_id)
            current = series_mod._vote(item, "previous_final_id")

            diagnostic[photo_id].update(
                {
                    "series_fp": winner,
                    "hybrid_series_match": (current == winner) if winner else None,
                    "series_clean": series_clean,
                }
            )

    # --- Номер таблички + соседи: устойчивая серия без сбоев -------------------
    for group in series_mod._group(usable, series_mod._folder_key, gap_seconds=gap_seconds):
        numbers = [
            str(item.plate_number)
            for item in group
            if getattr(item, "plate_number", None)
            and len(getattr(item, "plate_address_ids", ()) or ()) == 1
        ]

        checked = len(numbers) >= min_group
        stable = False
        winner_number = None

        if checked:
            winner_number, votes = Counter(numbers).most_common(1)[0]
            stable = votes / len(numbers) >= share

        plate_series_checked = bool(checked and stable and winner_number)

        for item in group:
            photo_id = str(item.photo_id)
            has_plate = bool(getattr(item, "plate_number", None))
            current_number = str(item.plate_number) if has_plate else None
            known_owner = len(getattr(item, "plate_address_ids", ()) or ()) == 1

            if not plate_series_checked or not winner_number:
                plate_fit = None
                plate_conflict = None
            elif current_number == winner_number:
                plate_fit = True
                plate_conflict = False
            elif has_plate and known_owner:
                plate_fit = False
                plate_conflict = True
            else:
                plate_fit = False
                plate_conflict = False

            diagnostic[photo_id].update(
                {
                    "plate_series_fit": plate_fit,
                    "plate_series_checked": plate_series_checked,
                    "plate_series_conflict": plate_conflict,
                    "plate_series_number": winner_number if plate_series_checked else None,
                }
            )

    return diagnostic


def arbitrate_final(
    item: HybridWorkItem,
    hybrid_final_id: str | None,
) -> dict[str, Any]:
    """
    Финальный вердикт одного фото: номер (приоритет) + Гибрид + серия.

    Возвращает словарь с ключами: ``photo_id``, ``final_fingerprint_id``,
    ``final_plate_number``, ``source``, ``changed``, ``reason``.
    """

    final_fingerprint_id = str(hybrid_final_id) if hybrid_final_id else None
    final_plate_number = item.plate_number
    plate_addresses = list(item.plate_address_ids or ())
    plate_fingerprints = list(item.plate_address_fingerprints or ())
    series_fingerprint_id = item.series_fp

    source = FINAL_SOURCE_NONE
    changed = False
    reason = "нет данных"

    if plate_fingerprints and plate_addresses:
        # Номер закреплён за владельцами: финальный адрес обязан принадлежать
        # одному из них (число — общая для сторон щита, владелец фиксирован).
        scores = _candidate_scores(item)

        if final_fingerprint_id and final_fingerprint_id in plate_fingerprints:
            # Гибрид уже выбрал сторону внутри владельцев номера — номер
            # подтвердил вердикт, ничего менять не нужно.
            source = FINAL_SOURCE_PLATE
            changed = False
            reason = "plate-owner already chosen by hybrid"
        else:
            # Номер имеет приоритет: финальный слепок — лучший среди владельцев.
            final_fingerprint_id = max(
                plate_fingerprints, key=lambda fp: scores.get(fp, 0.0)
            )
            source = FINAL_SOURCE_PLATE
            changed = True
            reason = "plate overrode hybrid verdict"

    elif not item.plate_number and series_fingerprint_id:
        # Без номера вердикт формирует серия (консенсус соседей/времени).
        final_fingerprint_id = series_fingerprint_id
        source = FINAL_SOURCE_SERIES
        changed = final_fingerprint_id != hybrid_final_id
        reason = "series consensus"

    else:
        source = FINAL_SOURCE_HYBRID
        reason = "plate missing, hybrid verdict stands"

    return {
        "photo_id": str(item.photo_id),
        "final_fingerprint_id": final_fingerprint_id,
        "final_plate_number": (
            final_plate_number if source == FINAL_SOURCE_PLATE else None
        ),
        "source": source,
        "changed": bool(changed and final_fingerprint_id),
        "reason": reason,
    }


def arbitrate_run(hybrid_run_id: int) -> dict[str, Any]:
    """
    Собрать финальные вердикты по всем фото прогона HYBRID.

    Возвращает ``{"decided": int, "changed": int, "sources": {...}}`` и
    проставляет обновлённые финальные адреса обратно в ``hybrid_results``.
    """

    items = get_run_items(int(hybrid_run_id))

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT photo_id, hybrid_final_id
                FROM public.hybrid_results
                WHERE hybrid_run_id = %s AND status = 'DONE'
                """,
                (int(hybrid_run_id),),
            )
            finals: dict[str, str | None] = {
                str(row[0]): (str(row[1]) if row[1] is not None else None)
                for row in cur.fetchall()
            }

            series_diag = series_diagnostic(items, finals)

            verdicts = []
            for item in items:
                photo_id = str(item.photo_id)
                verdict = arbitrate_final(item, finals.get(photo_id))

                verdict.update(series_diag.get(photo_id) or {})

                series_fp = verdict.get("series_fp")
                verdict["series_match"] = (
                    verdict.get("final_fingerprint_id") == series_fp
                    if series_fp
                    else None
                )

                verdicts.append(verdict)

            changed = 0
            for verdict in verdicts:
                if not verdict.get("changed"):
                    continue
                final_id = verdict.get("final_fingerprint_id")
                if not final_id:
                    continue
                cur.execute(
                    """
                    UPDATE public.hybrid_results
                    SET hybrid_final_id = %s
                    WHERE hybrid_run_id = %s
                      AND photo_id = %s
                      AND status = 'DONE'
                    """,
                    (final_id, int(hybrid_run_id), str(verdict.get("photo_id"))),
                )
                changed += int(cur.rowcount == 1)

    sources: dict[str, int] = {}
    for verdict in verdicts:
        source = str(verdict.get("source") or FINAL_SOURCE_NONE)
        sources[source] = sources.get(source, 0) + 1

    def _count(flag: str, value: bool) -> int:
        return sum(1 for verdict in verdicts if verdict.get(flag) is value)

    def _checked(flag: str) -> int:
        return sum(1 for verdict in verdicts if verdict.get(flag))

    return {
        "decided": len(verdicts),
        "changed": int(changed),
        "sources": sources,
        # Серийные проверки: номер + соседи; серия адресов Гибрида vs серия.
        "series_checked": _checked("series_fp"),
        "series_match": _count("series_match", True),
        "series_conflicts": _count("series_match", False),
        "hybrid_series_match": _count("hybrid_series_match", True),
        "hybrid_series_conflicts": _count("hybrid_series_match", False),
        "series_clean": _count("series_clean", True),
        "plate_series_fit": _count("plate_series_fit", True),
        "plate_series_checked": _checked("plate_series_checked"),
        "plate_series_conflicts": _count("plate_series_conflict", True),
    }

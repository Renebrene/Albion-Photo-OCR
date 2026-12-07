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

            verdicts = [
                arbitrate_final(item, finals.get(str(item.photo_id)))
                for item in items
            ]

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

    return {
        "decided": len(verdicts),
        "changed": int(changed),
        "sources": sources,
    }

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

from datetime import datetime
from typing import Any

from app.api.sides import split_legal_side
from app.hybrid.database import (
    HybridWorkItem,
    get_run_items,
)
from app.ingest.database import get_connection


FINAL_SOURCE_PLATE = "plate"
FINAL_SOURCE_HYBRID = "hybrid"
FINAL_SOURCE_SERIES = "series"
FINAL_SOURCE_SERIES_PLATE = "series_plate"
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
    * ``plate_series_number`` — мажоритарный номер в серии;
    * ``plate_series_final`` — мажоритарный финал кадров этого номера в
      серии (fallback для кадров без номера, у которых DINO вообще не
      показал слепков владельцев).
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
        "plate_series_final": None,
        # Серия DINO-вердиктов по времени съёмки/папке: страховка от
        # выбросов HYBRID (одиночный сосед / малая серия 2:1).
        "dino_series_fp": None,
        "dino_series_checked": None,
        "dino_series_match": None,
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

        dino_voters = [
            vote
            for item in group
            if (vote := series_mod._vote(item, "dino_best_id")) is not None
        ]
        dino_winner = series_mod._winner(
            group, min_group=min_group, share=share, attr="dino_best_id"
        )

        series_clean = bool(winner) and len(counts) == 1

        for item in group:
            photo_id = str(item.photo_id)
            current = series_mod._vote(item, "previous_final_id")
            current_dino = series_mod._vote(item, "dino_best_id")

            diagnostic[photo_id].update(
                {
                    "series_fp": winner,
                    "hybrid_series_match": (current == winner) if winner else None,
                    "series_clean": series_clean,
                    "dino_series_fp": dino_winner,
                    "dino_series_checked": bool(dino_winner and dino_voters),
                    "dino_series_match": (
                        (current_dino == dino_winner)
                        if dino_winner
                        else None
                    ),
                }
            )

    # --- Номер таблички + соседи: устойчивая серия без сбоев -------------------
    for group in series_mod._group(usable, series_mod._folder_key, gap_seconds=gap_seconds):
        # Номер собираем без требования единственного владельца: общий
        # номер двух сторон (8071 у Космонавтов А и Б) — тоже улика серии;
        # владельцев внутри номера различит кандидат DINO у самого фото.
        numbers = [
            str(item.plate_number)
            for item in group
            if getattr(item, "plate_number", None)
        ]

        checked = len(numbers) >= min_group
        stable = False
        winner_number = None

        if checked:
            winner_number, votes = Counter(numbers).most_common(1)[0]
            stable = series_mod._is_clear_majority(
                votes, len(numbers), share
            )

        plate_series_checked = bool(checked and stable and winner_number)

        # Мажоритарный финал кадров, чей номер совпал с номером серии:
        # для кадров без номера и без слепков владельцев среди кандидатов DINO
        # это последний аргумент «серия соседей решила».
        plate_series_final = None
        if plate_series_checked:
            finals_of_number = [
                vote
                for item in group
                if str(getattr(item, "plate_number", None) or "")
                == winner_number
                and (vote := series_mod._vote(item, "previous_final_id"))
            ]
            if len(finals_of_number) >= min_group:
                final_winner, final_votes = Counter(
                    finals_of_number
                ).most_common(1)[0]
                if series_mod._is_clear_majority(
                    final_votes, len(finals_of_number), share
                ):
                    plate_series_final = final_winner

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
                    "plate_series_final": plate_series_final,
                }
            )

    return diagnostic


def arbitrate_final(
    item: HybridWorkItem,
    hybrid_final_id: str | None,
    *,
    force_plate_choice: bool = False,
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

        if (
            final_fingerprint_id
            and final_fingerprint_id in plate_fingerprints
            and not force_plate_choice
        ):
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

    elif series_fingerprint_id and not (plate_addresses or plate_fingerprints):
        # Без подтверждённого владельцем номера вердикт формирует серия
        # (консенсус соседей/времени). Шумовой/неразрешённый номер не
        # является 100% обоснованием для выброса из устойчивой серии.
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


def _series_dino_decision(
    item: HybridWorkItem,
    verdict: dict[str, Any],
    diag: dict[str, Any],
) -> dict[str, Any] | None:
    """
    Серия DINO-вердиктов по времени съёмки/папке как последняя страховка.

    Если у кадра нет подтверждённой владельцем таблички, не сработала серия
    номеров, а соседи того же временного ряда устойчиво дают один DINO-слепок
    (включая малую серию 2:1) и этот слепок есть среди кандидатов кадра —
    берём его. Это исправляет выбросы HYBRID, когда правило соседей/порог
    margin увело кадр в чужой адрес, а номер таблички не прочитан или шумной.
    """

    # Владелец, подтверждённый номером, — 100% обоснование; не перетираем.
    if item.plate_address_ids and item.plate_address_fingerprints:
        return None
    # Номер есть, но владелец не подтверждён (шум/не зарегистрирован): даём
    # серии DINO шанс исправить выброс, если серия устойчива.
    if verdict.get("source") not in (
        FINAL_SOURCE_HYBRID,
        FINAL_SOURCE_SERIES,
        FINAL_SOURCE_NONE,
    ):
        return None

    winner = diag.get("dino_series_fp")
    if not winner:
        return None

    current = verdict.get("final_fingerprint_id")
    if current == winner:
        return None

    scores = _candidate_scores(item)
    if winner not in scores:
        return None

    return {
        "photo_id": str(item.photo_id),
        "final_fingerprint_id": str(winner),
        "final_plate_number": None,
        "source": FINAL_SOURCE_SERIES,
        "changed": True,
        "reason": f"DINO series: соседи по времени дали {winner}",
    }


def _series_plate_decision(
    item: HybridWorkItem,
    verdict: dict[str, Any],
    diag: dict[str, Any],
    owners_by_number: dict[str, list[str]],
) -> dict[str, Any] | None:
    """
    Серия табличек соседей — последний аргумент адреса кадра.

    Два случая:

    * **Без своего номера** (таблички в кадре не видно): соседи по серии
      прочитали один номер устойчиво (`plate_series_checked`) — финал лучший
      по DINO кандидат среди владельцев этого номера, как если бы номер
      прочитали у самого фото. Без кандидатов-владельцев решает мажоритарный
      финал кадров номера в серии.
    * **С номером, но финал не подтверждён DINO**: кадр 004 серии
      «нагибина_19_Б» — общий номер двух сторон, среди кандидатов нет ни одного
      слепка владельцев, и выбор между ними был произволом. Если серия кадров
      этого номера дала устойчивый мажоритарный финал (владелец номера) —
      берём его.
    """

    if not diag.get("plate_series_checked"):
        return None

    number = diag.get("plate_series_number")
    if not number:
        return None

    owners = owners_by_number.get(str(number)) or []
    if not owners:
        return None

    scores = _candidate_scores(item)
    verdict_final = verdict.get("final_fingerprint_id")

    if item.plate_number:
        # Номер есть, но финал не оценен ни одним кандидатом DINO: выбор
        # среди владельцев числился, но не имел сигнала.
        if verdict.get("source") != FINAL_SOURCE_PLATE:
            return None
        if verdict_final and verdict_final in scores:
            return None
        series_final = diag.get("plate_series_final")
        if not series_final or series_final not in owners:
            return None
        if series_final == verdict_final:
            return None
        return {
            "photo_id": str(item.photo_id),
            "final_fingerprint_id": str(series_final),
            "final_plate_number": None,
            "source": FINAL_SOURCE_SERIES_PLATE,
            "changed": True,
            "reason": (
                f"plate series {number}: финал серии кадров с номером "
                f"{series_final}"
            ),
        }

    if verdict.get("source") not in (
        FINAL_SOURCE_HYBRID,
        FINAL_SOURCE_SERIES,
        FINAL_SOURCE_NONE,
    ):
        return None

    pool = [fp for fp in owners if fp in scores]
    if pool:
        best = max(pool, key=lambda fp: scores[fp])
        reason = f"plate series {number}: соседи по серии прочитали табличку"
    else:
        # DINO вообще не показал слепков владельцев номера (кадр 008 серии
        # «нагибина_19_Б»): решает мажоритарный финал кадров того же номера
        # в серии, если он принадлежит владельцам.
        series_final = diag.get("plate_series_final")
        if not series_final or series_final not in owners:
            return None
        best = str(series_final)
        reason = (
            f"plate series {number}: финал серии кадров с номером {best}"
        )

    return {
        "photo_id": str(item.photo_id),
        "final_fingerprint_id": best,
        "final_plate_number": None,
        "source": FINAL_SOURCE_SERIES_PLATE,
        "changed": bool(best != verdict.get("final_fingerprint_id")),
        "reason": reason,
    }


def _non_video_screen_address_ids(
    cur,
    address_ids: list[int] | tuple[int, ...],
) -> set[int]:
    """Return address ids belonging to active non-video-screen constructions."""

    ids = sorted({int(address_id) for address_id in address_ids})
    if not ids:
        return set()

    cur.execute(
        """
        SELECT address_id
        FROM public.address_directory
        WHERE active
          AND address_id = ANY(%s)
          AND coalesce(panel_group, '') <> 'screens'
          AND coalesce(scope, '') <> 'screens'
          AND lower(coalesce(format, '')) NOT LIKE '%%экран%%'
          AND lower(coalesce(format, '')) NOT LIKE '%%screen%%'
        """,
        (ids,),
    )
    return {int(row[0]) for row in cur.fetchall()}


def _number_only_address_id(
    cur,
    address_ids: list[int] | tuple[int, ...],
) -> int | None:
    """Choose an unambiguous address from numbering data, never a fingerprint."""

    ids = sorted({int(address_id) for address_id in address_ids})

    if len(ids) == 1:
        return ids[0]

    if len(ids) == 2:
        return _preferred_side_a_address_id(cur, ids)

    # 3+ owners with same number: if they are the same construction
    # (same base legal address) and differ only by panel/side suffix,
    # pick the deterministic first panel (A1(1)/A over B, then lowest id).
    if len(ids) > 2:
        cur.execute(
            """
            SELECT address_id, legal_address
            FROM public.address_directory
            WHERE active
              AND address_id = ANY(%s)
            """,
            (ids,),
        )
        rows = [(int(r[0]), str(r[1] or "")) for r in cur.fetchall()]
        if len(rows) != len(ids):
            return None
        bases = {split_legal_side(legal)[0].strip().lower() for _, legal in rows}
        if len(bases) != 1:
            return None
        # Same construction: prefer A/A(1)/A1(1) sides, then lowest address_id.
        def _rank(row: tuple[int, str]) -> tuple[int, str, int]:
            _aid, legal = row
            _base, side = split_legal_side(legal)
            side_u = side.upper().strip()
            # A / A(...) preferred over B / others
            is_a = 0 if side_u == "A" or side_u.startswith("A(") or side_u.startswith("A1") else 1
            return (is_a, side_u, int(_aid))
        rows.sort(key=_rank)
        return int(rows[0][0])

    return None


def _insert_numbering_address(
    cur,
    *,
    photo_id: str,
    address_id: int,
    plate_number: str,
) -> bool:
    """Insert automatic `numbering`, preserving any existing human/legacy choice.

    Устаревшая автоматическая строка (`source='numbering'`, например от
    прошлого прогона с неверным владельцем номера) перепривязывается к
    актуальному адресу; ручные (`manual`/`legacy`) не перезаписываются.
    """

    cur.execute(
        """
        INSERT INTO public.photo_address_overrides
            (photo_id, address_id, source, plate_number)
        VALUES (%s, %s, 'numbering', %s)
        ON CONFLICT (photo_id) DO UPDATE
        SET address_id = EXCLUDED.address_id,
            plate_number = EXCLUDED.plate_number,
            updated_at = CURRENT_TIMESTAMP
        WHERE public.photo_address_overrides.source = 'numbering'
          AND (
                public.photo_address_overrides.address_id <> EXCLUDED.address_id
             OR public.photo_address_overrides.plate_number IS DISTINCT FROM EXCLUDED.plate_number
          )
        """,
        (photo_id, int(address_id), plate_number),
    )
    return cur.rowcount > 0


def _preferred_side_a_address_id(
    cur,
    address_ids: list[int] | tuple[int, ...],
) -> int | None:
    """One shared number on two non-screen sides with no fingerprints -> side A."""

    if len(address_ids) != 2:
        return None

    cur.execute(
        """
        SELECT address_id, legal_address
        FROM public.address_directory
        WHERE active
          AND address_id = ANY(%s)
          AND coalesce(panel_group, '') <> 'screens'
          AND coalesce(scope, '') <> 'screens'
          AND lower(coalesce(format, '')) NOT LIKE '%%экран%%'
          AND lower(coalesce(format, '')) NOT LIKE '%%screen%%'
        """,
        (list(address_ids),),
    )
    rows = cur.fetchall()

    if len(rows) != 2:
        return None

    for address_id, legal_address in rows:
        _base, side = split_legal_side(str(legal_address or ""))
        if side.upper() == "A":
            return int(address_id)

    return None


def _numbering_override_exists(cur, photo_id: str) -> bool:
    """Whether a per-photo override already blocks a `numbering` insert."""

    cur.execute(
        "SELECT 1 FROM public.photo_address_overrides WHERE photo_id = %s",
        (str(photo_id),),
    )
    return cur.fetchone() is not None


def arbitrate_run(
    hybrid_run_id: int,
    *,
    numbering_only_enabled: bool | None = None,
    numbering_only_address_ids: set[int] | None = None,
    taken_since: datetime | None = None,
    dry_run: bool = False,
    collect_verdicts: bool = False,
    pipeline_mode: str | None = None,
) -> dict[str, Any]:
    """
    Собрать финальные вердикты по всем фото прогона HYBRID.

    Возвращает ``{"decided": int, "changed": int, "sources": {...}}`` и
    проставляет обновлённые финальные адреса обратно в ``hybrid_results``.
    """

    if numbering_only_enabled is None or numbering_only_address_ids is None:
        try:
            from app.billboard import ocr_config

            settings = ocr_config.resolve_settings()
            if numbering_only_enabled is None:
                numbering_only_enabled = bool(settings.get("numbering_only_enabled"))
            if numbering_only_address_ids is None:
                raw = settings.get("numbering_only_address_ids") or []
                numbering_only_address_ids = {
                    int(x) for x in raw if str(x).strip().isdigit()
                }
        except Exception:
            numbering_only_enabled = bool(numbering_only_enabled)
            numbering_only_address_ids = set(numbering_only_address_ids or [])

    numbering_only_address_ids = {
        int(x) for x in (numbering_only_address_ids or [])
    }

    items = get_run_items(int(hybrid_run_id))
    if taken_since is not None:
        items = [
            item
            for item in items
            if item.taken_at is not None and item.taken_at >= taken_since
        ]

    with get_connection() as conn:
        with conn.cursor() as cur:
            # Массовый арбитраж между Python-циклами (серия, гибрид, глубокий
            # скан, перебор вариантов) может занимать дольше дефолтного
            # ``idle_in_transaction_session_timeout`` (1 минута) без
            # промахов SQL между ними. Увеличиваем лимит для этого
            # транзакции только.
            cur.execute(
                "SET LOCAL idle_in_transaction_session_timeout = '30min'"
            )
            cur.execute(
                """
                SELECT photo_id,
                       COALESCE(hybrid_verdict_id, hybrid_final_id)
                FROM public.hybrid_results
                WHERE hybrid_run_id = %s AND status = 'DONE'
                """,
                (int(hybrid_run_id),),
            )
            finals: dict[str, str | None] = {
                str(row[0]): (str(row[1]) if row[1] is not None else None)
                for row in cur.fetchall()
            }

            # Режим C: спорные вердикты этого HYBRID-прогона арбитраж обязан
            # уточнить свежим номером даже внутри владельцев (filtered-выбор),
            # а не только когда гибрид выбрал вне владельцев.
            disputed_ids: set[str] = set()
            if pipeline_mode == "dino_first_disputed":
                cur.execute(
                    """
                    SELECT photo_id FROM public.hybrid_results
                    WHERE hybrid_run_id = %s AND status = 'DONE'
                      AND (hybrid_changed OR hybrid_margin < 0.015)
                    """,
                    (int(hybrid_run_id),),
                )
                disputed_ids = {str(row[0]) for row in cur.fetchall()}

            # Внутри текущего прогона previous_final_id для серийных проверок
            # должен быть чистым вердиктом HYBRID (а не прошлым арбитражным
            # финалом из той же строки, который сам себя подтверждал).
            raw_finals = {
                str(item.photo_id): (
                    finals.get(str(item.photo_id))
                    if finals.get(str(item.photo_id)) is not None
                    else item.previous_final_id
                )
                for item in items
            }
            series_diag = series_diagnostic(items, raw_finals)

            # Overload-правила адресов («дабл» и подобные): контекст строится
            # по геометрии табличек и цвету серии; сбой обогащения означает
            # только молчащие правила, не падение арбитража.
            try:
                from app.hybrid import overloads as overloads_module

                overload_contexts = overloads_module.build_overload_contexts(
                    cur, items, finals
                )
                enabled_overloads = overloads_module.enabled_overload_names()
            except Exception:  # noqa: BLE001 - enrichment is best-effort
                overload_contexts = {}
                enabled_overloads = None

            # Для защиты от увода экранных фото в не-экраны номером смотрим
            # ПОСЛЕДНИЙ DONE-финал по фото (как в гриде), а не только текущий
            # прогон: иначе арбитраж старого прогона создаёт override, который
            # противоречит более новому экранному вердикту.
            item_photo_ids = [str(item.photo_id) for item in items]
            latest_finals: dict[str, str | None] = {}
            if item_photo_ids:
                cur.execute(
                    """
                    SELECT DISTINCT ON (photo_id) photo_id,
                           COALESCE(hybrid_verdict_id, hybrid_final_id)
                    FROM public.hybrid_results
                    WHERE status = 'DONE' AND photo_id = ANY(%s)
                    ORDER BY photo_id,
                             finished_at DESC NULLS LAST,
                             hybrid_run_id DESC
                    """,
                    (item_photo_ids,),
                )
                latest_finals = {
                    str(row[0]): (str(row[1]) if row[1] is not None else None)
                    for row in cur.fetchall()
                }

            cur.execute("""
                SELECT af.fingerprint_id
                FROM public.address_fingerprints af
                JOIN public.address_directory ad ON ad.address_id = af.address_id
                WHERE coalesce(ad.scope, '') = 'screens'
                   OR coalesce(ad.panel_group, '') = 'screens'
            """)
            screen_fp_ids = {str(r[0]) for r in cur.fetchall()}

            # Владельцы номеров табличек: номер → активные слепки адресов.
            # Нужно фолбэку «серия табличек» для фото без своего номера.
            owners_by_number: dict[str, list[str]] = {}
            cur.execute(
                """
                SELECT ad.number, af.fingerprint_id
                FROM public.address_directory AS ad
                JOIN public.address_fingerprints AS af
                  ON af.address_id = ad.address_id AND af.active
                JOIN public.fingerprints AS reg
                  ON reg.fingerprint_id = af.fingerprint_id AND reg.active
                WHERE ad.active AND ad.number IS NOT NULL
                  AND btrim(ad.number) <> ''
                """
            )
            for number, fingerprint_id in cur.fetchall():
                owners_by_number.setdefault(
                    str(number).strip(), []
                ).append(str(fingerprint_id))

            verdicts = []
            side_a_fallbacks = 0
            for item in items:
                photo_id = str(item.photo_id)
                final_fp = finals.get(photo_id)
                verdict = arbitrate_final(
                    item,
                    final_fp,
                    force_plate_choice=photo_id in disputed_ids,
                )

                # Overload-правила адресов имеют приоритет над общим
                # порядком: направление «дабла» по геометрии табличек,
                # якорю серии и цвету кропов (см. app/hybrid/overloads.py).
                overload_numbering_address_id = None
                overload_decided = False
                ctx = overload_contexts.get(photo_id)
                if ctx is not None:
                    decision = overloads_module.decide_with_overloads(
                        ctx, enabled=enabled_overloads
                    )
                    if decision is not None:
                        # Подтверждённый номером единственный владелец важнее
                        # overload-правила: его слепок есть среди кандидатов,
                        # а правило уводит в другой адрес.
                        owner_ids = tuple(item.plate_address_ids or ())
                        owner_fps = set(item.plate_address_fingerprints or ())
                        candidate_ids = set(_candidate_scores(item))
                        if (
                            len(owner_ids) == 1
                            and owner_fps
                            and owner_fps & candidate_ids
                            and decision.final_fingerprint_id not in owner_fps
                        ):
                            decision = None
                    if decision is not None:
                        overload_decided = True
                        verdict["final_fingerprint_id"] = (
                            decision.final_fingerprint_id
                        )
                        verdict["source"] = decision.source
                        verdict["reason"] = decision.reason
                        verdict["changed"] = bool(
                            decision.final_fingerprint_id
                            and decision.final_fingerprint_id != final_fp
                        )
                        verdict["overload"] = decision.source
                        overload_numbering_address_id = decision.address_id

                plate_address_ids = list(item.plate_address_ids or ())
                numbering_address_id = overload_numbering_address_id
                inserted = False
                number_only_non_video_screen = False

                if (
                    not overload_decided
                    and item.plate_number
                    and plate_address_ids
                ):
                    non_video_screen_ids = _non_video_screen_address_ids(
                        cur, plate_address_ids
                    )
                    non_video_plate_ids = [
                        aid for aid in plate_address_ids if aid in non_video_screen_ids
                    ]
                    screen_plate_ids = [
                        aid for aid in plate_address_ids if aid not in non_video_screen_ids
                    ]
                    # Только если номер принадлежит ТОЛЬКО не-видеоэкранам.
                    # Если номер общий с видеоэкраном — не присваиваем: можно
                    # ошибочно увести экранное фото в не-экран.
                    # Учитываем параметры раздела «Нумерация».
                    latest_final_fp = latest_finals.get(photo_id, final_fp)
                    final_is_screen_fp = bool(latest_final_fp) and str(latest_final_fp) in screen_fp_ids
                    if final_is_screen_fp:
                        verdict["screen_final_fp"] = True
                    if numbering_only_enabled and non_video_plate_ids and not screen_plate_ids and not final_is_screen_fp:
                        allowed = numbering_only_address_ids
                        candidate_ids = [
                            aid for aid in non_video_plate_ids
                            if not allowed or aid in allowed
                        ]
                        if candidate_ids:
                            # Не-видеоэкраны: адрес определяется только номером.
                            # DINO/Hybrid/слепки не перебивают номер для выбранных
                            # не-экранов (параметр нумерации). Но если финальный
                            # fingerprint уже экранный — это экранное фото, его не
                            # уводим в не-экран. Ручные `manual`/`legacy` и
                            # существующий `numbering` защищены ON CONFLICT DO NOTHING.
                            numbering_address_id = _number_only_address_id(
                                cur, candidate_ids
                            )
                            verdict["number_only_non_video_screen"] = True
                            if numbering_address_id is None and len(candidate_ids) > 2:
                                verdict["numbering_ambiguous_non_video_screen"] = True

                    elif (
                        numbering_only_enabled
                        and not item.plate_address_fingerprints
                        and verdict.get("source") != FINAL_SOURCE_PLATE
                    ):
                        # Владелец(ы) номера однозначно определены табличкой,
                        # но слепков у них нет: DINO выбирать не из чего —
                        # решает номер (слепок не нужен). Экранное фото
                        # в не-экранного владельца при этом не уводим.
                        allowed_no_fp = numbering_only_address_ids
                        no_fp_candidates = [
                            aid for aid in plate_address_ids
                            if not allowed_no_fp or aid in allowed_no_fp
                        ]
                        if final_is_screen_fp:
                            no_fp_candidates = [
                                aid for aid in no_fp_candidates
                                if aid in screen_plate_ids
                            ]
                        if no_fp_candidates:
                            numbering_address_id = _number_only_address_id(
                                cur, no_fp_candidates
                            )

                if numbering_address_id is not None and item.plate_number:
                    if dry_run:
                        inserted = not _numbering_override_exists(cur, photo_id)
                    else:
                        inserted = _insert_numbering_address(
                            cur,
                            photo_id=photo_id,
                            address_id=numbering_address_id,
                            plate_number=item.plate_number,
                        )
                    side_a_fallbacks += int(inserted)
                    verdict["numbering_address_id"] = numbering_address_id
                    verdict["numbering_inserted"] = inserted

                # Уникальный владелец таблички: его адрес должен быть и
                # автоматическим override. Перепривязываем устаревшую
                # numbering-строку прошлого прогона (ручные не трогаем),
                # даже если overload/plate уже не решал это фото.
                elif (
                    not dry_run
                    and item.plate_number
                    and len(plate_address_ids) == 1
                ):
                    inserted = _insert_numbering_address(
                        cur,
                        photo_id=photo_id,
                        address_id=plate_address_ids[0],
                        plate_number=item.plate_number,
                    )
                    side_a_fallbacks += int(inserted)
                    verdict["numbering_address_id"] = plate_address_ids[0]
                    verdict["numbering_inserted"] = inserted

                verdict.update(series_diag.get(photo_id) or {})

                series_fp = verdict.get("series_fp")
                verdict["series_match"] = (
                    verdict.get("final_fingerprint_id") == series_fp
                    if series_fp
                    else None
                )

                # Свой таблички нет / номер шумовой — номер серии соседей решает
                # (см. _series_plate_decision).
                series_plate = _series_plate_decision(
                    item,
                    verdict,
                    series_diag.get(photo_id) or {},
                    owners_by_number,
                )
                if series_plate is not None:
                    verdict["final_fingerprint_id"] = series_plate[
                        "final_fingerprint_id"
                    ]
                    verdict["source"] = series_plate["source"]
                    verdict["reason"] = series_plate["reason"]
                    verdict["changed"] = series_plate["changed"]
                    verdict["series_plate_number"] = (
                        series_diag.get(photo_id) or {}
                    ).get("plate_series_number")
                else:
                    series_dino = _series_dino_decision(
                        item,
                        verdict,
                        series_diag.get(photo_id) or {},
                    )
                    if series_dino is not None:
                        verdict["final_fingerprint_id"] = series_dino[
                            "final_fingerprint_id"
                        ]
                        verdict["source"] = series_dino["source"]
                        verdict["reason"] = series_dino["reason"]
                        verdict["changed"] = series_dino["changed"]
                        verdict["series_dino_fp"] = series_dino[
                            "final_fingerprint_id"
                        ]

                verdicts.append(verdict)

            changed = 0
            if dry_run:
                changed = sum(
                    1
                    for verdict in verdicts
                    if verdict.get("changed") and verdict.get("final_fingerprint_id")
                )
            for verdict in verdicts:
                if dry_run:
                    continue

                # Финал арбитража принимается без порога (в т.ч. вердикты по
                # соседям/серии): помечаем обработанные строки arbitrated_at,
                # принятый адрес в чтении порог для них не применяет.
                final_id = verdict.get("final_fingerprint_id")
                cur.execute(
                    """
                    UPDATE public.hybrid_results
                    SET hybrid_final_id = %s,
                        arbitrated_at = CURRENT_TIMESTAMP
                    WHERE hybrid_run_id = %s
                      AND photo_id = %s
                      AND status = 'DONE'
                    """,
                    (final_id, int(hybrid_run_id), str(verdict.get("photo_id"))),
                )
                if verdict.get("changed") and final_id and cur.rowcount == 1:
                    changed += 1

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
        "dry_run": bool(dry_run),
        "sources": sources,
        **({"verdicts": verdicts} if collect_verdicts else {}),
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
        "side_a_fallbacks": side_a_fallbacks,
    }

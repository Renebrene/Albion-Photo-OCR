"""
PostgreSQL access for QWEN metadata (public.photo_qwen).

Independent from DINO/HYBRID; only writes textual metadata rows.
"""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Json

from app.ingest.database import get_connection


def base_value_frequencies(*, use_aliases: bool = True) -> dict[str, Any]:
    """
    How often each client/brand/tag occurs in the whole QWEN base.

    One photo card is one vote per value, so a photo with two billboards does
    not count twice. ``any`` is the union of the three kinds: an advertiser
    mentioned as a tag is still popular. Keys are compact (case, spaces and
    punctuation ignored), ready for crop aggregation weighting.
    """

    from app.qwen.crop_aggregation import _compact

    alias_map: dict[str, dict[str, str]] = {"client": {}, "brand": {}}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            if use_aliases:
                cur.execute(
                    "SELECT kind, alias, canonical FROM public.client_aliases"
                )
                for kind, alias, canonical in cur.fetchall():
                    if kind in alias_map and alias and canonical:
                        alias_map[kind][str(alias).casefold()] = str(canonical).strip()
            cur.execute(
                "SELECT photo_id, client, brand, tags "
                "FROM public.photo_qwen WHERE status='DONE'"
            )
            rows = cur.fetchall()

    result: dict[str, dict[str, int]] = {
        "client": {}, "brand": {}, "tag": {}, "any": {},
    }
    display: dict[str, str] = {}

    for photo_id, client, brand, tags in rows:
        values: dict[str, set[str]] = {"client": set(), "brand": set(), "tag": set()}

        for kind, raw in (("client", client), ("brand", brand)):
            text = str(raw or "").strip()
            if text:
                if use_aliases:
                    text = alias_map[kind].get(text.casefold(), text)
                values[kind].add(text)

        for raw in tags or []:
            text = str(raw or "").strip()
            if text:
                values["tag"].add(text)

        for kind, items in values.items():
            for text in items:
                key = _compact(text)
                result[kind][key] = result[kind].get(key, 0) + 1
                if key not in display or (display[key].isupper() and not text.isupper()):
                    display[key] = text

        for text in values["client"] | values["brand"] | values["tag"]:
            key = _compact(text)
            result["any"][key] = result["any"].get(key, 0) + 1
            if key not in display or (display[key].isupper() and not text.isupper()):
                display[key] = text

    result["display"] = display
    return result


def stored_value_frequencies() -> dict[str, Any] | None:
    """
    Read the precomputed frequency table (schema/058).

    Returns ``None`` when the table has not been created yet so callers can
    fall back to a live calculation.
    """

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(
                    "SELECT kind, value_key, value, photo_count "
                    "FROM public.qwen_value_frequencies"
                )
                rows = cur.fetchall()
    except Exception:  # noqa: BLE001 - table may not exist before migration 058
        return None

    result: dict[str, dict[str, int]] = {
        "client": {}, "brand": {}, "tag": {}, "any": {},
    }
    raw: dict[str, dict[str, int]] = {
        "client": {}, "brand": {}, "tag": {}, "any": {},
    }

    display: dict[str, str] = {}

    for kind, key, value, count in rows:
        text = str(key)
        if kind in raw:
            raw[kind][text] = int(count)
        if kind in {"client", "brand", "tag"}:
            shown = str(value or "").strip()
            if shown and (
                text not in display
                or (display[text].isupper() and not shown.isupper())
            ):
                display[text] = shown

    # Advertiser preference uses the union of all mentions.
    result["client"] = dict(raw["any"])
    result["brand"] = dict(raw["any"])
    result["tag"] = dict(raw["tag"])
    result["any"] = dict(raw["any"])
    result["display"] = display
    return result

_COLUMNS = (
    "photo_id, status, description, address, client, brand, category, "
    "tags, raw, qwen_model, qwen_time_sec, error_message, "
    "created_at, finished_at, prompt_tokens, completion_tokens, total_tokens"
)


def _row_to_dict(row) -> dict:
    return {
        "photo_id": row[0],
        "status": row[1],
        "description": row[2],
        "address": row[3],
        "client": row[4],
        "brand": row[5],
        "category": row[6],
        "tags": row[7],
        "raw": row[8],
        "qwen_model": row[9],
        "qwen_time_sec": row[10],
        "error_message": row[11],
        "created_at": row[12],
        "finished_at": row[13],
        "prompt_tokens": row[14],
        "completion_tokens": row[15],
        "total_tokens": row[16],
    }


def token_usage(raw: dict | None) -> tuple[int | None, int | None, int | None]:
    """
    Расход токенов из ответа провайдера, если он его сообщает.

    Облако отдаёт OpenAI-совместимый `usage`; локальная Ollama счётчиков не
    возвращает, поэтому там остаются NULL.
    """

    if not isinstance(raw, dict):
        return (None, None, None)

    usage = raw.get("usage")

    if not isinstance(usage, dict):
        return (None, None, None)

    def number(key: str) -> int | None:
        value = usage.get(key)
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    return (
        number("prompt_tokens"),
        number("completion_tokens"),
        number("total_tokens"),
    )


def _archive_previous(cur, photo_id: str, replaced_by_model: str) -> None:
    """
    Сложить прежний результат в историю перед перезаписью.

    Владелец выбрал «полная перезапись + история версий»: смена модели не
    должна стирать то, что было, чтобы результаты можно было сравнить и
    вернуть.
    """

    cur.execute(
        """
        INSERT INTO public.photo_qwen_history (
            photo_id, status, description, address, client, brand, category,
            tags, raw, qwen_model, qwen_time_sec, error_message,
            prompt_tokens, completion_tokens, total_tokens, finished_at,
            replaced_by_model
        )
        SELECT
            photo_id, status, description, address, client, brand, category,
            tags, raw, qwen_model, qwen_time_sec, error_message,
            prompt_tokens, completion_tokens, total_tokens, finished_at,
            %s
        FROM public.photo_qwen
        WHERE photo_id = %s
          AND (
              COALESCE(description, '') <> ''
              OR COALESCE(client, '') <> ''
              OR COALESCE(brand, '') <> ''
              OR COALESCE(category, '') <> ''
          )
        """,
        (replaced_by_model, photo_id),
    )


def list_history(photo_id: str, *, limit: int = 20) -> list[dict]:
    """Прежние результаты распознавания этого фото, новые сверху."""

    limit = max(1, min(int(limit), 100))

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT history_id, status, description, client, brand,
                       category, tags, qwen_model, qwen_time_sec,
                       error_message, total_tokens, finished_at, replaced_at,
                       replaced_by_model
                FROM public.photo_qwen_history
                WHERE photo_id = %s
                ORDER BY history_id DESC
                LIMIT %s
                """,
                (photo_id, limit),
            )
            rows = cur.fetchall()

    return [
        {
            "history_id": int(row[0]),
            "status": row[1],
            "description": row[2],
            "client": row[3],
            "brand": row[4],
            "category": row[5],
            "tags": row[6],
            "qwen_model": row[7],
            "qwen_time_sec": row[8],
            "error_message": row[9],
            "total_tokens": row[10],
            "finished_at": row[11],
            "replaced_at": row[12],
            "replaced_by_model": row[13],
        }
        for row in rows
    ]


def list_global_history(*, limit: int = 200) -> list[dict]:
    """Recent QWEN versions across all photos, newest first."""
    limit = max(1, min(int(limit), 1000))
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT h.history_id, h.photo_id, p.filename, h.status,
                       h.description, h.client, h.brand, h.category, h.tags,
                       h.qwen_model, h.total_tokens, h.replaced_at,
                       h.replaced_by_model
                FROM public.photo_qwen_history AS h
                LEFT JOIN public.photos AS p ON p.photo_id = h.photo_id
                ORDER BY h.history_id DESC
                LIMIT %s
                """,
                (limit,),
            )
            rows = cur.fetchall()

    return [
        {
            "history_id": int(row[0]),
            "photo_id": row[1],
            "filename": row[2],
            "status": row[3],
            "description": row[4],
            "client": row[5],
            "brand": row[6],
            "category": row[7],
            "tags": row[8],
            "qwen_model": row[9],
            "total_tokens": row[10],
            "replaced_at": row[11],
            "replaced_by_model": row[12],
        }
        for row in rows
    ]


# Адрес фото так же, как в гриде: ручное переопределение важнее вердикта,
# вердикт — последний DONE HYBRID, активный слепок и активный адрес. Пустой
# список адресов означает «все адреса», условие тогда не добавляется.
_ADDRESS_CLAUSE = """
    AND COALESCE(
        (SELECT ov.address_id FROM public.photo_address_overrides AS ov
          WHERE ov.photo_id = p.photo_id),
        (SELECT af.address_id
           FROM public.hybrid_results AS h
           JOIN public.address_fingerprints AS af
             ON af.fingerprint_id = h.hybrid_final_id AND af.active
           JOIN public.fingerprints AS fp
             ON fp.fingerprint_id = af.fingerprint_id AND fp.active
          WHERE h.photo_id = p.photo_id AND h.status = 'DONE'
          ORDER BY h.hybrid_run_id DESC
          LIMIT 1)
    ) = ANY(%s)
"""


def photo_ids_in_period(
    *, date_from, date_to, date_mode: str = "upload", address_ids: list[int] | None = None
) -> list[str]:
    """Registered photo ids whose upload or capture date is in [from, to]."""
    if date_mode not in {"upload", "capture"}:
        raise ValueError("date_mode must be upload or capture")
    date_column = "taken_at" if date_mode == "capture" else "created_at"

    address_clause = _ADDRESS_CLAUSE if address_ids else ""
    params: list[object] = [date_from, date_to]

    if address_ids:
        params.append(sorted({int(value) for value in address_ids}))

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT p.photo_id FROM public.photos AS p "
                f"WHERE p.{date_column} >= %s::date "
                f"AND p.{date_column} < (%s::date + interval '1 day') "
                + address_clause
                + " ORDER BY p.photo_id",  # noqa: S608 - date_column is allowlisted above
                params,
            )
            return [str(row[0]) for row in cur.fetchall()]


def photo_ids_missing_in_period(
    *,
    date_from,
    date_to,
    date_mode: str = "capture",
    limit: int = 1000,
    address_ids: list[int] | None = None,
) -> list[str]:
    """
    Photo ids in [from, to] that still need a description.

    A DONE row with an empty ``description`` is NOT a successful description:
    QWEN can return an unreadable/empty answer and still finish successfully.
    Such photos must be retried by the manual "дополнить" scan — checking only
    ``status='DONE'`` excluded them and was the reason catch-up did nothing.
    Photos with a manual edit are never selected for automatic re-description.

    Non-destructive: existing descriptions are never touched. Used after a
    pipeline run that skipped QWEN, and for a targeted catch-up scan.
    """

    if date_mode not in {"upload", "capture"}:
        raise ValueError("date_mode must be upload or capture")

    date_column = "p.taken_at" if date_mode == "capture" else "p.created_at"
    limit = max(1, min(int(limit), 5000))

    address_clause = _ADDRESS_CLAUSE if address_ids else ""
    params: list[object] = [date_from, date_to]

    if address_ids:
        params.append(sorted({int(value) for value in address_ids}))

    params.append(limit)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT p.photo_id
                FROM public.photos AS p
                WHERE {date_column} >= %s::date
                  AND {date_column} < (%s::date + interval '1 day')
                  AND NOT EXISTS (
                      SELECT 1 FROM public.photo_qwen AS q
                      WHERE q.photo_id = p.photo_id
                        AND q.status = 'DONE'
                        AND q.description IS NOT NULL
                        AND btrim(q.description) <> ''
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM public.photo_qwen AS q
                      WHERE q.photo_id = p.photo_id
                        AND q.qwen_model = 'manual-edit'
                  )
                """
                + address_clause
                + """
                ORDER BY p.photo_id
                LIMIT %s
                """,  # noqa: S608 - date_column is allowlisted above
                params,
            )
            return [str(row[0]) for row in cur.fetchall()]


def archive_and_clear(photo_ids: list[str], *, replaced_by_model: str) -> int:
    """Copy current QWEN rows to history, then delete them in one transaction."""
    if not photo_ids:
        return 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.photo_qwen_history (
                    photo_id, status, description, address, client, brand,
                    category, tags, raw, qwen_model, qwen_time_sec,
                    error_message, prompt_tokens, completion_tokens,
                    total_tokens, finished_at, replaced_by_model
                )
                SELECT photo_id, status, description, address, client, brand,
                       category, tags, raw, qwen_model, qwen_time_sec,
                       error_message, prompt_tokens, completion_tokens,
                       total_tokens, finished_at, %s
                FROM public.photo_qwen
                WHERE photo_id = ANY(%s)
                """,
                (replaced_by_model, photo_ids),
            )
            archived = cur.rowcount
            cur.execute(
                "DELETE FROM public.photo_qwen WHERE photo_id = ANY(%s)",
                (photo_ids,),
            )
            return int(archived or 0)


def get_photo_source(photo_id: str) -> str | None:
    """Return the registered source_path for one photo, or None."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT source_path FROM public.photos WHERE photo_id = %s",
                (photo_id,),
            )
            row = cur.fetchone()

    return row[0] if row is not None else None


def mark_running(photo_id: str) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.photo_qwen (photo_id, status)
                VALUES (%s, 'RUNNING')
                ON CONFLICT (photo_id)
                DO UPDATE SET
                    status = 'RUNNING',
                    error_message = NULL,
                    finished_at = NULL
                WHERE photo_qwen.qwen_model IS DISTINCT FROM 'manual-edit'
                """,
                (photo_id,),
            )


def save_success(
    photo_id: str,
    *,
    fields: dict[str, Any],
    raw: dict[str, Any],
    model: str,
    time_sec: float,
) -> None:
    prompt_tokens, completion_tokens, total_tokens = token_usage(raw)

    with get_connection() as conn:
        with conn.cursor() as cur:
            # Полная перезапись — но прежний результат остаётся в истории.
            _archive_previous(cur, photo_id, model)

            cur.execute(
                """
                INSERT INTO public.photo_qwen (
                    photo_id, status, description, address, client,
                    brand, category, tags, raw, qwen_model,
                    qwen_time_sec, finished_at,
                    prompt_tokens, completion_tokens, total_tokens
                )
                VALUES (
                    %s, 'DONE', %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    CURRENT_TIMESTAMP, %s, %s, %s
                )
                ON CONFLICT (photo_id)
                DO UPDATE SET
                    status = 'DONE',
                    description = EXCLUDED.description,
                    address = EXCLUDED.address,
                    client = EXCLUDED.client,
                    brand = EXCLUDED.brand,
                    category = EXCLUDED.category,
                    tags = EXCLUDED.tags,
                    raw = EXCLUDED.raw,
                    qwen_model = EXCLUDED.qwen_model,
                    qwen_time_sec = EXCLUDED.qwen_time_sec,
                    error_message = NULL,
                    finished_at = CURRENT_TIMESTAMP,
                    prompt_tokens = EXCLUDED.prompt_tokens,
                    completion_tokens = EXCLUDED.completion_tokens,
                    total_tokens = EXCLUDED.total_tokens
                WHERE photo_qwen.qwen_model IS DISTINCT FROM 'manual-edit'
                """,
                (
                    photo_id,
                    fields.get("description"),
                    fields.get("address"),
                    fields.get("client"),
                    fields.get("brand"),
                    fields.get("category"),
                    Json(fields.get("tags") or []),
                    Json(raw),
                    model,
                    float(time_sec),
                    prompt_tokens,
                    completion_tokens,
                    total_tokens,
                ),
            )


MANUAL_MODEL = "manual-edit"


def save_manual(
    photo_id: str,
    *,
    fields: dict[str, Any],
) -> None:
    """
    Persist a hand-edited description from the photo card.

    The previous result goes to the history (same contract as a re-run); the
    row is marked with qwen_model="manual-edit" so the UI can show it.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            _archive_previous(cur, photo_id, MANUAL_MODEL)

            cur.execute(
                """
                INSERT INTO public.photo_qwen (
                    photo_id, status, description, address, client,
                    brand, category, tags, raw, qwen_model,
                    qwen_time_sec, finished_at, error_message,
                    prompt_tokens, completion_tokens, total_tokens
                )
                VALUES (
                    %s, 'DONE', %s, %s, %s, %s, %s, %s, %s, %s,
                    0, CURRENT_TIMESTAMP, NULL, NULL, NULL, NULL
                )
                ON CONFLICT (photo_id)
                DO UPDATE SET
                    status = 'DONE',
                    description = EXCLUDED.description,
                    address = EXCLUDED.address,
                    client = EXCLUDED.client,
                    brand = EXCLUDED.brand,
                    category = EXCLUDED.category,
                    tags = EXCLUDED.tags,
                    raw = EXCLUDED.raw,
                    qwen_model = EXCLUDED.qwen_model,
                    qwen_time_sec = 0,
                    error_message = NULL,
                    finished_at = CURRENT_TIMESTAMP,
                    prompt_tokens = NULL,
                    completion_tokens = NULL,
                    total_tokens = NULL
                """,
                (
                    photo_id,
                    fields.get("description"),
                    fields.get("address"),
                    fields.get("client"),
                    fields.get("brand"),
                    fields.get("category"),
                    Json(fields.get("tags") or []),
                    Json({"manual": True}),
                    MANUAL_MODEL,
                ),
            )


def apply_refined_values(
    photo_id: str,
    changes: dict[str, Any],
    *,
    reason: str = "refine",
    expected_description: str | None = None,
    expected_tags: list[str] | None = None,
    expected_status: str | None = None,
) -> bool:
    """
    Обновить отдельные поля описания после этапа «Уточнение».

    Прежняя строка уходит в историю (`photo_qwen_history`) с пометкой причины,
    поэтому результат обратим и виден в истории распознавания фото. Поля строго
    allowlist: client/brand/description/tags. Optional expected values protect
    against applying stale proposals after a newer QWEN/manual update.

    Возвращает True, если строка действительно обновлена.
    """

    allowed = {"client", "brand", "description", "tags"}
    fields = {key: value for key, value in changes.items() if key in allowed}
    if not fields:
        return False

    # «Уточнение» берёт значения из соседних кадров серии, поэтому фильтр
    # запрещённых слов применяется и здесь: иначе слово вернулось бы в
    # карточку мимо QWEN-прогона.
    from app.qwen.processor import forbidden_words
    from app.qwen.sanitize import sanitize_fields

    fields = sanitize_fields(fields, forbidden_words())

    if not fields or all(value in (None, "", []) for value in fields.values()):
        return False

    assignments: list[str] = []
    values: list[object] = []
    for key, value in fields.items():
        assignments.append(f"{key} = %s")
        values.append(Json(value) if key == "tags" else value)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT description, tags, status, qwen_model FROM public.photo_qwen "
                "WHERE photo_id = %s FOR UPDATE",
                (photo_id,),
            )
            current = cur.fetchone()
            if current is None:
                return False
            if len(current) > 3 and current[3] == MANUAL_MODEL:
                # Автоматическое «Уточнение» не заменяет ручные правки.
                return False
            if expected_description is not None and current[0] != expected_description:
                return False
            if current[2] != "DONE":
                return False
            if expected_description is not None and current[0] != expected_description:
                return False
            if expected_tags is not None and current[1] != expected_tags:
                return False
            if expected_status is not None and current[2] != expected_status:
                return False

            # The previous complete QWEN row is archived before any update.
            cur.execute(
                "INSERT INTO public.photo_qwen_history ("
                "photo_id, status, description, address, client, brand, category, tags, raw, "
                "qwen_model, qwen_time_sec, error_message, prompt_tokens, completion_tokens, "
                "total_tokens, finished_at, replaced_by_model) "
                "SELECT photo_id, status, description, address, client, brand, category, tags, raw, "
                "qwen_model, qwen_time_sec, error_message, prompt_tokens, completion_tokens, "
                "total_tokens, finished_at, %s FROM public.photo_qwen WHERE photo_id = %s",
                (reason, photo_id),
            )
            cur.execute(
                "UPDATE public.photo_qwen SET "
                + ", ".join(assignments)
                + " WHERE photo_id = %s AND status = 'DONE'",
                values + [photo_id],
            )
            return cur.rowcount == 1


def save_failure(photo_id: str, error_message: str) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.photo_qwen (
                    photo_id, status, error_message, finished_at
                )
                VALUES (%s, 'FAILED', %s, CURRENT_TIMESTAMP)
                ON CONFLICT (photo_id)
                DO UPDATE SET
                    status = 'FAILED',
                    error_message = EXCLUDED.error_message,
                    finished_at = CURRENT_TIMESTAMP
                WHERE photo_qwen.qwen_model IS DISTINCT FROM 'manual-edit'
                """,
                (photo_id, str(error_message)),
            )


def get(photo_id: str) -> dict | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM public.photo_qwen WHERE photo_id = %s",  # noqa: S608
                (photo_id,),
            )
            row = cur.fetchone()

    return _row_to_dict(row) if row is not None else None


def reset_all() -> dict:
    """
    Жёсткий сброс описаний: карточки, история и архивы.

    Фото, превью, кропы и распознавание не трогаются. Qwen-поля регионов
    очищаются вместе с карточками — иначе `qwen_source` в гриде показывал бы
    «по кропам», хотя описания уже нет. Задания очереди снимает маршрут:
    здесь только данные.

    Возвращает число удалённых строк по таблицам; вызывающий пишет отчёт.
    """

    tables = (
        "photo_qwen",
        "photo_qwen_history",
        "photo_qwen_archive",
        "photo_qwen_history_archive",
    )
    deleted: dict[str, int] = {}

    with get_connection() as conn:
        with conn.cursor() as cur:
            for table in tables:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                exists = cur.fetchone()[0] is not None

                if not exists:
                    deleted[table] = 0
                    continue

                cur.execute(f"DELETE FROM public.{table}")  # noqa: S608 - имя из фиксированного списка
                deleted[table] = max(0, int(cur.rowcount))

            cur.execute(
                """
                UPDATE public.photo_regions
                   SET qwen_status = NULL,
                       qwen_fields = NULL,
                       qwen_model = NULL,
                       qwen_error = NULL,
                       qwen_finished_at = NULL,
                       qwen_time_sec = NULL
                 WHERE qwen_status IS NOT NULL
                    OR qwen_fields IS NOT NULL
                """
            )
            deleted["photo_regions"] = max(0, int(cur.rowcount))

    return deleted

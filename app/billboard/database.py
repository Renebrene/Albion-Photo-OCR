"""
PostgreSQL access for detected billboard regions (public.photo_regions).

Regions are derived data: a repeated detection replaces the rows of one photo
in a single transaction. Crop-level QWEN results live on the same row, so the
full-frame public.photo_qwen path is never overwritten.
"""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Json

from app.ingest.database import get_connection

_COLUMNS = (
    "region_id, photo_id, kind, crop_index, bbox_x, bbox_y, bbox_w, bbox_h, score, "
    "detector, crop_path, crop_width, crop_height, qwen_status, qwen_fields, "
    "qwen_model, qwen_time_sec, qwen_error, created_at, updated_at, "
    "plate_status, plate_number, plate_suffix, plate_text, plate_confidence, "
    "plate_variants, plate_crop_path, plate_model, plate_time_sec, plate_error, "
    "plate_finished_at, plate_attempt_status, plate_attempt_error, plate_attempt_at"
)


def _row_to_dict(row) -> dict:
    return {
        "region_id": int(row[0]),
        "photo_id": row[1],
        "kind": row[2],
        "crop_index": int(row[3] or 0),
        "bbox_x": int(row[4]),
        "bbox_y": int(row[5]),
        "bbox_w": int(row[6]),
        "bbox_h": int(row[7]),
        "score": float(row[8]),
        "detector": row[9],
        "crop_path": row[10],
        "crop_width": int(row[11]),
        "crop_height": int(row[12]),
        "qwen_status": row[13],
        "qwen_fields": row[14],
        "qwen_model": row[15],
        "qwen_time_sec": row[16],
        "qwen_error": row[17],
        "created_at": row[18],
        "updated_at": row[19],
        "plate_status": row[20],
        "plate_number": row[21],
        "plate_suffix": row[22],
        "plate_text": row[23],
        "plate_confidence": row[24],
        "plate_variants": row[25],
        "plate_crop_path": row[26],
        "plate_model": row[27],
        "plate_time_sec": row[28],
        "plate_error": row[29],
        "plate_finished_at": row[30],
        "plate_attempt_status": row[31],
        "plate_attempt_error": row[32],
        "plate_attempt_at": row[33],
    }


def replace_regions(photo_id: str, regions: list[dict]) -> list[int]:
    """
    Replace all regions of one photo with *regions* (none = clear).

    Regions must already carry bbox/score/detector/crop fields.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM public.photo_regions WHERE photo_id = %s",
                (photo_id,),
            )

            region_ids: list[int] = []

            for region in regions:
                cur.execute(
                    """
                    INSERT INTO public.photo_regions (
                        photo_id, kind, crop_index, bbox_x, bbox_y, bbox_w, bbox_h,
                        score, detector, crop_path, crop_width, crop_height,
                        crop_phash, crop_phash_p, photo_taken_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING region_id
                    """,
                    (
                        photo_id,
                        str(region.get("kind") or "billboard"),
                        int(region.get("crop_index", len(region_ids))),
                        int(region["bbox_x"]),
                        int(region["bbox_y"]),
                        int(region["bbox_w"]),
                        int(region["bbox_h"]),
                        float(region["score"]),
                        str(region["detector"]),
                        str(region["crop_path"]),
                        int(region["crop_width"]),
                        int(region["crop_height"]),
                        region.get("crop_phash"),
                        region.get("crop_phash_p"),
                        region.get("photo_taken_at"),
                    ),
                )
                region_ids.append(int(cur.fetchone()[0]))

    return region_ids


def get_region(region_id: int) -> dict | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM public.photo_regions WHERE region_id = %s",  # noqa: S608
                (int(region_id),),
            )
            row = cur.fetchone()

    return _row_to_dict(row) if row is not None else None


def get_billboard_region(photo_id: str) -> dict | None:
    """Primary/largest stored billboard region of a photo."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_COLUMNS} FROM public.photo_regions
                WHERE photo_id = %s AND kind = 'billboard'
                ORDER BY crop_index, region_id
                LIMIT 1
                """,  # noqa: S608
                (photo_id,),
            )
            row = cur.fetchone()

    return _row_to_dict(row) if row is not None else None


def get_billboard_regions(photo_id: str) -> list[dict]:
    """All detected billboard crop rows, largest/primary first."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM public.photo_regions "
                "WHERE photo_id = %s AND kind = 'billboard' "
                "ORDER BY crop_index, region_id",  # noqa: S608
                (photo_id,),
            )
            rows = cur.fetchall()
    return [_row_to_dict(row) for row in rows]


def list_regions(photo_id: str) -> list[dict]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_COLUMNS} FROM public.photo_regions
                WHERE photo_id = %s
                ORDER BY crop_index, region_id
                """,  # noqa: S608
                (photo_id,),
            )
            rows = cur.fetchall()

    return [_row_to_dict(row) for row in rows]


def get_qwen_frequency_snapshot(*, date_from: str, date_to: str, use_aliases: bool = True) -> dict:
    """Crop-occurrence frequency by client/brand in an inclusive capture range."""

    alias_client = (
        "LEFT JOIN public.client_aliases AS ca "
        "ON ca.kind='client' AND LOWER(ca.alias)=LOWER(q.qwen_fields->>'client') "
        if use_aliases else ""
    )
    alias_brand = (
        "LEFT JOIN public.client_aliases AS ba "
        "ON ba.kind='brand' AND LOWER(ba.alias)=LOWER(q.qwen_fields->>'brand') "
        if use_aliases else ""
    )
    client_name = "COALESCE(ca.canonical, NULLIF(BTRIM(q.qwen_fields->>'client'), ''))" if use_aliases else "NULLIF(BTRIM(q.qwen_fields->>'client'), '')"
    brand_name = "COALESCE(ba.canonical, NULLIF(BTRIM(q.qwen_fields->>'brand'), ''))" if use_aliases else "NULLIF(BTRIM(q.qwen_fields->>'brand'), '')"
    sql = f"""
        WITH crop_observations AS (
            SELECT q.photo_id, q.crop_index,
                   {client_name} AS client_name,
                   {brand_name} AS brand_name
            FROM public.photo_regions AS q
            JOIN public.photos AS p ON p.photo_id=q.photo_id
            {alias_client}
            {alias_brand}
            WHERE q.kind='billboard' AND q.qwen_status='DONE'
              AND COALESCE(q.photo_taken_at,p.taken_at) >= %s::date
              AND COALESCE(q.photo_taken_at,p.taken_at) < (%s::date + interval '1 day')
        ), observations AS (
            SELECT 'client' AS kind, client_name AS canonical_name FROM crop_observations
            UNION ALL
            SELECT 'brand' AS kind, brand_name AS canonical_name FROM crop_observations
        )
        SELECT kind, canonical_name, count(*)
        FROM observations
        WHERE canonical_name IS NOT NULL
        GROUP BY kind, canonical_name
        ORDER BY kind, count(*) DESC, lower(canonical_name)
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(sql, (date_from, date_to))
            rows = cur.fetchall()
    result = {"client": [], "brand": []}
    for kind, name, count in rows:
        result[kind].append({"name": name, "count": int(count)})
    return result


def mark_qwen_running(region_id: int) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.photo_regions
                SET qwen_status = 'RUNNING',
                    qwen_error = NULL,
                    qwen_finished_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE region_id = %s
                """,
                (int(region_id),),
            )


def save_qwen_success(
    region_id: int,
    *,
    fields: dict[str, Any],
    model: str,
    time_sec: float,
) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.photo_regions
                SET qwen_status = 'DONE',
                    qwen_fields = %s,
                    qwen_model = %s,
                    qwen_time_sec = %s,
                    qwen_error = NULL,
                    qwen_finished_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE region_id = %s
                """,
                (Json(fields), str(model), float(time_sec), int(region_id)),
            )


def save_qwen_failure(region_id: int, error_message: str) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.photo_regions
                SET qwen_status = 'FAILED',
                    qwen_error = %s,
                    qwen_finished_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE region_id = %s
                """,
                (str(error_message), int(region_id)),
            )


def mark_plate_running(region_id: int) -> None:
    """Открывает попытку распознавания, не трогая последний успешный номер."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.photo_regions
                SET plate_attempt_status = 'RUNNING',
                    plate_attempt_error = NULL,
                    plate_attempt_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE region_id = %s
                """,
                (int(region_id),),
            )


# ---------------------------------------------------------------------------
# Сопоставление номера таблички с юридическим адресом (schema/064).
# ---------------------------------------------------------------------------


def get_known_plate_numbers() -> set[str]:
    """Активные номера конструкций из справочника (для разрешения конфликтов OCR)."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT btrim(number)
                FROM public.address_directory
                WHERE active
                  AND number IS NOT NULL
                  AND btrim(number) <> ''
                """
            )
            return {
                str(row[0])
                for row in cur.fetchall()
                if row[0] is not None and str(row[0]).strip()
            }


def map_number_to_address(number: str, address_ids: list[int]) -> int | None:
    """
    Адрес из выбранного пула, у которого сохранён этот номер конструкции.

    Возвращает `None`, если номер не задан, пул пуст или номер встречается у
    нескольких адресов: лучше не присвоить адрес, чем присвоить неверный.
    """

    value = "".join(ch for ch in str(number or "") if ch.isdigit())

    if not value or not address_ids:
        return None

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT address_id
                FROM public.address_directory
                WHERE active
                  AND address_id = ANY(%s)
                  AND btrim(number) = %s
                """,
                (list(address_ids), value),
            )
            rows = cur.fetchall()

    if len(rows) != 1:
        return None

    return int(rows[0][0])


def set_numbering_override(
    photo_id: str, address_id: int, *, plate_number: str | None = None
) -> bool:
    """
    Присвоить адрес по номеру, не перетирая ручную правку.

    `photo_address_overrides` — та же таблица, что и ручной выбор адреса в
    карточке фото; поэтому обновляем только автоматическую строку
    (`source='numbering'`), а `manual`/`legacy` сохраняют приоритет человека.
    `source`/`plate_number` отличают автоматику режима «только нумерация»
    от ручной правки.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.photo_address_overrides AS o
                    (photo_id, address_id, source, plate_number)
                VALUES (%s, %s, 'numbering', %s)
                ON CONFLICT (photo_id) DO UPDATE
                SET address_id = EXCLUDED.address_id,
                    plate_number = EXCLUDED.plate_number,
                    updated_at = CURRENT_TIMESTAMP
                WHERE o.source = 'numbering'
                """,
                (photo_id, int(address_id), plate_number),
            )
            return cur.rowcount > 0


def insert_synthetic_plate_region(
    photo_id: str,
    *,
    bbox_x: int,
    bbox_y: int,
    bbox_w: int,
    bbox_h: int,
    detector: str = "deep_scan_fullframe",
    crop_path: str = "",
    crop_width: int = 0,
    crop_height: int = 0,
    photo_taken_at: Any = None,
) -> int:
    """Create a minimal billboard region for a number found by deep scan.

    Used when billboard detector found no crop but deep scan read a number from
    the full frame. The result is stored as a normal photo_regions row so the
    photo_plate view and downstream logic can see the number.
    """

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.photo_regions (
                    photo_id, kind, crop_index, bbox_x, bbox_y, bbox_w, bbox_h,
                    score, detector, crop_path, crop_width, crop_height,
                    photo_taken_at
                )
                VALUES (%s, 'billboard', 0, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING region_id
                """,
                (
                    str(photo_id),
                    int(bbox_x),
                    int(bbox_y),
                    int(bbox_w),
                    int(bbox_h),
                    0.0,
                    str(detector),
                    str(crop_path),
                    int(crop_width),
                    int(crop_height),
                    photo_taken_at,
                ),
            )
            return int(cur.fetchone()[0])


def save_plate_result(
    region_id: int,
    *,
    status: str,
    number: str | None = None,
    suffix: str | None = None,
    text: str | None = None,
    confidence: float | None = None,
    variants: dict | None = None,
    crop_path: str | None = None,
    model: str | None = None,
    time_sec: float | None = None,
    error: str | None = None,
) -> None:
    """
    Persist one plate-OCR attempt and, on success, its last known result.

    ``DONE``/``REVIEW`` — результат попытки: обновляет ``plate_status`` и
    ``plate_number``. Если в новой попытке номера нет (``REVIEW``-конфликт
    вариантов или ничего не прочитано), последний известный номер и его
    поля (суффикс, текст, уверенность) сохраняются: ``COALESCE``/``CASE`` не
    дают пустому повтору стереть ранее прочитанный номер. ``FAILED`` и
    ``SKIPPED`` пишут только ``plate_attempt_*``: последний успешный номер
    сохраняется, иначе неудачный повтор стирал бы хорошее чтение.

    Номер не всегда есть — это нормальное состояние, а не ошибка.
    """

    success = str(status) in {"DONE", "REVIEW"}

    with get_connection() as conn:
        with conn.cursor() as cur:
            if success:
                cur.execute(
                    """
                    UPDATE public.photo_regions
                    SET plate_attempt_status = %s,
                        plate_attempt_error = %s,
                        plate_attempt_at = CURRENT_TIMESTAMP,
                        plate_status = %s,
                        plate_number = COALESCE(%s::text, plate_number),
                        plate_suffix = CASE WHEN %s::text IS NOT NULL
                                            THEN %s ELSE plate_suffix END,
                        plate_text = CASE WHEN %s::text IS NOT NULL
                                          THEN %s ELSE plate_text END,
                        plate_confidence = CASE WHEN %s::text IS NOT NULL
                                                THEN %s::real ELSE plate_confidence END,
                        plate_variants = %s,
                        plate_crop_path = COALESCE(%s::text, plate_crop_path),
                        plate_model = %s,
                        plate_time_sec = %s,
                        plate_error = NULL,
                        plate_finished_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE region_id = %s
                    """,
                    (
                        str(status),
                        error,
                        str(status),
                        number,
                        number,
                        suffix,
                        number,
                        text,
                        number,
                        confidence,
                        Json(variants) if variants is not None else None,
                        crop_path,
                        model,
                        time_sec,
                        int(region_id),
                    ),
                )
            else:
                cur.execute(
                    """
                    UPDATE public.photo_regions
                    SET plate_attempt_status = %s,
                        plate_attempt_error = %s,
                        plate_attempt_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE region_id = %s
                    """,
                    (str(status), error, int(region_id)),
                )

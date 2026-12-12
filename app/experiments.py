"""Сохранение результатов экспериментов в БД для будущих сравнений.

Экспериментальные скрипты (number-first, dry-run арбитраж) пишут report.json
в data/experiments/ — gitignored папку одного диска. Эта таблица —
дубль отчёта в БД: полный JSON + git-коммит и параметры прогона, чтобы
можно было сравнить «стало/было» по цифрам, а не по файлам.
"""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any


def current_git_commit() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001 - эксперимент не должен падать из-за git
        return None


def _generated_at(report: dict[str, Any]) -> datetime | str | None:
    value = report.get("generated_at")
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return value


def save_experiment_result(
    *,
    kind: str,
    name: str,
    report: dict[str, Any],
    params: dict[str, Any] | None = None,
    source_path: str | Path | None = None,
    git_commit: str | None = None,
    row_count: int | None = None,
    replace: bool = False,
) -> int | None:
    """Вставить отчёт в experiment_results; вернуть id или None при ошибке БД."""
    from psycopg.types.json import Json

    from app.ingest.database import get_connection

    source = str(source_path) if source_path is not None else None

    try:
        with get_connection() as conn, conn.cursor() as cur:
            if replace and source is not None:
                cur.execute(
                    "DELETE FROM public.experiment_results "
                    "WHERE kind = %s AND source_path = %s",
                    (kind, source),
                )
            cur.execute(
                """
                INSERT INTO public.experiment_results
                    (kind, name, git_commit, params, report, source_path,
                     row_count, generated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    kind,
                    name,
                    git_commit,
                    Json(params or {}),
                    Json(report),
                    source,
                    row_count,
                    _generated_at(report),
                ),
            )
            row = cur.fetchone()
            return int(row[0]) if row is not None else None
    except Exception as exc:  # noqa: BLE001 - БД не должна валить эксперимент
        print(f"experiment_results: не сохранилось в БД ({type(exc).__name__}: {exc})")
        return None


def save_experiment_photo_rows(
    experiment_id: int,
    rows: list[dict[str, Any]],
    *,
    replace: bool = True,
) -> int:
    """Сохранить попарные строки эксперимента (actual.jsonl) в БД.

    Каждая строка — dict с photo_id и полями режима/таймингов/кандидатов;
    неизвестные поля целиком уходят в payload. Возвращает число строк.
    """
    from psycopg.types.json import Json

    from app.ingest.database import get_connection

    if not rows:
        return 0

    def _num(row: dict[str, Any], key: str) -> float | None:
        value = row.get(key)
        return float(value) if isinstance(value, (int, float)) else None

    def _text(row: dict[str, Any], key: str) -> str | None:
        value = row.get(key)
        return str(value) if value is not None else None

    params = [
        (
            experiment_id,
            str(row.get("photo_id") or ""),
            _text(row, "mode"),
            _num(row, "embed_sec"),
            _num(row, "descriptor_sec"),
            _num(row, "filtered_rank_sec"),
            _num(row, "full_rank_sec"),
            _text(row, "filtered_best"),
            _text(row, "full_best"),
            _num(row, "filtered_score"),
            _num(row, "full_score"),
            _num(row, "filtered_margin"),
            _num(row, "full_margin"),
            _text(row, "error"),
            Json(row),
        )
        for row in rows
        if row.get("photo_id") is not None
    ]

    with get_connection() as conn, conn.cursor() as cur:
        if replace:
            cur.execute(
                "DELETE FROM public.experiment_photo_rows WHERE experiment_id = %s",
                (experiment_id,),
            )
        cur.executemany(
            """
            INSERT INTO public.experiment_photo_rows
                (experiment_id, photo_id, mode, embed_sec, descriptor_sec,
                 filtered_rank_sec, full_rank_sec, filtered_best, full_best,
                 filtered_score, full_score, filtered_margin, full_margin,
                 error, payload)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            params,
        )

    return len(params)

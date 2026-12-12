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

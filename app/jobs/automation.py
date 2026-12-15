"""
Automation scheduler (single-row `automation_settings` + таймеры).

Один тик — это нажатие кнопки «Обновление базы»: создаётся обычный прогон
пайплайна (mode=``schedule``), этапы идут последовательно (Инспекция →
Превью → Нумерация → DINO → Гибрид → Арбитраж → QWEN последним), а этапы,
выключенные в своих вкладках (Нумерация, QWEN в пайплайне), пропускаются
самими стадиями. Планировщик ничего не читает и не удаляет сам — только
ставит прогон в работу. Выключен по умолчанию; включить явно.

Расписание: интервал либо несколько таймеров в определённое время суток
(таблица ``automation_timers``, schema/070; прежнее ``daily_time`` — фолбэк).
Тик вручную: POST /v1/automation/run.
"""

from __future__ import annotations

import datetime

from typing import Any

from app import settings_store
from app.ingest.database import get_connection

# Профиль пайплайна: gpu — текущий рабочий; cpu — в разработке и пока
# недоступен для включения (см. docs/cpu_pipeline_proposal.md).
PIPELINE_PROFILE_KEY = "pipeline_profile"
PIPELINE_PROFILES = ("gpu", "cpu")
DEFAULT_PIPELINE_PROFILE = "gpu"


def get_pipeline_profile() -> dict:
    profile = str(settings_store.get(PIPELINE_PROFILE_KEY) or DEFAULT_PIPELINE_PROFILE)
    if profile not in PIPELINE_PROFILES:
        profile = DEFAULT_PIPELINE_PROFILE
    return {
        "profile": profile,
        "available": ["gpu"],
        "cpu_available": False,
    }


def set_pipeline_profile(profile: str) -> dict:
    value = str(profile or "").strip().lower()
    if value not in PIPELINE_PROFILES:
        raise ValueError("profile must be gpu or cpu")
    if value == "cpu":
        raise ValueError("CPU-профиль пока недоступен")
    settings_store.set_value(PIPELINE_PROFILE_KEY, value)
    return get_pipeline_profile()

_SETTINGS_COLUMNS = (
    "enabled, interval_minutes, mode, daily_time, auto_qwen, last_tick, "
    "updated_at"
)


def _row_to_settings(row) -> dict:
    return {
        "enabled": bool(row[0]),
        "interval_minutes": int(row[1]),
        "mode": row[2] or "interval",
        "daily_time": row[3].strftime("%H:%M") if row[3] else None,
        "auto_qwen": bool(row[4]),
        "last_tick": row[5],
        "updated_at": row[6],
    }


def last_run() -> dict | None:
    """Latest scheduler tick: date, status, counts and log availability."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.run_history')")

            if cur.fetchone()[0] is None:
                return None

            cur.execute(
                """
                SELECT run_id, status, started_at, finished_at, counts,
                       message, error_count, (log_path IS NOT NULL) AS has_log
                FROM public.run_history
                WHERE kind = 'scheduler'
                ORDER BY run_id DESC
                LIMIT 1
                """
            )
            row = cur.fetchone()

    if row is None:
        return None

    return {
        "run_id": int(row[0]),
        "status": row[1],
        "started_at": row[2],
        "finished_at": row[3],
        "counts": row[4] or {},
        "message": row[5],
        "error_count": int(row[6] or 0),
        "has_log": bool(row[7]),
    }


def list_timers() -> list[dict]:
    """Таймеры запуска в определённое время суток, по возрастанию времени."""

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT timer_id, run_at, enabled
                    FROM public.automation_timers
                    ORDER BY run_at, timer_id
                    """
                )
                rows = cur.fetchall()
    except Exception:  # noqa: BLE001 - БД без миграции 070: таймеров нет
        return []

    return [
        {
            "timer_id": int(row[0]),
            "time": row[1].strftime("%H:%M") if hasattr(row[1], "strftime") else str(row[1])[:5],
            "enabled": bool(row[2]),
        }
        for row in rows
    ]


def _validate_time(value: str) -> str:
    text = str(value).strip()

    try:
        parsed = datetime.time.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("time must be HH:MM") from exc

    return parsed.strftime("%H:%M")


def add_timer(value: str, *, enabled: bool = True) -> list[dict]:
    """Добавить таймер (дубль времени обновляет включённость)."""

    run_at = _validate_time(value)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.automation_timers (run_at, enabled)
                VALUES (%s::time, %s)
                ON CONFLICT (run_at) DO UPDATE SET enabled = EXCLUDED.enabled
                """,
                (run_at, bool(enabled)),
            )

    return list_timers()


def set_timer_enabled(timer_id: int, enabled: bool) -> list[dict]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.automation_timers SET enabled = %s WHERE timer_id = %s",
                (bool(enabled), int(timer_id)),
            )

            if cur.rowcount == 0:
                raise ValueError("timer not found")

    return list_timers()


def delete_timer(timer_id: int) -> list[dict]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM public.automation_timers WHERE timer_id = %s",
                (int(timer_id),),
            )

            if cur.rowcount == 0:
                raise ValueError("timer not found")

    return list_timers()


def get_settings() -> dict:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_SETTINGS_COLUMNS} FROM public.automation_settings "  # noqa: S608
                "WHERE id = 1"
            )
            row = cur.fetchone()

    result = _row_to_settings(row)
    result["timers"] = list_timers()
    result["last_run"] = last_run()
    return result


def update_settings(
    *,
    enabled: bool | None = None,
    interval_minutes: int | None = None,
    mode: str | None = None,
    daily_time: str | None = None,
    auto_qwen: bool | None = None,
) -> dict:
    """Update only the supplied fields; return the resulting settings."""

    assignments: list[str] = []
    params: list[Any] = []

    if enabled is not None:
        assignments.append("enabled = %s")
        params.append(bool(enabled))
    if interval_minutes is not None:
        assignments.append("interval_minutes = %s")
        params.append(int(interval_minutes))
    if mode is not None:
        if mode not in ("interval", "daily"):
            raise ValueError("mode must be 'interval' or 'daily'")
        assignments.append("mode = %s")
        params.append(mode)
    if daily_time is not None:
        value = str(daily_time).strip()
        if value:
            try:
                datetime.time.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("daily_time must be HH:MM") from exc
            assignments.append("daily_time = %s")
            params.append(value)
        else:
            assignments.append("daily_time = NULL")
    if auto_qwen is not None:
        assignments.append("auto_qwen = %s")
        params.append(bool(auto_qwen))

    if assignments:
        assignments.append("updated_at = CURRENT_TIMESTAMP")
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.automation_settings SET "
                    + ", ".join(assignments)
                    + " WHERE id = 1",
                    params,
                )

    return get_settings()


def is_due(settings: dict) -> bool:
    """
    True when the scheduler should run.

    Interval mode: enough time passed since the last tick. Daily mode: the
    configured time has arrived today and the scheduler has not ticked since.
    """

    if not settings["enabled"]:
        return False

    now = datetime.datetime.now()
    last = settings["last_tick"]

    if settings.get("mode") == "daily":
        targets: list[datetime.time] = []

        for timer in settings.get("timers") or []:
            if not timer.get("enabled", True):
                continue

            raw = timer.get("time") or timer.get("run_at")

            if raw:
                try:
                    targets.append(
                        raw if isinstance(raw, datetime.time) else datetime.time.fromisoformat(str(raw)[:5])
                    )
                except ValueError:
                    continue

        if not targets and settings.get("daily_time"):
            targets = [datetime.time.fromisoformat(settings["daily_time"])]

        for target in targets:
            if now.time() < target:
                continue

            if last is None:
                return True

            if last.date() < now.date() or (
                last.date() == now.date() and last.time() < target
            ):
                return True

        return False

    if last is None:
        return True

    elapsed = now - last
    return elapsed >= datetime.timedelta(minutes=settings["interval_minutes"])


def _start_pipeline_run() -> int:
    """
    Имитация кнопки «Обновление базы»: обычный прогон mode=``schedule``.

    Папку берём настроенную в Инспекторе, глубину — стандартную (неделя по
    дате файла), окно incremental — как у ручного запуска (после прошлого
    завершённого прогона). Этапы выключенные в своих вкладках пропускают
    сами стадии пайплайна.
    """

    from app.api.sources import current_folder
    from app.supervisor import runs as pipeline_runs

    run = pipeline_runs.create_run(
        mode="schedule",
        folder=current_folder() or None,
    )

    return int(run["run_id"])


# Advisory lock key so only one tick can create work at a time.
_TICK_LOCK_KEY = 0x5CE7E1


def run_tick(*, force: bool = False) -> dict:
    """
    Enqueue one round of automatic work.

    Serialized with a PostgreSQL advisory lock, so two workers (or a manual
    tick overlapping the loop) cannot both create the same DINO batch / QWEN
    jobs. Does nothing when disabled (unless *force*), when not yet due, or
    when there is nothing new to process.
    """

    settings = get_settings()

    if not settings["enabled"] and not force:
        return {"skipped": "disabled"}

    if not force and not is_due(settings):
        return {"skipped": "not_due"}

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_TICK_LOCK_KEY,))
            locked = bool(cur.fetchone()[0])

        if not locked:
            return {"skipped": "locked"}

        history_id = None
        try:
            from app.runs import coordination

            try:
                with coordination.launch_guard():
                    active = coordination.active_operation()
                    if active:
                        return {"skipped": f"{active['kind']}_active"}

                    current = get_settings()
                    if not current["enabled"] and not force:
                        return {"skipped": "disabled"}
                    if not force and not is_due(current):
                        return {"skipped": "not_due"}

                    history_id = _create_scheduler_history()
                    result = _run_tick_locked(current, history_id=history_id)
            except coordination.OperationBusy:
                return {"skipped": "launch_busy"}
        except Exception as exc:
            _finalize_scheduler_failure(history_id, exc)
            raise
        finally:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (_TICK_LOCK_KEY,))
        return result


def _create_scheduler_history() -> int | None:
    try:
        from app.runs import history

        return history.create_run(
            kind="scheduler",
            mode="schedule",
            title="Тик планировщика",
            status="RUNNING",
            started=True,
        )
    except Exception:
        # History is observational; it must not block scheduling.
        return None


def _finalize_scheduler_failure(run_id: int | None, exc: Exception) -> None:
    if run_id is None:
        return
    try:
        from app.runs import history

        run = history.get_run(run_id)
        if run is not None and not run["enqueue_complete"]:
            history.finish_enqueue(
                run_id,
                total=int(run["counts"].get("jobs_total", 0)),
            )
        run = history.get_run(run_id)
        jobs_total = int(run["counts"].get("jobs_total", 0)) if run else 0
        history.update_run(
            run_id,
            status=None if jobs_total else "FAILED",
            message=f"Ошибка тика планировщика: {type(exc).__name__}",
            finished=not jobs_total,
            error_count_delta=1,
            log_lines=[f"scheduler tick failed: {type(exc).__name__}"],
        )
    except Exception:
        # Do not mask the scheduling failure with a history failure.
        return


def _run_tick_locked(settings: dict, *, history_id: int | None = None) -> dict:
    """
    Один тик = один прогон «Обновление базы».

    Этапы идут последовательно в порядке пайплайна, QWEN — последним;
    выключенные в своих вкладках этапы пропускаются. Если прогон уже идёт,
    тик пропускается (``skipped=pipeline_active``), а не ставит второй.
    """

    from app.supervisor.runs import PipelineBusy

    result: dict = {
        "pipeline_run_id": None,
        "dino_batch_id": None,
        "qwen_jobs": 0,
    }

    try:
        run_id = _start_pipeline_run()
    except PipelineBusy:
        result["skipped"] = "pipeline_active"

        if history_id is not None:
            _finish_scheduler_history(history_id, total=0, skipped=1)

        return result

    result["pipeline_run_id"] = run_id

    if history_id is not None:
        _finish_scheduler_history(history_id, total=1, skipped=0)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.automation_settings "
                "SET last_tick = CURRENT_TIMESTAMP WHERE id = 1"
            )

    return result


def _finish_scheduler_history(run_id: int, *, total: int, skipped: int) -> None:
    try:
        from app.runs import history

        if skipped:
            history.update_run(
                run_id,
                counts_delta={"skipped": skipped},
                log_lines=[f"skipped/deduplicated jobs: {skipped}"],
            )
        history.finish_enqueue(run_id, total=total)
    except Exception:
        # Jobs are authoritative; history failures must not undo enqueued work.
        return

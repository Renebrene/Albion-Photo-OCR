"""
Resumable pipeline supervisor.

One *run* walks the fixed stages INGEST -> PREVIEW -> DINO -> HYBRID -> QWEN.
The supervisor is a thin, stateless orchestrator: on every tick it looks at the
run row, enqueues the child work the manual flows already produce (INGEST_DIR,
PHOTO_PREVIEW, DINO_BATCH, HYBRID_RUN, QWEN_PHOTO) and advances to the next
stage when that work is finished. It never runs inference, never reads or
writes source media itself, and never rewrites the DINO/HYBRID/QWEN runners.

Design points that matter:

* **Immutable input snapshot.** When INGEST starts, the folder listing is frozen
  in ``manifest["files"]`` and, once INGEST completes, a ``photo_cutoff``
  timestamp is recorded. A run that is stopped and later *resumed* therefore
  never picks up media that appeared while it was stopped. A *restart*
  (``Заново``) is a brand-new run with a fresh snapshot; steps that are already
  done are skipped by the existing idempotency (registered files, valid
  previews, DONE DINO runs, existing QWEN rows).
* **Cooperative stop.** ``request_stop`` only sets a flag; the next tick marks
  the run STOPPED. Child jobs already in flight finish on their own — the
  supervisor does not kill an in-progress DINO/QWEN step.
* **Single active run** is enforced by a partial unique index (PENDING/RUNNING);
  starting a new run supersedes a stopped one.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from psycopg.types.json import Json

from app.dino import database as dino_db
from app.hybrid import database as hybrid_db
from app.ingest.database import get_connection
from app.jobs import database as jobs_db

logger = logging.getLogger(__name__)
from app.preview.queue import enqueue_missing_previews

STAGES: tuple[str, ...] = (
    "INGEST", "PREVIEW", "OCR", "DINO", "HYBRID", "ARBITRATION", "QWEN",
)


def _stage_order(pipeline_mode: object) -> tuple[str, ...]:
    """Порядок стадий по режиму пайплайна (A/B/C) для нового прогона.

    B (number_first, дефолт) — STAGES: OCR до DINO, чтобы номер мог
    пропустить DINO. A (legacy) — DINO, затем OCR. C (dino_first_disputed)
    — DINO и HYBRID для всех, OCR только спорных вердиктов, затем арбитраж.
    """
    head = ("INGEST", "PREVIEW")
    tail = ("ARBITRATION", "QWEN")
    if pipeline_mode == "legacy":
        return head + ("DINO", "OCR", "HYBRID") + tail
    if pipeline_mode == "dino_first_disputed":
        return head + ("DINO", "HYBRID", "OCR") + tail
    return STAGES

# Глубина сканирования новых фото по умолчанию — неделя. Инспектор не обходит
# весь том заново: уже зарегистрированные файлы он и так пропускает, но сам
# обход большого дерева на каждом запуске стоит времени.
DEFAULT_SCAN_DAYS = 7
MODES = ("manual", "schedule", "outofqueue")
_ACTIVE = ("PENDING", "RUNNING")

# Advisory-lock key base so one tick per run is serialised across workers.
_LOCK_BASE = 0x5CE7_2000

_RUN_COLUMNS = (
    "run_id, mode, status, stage, stop_requested, folder, manifest, counts, "
    "message, created_by, created_at, started_at, finished_at, updated_at"
)
# Те же поля без манифеста. В манифесте лежит список ВСЕХ имён файлов прогона:
# на корпусе в 57 тысяч фото это 3,4 МБ JSONB, и чтение строки ради стадий
# тянет их с диска (0,26 с вместо 0,02 с — аудит 28.10.2026). Интерфейсу нужны
# только стадии, поэтому статус и список прогонов читаются без манифеста, а
# супервизор (возобновление прогона) — с ним, как раньше.
_RUN_COLUMNS_LIGHT = (
    "run_id, mode, status, stage, stop_requested, folder, counts, "
    "message, created_by, created_at, started_at, finished_at, updated_at"
)
_STAGE_COLUMNS = (
    "run_id, stage, position, status, total_count, done_count, failed_count, "
    "ref, message, started_at, finished_at"
)


class PipelineBusy(RuntimeError):
    """Raised when a run is already active and a second one is requested."""


def _run_row(row) -> dict:
    return {
        "run_id": int(row[0]),
        "mode": str(row[1]),
        "status": str(row[2]),
        "stage": str(row[3]),
        "stop_requested": bool(row[4]),
        "folder": row[5],
        "manifest": row[6] or {},
        "counts": row[7] or {},
        "message": row[8],
        "created_by": row[9],
        "created_at": row[10],
        "started_at": row[11],
        "finished_at": row[12],
        "updated_at": row[13],
    }


def _run_row_light(row) -> dict:
    """Строка прогона без манифеста (SELECT без этой колонки)."""

    return {
        "run_id": int(row[0]),
        "mode": str(row[1]),
        "status": str(row[2]),
        "stage": str(row[3]),
        "stop_requested": bool(row[4]),
        "folder": row[5],
        "counts": row[6] or {},
        "message": row[7],
        "created_by": row[8],
        "created_at": row[9],
        "started_at": row[10],
        "finished_at": row[11],
        "updated_at": row[12],
    }


def _stage_row(row) -> dict:
    return {
        "run_id": int(row[0]),
        "stage": str(row[1]),
        "position": int(row[2]),
        "status": str(row[3]),
        "total_count": int(row[4]),
        "done_count": int(row[5]),
        "failed_count": int(row[6]),
        "ref": row[7] or {},
        "message": row[8],
        "started_at": row[9],
        "finished_at": row[10],
    }


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def get_run(run_id: int, *, with_manifest: bool = True) -> dict | None:
    """
    Прогон по номеру.

    `with_manifest=False` не читает колонку манифеста: она нужна супервизору для
    возобновления, а интерфейсу — нет (см. `_RUN_COLUMNS_LIGHT`).
    """

    columns = _RUN_COLUMNS if with_manifest else _RUN_COLUMNS_LIGHT
    mapper = _run_row if with_manifest else _run_row_light

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {columns} FROM public.pipeline_runs WHERE run_id = %s",  # noqa: S608
                (int(run_id),),
            )
            row = cur.fetchone()

    return mapper(row) if row is not None else None


def get_stages(run_id: int) -> list[dict]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_STAGE_COLUMNS} FROM public.pipeline_run_stages "  # noqa: S608
                "WHERE run_id = %s ORDER BY position",
                (int(run_id),),
            )
            rows = cur.fetchall()

    return [_stage_row(row) for row in rows]


def get_run_with_stages(run_id: int, *, with_manifest: bool = True) -> dict | None:
    run = get_run(run_id, with_manifest=with_manifest)
    if run is None:
        return None
    run["stages"] = get_stages(run_id)
    return run


def active_run(*, with_manifest: bool = True) -> dict | None:
    columns = _RUN_COLUMNS if with_manifest else _RUN_COLUMNS_LIGHT
    mapper = _run_row if with_manifest else _run_row_light

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {columns} FROM public.pipeline_runs "  # noqa: S608
                "WHERE status IN ('PENDING', 'RUNNING') ORDER BY run_id DESC LIMIT 1"
            )
            row = cur.fetchone()

    return mapper(row) if row is not None else None


def latest_run(*, with_manifest: bool = True) -> dict | None:
    columns = _RUN_COLUMNS if with_manifest else _RUN_COLUMNS_LIGHT
    mapper = _run_row if with_manifest else _run_row_light

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {columns} FROM public.pipeline_runs "  # noqa: S608
                "ORDER BY run_id DESC LIMIT 1"
            )
            row = cur.fetchone()

    return mapper(row) if row is not None else None


def list_runs(*, limit: int = 20, with_manifest: bool = True) -> list[dict]:
    limit = max(1, min(int(limit), 100))
    columns = _RUN_COLUMNS if with_manifest else _RUN_COLUMNS_LIGHT
    mapper = _run_row if with_manifest else _run_row_light

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {columns} FROM public.pipeline_runs "  # noqa: S608
                "ORDER BY run_id DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()

    return [mapper(row) for row in rows]


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def create_run(
    *,
    mode: str = "manual",
    folder: str | None = None,
    created_by: str | None = None,
    skip_qwen: bool = False,
    skip_refine: bool = False,
    scan_days: int | None = DEFAULT_SCAN_DAYS,
    full_recheck: bool = False,
    pipeline_mode: str | None = None,
    sample_photo_ids: list[str] | None = None,
) -> dict:
    """
    Start a new run, superseding any stopped run.

    *scan_days* — глубина сканирования новых фото: инспектор берёт только файлы,
    изменённые за этот период (по дате файла). По умолчанию неделя: повторный
    обход всего тома на каждом запуске не нужен, старые копии подхватываются
    явным выбором «Все даты» (None).

    Raises PipelineBusy when a PENDING/RUNNING run already exists (enforced by
    the partial unique index as well, so two concurrent callers cannot both
    win).
    """

    if mode not in MODES:
        raise ValueError(f"unsupported mode: {mode}")

    # Режим пайплайна фиксируется в манифесте: продолжение прогона через день
    # не должно менять порядок этапов. Явный аргумент важнее настройки.
    from app.pipeline import config as pipeline_config

    run_pipeline_mode = pipeline_mode or pipeline_config.resolve_mode()
    if run_pipeline_mode not in pipeline_config.VALID_MODES:
        run_pipeline_mode = pipeline_config.DEFAULT_MODE

    from psycopg import errors as pg_errors

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE public.pipeline_runs
                    SET status = 'SUPERSEDED',
                        finished_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE status = 'STOPPED'
                    """
                )
                # Граница «новых» фото: всё, что зарегистрировано после
                # прошлого завершённого прогона. Старый корпус автоматически
                # не переобрабатывается (владелец, 21.11.2026); для него есть
                # ручные «Дописать отсутствующие», DINO-батч и дозаполнение.
                cur.execute(
                    "SELECT max(finished_at) FROM public.pipeline_runs"
                    " WHERE status = 'DONE'"
                )
                previous_finished = cur.fetchone()[0]

                cur.execute(
                    """
                    INSERT INTO public.pipeline_runs
                        (mode, status, stage, folder, created_by, manifest,
                         started_at)
                    VALUES (%s, 'RUNNING', 'INGEST', %s, %s, %s,
                            CURRENT_TIMESTAMP)
                    RETURNING run_id
                    """,
                    (
                        mode,
                        folder,
                        created_by,
                        Json(
                            {
                                **({"skip_qwen": True} if skip_qwen else {}),
                                **({"skip_refine": True} if skip_refine else {}),
                                **({"scan_days": int(scan_days)} if scan_days else {}),
                                **({"full_recheck": True} if full_recheck else {}),
                                "pipeline_mode": run_pipeline_mode,
                                **(
                                    {"sample_photo_ids": [str(x) for x in sample_photo_ids]}
                                    if sample_photo_ids
                                    else {}
                                ),
                                **(
                                    {"photo_since": previous_finished.isoformat(sep=" ")}
                                    # Сэмпл-прогон не ограничиваем окном: фото сэмпла
                                    # старше окна иначе молча скипают все стадии.
                                    if previous_finished is not None
                                    and not full_recheck
                                    and not sample_photo_ids
                                    else {}
                                ),
                            }
                        ),
                    ),
                )
                run_id = int(cur.fetchone()[0])
                for position, stage in enumerate(_stage_order(run_pipeline_mode)):
                    cur.execute(
                        """
                        INSERT INTO public.pipeline_run_stages
                            (run_id, stage, position)
                        VALUES (%s, %s, %s)
                        """,
                        (run_id, stage, position),
                    )
    except pg_errors.UniqueViolation as exc:  # pragma: no cover - race path
        raise PipelineBusy("pipeline run already active") from exc

    result = get_run_with_stages(run_id)
    try:
        from app.runs import history as run_history

        run_history.sync_pipeline(result)
    except Exception as exc:  # noqa: BLE001 - history is observational
        logger.warning("pipeline history sync failed (%s)", type(exc).__name__)
    return result


def request_stop(run_id: int, *, stopped_by: str | None = None) -> bool:
    """
    Ask the supervisor to stop (pause) the run at the next tick (cooperative).

    `stopped_by` попадает в сообщение прогона, а оно — в журнал запусков: по
    нему видно, кто и когда приостановил процесс. Перезапуск с главной
    страницы продолжает с того же места (`resume_run`), ничего не пересчитывая.
    """

    message = "приостановлено пользователем"
    if stopped_by:
        message = f"{message} {stopped_by}"

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.pipeline_runs
                SET stop_requested = TRUE,
                    message = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE run_id = %s AND status IN ('PENDING', 'RUNNING')
                """,
                (message, int(run_id)),
            )
            changed = cur.rowcount == 1

    # A run whose current stage is not in flight stops immediately; a stage that
    # is RUNNING waits for the next tick (in-flight child jobs finish on their
    # own, the supervisor does not kill them).
    if changed:
        run = get_run(run_id)
        raw = _raw_stage(run_id, run["stage"]) if run is not None else None
        if raw is not None and _stage_row(raw)["status"] in ("PENDING", "DONE", "SKIPPED"):
            _finish_run(run_id, "STOPPED", message=message)
        _sync_history(run_id)

    return changed


def resume_run(run_id: int) -> bool:
    """Resume a STOPPED run; refuses when another run is active."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM public.pipeline_runs "
                "WHERE status IN ('PENDING', 'RUNNING') AND run_id <> %s",
                (int(run_id),),
            )
            if cur.fetchone() is not None:
                raise PipelineBusy("another pipeline run is active")
            cur.execute(
                """
                UPDATE public.pipeline_runs
                SET status = 'RUNNING',
                    stop_requested = FALSE,
                    finished_at = NULL,
                    message = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE run_id = %s AND status = 'STOPPED'
                """,
                (int(run_id),),
            )
            changed = cur.rowcount == 1

    if changed:
        # Jobs paused by the stop go back to PENDING; the run continues from
        # the same stage and does not redo finished work.
        jobs_db.resume_paused_for_pipeline(run_id)
        _sync_history(run_id)
    return changed


# ---------------------------------------------------------------------------
# Ticking
# ---------------------------------------------------------------------------


def tick(run_id: int | None = None) -> dict:
    """Advance the active run (or the given one) by one step."""

    run = get_run(run_id) if run_id is not None else active_run()

    if run is None:
        return {"skipped": "no run"}
    if run["status"] not in _ACTIVE:
        return {"skipped": f"status {run['status']}"}

    lock = _LOCK_BASE + int(run["run_id"])

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (lock,))
            if not cur.fetchone()[0]:
                return {"skipped": "locked"}

        try:
            result = _advance(int(run["run_id"]))
            _sync_history(int(run["run_id"]))
            return result
        finally:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (lock,))


def _advance(run_id: int) -> dict:
    run = get_run(run_id)

    if run is None or run["status"] not in _ACTIVE:
        return {"skipped": "no active run"}

    if run["stop_requested"]:
        # Pause the run's queued child jobs: otherwise PREVIEW/QWEN jobs keep
        # the workers busy long after the run is marked STOPPED. Jobs already
        # running finish on their own, as documented.
        paused = jobs_db.pause_pending_for_pipeline(
            run_id,
            run.get("started_at") or run.get("created_at"),
        )
        # Сообщение о приостановке уже написано в request_stop (с именем
        # пользователя) — дополняем его числом приостановленных заданий, а не
        # затираем.
        _finish_run(
            run_id,
            "STOPPED",
            message=(
                f"{run.get('message') or 'приостановлено пользователем'}; "
                f"заданий приостановлено: {paused}"
            ),
        )
        return {"outcome": "STOPPED"}

    stage = run["stage"]
    row = _stage_row(_raw_stage(run_id, stage))
    outcome = _HANDLERS[stage](run, row)
    result = outcome.get("outcome")

    if result == "WAIT":
        _apply_progress(run_id, stage, outcome)
        return {"outcome": "WAIT", "stage": stage, "progress": outcome}

    if result in ("DONE", "SKIPPED"):
        _complete_stage(run_id, stage, outcome)
        nxt = _next_stage(
            stage, _stage_order((run.get("manifest") or {}).get("pipeline_mode"))
        )

        if nxt is None:
            _finish_run(run_id, "DONE", message="база обновлена")
            return {"outcome": "DONE", "stage": stage}

        _update_run(run_id, stage=nxt)
        return {"outcome": "ADVANCED", "stage": nxt}

    message = outcome.get("message")
    _fail_stage(run_id, stage, message)
    _finish_run(run_id, "FAILED", message=message)
    return {"outcome": "FAILED", "stage": stage, "message": message}


# ---------------------------------------------------------------------------
# Stage handlers
# ---------------------------------------------------------------------------


def _qwen_in_pipeline() -> bool:
    """Настройка «Запускать QWEN в обновлении базы» (по умолчанию включена)."""

    try:
        from app.qwen import processor as qwen_processor

        return bool(qwen_processor.in_pipeline())
    except Exception:  # noqa: BLE001 - без настроек считаем QWEN включённым
        return True


def _stage_ingest(run: dict, stage: dict) -> dict:
    folder = run["folder"]

    if not folder:
        return {"outcome": "SKIPPED", "message": "папка не задана"}

    manifest = dict(run["manifest"] or {})

    if stage["status"] == "PENDING":
        if manifest.get("full_recheck"):
            from app.originals_sync import resync_originals

            originals_sync = resync_originals(folder)
            manifest["originals_sync"] = {
                key: value
                for key, value in originals_sync.items()
                if key != "renamed_ids"
            }

            if originals_sync.get("root_unavailable"):
                _update_run(run["run_id"], manifest=manifest)
                return {
                    "outcome": "FAILED",
                    "message": (
                        "originals root unavailable; nothing was removed or recalculated: "
                        + str(originals_sync["root_unavailable"])
                    ),
                }

            # Полный пересчёт снимает только автоматические назначения по
            # номеру; ручные `source='manual'` и legacy-правки сохраняются.
            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        DELETE FROM public.photo_address_overrides
                        WHERE source = 'numbering'
                        """
                    )

        # Окно сканирования фиксируется в манифесте при первом заходе: продолжение
        # прогона через день не должно расширять глубину само.
        scan_days = manifest.get("scan_days")

        full_recheck = bool(manifest.get("full_recheck"))
        if full_recheck:
            scan_days = None
            manifest["scan_from"] = None

        if scan_days and "scan_from" not in manifest:
            from datetime import date as date_type
            from datetime import timedelta

            manifest["scan_from"] = (
                date_type.today() - timedelta(days=int(scan_days))
            ).isoformat()

        if "files" not in manifest:
            try:
                manifest["files"] = _snapshot_files(
                    folder,
                    None if full_recheck else manifest.get("scan_from"),
                )
            except OSError as exc:
                return {"outcome": "FAILED", "message": f"не удалось прочитать папку: {exc}"}

        # Период уже применён к снимку: повторная фильтрация по mtime внутри
        # задания отбросила бы копии с сохранённой датой съёмки, которые снимок
        # как раз и включил (ctime). Снимок и есть граница прогона.
        job_id = jobs_db.enqueue_ingest(
            folder,
            only_files=manifest.get("files"),
        )

        if job_id is None:
            job_id = _find_active_job("INGEST_DIR", "directory", folder)

        _set_stage(
            run["run_id"], "INGEST",
            status="RUNNING",
            started_at_sql=True,
            ref={"job_id": job_id},
            total_count=len(manifest.get("files") or []),
        )
        _update_run(run["run_id"], manifest=manifest)
        return {"outcome": "WAIT"}

    job_id = (stage["ref"] or {}).get("job_id")

    if job_id is None:
        return {"outcome": "DONE"}

    job = jobs_db.get_job(int(job_id))

    if job is None:
        return {"outcome": "WAIT"}

    if job["status"] == "DONE":
        result = job["result"] or {}
        manifest["photo_cutoff"] = _db_now()

        # QWEN идёт последним этапом после арбитража (см. _stage_qwen):
        # ранний параллельный запуск читал бы адреса/кропы до арбитража
        # и делил GPU с OCR/DINO.
        _update_run(run["run_id"], manifest=manifest)
        return {
            "outcome": "DONE",
            "message": None,
            "counts": {
                "discovered": result.get("discovered"),
                "registered": result.get("registered"),
                "existing": result.get("existing"),
            },
            "total_count": int(result.get("discovered") or 0),
            # Готово — все обнаруженные файлы обработаны (existing+registered);
            # старый счётчик показывал только вновь зарегистрированные (0 при
            # повторном скане существующего корпуса).
            "done_count": int(
                result.get("discovered") or result.get("registered") or 0
            ),
        }

    if job["status"] in ("FAILED", "CANCELLED"):
        return {"outcome": "FAILED", "message": job.get("error_message") or job["status"]}

    # Surface the child job's live progress so the UI can show "обработано x/y".
    prog = job.get("progress") or {}
    done = prog.get("done")
    total = prog.get("total")

    if isinstance(done, int) and isinstance(total, int):
        return {"outcome": "WAIT", "done_count": done, "total_count": total}

    return {"outcome": "WAIT"}


# Сколько тиков подряд без прироста готовых превью считаем остановкой.
# Три секунды на тик, то есть минута: за это время батч превью успевает
# продвинуться, а нечитаемые файлы уже не дадут ни одного нового превью.
PREVIEW_STALL_TICKS = 20
# Страница постановки в очередь за один тик (enqueue_missing_previews).
PREVIEW_ENQUEUE_PAGE = 2000


def _stage_preview(run: dict, stage: dict) -> dict:
    """
    Довести превью до готовности.

    Инспектор ставит превью только для новых файлов, поэтому после очистки
    превью (или при повторном прогоне по уже зарегистрированному корпусу)
    стадия сама наполняет очередь — страницами, пока не останется фото без
    превью. Раньше она ставила одну страницу и завершалась, как только та
    опустеет: DINO уходил в бой по части корпуса.

    Битые исходники превью не получат никогда, поэтому есть сторож: если
    счётчик готовых не растёт PREVIEW_STALL_TICKS тиков, стадия завершается с
    сообщением, сколько фото осталось без превью.
    """

    ref = dict(stage["ref"] or {})

    if stage["status"] == "PENDING":
        total = _photos_total(run)
        _set_stage(
            run["run_id"], "PREVIEW",
            status="RUNNING", started_at_sql=True, total_count=total,
        )

    active = _active_type_count("PHOTO_PREVIEW")
    done = _preview_ready_count(run)
    total = _photos_total(run)
    missing = max(0, total - done)
    last_done = int(ref.get("last_done") or -1)
    stall = int(ref.get("stall") or 0)

    if not missing:
        return {"outcome": "DONE", "total_count": total, "done_count": done}

    # Сторож считает именно простой: долив очереди его не сбрасывает. Иначе
    # битые исходники, которые воркер ставит и снова роняет, крутили бы
    # стадию бесконечно (2 фото из 56 870 в пуле).
    stall = 0 if done > last_done else stall + 1

    if active == 0:
        # Очередь опустела, а превью ещё не хватает: доливаем — только по фото
        # этого прогона, чтобы «Обновление базы» не строило превью старого
        # корпуса (владелец, 21.11.2026).
        ids = _photos_without_preview_ids(run, PREVIEW_ENQUEUE_PAGE)

        if ids:
            enqueue_missing_previews(limit=PREVIEW_ENQUEUE_PAGE, photo_ids=ids)

    ref.update({"last_done": done, "stall": stall})
    message = _preview_message(done, total, missing)

    if stall >= PREVIEW_STALL_TICKS:
        return {
            "outcome": "DONE",
            "total_count": total,
            "done_count": done,
            "failed_count": missing,
            "message": (
                f"превью не создаётся: {missing} фото (нечитаемые исходники); "
                f"готово {done} из {total}"
            ),
        }

    _set_stage(run["run_id"], "PREVIEW", ref=ref, message=message)

    return {"outcome": "WAIT", "total_count": total, "done_count": done}


def _preview_message(done: int, total: int, missing: int) -> str | None:
    if not missing:
        return None

    return f"превью: {done} из {total} (осталось {missing})"


def _number_first_filter(
    run: dict,
    photo_ids: list[str],
    *,
    full_recheck: bool,
):
    """Split DINO candidates into number-resolved and still-ambiguous ones."""

    from app.hybrid import number_first

    # Серия нужна и в обычном прогоне, чтобы шумный/потерянный номер
    # ловился до DINO/арбитража. Пилотная выборка (sample) серию не строит:
    # её кадры могут быть неполной частью съёмки.
    apply_series = _sample_ids(run) is None
    plan = number_first.build_plan(photo_ids, apply_series=apply_series)
    written = number_first.apply_overrides(plan)
    summary = {
        "mode": "number_first",
        "candidates": len(photo_ids),
        "skip": len(photo_ids) - len(plan.dino_ids),
        "dino": len(plan.dino_ids),
        "overrides_written": written,
        "modes": dict(plan.modes),
    }
    logger.info(
        "number-first run %s: candidates=%s dino=%s skip=%s overrides=%s",
        run.get("run_id"), summary["candidates"], summary["dino"], summary["skip"], written,
    )
    return plan.dino_ids, summary


def _stage_dino(run: dict, stage: dict) -> dict:
    ref = stage["ref"] or {}

    if stage["status"] == "PENDING":
        full_recheck = bool((run.get("manifest") or {}).get("full_recheck"))
        number_first = (
            (run.get("manifest") or {}).get("pipeline_mode") == "number_first"
        )
        photo_ids = _photos_all_with_preview(run) if full_recheck else _photos_without_dino(run)
        skipped = _photos_without_preview(run)

        nf_summary = None
        if number_first:
            # A pilot subset has no neighbours to form a series: use the raw
            # number only, never infer one from an incomplete sample.
            photo_ids, nf_summary = _number_first_filter(
                run,
                photo_ids,
                full_recheck=full_recheck and _sample_ids(run) is None,
            )

        if not photo_ids:
            if nf_summary is not None:
                _set_stage(
                    run["run_id"], "DINO", ref={"number_first": nf_summary}
                )
            return {
                "outcome": "SKIPPED",
                "message": _dino_message(
                    "номер-first: все фото разрешены номером"
                    if nf_summary is not None
                    else "нет фото для DINO",
                    0,
                    skipped,
                ),
            }

        batch = dino_db.create_batch("FORCE_RERUN" if full_recheck else "NORMAL", photo_ids)
        job_id = (
            jobs_db.enqueue("DINO_BATCH", {"batch_id": batch.batch_id})
            if batch.total_count
            else None
        )
        _set_stage(
            run["run_id"], "DINO",
            status="RUNNING", started_at_sql=True,
            ref={
                "batch_id": batch.batch_id,
                "job_id": job_id,
                "attempt": 1,
                **({"number_first": nf_summary} if nf_summary else {}),
            },
            total_count=batch.total_count,
            message=_dino_message(None, 0, skipped),
        )
        return {"outcome": "WAIT", "total_count": batch.total_count}

    batch_id = ref.get("batch_id")

    if batch_id is None:
        return {"outcome": "SKIPPED", "message": "нет batch"}

    batch = dino_db.get_batch(int(batch_id))
    status = batch.status
    skipped = _photos_without_preview(run)
    counts = _batch_run_counts(int(batch_id))

    if status == "FAILED":
        # A batch where nothing was recognised is not HYBRID input. Retry once
        # over what is still missing: a transient model/host failure should not
        # end the whole run, and unreadable files already failed individually.
        attempt = int(ref.get("attempt") or 1)
        full_recheck = bool((run.get("manifest") or {}).get("full_recheck"))
        number_first = (
            (run.get("manifest") or {}).get("pipeline_mode") == "number_first"
        )
        retry_ids = _photos_without_dino(run) if attempt < 2 else []
        nf_summary = None
        if retry_ids and number_first:
            retry_ids, nf_summary = _number_first_filter(
                run, retry_ids, full_recheck=full_recheck
            )

        if not retry_ids:
            if nf_summary is not None:
                _set_stage(
                    run["run_id"], "DINO", ref={"number_first": nf_summary}
                )
                return {
                    "outcome": "DONE",
                    "message": "номер-first: все оставшиеся фото разрешены номером",
                }
            return {
                "outcome": "FAILED",
                "message": _dino_message(
                    "DINO batch failed", counts["failed"], skipped
                ),
            }

        retry = dino_db.create_batch(
            "FORCE_RERUN" if full_recheck else "NORMAL",
            retry_ids,
        )
        job_id = (
            jobs_db.enqueue("DINO_BATCH", {"batch_id": retry.batch_id})
            if retry.total_count
            else None
        )
        _set_stage(
            run["run_id"], "DINO",
            ref={
                "batch_id": retry.batch_id,
                "job_id": job_id,
                "attempt": attempt + 1,
                **({"number_first": nf_summary} if nf_summary else {}),
            },
            total_count=retry.total_count,
        )
        logger.warning(
            "DINO batch %s failed; retrying as batch %s (%s фото)",
            batch_id, retry.batch_id, retry.total_count,
        )
        return {"outcome": "WAIT"}

    if status == "DONE":
        return {
            "outcome": "DONE",
            "total_count": batch.total_count,
            "done_count": batch.completed_count,
            "failed_count": batch.failed_count,
            "message": _dino_message(None, batch.failed_count, skipped),
        }

    return {
        "outcome": "WAIT",
        "total_count": batch.total_count,
        "done_count": counts["done"],
        "failed_count": counts["failed"],
        "message": _dino_message(None, counts["failed"], skipped),
    }


def _dino_batch_photo_ids(batch_id: int) -> set[str]:
    """Photo ids of a fixed DINO batch (any status)."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT photo_id FROM public.dino_runs WHERE batch_id = %s",
                (int(batch_id),),
            )
            return {str(row[0]) for row in cur.fetchall()}


# Барьер «детектор → OCR»: сколько тиков подряд без движения активной
# очереди детекта считаем зависанием (3 с на тик — около десяти минут).
# Дальше OCR идёт без барьера: зависший детектор не должен вешать прогон.
DETECT_BARRIER_STALL_TICKS = 200


def _billboard_detect_enabled() -> bool:
    try:
        from app.billboard.config import resolve_settings as billboard_settings

        return bool(billboard_settings().get("enabled"))
    except Exception:  # noqa: BLE001 - без настроек барьера нет
        return False


def _detect_candidates_sql(run: dict) -> tuple[str, list[Any], str]:
    """
    Условие «фото прогона ещё не детектировалось» для SQL ниже.

    Детект завершён, если у фото есть регион щита ИЛИ успешное задание
    BILLBOARD_DETECT в очереди/архиве (пустой детект регионов не оставляет,
    поэтому без истории заданий его от «ещё не было» не отличить).
    Возвращает (clause по алиасу p, params, archive-NOT-EXISTS или '').
    """

    clause, params = _cutoff_clause(run)
    sample = _sample_ids(run)

    if sample is not None:
        clause += " AND p.photo_id = ANY(%s)"
        params.append(sorted(sample))

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.job_queue_archive')")
            has_archive = cur.fetchone()[0] is not None

    archive_clause = ""
    if has_archive:
        archive_clause = (
            "AND NOT EXISTS ("
            "  SELECT 1 FROM public.job_queue_archive AS a"
            "  WHERE a.job_type = 'BILLBOARD_DETECT' AND a.status = 'DONE'"
            "    AND a.payload_photo_id = p.photo_id"
            ")"
        )

    return clause, params, archive_clause


def _enqueue_missing_billboard_detects(run: dict) -> int:
    """Поставить детект фото прогона, у которых его ещё не было."""

    clause, params, archive_clause = _detect_candidates_sql(run)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.job_queue (job_type, payload, status)
                SELECT 'BILLBOARD_DETECT',
                       jsonb_build_object('photo_id', p.photo_id), 'PENDING'
                FROM public.photos AS p
                WHERE TRUE
                """
                + clause
                + """
                  AND NOT EXISTS (
                      SELECT 1 FROM public.photo_regions AS r
                      WHERE r.photo_id = p.photo_id AND r.kind = 'billboard'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM public.job_queue AS j
                      WHERE j.job_type = 'BILLBOARD_DETECT' AND j.status = 'DONE'
                        AND j.payload ->> 'photo_id' = p.photo_id
                  )
                """
                + archive_clause
                + """
                  AND NOT EXISTS (
                      SELECT 1 FROM public.job_queue AS j
                      WHERE j.job_type = 'BILLBOARD_DETECT'
                        AND j.status IN ('PENDING', 'RUNNING', 'PAUSED')
                        AND j.payload ->> 'photo_id' = p.photo_id
                  )
                """,
                params,
            )
            return int(cur.rowcount or 0)


def _active_billboard_detect_count(run: dict) -> int:
    """Активные задания детекта по фото-кандидатам барьера."""

    clause, params, archive_clause = _detect_candidates_sql(run)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT count(*)
                FROM public.job_queue AS j
                JOIN public.photos AS p
                  ON p.photo_id = j.payload ->> 'photo_id'
                WHERE j.job_type = 'BILLBOARD_DETECT'
                  AND j.status IN ('PENDING', 'RUNNING', 'PAUSED')
                """
                + clause
                + """
                  AND NOT EXISTS (
                      SELECT 1 FROM public.photo_regions AS r
                      WHERE r.photo_id = p.photo_id AND r.kind = 'billboard'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM public.job_queue AS done
                      WHERE done.job_type = 'BILLBOARD_DETECT'
                        AND done.status = 'DONE'
                        AND done.payload ->> 'photo_id' = p.photo_id
                  )
                """
                + archive_clause,
                params,
            )
            return int(cur.fetchone()[0])


def _ocr_detect_barrier(run: dict, stage: dict) -> dict | None:
    """
    Последовательность «детектор, затем OCR» внутри стадии OCR.

    Превью ставит детект фоновым заданием на каждое фото, поэтому в момент
    старта OCR регионы фото из окна прогона ещё могут отсутствовать — и
    отбор OCR их молча пропускал (прогон №50, 14.12.2026: 1617 из 1920 фото
    окна не попали в нумерацию, хотя номера на снимках видны). Барьер сначала
    ставит недостающий детект, затем ждёт опустошения активной очереди по
    кандидатам — и только потом отбирает фото в OCR.

    Возвращает WAIT-исход, пока детект не завершён, иначе None (идём дальше).
    Любая ошибка барьера — fail-open: OCR необязателен, прогон не валим.
    """

    if not _billboard_detect_enabled():
        return None

    try:
        ref = dict(stage.get("ref") or {})

        if ref.get("phase") != "detect":
            _enqueue_missing_billboard_detects(run)
            active = _active_billboard_detect_count(run)
            ref = {
                "phase": "detect",
                "detect_total": active,
                "detect_last_active": active,
                "detect_stall": 0,
            }
        else:
            active = _active_billboard_detect_count(run)
            last_active = int(ref.get("detect_last_active") or active)
            stall = int(ref.get("detect_stall") or 0)
            # Прогресс — убывание активной очереди: новые задания детекта
            # барьером не ставятся, очередь только пустеет.
            stall = 0 if active < last_active else stall + 1
            ref.update({"detect_last_active": active, "detect_stall": stall})

        if active <= 0:
            return None

        if int(ref.get("detect_stall") or 0) >= DETECT_BARRIER_STALL_TICKS:
            logger.warning(
                "OCR detect barrier stalled for run %s (%s active); "
                "proceeding to OCR without it",
                run.get("run_id"), active,
            )
            return None

        total = int(ref.get("detect_total") or active)
        done = max(0, total - active)
        message = f"Детектор щитов перед нумерацией: осталось {active} фото"
        _set_stage(
            run["run_id"], "OCR",
            status="RUNNING", started_at_sql=True, ref=ref,
            total_count=total, done_count=done, failed_count=0,
            message=message,
        )
        return {
            "outcome": "WAIT",
            "total_count": total,
            "done_count": done,
            "failed_count": 0,
            "message": message,
        }
    except Exception as exc:  # noqa: BLE001 - барьер не должен валить прогон
        logger.warning(
            "OCR detect barrier skipped for run %s: %s", run.get("run_id"), exc
        )
        return None


def _stage_ocr(run: dict, stage: dict) -> dict:
    """
    OCR_NUMBER: распознавание номера таблички под щитом.

    После Дино, перед Гибридой (в STAGES — между ними). Этап не обязателен:
    без `ocr_number_enabled` он сразу пропускается, а пайплайн идёт дальше.
    """

    from app.billboard import ocr_config as ocr_config_module
    from app.billboard import ocr as ocr_module

    settings = ocr_config_module.resolve_settings()
    full_recheck = bool((run.get("manifest") or {}).get("full_recheck"))

    # Фаза detect той же стадии: детектор ещё не дошёл до всех фото окна,
    # отбор в OCR делать рано — сначала барьер (ниже, перед отбором).
    detecting = (
        stage["status"] == "RUNNING"
        and (stage.get("ref") or {}).get("phase") == "detect"
    )

    if stage["status"] == "PENDING" or detecting:
        if not full_recheck and not bool(settings.get("enabled")):
            return {
                "outcome": "SKIPPED",
                "total_count": 0,
                "done_count": 0,
                "failed_count": 0,
                "message": "Нумерация выключена",
            }

        # `run_after_sort` — автозапуск внутри прогона. Ручной запуск
        # `/v1/ocr-number/run` этого флага не читает.
        if not full_recheck and not bool(
            settings.get("run_after_sort", ocr_config_module.DEFAULT_RUN_AFTER_SORT)
        ):
            return {
                "outcome": "SKIPPED",
                "total_count": 0,
                "done_count": 0,
                "failed_count": 0,
                "message": "Нумерация: автозапуск после сортировки выключен",
            }

        # Режим C: OCR — только спорные вердикты этого прогона (HYBRID уже
        # отработал: стадия OCR после HYBRID), независимо от настройки этапа
        # и от full_recheck.
        if (run.get("manifest") or {}).get("pipeline_mode") == "dino_first_disputed":
            mode = "disputed"
        else:
            mode = "all" if full_recheck else str(settings.get("mode") or "off")

        if mode not in ocr_config_module.VALID_MODES:
            mode = "off"

        # Детектор и OCR — последовательные процессы: сначала детект всех
        # фото окна прогона, только потом отбор по регионам и задания OCR.
        barrier = _ocr_detect_barrier(run, stage)
        if barrier is not None:
            return barrier

        numbering_enabled = bool(settings.get("numbering_only_enabled"))
        numbering_ids = list(settings.get("numbering_only_address_ids") or [])

        photo_ids = ocr_module.select_photo_ids(
            mode=mode,
            run=run,
            address_ids=list(settings.get("address_ids") or []),
        )
        photo_ids = ocr_module.merge_numbering_pool(
            photo_ids,
            run=run,
            numbering_ids=numbering_ids if numbering_enabled else [],
        )

        sample = _sample_ids(run)
        if sample is not None:
            photo_ids = [photo_id for photo_id in photo_ids if photo_id in sample]

        # `scan_only_new` (чекбокс «Сканировать только новые»): повторные
        # обновления базы не трогают уже прочитанные номера, а сканируют только
        # фото без успешного результата OCR.
        if not full_recheck and bool(
            settings.get("scan_only_new", ocr_config_module.DEFAULT_SCAN_ONLY_NEW)
        ):
            photo_ids = ocr_module.select_new_photos(photo_ids)

        if not photo_ids:
            return {
                "outcome": "SKIPPED",
                "total_count": 0,
                "done_count": 0,
                "failed_count": 0,
                "message": "нет фото для нумерации",
            }

        job_ids: list[int] = []

        chunk_size = int(ocr_module.OCR_JOB_CHUNK)

        device = str(settings.get("device") or "cpu")

        gpu_ratio = ocr_config_module.resolve_gpu_ratio(settings.get("gpu_ratio"))
        chunk_count = max(1, (len(photo_ids) + chunk_size - 1) // chunk_size)

        job_payload = {
            "mode": mode,
            "backend": str(settings.get("backend") or "qwen"),
            "variants": list(settings.get("variants") or ["strip", "edges"]),
            "workers": int(settings.get("workers") or ocr_config_module.default_workers()),
            "enhance": ocr_config_module.resolve_enhance(settings.get("enhance")),
            "numbering_only_enabled": numbering_enabled,
            "numbering_only_address_ids": numbering_ids,
            # Второй проход (deep_scan) стадия ставит отдельными job-ами после
            # завершения основных — здесь его внутри job-а не запускаем.
            "deep_scan": False,
        }
        deep_scan_enabled = bool(settings.get("deep_scan"))

        for index, start in enumerate(range(0, len(photo_ids), chunk_size)):
            chunk = photo_ids[start : start + chunk_size]

            # `both` не делим по пачкам: каждый job сам запускает GPU-поток и
            # CPU-пул параллельно (в очереди один OCR-воркер, деление пачек
            # между устройствами ничего бы не ускорило).
            if device == "both":
                device_payload = {
                    "device": "both",
                    "gpu": True,
                    "gpu_ratio": gpu_ratio,
                }
            else:
                device_payload = ocr_module.chunk_device(
                    device, index, gpu_ratio=gpu_ratio, total=chunk_count
                )

            job_id = jobs_db.enqueue(
                "OCR_NUMBER",
                {
                    **job_payload,
                    "photo_ids": chunk,
                    **device_payload,
                },
            )
            job_ids.append(int(job_id))

        _set_stage(
            run["run_id"],
            "OCR",
            status="RUNNING",
            started_at_sql=True,
            ref={
                "job_ids": job_ids,
                "mode": mode,
                "device": device,
                "total_count": len(photo_ids),
                "main_total_count": len(photo_ids),
                "deep_scan": deep_scan_enabled,
            },
            total_count=len(photo_ids),
            message="Нумерация: чтение табличек началось",
        )
        return {"outcome": "WAIT", "total_count": len(photo_ids)}

    ref = dict(stage.get("ref") or {})
    job_ids = [int(item) for item in ref.get("job_ids") or []]

    if not job_ids:
        return {"outcome": "SKIPPED", "message": "нет OCR job"}

    def _scan_jobs(ids: list[int]) -> tuple[list, int, int, bool]:
        jobs = []
        done_photos = 0
        failed_photos = 0
        active = False

        for job_id in ids:
            job = jobs_db.get_job(job_id)
            jobs.append(job)

            if job is None:
                continue

            status = str(job.get("status") or "FAILED")
            photo_n = len(((job.get("payload") or {}).get("photo_ids")) or [])

            if status == "DONE":
                done_photos += photo_n
            elif status == "FAILED":
                failed_photos += photo_n
            elif status in ("RUNNING", "PAUSED"):
                active = True
                # Текущий чанк: живой прогресс задания. Без него счётчик стадии
                # заморожен на нуле до конца первого чанка (100 фото), и шапка
                # показывает ложные «0 / всего» при фактически идущей работе.
                prog_done = (job.get("progress") or {}).get("done")
                if isinstance(prog_done, int) and not isinstance(prog_done, bool):
                    done_photos += min(prog_done, photo_n)
            elif status == "PENDING":
                active = True

        return jobs, done_photos, failed_photos, active

    main_jobs, done_photos, failed_photos, main_active = _scan_jobs(job_ids)
    if main_active:
        return {
            "outcome": "WAIT",
            "total_count": int(stage.get("total_count") or 0),
            "done_count": done_photos,
            "failed_count": failed_photos,
        }

    deep_job_ids = [int(item) for item in ref.get("deep_job_ids") or []]
    deep_done_photos = 0
    deep_failed_photos = 0

    if deep_job_ids:
        _deep_jobs, deep_done_photos, deep_failed_photos, deep_active = _scan_jobs(
            deep_job_ids
        )
        if deep_active:
            return {
                "outcome": "WAIT",
                "total_count": int(stage.get("total_count") or 0),
                "done_count": done_photos + deep_done_photos,
                "failed_count": failed_photos + deep_failed_photos,
            }
        done_photos += deep_done_photos
        failed_photos += deep_failed_photos
    elif bool(ref.get("deep_scan")) and (failed_photos == 0 or done_photos > 0):
        # Второй проход: после завершения основных job-ов читаем верхнюю часть
        # кадра для фото, у которых номер так и не определился. Частичный сбой
        # основных job-ов (есть и DONE, и FAILED) добор не отключает;
        # пропускаем его, только когда не завершился ни один основной job.
        main_photo_ids: list[str] = []
        for job in main_jobs:
            if job is None:
                continue
            for photo_id in (job.get("payload") or {}).get("photo_ids") or []:
                if str(photo_id) not in main_photo_ids:
                    main_photo_ids.append(str(photo_id))

        try:
            retry_ids = ocr_module.filter_photos_without_number(main_photo_ids)
        except Exception:  # noqa: BLE001 - без БД добор пропускаем
            retry_ids = []

        # Фото без billboard-региона основная выборка не берёт: детектор для
        # них уже отработал (барьер), щит не найден. В режиме «all» добавляем
        # их в deep-добор — читается весь кадр, при найденном номере
        # создаётся synthetic-регион (process_photo_deep).
        if str(ref.get("mode") or "") == "all":
            try:
                extra_deep_ids = ocr_module.select_photos_without_region(run)
            except Exception:  # noqa: BLE001 - без БД добор пропускаем
                extra_deep_ids = []
            known_ids = set(main_photo_ids) | {str(pid) for pid in retry_ids}
            for extra_id in extra_deep_ids:
                extra_id = str(extra_id)
                if extra_id not in known_ids:
                    retry_ids.append(extra_id)
                    known_ids.add(extra_id)

        if retry_ids:
            base_job = next((job for job in main_jobs if job is not None), None)
            base_payload = dict((base_job or {}).get("payload") or {})
            base_payload.pop("photo_ids", None)
            base_payload["deep_scan"] = True
            base_payload["deep_only"] = True

            chunk_size = int(ocr_module.OCR_JOB_CHUNK)
            deep_chunk_count = max(
                1, (len(retry_ids) + chunk_size - 1) // chunk_size
            )
            device = str(ref.get("device") or base_payload.get("device") or "cpu")
            gpu_ratio = ocr_config_module.resolve_gpu_ratio(
                settings.get("gpu_ratio", base_payload.get("gpu_ratio"))
            )
            deep_job_ids = []

            for index, start in enumerate(range(0, len(retry_ids), chunk_size)):
                chunk = retry_ids[start : start + chunk_size]

                if device == "both":
                    device_payload = {
                        "device": "both",
                        "gpu": True,
                        "gpu_ratio": gpu_ratio,
                    }
                else:
                    device_payload = ocr_module.chunk_device(
                        device,
                        index,
                        gpu_ratio=gpu_ratio,
                        total=deep_chunk_count,
                    )

                deep_job_id = jobs_db.enqueue(
                    "OCR_NUMBER",
                    {
                        **base_payload,
                        "photo_ids": chunk,
                        **device_payload,
                    },
                )
                deep_job_ids.append(int(deep_job_id))

            main_total = int(
                ref.get("main_total_count")
                or int(stage.get("total_count") or 0)
            )
            total_count = main_total + len(retry_ids)
            ref.update(
                {
                    "deep_job_ids": deep_job_ids,
                    "deep_total": len(retry_ids),
                    "main_total_count": main_total,
                }
            )
            _set_stage(
                run["run_id"],
                "OCR",
                ref=ref,
                total_count=total_count,
                message=(
                    f"Нумерация: повторное чтение {len(retry_ids)} фото "
                    "без определённого номера"
                ),
            )
            return {
                "outcome": "WAIT",
                "total_count": total_count,
                "done_count": done_photos,
                "failed_count": failed_photos,
            }

    failed = failed_photos
    done = done_photos

    if failed:
        # OCR — опциональный этап: ошибка бэкенда не должна валить весь
        # прогон. Успешные job-ы уже записали номера в БД; Hybrid их увидит.
        # Если есть хоть один успешный — это частичный успех, а не SKIPPED.
        if done > 0:
            return {
                "outcome": "DONE",
                "total_count": int(stage.get("total_count") or 0),
                "done_count": done,
                "failed_count": failed,
                "message": f"Нумерация частично: {done} фото OK, {failed} с ошибкой",
            }
        return {
            "outcome": "SKIPPED",
            "total_count": int(stage.get("total_count") or 0),
            "done_count": 0,
            "failed_count": failed,
            "message": f"Нумерация: {failed} фото завершились с ошибкой",
        }

    return {
        "outcome": "DONE",
        "total_count": int(stage.get("total_count") or 0),
        "done_count": done,
        "failed_count": 0,
    }


def _stage_hybrid(run: dict, stage: dict) -> dict:
    if stage["status"] == "PENDING":
        dino_stage = _stage_row(_raw_stage(run["run_id"], "DINO"))
        batch_id = (dino_stage["ref"] or {}).get("batch_id")

        if batch_id is None:
            nf = (dino_stage["ref"] or {}).get("number_first")
            if (
                isinstance(nf, dict)
                and int(nf.get("candidates") or 0) > 0
                and int(nf.get("dino") or 0) == 0
            ):
                return {
                    "outcome": "SKIPPED",
                    "message": (
                        "номер-first: все фото разрешены номером — "
                        "HYBRID не нужен"
                    ),
                }
            return {"outcome": "SKIPPED", "message": "нет DINO batch"}

        hybrid, job_id, _history_id = hybrid_db.create_and_enqueue_run(
            int(batch_id)
        )
        _set_stage(
            run["run_id"], "HYBRID",
            status="RUNNING", started_at_sql=True,
            ref={"hybrid_run_id": hybrid.hybrid_run_id, "job_id": job_id},
            total_count=hybrid.total_count,
        )
        return {"outcome": "WAIT"}

    hybrid_run_id = (stage["ref"] or {}).get("hybrid_run_id")

    if hybrid_run_id is None:
        return {"outcome": "SKIPPED", "message": "нет HYBRID run"}

    hybrid = hybrid_db.get_run(int(hybrid_run_id))
    status = hybrid.status

    if status == "DONE":
        return {
            "outcome": "DONE",
            "total_count": hybrid.total_count,
            "done_count": hybrid.completed_count,
        }
    if status == "FAILED":
        return {"outcome": "FAILED", "message": "HYBRID run failed"}

    return {
        "outcome": "WAIT",
        "total_count": hybrid.total_count,
        "done_count": hybrid.completed_count,
        "failed_count": hybrid.failed_count,
    }


def _stage_arbitration(run: dict, stage: dict) -> dict:
    """
    ARBITRATION: финальный вердикт по номеру таблички + Гибрид (HYBRID → ARBITRATION → QWEN).

    Стадия после Гибрида и перед «Описаниями» (QWEN): собирает уже готовые
    вердикты HYBRID и номера OCR, применяет приоритет номера и проставляет
    финальный адрес обратно в ``hybrid_results`` (он же — предсказание для
    качества, грида и «Описаний»).

    Этап чисто вычислительный: новых прогонов DINO/Гибрид/OCR не делает,
    пересчитывает только финальное решение по готовым данным. Опциональный:
    выключён галкой ``skip_arbitration`` в окне прогона или всегда.
    """

    if stage["status"] == "PENDING":
        if (run.get("manifest") or {}).get("skip_arbitration"):
            return {
                "outcome": "SKIPPED",
                "total_count": 0,
                "done_count": 0,
                "failed_count": 0,
                "message": "Арбитраж: выключен",
            }

        hybrid_stage = _stage_row(_raw_stage(run["run_id"], "HYBRID"))
        hybrid_run_id = (hybrid_stage.get("ref") or {}).get("hybrid_run_id")

        if hybrid_run_id is None:
            dino_stage = _stage_row(_raw_stage(run["run_id"], "DINO"))
            nf = (dino_stage.get("ref") or {}).get("number_first")
            if (
                isinstance(nf, dict)
                and int(nf.get("candidates") or 0) > 0
                and int(nf.get("dino") or 0) == 0
            ):
                return {
                    "outcome": "SKIPPED",
                    "message": (
                        "номер-first: все фото разрешены номером — "
                        "арбитраж не нужен"
                    ),
                }
            return {"outcome": "SKIPPED", "message": "нет HYBRID run"}

        from app.hybrid import arbitration as arbitration_module

        try:
            summary = arbitration_module.arbitrate_run(
                int(hybrid_run_id),
                pipeline_mode=(run.get("manifest") or {}).get("pipeline_mode"),
            )
        except Exception as exc:  # noqa: BLE001 - стадия не должна валить прогон молча
            return {
                "outcome": "FAILED",
                "total_count": 0,
                "done_count": 0,
                "failed_count": 0,
                "message": f"Арбитраж: {type(exc).__name__}: {exc}",
            }

        decided = int(summary.get("decided") or 0)
        changed = int(summary.get("changed") or 0)

        _set_stage(
            run["run_id"],
            "ARBITRATION",
            status="DONE",
            started_at_sql=True,
            ref={
                "hybrid_run_id": int(hybrid_run_id),
                "decided": decided,
                "changed": changed,
                "sources": summary.get("sources") or {},
            },
            total_count=decided,
            done_count=decided,
            failed_count=0,
            message=f"Арбитраж: применено {changed} финальных вердиктов",
        )

        return {
            "outcome": "DONE",
            "total_count": decided,
            "done_count": decided,
            "failed_count": 0,
            "message": f"Арбитраж: применено {changed} финальных вердиктов",
        }

    if stage["status"] == "FAILED":
        return {"outcome": "FAILED", "message": "Арбитраж: предыдущая попытка не удалась"}

    # DONE/FAILED после повторного входа: DONE — финальные вердикты уже
    # проставлены, FAILED — завершён с ошибкой.
    if stage["status"] == "DONE":
        return {
            "outcome": "DONE",
            "total_count": int(stage.get("total_count") or 0),
            "done_count": int(stage.get("done_count") or 0),
            "failed_count": 0,
        }

    return {"outcome": "SKIPPED", "message": "Арбитраж: нет HYBRID run"}


def _rebuild_clip_index_full() -> None:
    """Rebuild billboard CLIP crops after DINO recreated regions."""

    project_root = Path(__file__).resolve().parents[2]
    env = {**os.environ}
    # Allow GPU use for rebuild; caller can still override via env.
    env.pop("CUDA_VISIBLE_DEVICES", None)
    subprocess.run(
        [sys.executable, str(project_root / "scripts" / "clip_rebuild.py"), "--full"],
        cwd=project_root,
        env=env,
        check=True,
    )


def _finish_full_recheck_clip(run: dict, outcome: dict | None = None) -> dict:
    # Backward compat: old signature was (outcome).
    if outcome is None:
        outcome = run
        run = {}
    # Sample/pilot runs must not rebuild the whole CLIP index.
    if _sample_ids(run) is not None:
        return outcome
    try:
        _rebuild_clip_index_full()
    except Exception as exc:  # noqa: BLE001 - surface CLIP failure honestly
        logger.exception("CLIP rebuild failed after full recalculation")
        return {
            "outcome": "FAILED",
            "total_count": int(outcome.get("total_count") or 0),
            "done_count": int(outcome.get("done_count") or 0),
            "failed_count": int(outcome.get("failed_count") or 0),
            "message": f"CLIP rebuild failed: {type(exc).__name__}: {exc}",
        }

    return outcome


def _stage_qwen(run: dict, stage: dict) -> dict:
    full_recheck = bool((run.get("manifest") or {}).get("full_recheck"))

    # Обычный прогон выключается разовой галочкой `skip_qwen` или постоянной
    # настройкой `qwen_in_pipeline`. FULL_RECHECK всё равно запускает QWEN,
    # если `skip_qwen` явно не задан; одиночная кнопка передаёт skip_qwen=false.
    if (run.get("manifest") or {}).get("skip_qwen") or (
        not full_recheck and not _qwen_in_pipeline()
    ):
        outcome = {
            "outcome": "SKIPPED",
            "total_count": 0,
            "done_count": 0,
            "failed_count": 0,
            "message": (
                "QWEN пропущен — запустите отдельно за период "
                "(POST /v1/jobs/qwen/scan)"
            ),
        }
        return _finish_full_recheck_clip(run, outcome) if full_recheck else outcome

    if stage["status"] == "PENDING":
        photo_ids = _photos_all(run) if full_recheck else _photos_without_qwen(run)

        for photo_id in photo_ids:
            jobs_db.enqueue_qwen(photo_id, source="pipeline")

        _set_stage(
            run["run_id"], "QWEN",
            status="RUNNING", started_at_sql=True,
            ref={"qwen_enqueued": True}, total_count=len(photo_ids),
        )
    elif not (stage.get("ref") or {}).get("qwen_enqueued"):
        # Прогон, начатый по старой схеме (ранний параллельный QWEN):
        # недостающие описания доставляем один раз при достижении стадии.
        # enqueue_qwen дедуплицирует активные задания по фото.
        if not full_recheck:
            for photo_id in _photos_without_qwen(run):
                jobs_db.enqueue_qwen(photo_id, source="pipeline")

        _set_stage(run["run_id"], "QWEN", ref={"qwen_enqueued": True})

    active = _active_type_count("QWEN_PHOTO")
    done = _qwen_count(run, "DONE")
    failed = _qwen_count(run, "FAILED")
    total = _photos_total(run)

    if active:
        return {
            "outcome": "WAIT",
            "total_count": total,
            "done_count": done,
            "failed_count": failed,
        }

    # Второй прогон: фото, у которых после первой попытки так и не появилось
    # описание (пустой DONE, FAILED или нет строки), получают ещё одну попытку.
    # Флаг в ref ставится один раз — третьего автоматического прогона нет.
    ref = stage.get("ref") or {}
    if not ref.get("qwen_second_pass_enqueued"):
        retry_ids = _photos_without_description(run)
        for photo_id in retry_ids:
            jobs_db.enqueue_qwen(photo_id, source="pipeline")
        _set_stage(
            run["run_id"], "QWEN",
            ref={
                **ref,
                "qwen_enqueued": True,
                "qwen_second_pass_enqueued": True,
            },
        )
        if retry_ids:
            logger.info(
                "QWEN: второй прогон описаний для %s фото (прогон %s)",
                len(retry_ids), run.get("run_id"),
            )
            return {
                "outcome": "WAIT",
                "total_count": total,
                "done_count": done,
                "failed_count": failed,
                "message": f"второй прогон описаний: {len(retry_ids)}",
            }

    # QWEN закончил: последним этапом прогона идёт «Уточнение» (если включено
    # и есть что сравнивать). Прогон не сообщает «база обновлена», пока оно
    # работает.
    refine = _refine_after_qwen(run, stage)

    if refine is not None:
        if full_recheck and refine.get("outcome") == "DONE":
            return _finish_full_recheck_clip(run, refine)
        return refine

    message = f"ошибок: {failed}" if failed else None
    outcome = {
        "outcome": "DONE",
        "total_count": total,
        "done_count": done,
        "failed_count": failed,
        "message": message,
    }
    return _finish_full_recheck_clip(run, outcome) if full_recheck else outcome


def _refine_after_qwen(run: dict, stage: dict) -> dict | None:
    """
    Шаг «Уточнения» внутри стадии QWEN. Возвращает WAIT/DONE или None.

    None означает «этап не нужен»: он выключен в настройках или галкой в
    окне запуска, либо сравнивать нечего. Задание ставит сам супервизор (постановка идемпотентна: второе
    «Уточнение» не создаётся, пока первое в очереди). Ошибка «Уточнения» не
    валит прогон — описания QWEN уже сохранены.
    """

    # Выключатели: галка в окне запуска (манифест) и настройка этапа.
    if (run.get("manifest") or {}).get("skip_refine"):
        return None

    try:
        from app.refine import config as refine_config

        if not refine_config.enabled() or not refine_config.available():
            return None
    except Exception:  # noqa: BLE001 - этап может быть не установлен
        return None

    ref = dict(stage["ref"] or {})
    job_id = ref.get("refine_job_id")

    if job_id is None:
        # Уже идёт чужое «Уточнение» (например, после дозаполнения за период):
        # своё не ставим, но и не считаем прогон завершённым.
        active = jobs_db.active_refine_job()

        if active is not None:
            return {
                "outcome": "WAIT",
                "message": "уточнение: идёт задание из очереди",
            }

        job_id = jobs_db.enqueue_refine()

        if job_id is None:
            return None

        _set_stage(
            run["run_id"], "QWEN",
            ref={**ref, "refine_job_id": int(job_id)},
        )
        logger.info(
            "pipeline run %s: «Уточнение» поставлено заданием %s",
            run["run_id"], job_id,
        )
        return {"outcome": "WAIT", "message": "уточнение: поставлено в очередь"}

    job = jobs_db.get_job(int(job_id))

    if job is None:
        return None

    status = str(job.get("status") or "")

    if status in ("PENDING", "RUNNING", "PAUSED"):
        return {"outcome": "WAIT", "message": "уточнение: идёт"}

    if status == "DONE":
        result = job.get("result") or {}
        changed = result.get("photos_changed")
        message = "уточнение завершено"

        if changed:
            message = f"уточнение: изменено фото {changed}"
        elif result.get("status") == "empty":
            message = "уточнение: нечего связывать"

        return {"outcome": "DONE", "message": message}

    error = job.get("error_message") or status
    return {"outcome": "DONE", "message": f"уточнение: ошибка ({error})"}


_HANDLERS = {
    "INGEST": _stage_ingest,
    "PREVIEW": _stage_preview,
    "DINO": _stage_dino,
    "OCR": _stage_ocr,
    "HYBRID": _stage_hybrid,
    "ARBITRATION": _stage_arbitration,
    "QWEN": _stage_qwen,
}


# ---------------------------------------------------------------------------
# Row helpers
# ---------------------------------------------------------------------------


def _next_stage(
    stage: str, order: tuple[str, ...] | None = None
) -> str | None:
    sequence = order or STAGES
    index = sequence.index(stage)
    return sequence[index + 1] if index + 1 < len(sequence) else None


def _cutoff(run: dict) -> str | None:
    return (run.get("manifest") or {}).get("photo_cutoff")


def _window(run: dict) -> tuple[str | None, str | None]:
    """
    Какие фото относятся к прогону: (since, cutoff).

    «Обновление базы» затягивает только новые файлы (владелец, 21.11.2026):
    стадии берут фото, зарегистрированные после завершения прошлого прогона
    (`photo_since`) и до конца инспекции этого (`photo_cutoff`). Старый корпус
    автоматически не переобрабатывается — для него есть ручные «Дописать
    отсутствующие», DINO-батч и «Дозаполнить за период».
    """

    manifest = run.get("manifest") or {}

    if manifest.get("full_recheck"):
        return None, manifest.get("photo_cutoff")

    return manifest.get("photo_since"), manifest.get("photo_cutoff")


def _raw_stage(run_id: int, stage: str):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_STAGE_COLUMNS} FROM public.pipeline_run_stages "  # noqa: S608
                "WHERE run_id = %s AND stage = %s",
                (int(run_id), stage),
            )
            return cur.fetchone()


def _update_run(run_id: int, **fields) -> None:
    allowed = {"stage", "status", "manifest", "counts", "message", "stop_requested"}
    assignments = []
    params: list[Any] = []

    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"cannot update {key}")
        assignments.append(f"{key} = %s")
        params.append(Json(value) if key in ("manifest", "counts") else value)

    assignments.append("updated_at = CURRENT_TIMESTAMP")
    params.append(int(run_id))

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.pipeline_runs SET "
                + ", ".join(assignments)
                + " WHERE run_id = %s",
                params,
            )


def _set_stage(run_id: int, stage: str, **fields) -> None:
    allowed = {
        "status", "total_count", "done_count", "failed_count",
        "ref", "message", "finished_at_sql", "started_at_sql",
    }
    assignments = []
    params: list[Any] = []

    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"cannot update stage {key}")
        if key == "finished_at_sql":
            assignments.append("finished_at = CURRENT_TIMESTAMP")
            continue
        if key == "started_at_sql":
            if value:
                assignments.append("started_at = COALESCE(started_at, CURRENT_TIMESTAMP)")
            continue
        if key == "ref":
            assignments.append("ref = %s")
            params.append(Json(value))
            continue
        assignments.append(f"{key} = %s")
        params.append(value)

    params.extend([int(run_id), stage])

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.pipeline_run_stages SET "
                + ", ".join(assignments)
                + " WHERE run_id = %s AND stage = %s",
                params,
            )


def _complete_stage(run_id: int, stage: str, outcome: dict) -> None:
    _set_stage(
        run_id, stage,
        status="DONE" if outcome.get("outcome") == "DONE" else "SKIPPED",
        total_count=int(outcome.get("total_count") or 0),
        done_count=int(outcome.get("done_count") or 0),
        failed_count=int(outcome.get("failed_count") or 0),
        message=outcome.get("message"),
        finished_at_sql=True,
    )


def _fail_stage(run_id: int, stage: str, message: str | None) -> None:
    _set_stage(
        run_id, stage,
        status="FAILED", message=message, finished_at_sql=True,
    )


def _apply_progress(run_id: int, stage: str, outcome: dict) -> None:
    """Record in-flight counts so the UI can show progress before completion."""

    fields = {}
    for key in ("total_count", "done_count", "failed_count"):
        if outcome.get(key) is not None:
            fields[key] = int(outcome[key])
    if outcome.get("message") is not None:
        fields["message"] = outcome["message"]
    if fields:
        _set_stage(run_id, stage, **fields)


def _finish_run(run_id: int, status: str, *, message: str | None = None) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.pipeline_runs
                SET status = %s,
                    message = COALESCE(%s, message),
                    finished_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE run_id = %s
                """,
                (status, message, int(run_id)),
            )
    _sync_history(run_id)


def _sync_history(run_id: int) -> None:
    try:
        from app.runs import history as run_history

        snapshot = get_run_with_stages(run_id)
        if snapshot is not None:
            run_history.sync_pipeline(snapshot)
    except Exception as exc:  # noqa: BLE001 - history is observational
        logger.warning("pipeline history sync failed (%s)", type(exc).__name__)


# ---------------------------------------------------------------------------
# Small queries
# ---------------------------------------------------------------------------


def _db_now() -> str:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT CURRENT_TIMESTAMP::timestamp")
            value = cur.fetchone()[0]
    return value.isoformat(sep=" ")


def _snapshot_files(folder: str, scan_from: str | None = None) -> list[str]:
    """
    Снимок файлов прогона — только новые файлы.

    *scan_from* (YYYY-MM-DD) — глубина сканирования по **ctime**: копия старого
    снимка, положенная на носитель сегодня, для прогона новая (mtime при
    копировании сохраняется и обманул бы глубину).

    Уже зарегистрированные фото (совпадение имени и размера) в снимок не
    попадают: «Обновление базы» затягивает только новые файлы (владелец,
    21.11.2026), а не весь корпус повторно. Видео остаются в снимке целиком —
    их мало, а повторную проверку делает реестр видео.
    """

    from datetime import date as date_type

    from app.ingest.database import known_source_files
    from app.ingest.integrity import SUPPORTED_EXTENSIONS, discover_files
    from app.ingest.video_integrity import discover_video_files
    from pathlib import Path

    root = Path(folder)
    since = date_type.fromisoformat(scan_from) if scan_from else None
    photos: list[Path] = []
    videos: list[Path] = []

    for path in discover_files(folder, recursive=True):
        photos.append(Path(path))

    for path in discover_video_files(folder, recursive=True):
        videos.append(Path(path))

    if since is not None:
        photos = [path for path in photos if _fresh_enough(path, since)]
        videos = [path for path in videos if _fresh_enough(path, since)]

    known = known_source_files(_pairs(photos)) if photos else set()
    names: list[str] = []

    for path in photos + videos:
        if path.suffix.lower() in SUPPORTED_EXTENSIONS:
            try:
                size = path.stat().st_size
            except OSError:
                size = None

            if size is not None and (path.name, size) in known:
                continue

        try:
            names.append(str(path.relative_to(root)))
        except ValueError:
            names.append(path.name)

    return sorted(set(names))


def _appeared_on(path: Path) -> Any:
    """
    Дата появления файла на носителе (ctime) или None, если файл не читается.

    Именно ctime, а не mtime: копирование сохраняет дату съёмки, поэтому
    скопированный сегодня архив 2024 года по mtime «старый».
    """

    from datetime import datetime as datetime_type

    try:
        return datetime_type.fromtimestamp(path.stat().st_ctime).date()
    except OSError:
        return None


def _fresh_enough(path: Path, since: Any) -> bool:
    appeared = _appeared_on(path)

    return appeared is not None and appeared >= since


def _pairs(files: list[Any]) -> list[tuple[str, int]]:
    """(имя, размер) для предварительной проверки «уже в базе»."""

    pairs: list[tuple[str, int]] = []

    for path in files:
        try:
            pairs.append((path.name, path.stat().st_size))
        except OSError:
            continue

    return pairs


def _find_active_job(job_type: str, key: str, value: str) -> int | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id FROM public.job_queue
                WHERE job_type = %s
                  AND status IN ('PENDING', 'RUNNING', 'PAUSED')
                  AND payload ->> %s = %s
                ORDER BY id DESC LIMIT 1
                """,
                (job_type, key, value),
            )
            row = cur.fetchone()
    return int(row[0]) if row is not None else None


def _active_type_count(job_type: str) -> int:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM public.job_queue "
                "WHERE job_type = %s AND status IN ('PENDING', 'RUNNING', 'PAUSED')",
                (job_type,),
            )
            return int(cur.fetchone()[0])


def _cutoff_clause(run: dict) -> tuple[str, list[Any]]:
    since, cutoff = _window(run)
    clause = ""
    params: list[Any] = []

    if since:
        clause += " AND p.created_at > %s::timestamp"
        params.append(since)

    if cutoff:
        clause += " AND p.created_at <= %s::timestamp"
        params.append(cutoff)

    return clause, params


def _sample_ids(run: dict) -> set[str] | None:
    """Optional fixed photo subset for a pilot run (manifest.sample_photo_ids)."""

    raw = (run.get("manifest") or {}).get("sample_photo_ids")
    if not raw:
        return None
    return {str(item) for item in raw}


def _photos_total(run: dict) -> int:
    clause, params = _cutoff_clause(run)
    sample = _sample_ids(run)
    if sample is not None:
        clause += " AND p.photo_id = ANY(%s)"
        params.append(sorted(sample))
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM public.photos AS p WHERE TRUE" + clause,
                params,
            )
            return int(cur.fetchone()[0])


def _preview_ready_count(run: dict) -> int:
    clause, params = _cutoff_clause(run)
    sample = _sample_ids(run)
    if sample is not None:
        clause += " AND p.photo_id = ANY(%s)"
        params.append(sorted(sample))
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT count(*)
                FROM public.photos AS p
                JOIN public.photo_previews AS r ON r.photo_id = p.photo_id
                WHERE r.small_path IS NOT NULL AND r.middle_path IS NOT NULL
                """ + clause,
                params,
            )
            return int(cur.fetchone()[0])


def _photos_all_with_preview(run: dict) -> list[str]:
    """Все фото прогона с готовым превью для полного пересчёта."""

    clause, params = _cutoff_clause(run)
    sample = _sample_ids(run)
    if sample is not None:
        clause += " AND p.photo_id = ANY(%s)"
        params.append(sorted(sample))
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id
                FROM public.photos AS p
                WHERE EXISTS (
                    SELECT 1 FROM public.photo_previews AS v
                    WHERE v.photo_id = p.photo_id
                )
                """ + clause + " ORDER BY p.photo_id",
                params,
            )
            return [row[0] for row in cur.fetchall()]


def _photos_without_dino(run: dict) -> list[str]:
    """Фото для DINO: нет готового результата и есть превью-вход.

    DINO работает по MIDDLE-превью. Фото без превью — это либо битый файл,
    либо не удавшееся превью; в батч они не попадают (иначе батч всегда
    заканчивается сбоем на одном нечитаемом файле). Их количество отдельно
    показывается в сообщении стадии.
    """

    clause, params = _cutoff_clause(run)
    sample = _sample_ids(run)
    if sample is not None:
        clause += " AND p.photo_id = ANY(%s)"
        params.append(sorted(sample))
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id
                FROM public.photos AS p
                WHERE EXISTS (
                    SELECT 1 FROM public.photo_previews AS v
                    WHERE v.photo_id = p.photo_id
                )
                  AND NOT EXISTS (
                    SELECT 1 FROM public.dino_runs AS r
                    WHERE r.photo_id = p.photo_id AND r.status = 'DONE'
                  )
                """ + clause + " ORDER BY p.photo_id",
                params,
            )
            return [row[0] for row in cur.fetchall()]


def _photos_without_preview_ids(run: dict, limit: int) -> list[str]:
    """Фото прогона без превью — их ставит стадия PREVIEW."""

    clause, params = _cutoff_clause(run)
    sample = _sample_ids(run)
    if sample is not None:
        clause += " AND p.photo_id = ANY(%s)"
        params.append(sorted(sample))
    params.append(int(limit))

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id
                FROM public.photos AS p
                WHERE NOT EXISTS (
                    SELECT 1 FROM public.photo_previews AS v
                    WHERE v.photo_id = p.photo_id
                )
                """ + clause + " ORDER BY p.photo_id LIMIT %s",
                params,
            )
            return [row[0] for row in cur.fetchall()]


def _photos_without_preview(run: dict) -> int:
    """Сколько фото прогона остались без превью — они вне DINO."""

    clause, params = _cutoff_clause(run)
    sample = _sample_ids(run)
    if sample is not None:
        clause += " AND p.photo_id = ANY(%s)"
        params.append(sorted(sample))
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT count(*)
                FROM public.photos AS p
                WHERE NOT EXISTS (
                    SELECT 1 FROM public.photo_previews AS v
                    WHERE v.photo_id = p.photo_id
                )
                """ + clause,
                params,
            )
            return int(cur.fetchone()[0])


def _batch_run_counts(batch_id: int) -> dict:
    """Живые счётчики батча: dino_batches обновляется только на финише."""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) FILTER (WHERE status = 'DONE'),
                       COUNT(*) FILTER (WHERE status = 'FAILED')
                FROM public.dino_runs
                WHERE batch_id = %s
                """,
                (int(batch_id),),
            )
            done, failed = map(int, cur.fetchone())

    return {"done": done, "failed": failed}


def _dino_message(prefix: str | None, failed: int, skipped: int) -> str | None:
    """Сообщение стадии DINO: сбои по файлам и фото без превью."""

    parts = []
    if prefix:
        parts.append(prefix)
    if failed:
        parts.append(f"не удалось распознать файлов: {failed}")
    if skipped:
        parts.append(f"без превью (в DINO не ставим): {skipped}")

    return "; ".join(parts) or None


def _photos_all(run: dict, *, preserve_manual: bool = True) -> list[str]:
    """Все фото прогона; при полном пересчёте не стираем ручные правки."""

    clause, params = _cutoff_clause(run)
    manual_filter = """
          AND NOT EXISTS (
              SELECT 1 FROM public.photo_qwen AS q
              WHERE q.photo_id = p.photo_id
                AND q.qwen_model = 'manual-edit'
          )
    """ if preserve_manual else ""

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id
                FROM public.photos AS p
                WHERE TRUE
                """ + manual_filter + clause + " ORDER BY p.photo_id",
                params,
            )
            return [row[0] for row in cur.fetchall()]


def _photos_without_qwen(run: dict) -> list[str]:
    """
    Фото без УСПЕШНОГО описания — включая те, что в прошлый раз упали.

    Строка `photo_qwen` со статусом FAILED больше не исключает фото из
    следующего прогона: ошибку модели (таймаут, битый кроп) владелец хочет
    видеть исправленной на следующем запуске, а не исключённой навсегда.
    Исключить фото вручную можно там же, где оно видно (карточка «Описание»).
    """
    clause, params = _cutoff_clause(run)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id
                FROM public.photos AS p
                WHERE NOT EXISTS (
                    SELECT 1 FROM public.photo_qwen AS q
                    WHERE q.photo_id = p.photo_id
                      AND q.status IN ('DONE', 'RUNNING')
                )
                """ + clause + " ORDER BY p.photo_id",
                params,
            )
            return [row[0] for row in cur.fetchall()]


def _photos_without_description(run: dict) -> list[str]:
    """
    Фото без описания после первого прогона QWEN.

    В отличие от `_photos_without_qwen`, сюда попадают и строки со статусом
    DONE, но пустым `description`: пустой ответ модели не должен навсегда
    исключать фото из второго прогона. Ручные правки (`manual-edit`) не
    трогаем — в том числе если описание в них намеренно пустое.
    """

    clause, params = _cutoff_clause(run)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.photo_id
                FROM public.photos AS p
                WHERE NOT EXISTS (
                    SELECT 1 FROM public.photo_qwen AS q
                    WHERE q.photo_id = p.photo_id
                      AND q.description IS NOT NULL
                      AND btrim(q.description) <> ''
                )
                AND NOT EXISTS (
                    SELECT 1 FROM public.photo_qwen AS q
                    WHERE q.photo_id = p.photo_id
                      AND q.qwen_model = 'manual-edit'
                )
                """ + clause + " ORDER BY p.photo_id",
                params,
            )
            return [row[0] for row in cur.fetchall()]


def _qwen_count(run: dict, status: str) -> int:
    clause, params = _cutoff_clause(run)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT count(*)
                FROM public.photos AS p
                JOIN public.photo_qwen AS q ON q.photo_id = p.photo_id
                WHERE q.status = %s
                """ + clause,
                [status, *params],
            )
            return int(cur.fetchone()[0])

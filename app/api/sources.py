"""
The working (source) folder for INGEST: selection, validation and counting.

Nothing here reads image contents: a folder is only stat()-ed, so counting a
large tree stays cheap and the originals are never touched.
"""

from __future__ import annotations

import os
import struct
import subprocess
import time
from datetime import date, datetime
from pathlib import Path

from fastapi import HTTPException

from app import settings_store
from app.api.config import (
    SOURCE_FOLDER_DEFAULT,
    SOURCE_FOLDER_KEY,
    SOURCE_ROOTS,
    SOURCE_SCAN_FILE_LIMIT,
    SOURCE_SCAN_TIMEOUT_SECONDS,
)
from app.ingest.integrity import SUPPORTED_EXTENSIONS, date_in_period
from app.ingest.video_integrity import SUPPORTED_VIDEO_EXTENSIONS

MEDIA_EXTENSIONS = SUPPORTED_EXTENSIONS | SUPPORTED_VIDEO_EXTENSIONS
_PROBLEM_SAMPLE_LIMIT = 20


def _now() -> float:
    """Indirection for the scan deadline, patched in unit tests."""
    return time.monotonic()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False

    return True


def resolve_directory(raw: str) -> Path:
    """
    Validate a client-supplied folder and return its resolved path.

    Errors never echo server-side paths back: the message is generic, the
    status code carries the meaning. When SCENE_SOURCE_ROOTS is set, anything
    outside those roots is refused.
    """

    candidate = (raw or "").strip()

    if not candidate:
        raise HTTPException(status_code=400, detail="path is required")

    try:
        resolved = Path(candidate).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=404, detail="folder not found") from exc

    if not resolved.is_dir():
        raise HTTPException(status_code=400, detail="not a directory")

    if SOURCE_ROOTS and not any(
        _is_within(resolved, root) for root in SOURCE_ROOTS
    ):
        raise HTTPException(
            status_code=403,
            detail="folder is outside the allowed source roots",
        )

    return resolved


def last_ingest_finished_at(directory: str | Path) -> datetime | None:
    """
    Когда последняя инспекция этой папки завершилась успешно.

    Берётся из журнала заданий (`INGEST_DIR`, статус DONE): папка в payload
    записана в разрешённом виде, том же, что отдаёт resolve_directory().
    None — инспекции ещё не было, и «новых файлов» посчитать не от чего.
    """

    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT max(finished_at)
                FROM public.job_queue
                WHERE job_type = 'INGEST_DIR'
                  AND status = 'DONE'
                  AND (
                    payload ->> 'directory' = %s
                    -- Инспекция корня покрывает и подпапку: её прогон тоже
                    -- считается прошлой проверкой для выбранного каталога.
                    OR left(%s, length(payload ->> 'directory') + 1)
                       = (payload ->> 'directory') || '/'
                  )
                """,
                (str(directory), str(directory)),
            )
            row = cur.fetchone()

    return row[0] if row and row[0] is not None else None


# --- разрешение по заголовку файла -------------------------------------------
# «Проверить» остаётся предварительной оценкой: содержимое целиком не
# читается. Для фото достаточно заголовка (PNG IHDR, JPEG SOF-сегмента,
# WebP/GIF/BMP — первые десятки байт; JPEG сегменты пропускаются seek'ом,
# а не чтением). Для остальных форматов — PIL только ради .size. Видео
# читает ffprobe (метаданные, без декодирования). Неопределённое
# разрешение — не ошибка файла: такие файлы просто не попадают в счётчик.

_JPEG_SOF_MARKERS = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


def _jpeg_resolution(handle) -> tuple[int, int] | None:
    handle.seek(2)  # SOI уже прочитан вызывающим

    for _ in range(512):
        byte = handle.read(1)

        if not byte:
            return None

        if byte != b"\xff":
            continue

        marker = handle.read(1)

        while marker == b"\xff":  # padding перед маркером
            marker = handle.read(1)

        if not marker:
            return None

        code = marker[0]

        if code in {0xD9, 0xDA}:  # EOI / SOS: заголовок закончился
            return None

        if 0xD0 <= code <= 0xD7 or code == 0x01:  # автономные маркеры
            continue

        length_bytes = handle.read(2)

        if len(length_bytes) < 2:
            return None

        segment_length = int.from_bytes(length_bytes, "big")

        if segment_length < 2:
            return None

        if code in _JPEG_SOF_MARKERS:
            data = handle.read(5)

            if len(data) < 5:
                return None

            height = int.from_bytes(data[1:3], "big")
            width = int.from_bytes(data[3:5], "big")
            return (width, height) if width > 0 and height > 0 else None

        handle.seek(segment_length - 2, 1)

    return None


def _webp_resolution(handle, head: bytes) -> tuple[int, int] | None:
    chunk = head[12:16]

    if chunk == b"VP8X" and len(head) >= 30:
        width = int.from_bytes(head[24:27], "little") + 1
        height = int.from_bytes(head[27:30], "little") + 1
        return (width, height)

    if chunk == b"VP8L" and len(head) >= 25 and head[20] == 0x2F:
        bits = int.from_bytes(head[21:25], "little")
        return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)

    if chunk == b"VP8 " and len(head) >= 30:
        width = int.from_bytes(head[26:28], "little") & 0x3FFF
        height = int.from_bytes(head[28:30], "little") & 0x3FFF
        return (width, height) if width > 0 and height > 0 else None

    return None


def _image_resolution(entry: Path) -> tuple[int, int] | None:
    """(width, height) по заголовку файла; None — не удалось определить."""

    try:
        with entry.open("rb") as handle:
            head = handle.read(32)

            if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n":
                width, height = struct.unpack(">II", head[16:24])
                return (width, height) if width > 0 and height > 0 else None

            if len(head) >= 10 and head[:6] in {b"GIF87a", b"GIF89a"}:
                width, height = struct.unpack("<HH", head[6:10])
                return (width, height) if width > 0 and height > 0 else None

            if len(head) >= 26 and head[:2] == b"BM":
                width, height = struct.unpack("<ii", head[18:26])
                height = abs(height)
                return (width, height) if width > 0 and height > 0 else None

            if len(head) >= 16 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                return _webp_resolution(handle, head)

            if len(head) >= 2 and head[:2] == b"\xff\xd8":
                return _jpeg_resolution(handle)
    except OSError:
        return None

    # Прочие форматы (TIFF и т.п.): размер даёт PIL, декодирования нет.
    try:
        from PIL import Image

        with Image.open(entry) as image:
            width, height = image.size
    except Exception:  # noqa: BLE001 - битый/неподдержанный файл не ошибка скана
        return None

    return (int(width), int(height)) if width and height else None


def _video_resolution(entry: Path) -> tuple[int, int] | None:
    """(width, height) видео через ffprobe; None — не удалось определить."""

    ffprobe = os.getenv("SCENE_FFPROBE_BIN", "ffprobe")

    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=p=0",
                str(entry),
            ],
            capture_output=True,
            text=True,
            timeout=5,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if result.returncode != 0:
        return None

    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",") if part.strip()]

        if len(parts) >= 2:
            try:
                width, height = int(parts[0]), int(parts[1])
            except ValueError:
                continue

            return (width, height) if width > 0 and height > 0 else None

    return None


def _folder_like_pattern(path: Path) -> str:
    prefix = str(path).rstrip("/") + "/"
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def _registered_resolutions(path: Path) -> dict[str, tuple[int, int]]:
    """
    Разрешения уже зарегистрированных файлов папки — из БД, без чтения файлов.

    Инспекция уже прочитала заголовок каждого файла при регистрации, поэтому
    повторное чтение десятков тысяч заголовков с диска быстрее не станет:
    на рабочей папке это превращало 0,7-секундный stat-обход в обрезку по
    10-секундному дедлайну. Заголовки читаются только у незарегистрированных
    (новых) файлов. База недоступна (тесты без PostgreSQL) — пустой словарь,
    тогда всё читается с диска, как раньше. Видео лежат в ``video_assets``.
    """

    try:
        from app.ingest.database import get_connection

        pattern = _folder_like_pattern(path)
        rows = []

        with get_connection() as conn:
            with conn.cursor() as cur:
                for table in ("photos", "video_assets"):
                    try:
                        cur.execute(
                            f"""
                            SELECT source_path, width, height
                            FROM public.{table}
                            WHERE width > 0 AND height > 0
                              AND source_path LIKE %s ESCAPE '\\'
                            """,
                            (pattern,),
                        )
                        rows.extend(cur.fetchall())
                    except Exception:  # noqa: BLE001 - старой БД без таблицы
                        conn.rollback()
    except Exception:  # noqa: BLE001 - статистика папки не должна падать без БД
        return {}

    return {
        str(row[0]): (int(row[1]), int(row[2]))
        for row in rows
        if row[0] and row[1] and row[2]
    }


def _merge_monthly_rows(photo_rows, video_rows) -> list[dict]:
    """Слить помесячные строки фото и видео: месяц → фото/видео/байты."""

    merged: dict[str, dict[str, int]] = {}

    for rows, kind in ((photo_rows, "photos"), (video_rows, "videos")):
        for month, count, size_bytes in rows or []:
            if not month:
                continue

            bucket = merged.setdefault(
                str(month), {"photos": 0, "videos": 0, "bytes": 0}
            )
            bucket[kind] += int(count or 0)
            bucket["bytes"] += int(size_bytes or 0)

    return [{"month": key, **merged[key]} for key in sorted(merged)]


def _monthly_from_db(path: Path) -> list[dict]:
    """
    Помесячная сводка по дате съёмки (``taken_at``) из базы.

    Заполняется при заходе на страницу (``folder_state`` идёт через
    ``folder_stats``) и при «Проверить». Незарегистрированные файлы в
    месяцы не попадают — их дата съёмки появится в базе после инспекции.
    Фото без ``taken_at`` в месяцы не раскладываются.
    """

    try:
        from app.ingest.database import get_connection

        pattern = _folder_like_pattern(path)
        grouped: dict[str, list] = {"photos": [], "videos": []}

        with get_connection() as conn:
            with conn.cursor() as cur:
                for table, kind in (
                    ("photos", "photos"),
                    ("video_assets", "videos"),
                ):
                    try:
                        cur.execute(
                            f"""
                            SELECT to_char(date_trunc('month', taken_at), 'YYYY-MM'),
                                   count(*), COALESCE(sum(size_bytes), 0)
                            FROM public.{table}
                            WHERE taken_at IS NOT NULL
                              AND source_path LIKE %s ESCAPE '\\'
                            GROUP BY 1
                            """,
                            (pattern,),
                        )
                        grouped[kind] = cur.fetchall()
                    except Exception:  # noqa: BLE001 - старой БД без таблицы
                        conn.rollback()
    except Exception:  # noqa: BLE001 - статистика папки не должна падать без БД
        return []

    return _merge_monthly_rows(grouped["photos"], grouped["videos"])


def folder_stats(
    path: Path,
    *,
    since: date | None = None,
    until: date | None = None,
    appeared_after: datetime | None = None,
) -> dict:
    """
    Count supported photos and videos below *path* without decoding contents.

    This is a preliminary check for the folder picker: sizes come from stat(),
    resolutions and monthly capture-date totals maximally from the database
    (falling back to file headers / ffprobe for unregistered files), so
    a corrupt image/video is not detected until the INSPECT worker decodes it.
    Hidden directories are skipped. The walk is bounded by both a time budget
    and SOURCE_SCAN_FILE_LIMIT; either bound sets truncated=True.

    *since*/*until* (inclusive) apply the scan depth by time over each file's
    own date — the same cheap filter the worker uses in "дата загрузки" mode.
    Files outside the window are counted separately in *excluded_by_period*,
    so the counters keep describing the whole folder.

    *appeared_after* — время последней инспекции. Файлы, появившиеся на этом
    носителе позже (ctime), считаются отдельно: по ним видно, что именно
    добавится при следующем прогоне. ctime, а не mtime: копирование сохраняет
    дату съёмки, а «появился в папке» — это время записи на диск.
    """

    photos = 0
    videos = 0
    photo_bytes = 0
    video_bytes = 0
    excluded = 0
    new_photos = 0
    new_videos = 0
    new_bytes = 0
    appeared_ts = appeared_after.timestamp() if appeared_after is not None else None
    registered_resolutions = _registered_resolutions(path)
    # Месяцы — по дате съёмки из базы (см. _monthly_from_db), не по mtime.
    monthly_rows = _monthly_from_db(path)
    extensions: dict[str, int] = {}
    resolutions: dict[str, int] = {}
    problems: list[dict[str, str]] = []
    problem_count = 0
    photo_problem_count = 0
    video_problem_count = 0
    truncated = False
    timed_out = False
    processed = 0
    deadline = (
        _now() + SOURCE_SCAN_TIMEOUT_SECONDS
        if SOURCE_SCAN_TIMEOUT_SECONDS > 0
        else None
    )

    def note_problem(name: str, reason: str, *, is_video: bool) -> None:
        nonlocal problem_count, photo_problem_count, video_problem_count

        problem_count += 1

        if is_video:
            video_problem_count += 1
        else:
            photo_problem_count += 1

        if len(problems) < _PROBLEM_SAMPLE_LIMIT:
            problems.append(
                {
                    "filename": name,
                    "reason": reason,
                    "kind": "video" if is_video else "photo",
                }
            )

    for root, dirs, names in os.walk(path):
        dirs[:] = [name for name in dirs if not name.startswith(".")]

        for name in names:
            suffix = Path(name).suffix.lower()

            if suffix not in MEDIA_EXTENSIONS:
                continue

            if deadline is not None and _now() >= deadline:
                timed_out = True
                truncated = True
                break

            is_video = suffix in SUPPORTED_VIDEO_EXTENSIONS
            entry = Path(root) / name

            if is_video:
                videos += 1
            else:
                photos += 1

            extensions[suffix] = extensions.get(suffix, 0) + 1
            processed += 1

            if processed >= SOURCE_SCAN_FILE_LIMIT:
                truncated = True
                break

            try:
                info = entry.stat()
            except OSError:
                note_problem(
                    name, "не удалось прочитать размер файла", is_video=is_video
                )
            else:
                size = info.st_size

                # Месяц по mtime нужен только фильтру периода ниже (дата
                # загрузки); помесячная сводка берётся из БД по taken_at.
                month_dt = datetime.fromtimestamp(info.st_mtime)

                # Разрешение: сначала БД (файл уже зарегистрирован), иначе
                # по заголовку (фото) или ffprobe (видео) — без
                # декодирования. Не определилось — не ошибка, просто нет в
                # счётчике. Дедлайн ограничивает чтение заголовков.
                dims = registered_resolutions.get(str(entry))

                if dims is None and (deadline is None or _now() < deadline):
                    dims = (
                        _video_resolution(entry)
                        if is_video
                        else _image_resolution(entry)
                    )

                if dims is not None:
                    res_key = f"{dims[0]}x{dims[1]}"
                    resolutions[res_key] = resolutions.get(res_key, 0) + 1

                # «Появился после инспекции» — по ctime и независимо от
                # периода: это ответ на вопрос «что добавит следующий прогон».
                if appeared_ts is not None and info.st_ctime > appeared_ts:
                    new_bytes += size
                    if is_video:
                        new_videos += 1
                    else:
                        new_photos += 1

                # Дата файла — из уже сделанного stat() (month_dt выше), без
                # второго обращения к файловой системе на каждый файл.
                if not date_in_period(month_dt.date(), since, until):
                    excluded += 1
                else:
                    if is_video:
                        video_bytes += size
                    else:
                        photo_bytes += size

                    if size <= 0:
                        note_problem(name, "файл пуст", is_video=is_video)

        if truncated:
            break

    return {
        "path": str(path),
        # `files` stays the photo count for older clients; new clients use
        # `photos`/`videos` explicitly.
        "files": photos,
        "photos": photos,
        "videos": videos,
        "media_files": photos + videos,
        "bytes": photo_bytes + video_bytes,
        "photo_bytes": photo_bytes,
        "video_bytes": video_bytes,
        "extensions": dict(sorted(extensions.items())),
        # Разрешения ("WxH" → число файлов), сначала самые частые.
        "resolutions": dict(
            sorted(resolutions.items(), key=lambda item: (-item[1], item[0]))
        ),
        # Помесячная сводка по дате съёмки из базы: месяц → фото/видео/байты.
        "monthly": monthly_rows,
        # Scan depth by time: the counters above describe the whole folder,
        # these two say how much of it the selected period would scan.
        "excluded_by_period": excluded,
        "in_period": photos + videos - excluded,
        "period_applied": bool(since or until),
        # Дельта к прошлой инспекции: None — инспекции ещё не было.
        "last_inspection_at": appeared_after.isoformat() if appeared_after else None,
        "new_photos": new_photos if appeared_ts is not None else None,
        "new_videos": new_videos if appeared_ts is not None else None,
        "new_bytes": new_bytes if appeared_ts is not None else None,
        "problem_count": problem_count,
        "photo_problem_count": photo_problem_count,
        "video_problem_count": video_problem_count,
        "problems": problems,
        "preliminary": True,
        "truncated": truncated,
        "timed_out": timed_out,
    }


def current_folder() -> str:
    """Configured working folder (database value, then env default)."""

    stored = settings_store.get(SOURCE_FOLDER_KEY)

    if isinstance(stored, str) and stored.strip():
        return stored

    return SOURCE_FOLDER_DEFAULT


def folder_state() -> dict:
    """Configured folder plus its statistics, for the settings panel."""

    configured = current_folder()
    state = {
        "configured": configured,
        "files": 0,
        "photos": 0,
        "videos": 0,
        "media_files": 0,
        "bytes": 0,
        "photo_bytes": 0,
        "video_bytes": 0,
        "extensions": {},
        "resolutions": {},
        "monthly": [],
        "problem_count": 0,
        "photo_problem_count": 0,
        "video_problem_count": 0,
        "problems": [],
        "preliminary": True,
        "truncated": False,
        "timed_out": False,
        "exists": False,
    }

    if not configured:
        return state

    path = Path(configured).expanduser()

    if not path.is_dir():
        return state

    stats = folder_stats(
        path, appeared_after=last_ingest_finished_at(path)
    )

    state.update(
        files=stats["files"],
        photos=stats["photos"],
        videos=stats["videos"],
        media_files=stats["media_files"],
        bytes=stats["bytes"],
        photo_bytes=stats["photo_bytes"],
        video_bytes=stats["video_bytes"],
        extensions=stats["extensions"],
        resolutions=stats["resolutions"],
        monthly=stats["monthly"],
        problem_count=stats["problem_count"],
        photo_problem_count=stats["photo_problem_count"],
        video_problem_count=stats["video_problem_count"],
        problems=stats["problems"],
        preliminary=stats["preliminary"],
        truncated=stats["truncated"],
        timed_out=stats["timed_out"],
        last_inspection_at=stats["last_inspection_at"],
        new_photos=stats["new_photos"],
        new_videos=stats["new_videos"],
        new_bytes=stats["new_bytes"],
        exists=True,
    )

    return state


def folder_monthly() -> dict:
    """
    Помесячная сводка по дате съёмки — только из базы, без обхода папки.

    Отдельный лёгкий запрос (~десятки мс на корпусе): таблица может
    перечитывать его при любом изменении данных (возврат на вкладку,
    завершение инспекции/прогона), не дожидаясь полного ``folder_stats``
    с файловым обходом.
    """

    configured = current_folder()

    if not configured:
        return {"configured": configured, "monthly": []}

    return {
        "configured": configured,
        "monthly": _monthly_from_db(Path(configured).expanduser()),
    }


def set_folder(raw: str) -> dict:
    """Persist a validated folder and return the new state."""

    resolved = resolve_directory(raw)
    settings_store.set_value(SOURCE_FOLDER_KEY, str(resolved))

    return folder_state()

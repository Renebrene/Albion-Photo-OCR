"""
Working-folder endpoints for INGEST (items 5 and 6 of the UI backlog).

Validation runs everywhere; endpoints that persist a setting or enqueue a job
skip unless PostgreSQL is configured. The folder-setting tests restore the
previous value, so a developer's own choice is not overwritten.
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.api.main import app

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _no_last_inspection_lookup(monkeypatch):
    """Скан не ходит в базу в юнит-тестах: прошлую инспекцию подменяем.

    В рабочем режиме её время читается из журнала заданий и используется для
    дельты «сколько появилось после последней инспекции».
    """

    from app.api import sources

    monkeypatch.setattr(sources, "last_ingest_finished_at", lambda _path: None)


def _db_available() -> bool:
    if not os.getenv("INGEST_DB_PASSWORD"):
        return False
    try:
        from app.ingest.database import get_connection

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("select to_regclass('public.app_settings')")
                return cur.fetchone()[0] is not None
    except Exception:
        return False


def _ingest_job_type_available() -> bool:
    """True once schema/019 widened the job_type CHECK to INGEST_DIR."""

    if not _db_available():
        return False
    try:
        from app.ingest.database import get_connection

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_get_constraintdef(oid) "
                    "FROM pg_constraint WHERE conname = 'job_queue_job_type_check'"
                )
                row = cur.fetchone()
                return bool(row) and "INGEST_DIR" in row[0]
    except Exception:
        return False


requires_db = pytest.mark.skipif(
    not _db_available(),
    reason="integration PostgreSQL is not configured (INGEST_DB_*)",
)

requires_ingest_job = pytest.mark.skipif(
    not _ingest_job_type_available(),
    reason="schema/019 (INGEST_DIR job type) is not applied",
)


@pytest.fixture
def photo_folder(tmp_path):
    """A small folder tree with two photos and an unrelated text file."""

    (tmp_path / "a.jpg").write_bytes(b"x" * 10)
    nested = tmp_path / "sub"
    nested.mkdir()
    (nested / "b.JPG").write_bytes(b"y" * 20)
    (nested / "notes.txt").write_text("nope", encoding="utf-8")

    return tmp_path


# --- validation (no database) ------------------------------------------------


def test_folder_path_is_required():
    assert client.put("/api/v1/ingest/folder", json={"path": ""}).status_code == 422


def test_missing_folder_is_not_found():
    response = client.put("/api/v1/ingest/folder", json={"path": "/nope/nope"})
    assert response.status_code == 404
    # The client's own string is echoed nowhere in the error detail.
    assert "/nope" not in response.text


def test_a_file_is_not_a_directory(tmp_path):
    path = tmp_path / "file.jpg"
    path.write_bytes(b"x")

    response = client.put("/api/v1/ingest/folder", json={"path": str(path)})

    assert response.status_code == 400


def test_scan_of_a_missing_folder_is_not_found():
    response = client.post("/api/v1/ingest/scan", json={"path": "/nope/nope"})
    assert response.status_code == 404


def test_scan_path_is_required():
    assert client.post("/api/v1/ingest/scan", json={}).status_code == 422


# --- counting (no database) --------------------------------------------------


def test_scan_counts_photos_recursively(photo_folder):
    response = client.post(
        "/api/v1/ingest/scan", json={"path": str(photo_folder)}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["files"] == 2
    assert body["bytes"] == 30
    assert body["truncated"] is False


def test_scan_does_not_decode_images(tmp_path):
    # A file with a photo extension but broken content is still counted: the
    # folder picker must not spend time decoding.
    (tmp_path / "broken.jpg").write_bytes(b"not an image")

    body = client.post("/api/v1/ingest/scan", json={"path": str(tmp_path)}).json()

    assert body["files"] == 1


def test_scan_counts_photos_videos_and_extensions(tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"x" * 10)
    (tmp_path / "clip.mov").write_bytes(b"v" * 20)
    nested = tmp_path / "sub"
    nested.mkdir()
    (nested / "clip.MP4").write_bytes(b"w" * 30)
    (nested / "notes.txt").write_text("ignored", encoding="utf-8")

    body = client.post("/api/v1/ingest/scan", json={"path": str(tmp_path)}).json()

    assert body["photos"] == 1
    assert body["videos"] == 2
    assert body["media_files"] == 3
    assert body["files"] == 1  # legacy photo-only field
    assert body["photo_bytes"] == 10
    assert body["video_bytes"] == 50
    assert body["bytes"] == 60
    assert body["extensions"] == {".jpg": 1, ".mov": 1, ".mp4": 1}
    assert body["problem_count"] == 0
    assert body["preliminary"] is True
    assert body["timed_out"] is False


def test_scan_reports_empty_supported_files_as_problems(tmp_path):
    (tmp_path / "ok.jpg").write_bytes(b"x" * 5)
    (tmp_path / "empty.mp4").write_bytes(b"")

    body = client.post("/api/v1/ingest/scan", json={"path": str(tmp_path)}).json()

    assert body["photos"] == 1
    assert body["videos"] == 1
    assert body["problem_count"] == 1
    assert body["photo_problem_count"] == 0
    assert body["video_problem_count"] == 1
    assert body["problems"] == [
        {"filename": "empty.mp4", "reason": "файл пуст", "kind": "video"}
    ]


def _jpeg_bytes(width: int, height: int) -> bytes:
    """Минимальный JPEG с настоящим SOF-сегментом (заголовок без декодирования)."""

    import struct

    sof = (
        b"\xff\xc0"
        + struct.pack(">H", 17)
        + bytes([8])
        + struct.pack(">HH", height, width)
        + b"\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    )
    app1 = b"\xff\xe1" + struct.pack(">H", 8) + b"Exif\x00\x00"
    return b"\xff\xd8" + app1 + sof + b"\xff\xd9"


def test_image_resolution_reads_headers_without_decoding(tmp_path):
    from app.api import sources

    png = tmp_path / "shot.jpg"
    png.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + (13).to_bytes(4, "big")
        + b"IHDR"
        + (4032).to_bytes(4, "big")
        + (3024).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"
    )
    jpg = tmp_path / "photo.jpg"
    jpg.write_bytes(_jpeg_bytes(1920, 1080))
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"not a jpeg at all")

    assert sources._image_resolution(png) == (4032, 3024)
    assert sources._image_resolution(jpg) == (1920, 1080)
    # Нечитаемый заголовок — не ошибка скана, просто нет разрешения.
    assert sources._image_resolution(broken) is None


def test_scan_reports_resolutions_and_monthly_totals(tmp_path, monkeypatch):
    from app.api import sources

    monkeypatch.setattr(
        sources, "_video_resolution", lambda _entry: (1280, 720)
    )

    dec_photo = tmp_path / "dec.jpg"
    dec_photo.write_bytes(_jpeg_bytes(4032, 3024))

    nov_photo = tmp_path / "nov.jpg"
    nov_photo.write_bytes(_jpeg_bytes(4032, 3024))

    dec_video = tmp_path / "dec.mp4"
    dec_video.write_bytes(b"v" * 20)

    # Разрешение dec.jpg — из БД (зарегистрирован): заголовок файла намеренно
    # не читается. nov.jpg не зарегистрирован — разрешение по заголовку.
    monkeypatch.setattr(
        sources,
        "_registered_resolutions",
        lambda _path: {str(dec_photo): (4032, 3024)},
    )
    # Месяцы — по дате съёмки из базы, не по mtime файлов.
    monkeypatch.setattr(
        sources,
        "_monthly_from_db",
        lambda _path: [
            {"month": "2026-11", "photos": 1, "videos": 0, "bytes": 111},
            {"month": "2026-12", "photos": 1, "videos": 1, "bytes": 222},
        ],
    )

    body = client.post("/api/v1/ingest/scan", json={"path": str(tmp_path)}).json()

    assert body["resolutions"] == {"4032x3024": 2, "1280x720": 1}
    assert body["monthly"] == [
        {"month": "2026-11", "photos": 1, "videos": 0, "bytes": 111},
        {"month": "2026-12", "photos": 1, "videos": 1, "bytes": 222},
    ]
    assert body["photo_problem_count"] == 0
    assert body["video_problem_count"] == 0


def test_merge_monthly_rows_combines_photos_and_videos():
    from app.api import sources

    merged = sources._merge_monthly_rows(
        [("2026-12", 2, 100), ("2026-11", 1, 40)],
        [("2026-12", 1, 50), (None, 3, 999)],
    )

    assert merged == [
        {"month": "2026-11", "photos": 1, "videos": 0, "bytes": 40},
        {"month": "2026-12", "photos": 2, "videos": 1, "bytes": 150},
    ]


def test_folder_monthly_reads_only_database_without_folder_walk(monkeypatch):
    from app.api import sources

    monkeypatch.setattr(sources, "current_folder", lambda: "/photos")
    monkeypatch.setattr(
        sources,
        "_monthly_from_db",
        lambda path: [
            {"month": "2026-12", "photos": 2, "videos": 1, "bytes": 333}
        ],
    )

    def fail_walk(*args, **kwargs):  # pragma: no cover - guard
        raise AssertionError("monthly must not walk the folder")

    monkeypatch.setattr(sources, "folder_stats", fail_walk)

    assert sources.folder_monthly() == {
        "configured": "/photos",
        "monthly": [{"month": "2026-12", "photos": 2, "videos": 1, "bytes": 333}],
    }


def test_scan_counts_files_that_appeared_after_the_last_inspection(tmp_path):
    """Проверка отвечает, что добавит следующий прогон: файл, скопированный
    после инспекции, считается новым даже если его дата съёмки старая."""

    import os
    from datetime import datetime, timedelta, timezone

    from app.api import sources

    fresh = tmp_path / "fresh.mp4"
    fresh.write_bytes(b"v" * 20)
    # Копирование сохраняет дату съёмки (mtime), но ctime — время записи на
    # этот носитель; именно он и означает «появился в папке».
    os.utime(fresh, (1_700_000_000, 1_700_000_000))

    last = datetime.now(timezone.utc) - timedelta(minutes=5)
    body = sources.folder_stats(tmp_path, appeared_after=last)

    assert body["last_inspection_at"] == last.isoformat()
    assert body["new_videos"] == 1
    assert body["new_photos"] == 0
    assert body["new_bytes"] == 20

    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert sources.folder_stats(tmp_path, appeared_after=later)["new_videos"] == 0


def test_scan_without_previous_inspection_reports_unknown_delta(tmp_path):
    from app.api import sources

    (tmp_path / "a.jpg").write_bytes(b"x")

    body = sources.folder_stats(tmp_path, appeared_after=None)

    assert body["last_inspection_at"] is None
    assert body["new_photos"] is None
    assert body["new_videos"] is None
    assert body["new_bytes"] is None


def test_scan_endpoint_uses_the_last_inspection_time(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.api import sources

    (tmp_path / "a.jpg").write_bytes(b"x")
    last = datetime.now(timezone.utc) - timedelta(minutes=1)
    monkeypatch.setattr(sources, "last_ingest_finished_at", lambda _path: last)

    body = client.post("/api/v1/ingest/scan", json={"path": str(tmp_path)}).json()

    assert body["last_inspection_at"] == last.isoformat()
    assert body["new_photos"] == 1


def test_scan_is_bounded_by_file_count(tmp_path, monkeypatch):
    from app.api import sources

    (tmp_path / "a.jpg").write_bytes(b"x")
    (tmp_path / "b.jpg").write_bytes(b"y")
    monkeypatch.setattr(sources, "SOURCE_SCAN_FILE_LIMIT", 1)

    body = client.post("/api/v1/ingest/scan", json={"path": str(tmp_path)}).json()

    assert body["media_files"] == 1
    assert body["truncated"] is True
    assert body["timed_out"] is False


def test_scan_is_bounded_by_time(tmp_path, monkeypatch):
    from app.api import sources

    (tmp_path / "a.jpg").write_bytes(b"x" * 5)
    monkeypatch.setattr(sources, "SOURCE_SCAN_TIMEOUT_SECONDS", 1.0)
    moments = iter([0.0] + [100.0] * 8)
    monkeypatch.setattr(sources, "_now", lambda: next(moments))

    body = client.post("/api/v1/ingest/scan", json={"path": str(tmp_path)}).json()

    assert body["media_files"] == 0
    assert body["truncated"] is True
    assert body["timed_out"] is True


# --- persistence (database) --------------------------------------------------


@requires_db
def test_folder_is_saved_and_reported_back(photo_folder):
    from app import settings_store
    from app.api.config import SOURCE_FOLDER_KEY

    previous = settings_store.get(SOURCE_FOLDER_KEY)

    try:
        saved = client.put(
            "/api/v1/ingest/folder", json={"path": str(photo_folder)}
        )
        assert saved.status_code == 200

        body = saved.json()
        assert body["configured"] == str(photo_folder)
        assert body["exists"] is True
        assert body["files"] == 2
        assert body["bytes"] == 30

        reported = client.get("/api/v1/ingest/folder")
        assert reported.status_code == 200
        assert reported.json()["configured"] == str(photo_folder)
    finally:
        if previous is None:
            from app.ingest.database import get_connection

            with get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM public.app_settings WHERE key = %s",
                        (SOURCE_FOLDER_KEY,),
                    )
        else:
            settings_store.set_value(SOURCE_FOLDER_KEY, previous)


# --- launch (database + schema 019) -----------------------------------------


@requires_ingest_job
def test_run_enqueues_an_ingest_job(photo_folder):
    from app.ingest.database import get_connection

    response = client.post(
        "/api/v1/ingest/run", json={"path": str(photo_folder)}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["job_id"]
    first_history_id = body["run_history_id"]
    second_history_id = None

    try:
        # The second call must not duplicate the pending job.
        again = client.post(
            "/api/v1/ingest/run", json={"path": str(photo_folder)}
        ).json()
        assert again["skipped"] is True
        assert again["job_id"] is None
        second_history_id = again["run_history_id"]
    finally:
        # Remove only the rows this test created, including the history rows
        # (job_queue deletion intentionally does not cascade into run history).
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.run_history')")
                if cur.fetchone()[0] is not None:
                    cur.execute(
                        "DELETE FROM public.run_history WHERE run_id = ANY(%s)",
                        ([first_history_id, second_history_id],),
                    )
                cur.execute(
                    "DELETE FROM public.job_queue "
                    "WHERE job_type = 'INGEST_DIR' "
                    "AND payload ->> 'directory' = %s",
                    (str(photo_folder),),
                )


def test_scan_endpoint_reports_the_period_split(tmp_path):
    import os
    from datetime import datetime

    inside = tmp_path / "inside.jpg"
    outside = tmp_path / "outside.jpg"
    for path in (inside, outside):
        path.write_bytes(b"x")

    def stamp(path, day):
        moment = datetime.strptime(day, "%Y-%m-%d").replace(hour=12).timestamp()
        os.utime(path, (moment, moment))

    stamp(inside, "2026-05-10")
    stamp(outside, "2026-01-01")

    body = client.post(
        "/api/v1/ingest/scan",
        json={
            "path": str(tmp_path),
            "date_from": "2026-05-10",
            "date_to": "2026-05-10",
            "date_mode": "upload",
        },
    ).json()

    # The folder counters keep describing the whole folder.
    assert body["media_files"] == 2
    assert body["excluded_by_period"] == 1
    assert body["in_period"] == 1
    assert body["period_applied"] is True


def test_scan_endpoint_without_a_period_reports_no_split(tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"x")

    body = client.post("/api/v1/ingest/scan", json={"path": str(tmp_path)}).json()

    assert body["excluded_by_period"] == 0
    assert body["in_period"] == 1
    assert body["period_applied"] is False


def test_scan_endpoint_rejects_an_inverted_period(tmp_path):
    response = client.post(
        "/api/v1/ingest/scan",
        json={
            "path": str(tmp_path),
            "date_from": "2026-05-10",
            "date_to": "2026-05-01",
        },
    )

    assert response.status_code == 422


def test_ingest_run_rejects_an_inverted_period(tmp_path):
    response = client.post(
        "/api/v1/ingest/run",
        json={
            "path": str(tmp_path),
            "date_from": "2026-05-10",
            "date_to": "2026-05-01",
        },
    )

    assert response.status_code == 422


def test_ingest_run_rejects_an_unknown_date_mode(tmp_path):
    response = client.post(
        "/api/v1/ingest/run",
        json={"path": str(tmp_path), "date_mode": "yesterday"},
    )

    assert response.status_code == 422

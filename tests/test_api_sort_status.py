"""Sorting status endpoint (DINO/HYBRID summary)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.main import app
from app.runs import sort_status

client = TestClient(app)


def test_sort_status_returns_the_aggregate(monkeypatch):
    payload = {
        "last": {
            "run_id": 7,
            "kind": "sort",
            "mode": "manual",
            "status": "DONE",
            "has_log": True,
            "stats": {"matched": 12, "total": 20, "failed": 1},
        },
        "modes": {"manual": None, "schedule": None, "outofqueue": None},
        "current": None,
        "active": None,
    }
    monkeypatch.setattr(sort_status, "status", lambda: payload)

    response = client.get("/api/v1/sort/status")

    assert response.status_code == 200
    assert response.json()["last"]["stats"]["matched"] == 12


def _run(run_id, kind, mode, started, title, source_id):
    return {
        "run_id": run_id,
        "kind": kind,
        "mode": mode,
        "status": "DONE",
        "source_id": source_id,
        "title": title,
        "counts": {},
        "stages": [],
        "message": None,
        "error_count": 0,
        "has_log": False,
        "started_at": started,
        "finished_at": started,
    }


def test_pipeline_stage_supplies_stats_without_sort_history(monkeypatch):
    """«Обновление базы» does not create a sort row; its DINO stage must show."""

    pipeline = {
        **_run(21, "pipeline", "manual", "2026-10-17 22:08:58", "Обновление базы — DINO/HYBRID", 7),
        "stats": {"batch_id": 7, "total": 20, "done": 20, "failed": 0, "matched": 18},
    }

    monkeypatch.setattr(sort_status, "_latest_run", lambda **kwargs: None)
    monkeypatch.setattr(sort_status, "_latest_pipeline_sort", lambda: pipeline)
    monkeypatch.setattr(sort_status, "_active_batch", lambda: None)
    monkeypatch.setattr(sort_status.coordination, "active_operation", lambda: None)
    # sort_resume.load() читает настройки из БД: в юнит-тесте подменяем.
    monkeypatch.setattr("app.runs.sort_resume.load", lambda: None)

    data = sort_status.status()

    assert data["last"]["stats"]["matched"] == 18
    assert data["last"]["stats"]["total"] == 20
    assert data["modes"]["pipeline"] == pipeline


def test_newest_sorting_event_wins(monkeypatch):
    manual = _run(1, "sort", "manual", "2026-10-17 20:00:00", "DINO batch #3", 3)
    pipeline = {
        **_run(2, "pipeline", "manual", "2026-10-17 22:00:00", "Обновление базы — DINO/HYBRID", 4),
        "stats": {"batch_id": 4, "total": 10, "done": 10, "failed": 0, "matched": 9},
    }

    def latest_run(*, kind=None, mode=None):
        if kind == "sort" and mode == "manual":
            return manual
        if kind == "sort":
            return manual
        return None

    monkeypatch.setattr(sort_status, "_latest_run", latest_run)
    monkeypatch.setattr(sort_status, "_latest_pipeline_sort", lambda: pipeline)
    monkeypatch.setattr(sort_status, "_active_batch", lambda: None)
    monkeypatch.setattr(sort_status.coordination, "active_operation", lambda: None)
    monkeypatch.setattr(
        sort_status, "_sort_run_stats",
        lambda run: {"batch_id": 3, "total": 10, "done": 10, "failed": 0, "matched": 7},
    )
    # sort_resume.load() читает настройки из БД: в юнит-тесте подменяем.
    monkeypatch.setattr("app.runs.sort_resume.load", lambda: None)

    data = sort_status.status()

    assert data["last"]["kind"] == "pipeline"
    assert data["last"]["stats"]["matched"] == 9


def _fake_sort_connection(monkeypatch, row):
    from contextlib import contextmanager

    class Cursor:
        def execute(self, sql, params=None):
            self.sql = sql

        def fetchone(self):
            return row

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Connection:
        def cursor(self):
            return Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    @contextmanager
    def fake():
        yield Connection()

    monkeypatch.setattr(sort_status, "get_connection", fake)


def test_latest_dino_stats_reports_trigger_and_counts(monkeypatch):
    _fake_sort_connection(
        monkeypatch,
        (
            27, "FORCE_RERUN", "DONE", 100, 97, 3,
            "2026-12-13 10:00:00", "2026-12-13 10:01:00", "2026-12-13 10:05:00",
            "manual", False,
        ),
    )

    stats = sort_status._latest_dino_stats()

    assert stats["batch_id"] == 27
    assert stats["mode"] == "manual"
    assert stats["started_at"] == "2026-12-13 10:01:00"
    assert stats["done"] == 97
    assert stats["total"] == 100
    assert stats["failed"] == 3


def test_latest_dino_stats_pipeline_mode_fallback(monkeypatch):
    _fake_sort_connection(
        monkeypatch,
        (
            28, "NORMAL", "DONE", 10, 10, 0,
            "2026-12-13 11:00:00", "2026-12-13 11:01:00", "2026-12-13 11:02:00",
            None, True,
        ),
    )

    assert sort_status._latest_dino_stats()["mode"] == "pipeline"


def test_latest_hybrid_stats_computes_disagreement_pct(monkeypatch):
    _fake_sort_connection(
        monkeypatch,
        (
            46, 27, "DONE", 1000, 990, 10,
            "2026-12-13 12:00:00", "2026-12-13 12:01:00", "2026-12-13 12:03:00",
            990, 99, 5,
        ),
    )

    stats = sort_status._latest_hybrid_stats()

    assert stats["hybrid_run_id"] == 46
    assert stats["disagreements"] == 99
    assert stats["disagreement_pct"] == 10.0
    assert stats["no_verdict"] == 5
    assert stats["failed"] == 10


def test_archive_sort_state_copies_done_rows_with_dedupe(monkeypatch):
    """Сброс сортировки сначала архивирует DONE-состояние, с дедупом."""

    from contextlib import contextmanager

    from app.api import routes as api_routes
    from app.ingest import database as ingest_db

    statements = []

    class Cursor:
        rowcount = 3

        def execute(self, sql, params=None):
            statements.append(" ".join(sql.split()))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Connection:
        def cursor(self):
            return Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    @contextmanager
    def fake():
        yield Connection()

    monkeypatch.setattr(ingest_db, "get_connection", fake)

    archived = api_routes._archive_sort_state_before_reset()

    assert archived == {
        "dino_batches": 3,
        "dino_runs": 3,
        "dino_candidates": 3,
        "hybrid_runs": 3,
        "hybrid_results": 3,
    }
    assert len(statements) == 5
    assert all("NOT EXISTS" in sql for sql in statements)
    assert all("_archive" in sql for sql in statements)


def test_photo_trace_assembles_chain_and_final(monkeypatch):
    """Трейс фото: табличка, DINO, HYBRID и финал с источником."""

    from contextlib import contextmanager

    from app.api import repository

    row = (
        "PH_1", "IMG_1.JPG", "/photos/IMG_1.JPG", "2026-12-01 10:00:00",
        4204136, 4032, 3024,
        "5251", None, "DONE",
        None, None,
        630147, 27, "DONE", "11_ts_v33", "№ 11 · Стачки 76",
        0.87, 0.80, 0.07, "HIGH", "2026-12-12 20:00:00", None,
        46, "DONE", "11_ts_v33", "№ 11 · Стачки 76",
        "12_ts_v33", "№ 12 · Стачки 78",
        True, 9.4, 10.2, 0.014, '{"left":"12_v33"}', "2026-12-12 20:01:00",
        None,
        None, None, None, None, None, None,
    )

    class Cursor:
        def execute(self, sql, params=None):
            self.sql = sql
            self.params = params

        def fetchone(self):
            return row

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Connection:
        def cursor(self):
            return Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    @contextmanager
    def fake():
        yield Connection()

    monkeypatch.setattr(repository, "get_connection", fake)

    trace = repository.photo_trace("PH_1")

    assert trace["photo"]["source_path"] == "/photos/IMG_1.JPG"
    assert trace["plate"] == {
        "number": "5251", "suffix": None, "status": "DONE", "confidence": None,
    }
    assert trace["dino"]["best_label"] == "№ 11 · Стачки 76"
    assert trace["dino"]["score"] == 0.87
    assert trace["hybrid"]["final_label"] == "№ 12 · Стачки 78"
    assert trace["hybrid"]["differs_from_dino"] is True
    # Без override финал — вердикт гибрида (арбитраж пишет его туда же).
    assert trace["arbitration"]["final"] == {
        "label": "№ 12 · Стачки 78",
        "source": "hybrid",
        "fingerprint_id": "12_ts_v33",
    }
    assert trace["arbitration"]["override"] is None


def test_photo_trace_prefers_pipeline_plate_number_region(monkeypatch):
    """Карточка берёт номер регионом photo_plate (DONE), а не последним OCR."""

    from contextlib import contextmanager

    from app.api import repository

    seen = {}

    class Cursor:
        def execute(self, sql, params=None):
            seen["sql"] = " ".join(str(sql).split())

        def fetchone(self):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Connection:
        def cursor(self):
            return Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    @contextmanager
    def fake():
        yield Connection()

    monkeypatch.setattr(repository, "get_connection", fake)

    assert repository.photo_trace("PH_1") is None

    sql = seen["sql"]
    # photo_plate присоединяется до LATERAL: по нему же сортируются регионы.
    assert sql.index("LEFT JOIN public.photo_plate AS pp") < sql.index("AS pr ON TRUE")
    assert (
        "(pp.plate_number IS NOT NULL AND r.plate_status = 'DONE' "
        "AND r.plate_number = pp.plate_number) DESC"
    ) in sql
    assert "(r.plate_status = 'DONE') DESC" in sql
    assert "r.plate_finished_at DESC NULLS LAST, r.region_id DESC" in sql


def test_hybrid_sort_resolves_its_dino_batch(monkeypatch):
    seen = {}

    def batch_for_hybrid(run_id):
        seen["hybrid_run_id"] = run_id
        return 55

    monkeypatch.setattr(sort_status, "_batch_for_hybrid", batch_for_hybrid)
    monkeypatch.setattr(
        sort_status, "_batch_stats",
        lambda batch_id: {"batch_id": batch_id, "total": 1, "done": 1, "failed": 0, "matched": 1},
    )

    stats = sort_status._sort_run_stats(  # noqa: SLF001 - focused unit test
        _run(5, "sort", "manual", "2026-10-17 20:00:00", "HYBRID run #77", 77)
    )

    assert seen["hybrid_run_id"] == 77
    assert stats["batch_id"] == 55

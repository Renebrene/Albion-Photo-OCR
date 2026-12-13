"""
Stopping a pipeline run also pauses its queued child jobs.

Pure tests: a fake connection captures the SQL, and the supervisor stop path
is driven with stubbed helpers.
"""

from __future__ import annotations

from contextlib import contextmanager

from app.jobs import database as jobs_db
from app.supervisor import runs


def _fake_connection(monkeypatch, captured, rowcount=7):
    class Cursor:
        def execute(self, sql, params=None):
            captured["sql"] = " ".join(sql.split())
            captured["params"] = params
            self.rowcount = rowcount

        def fetchone(self):
            return (rowcount,)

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

    monkeypatch.setattr(jobs_db, "get_connection", fake)


def test_pause_pending_pipeline_jobs(monkeypatch):
    captured = {}
    _fake_connection(monkeypatch, captured)

    paused = jobs_db.pause_pending_for_pipeline(42, "2026-10-24 00:14:05")

    assert paused == 7
    assert "status = 'PAUSED'" in captured["sql"]
    assert "paused_by_pipeline_run" in captured["sql"]
    assert "job_type = ANY" in captured["sql"]
    assert captured["params"][0] == 42
    assert "INGEST_DIR" in captured["params"][1]
    assert "PHOTO_PREVIEW" in captured["params"][1]
    # OCR-стадия пайплайна: без неё остановка прогона не ставила на паузу
    # ожидающие OCR-задания (кейс run 13, 12.12.2026).
    assert "OCR_NUMBER" in captured["params"][1]
    assert captured["params"][2] == "2026-10-24 00:14:05"


def test_resume_jobs_filtered_by_pipeline_run(monkeypatch):
    captured = {}
    _fake_connection(monkeypatch, captured)

    resumed = jobs_db.resume_jobs("OCR_NUMBER", pipeline_run_id=42)

    assert resumed == 7
    assert "paused_by_pipeline_run' = %s" in captured["sql"]
    assert captured["params"] == ["OCR_NUMBER", "42"]


def test_resume_jobs_only_unmarked_manual_pauses(monkeypatch):
    captured = {}
    _fake_connection(monkeypatch, captured)

    resumed = jobs_db.resume_jobs("OCR_NUMBER", only_unmarked=True)

    assert resumed == 7
    assert "paused_by_pipeline_run' IS NULL" in captured["sql"]
    assert captured["params"] == ["OCR_NUMBER"]


def test_enqueue_repoint_casts_payload_to_jsonb(monkeypatch):
    """Дедуп перевеса сравнивает jsonb-колонку с параметром Json.

    Без ``::jsonb`` PostgreSQL падает с ``operator does not exist:
    jsonb = json`` — кнопка «Проверить» перевеса/превью отдавала 500
    (13.12.2026, живой журнал scene-api).
    """

    captured = {}
    _fake_connection(monkeypatch, captured)

    job_id = jobs_db.enqueue_repoint_originals(
        from_folder="/photos", apply=False
    )

    assert job_id == 7
    assert "payload = %s::jsonb" in captured["sql"]


def test_repoint_worker_adapts_stage_control(monkeypatch):
    """Модуль перевеса зовёт control(stage, progress), job_control — наоборот.

    Без адаптера в воркере задание падало с TypeError на первом report
    (13.12.2026): кнопка «Проверить» перевеса уходила в FAILED.
    """

    from app.jobs import worker
    from app.originals import repoint as repoint_module

    seen = []

    def fake_run(*, from_folder, scope=None, apply=False, control=None):
        seen.append((from_folder, scope, apply))
        control("scan_db", {"folder": from_folder})
        control("plan", {"checked": 3})
        return {"checked": 3, "repairable_count": 0}

    monkeypatch.setattr(repoint_module, "run", fake_run)
    monkeypatch.setattr(worker.jobs, "set_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(worker.jobs, "job_status", lambda _id: "RUNNING")

    result = worker._execute(
        {
            "id": 5,
            "job_type": "REPOINT_ORIGINALS",
            "payload": {"from_folder": "/tmp/x", "apply": False, "scope": None},
        }
    )

    assert result == {"checked": 3, "repairable_count": 0}
    assert seen == [("/tmp/x", None, False)]


def test_resume_returns_only_jobs_of_this_run(monkeypatch):
    captured = {}
    _fake_connection(monkeypatch, captured)

    resumed = jobs_db.resume_paused_for_pipeline(42)

    assert resumed == 7
    assert "status = 'PENDING'" in captured["sql"]
    assert "payload ->> 'paused_by_pipeline_run'" in captured["sql"]
    assert captured["params"] == ("42",)


def test_supervisor_stop_pauses_jobs_and_reports_count(monkeypatch):
    run = {
        "run_id": 42,
        "status": "RUNNING",
        "stage": "PREVIEW",
        "stop_requested": True,
        "started_at": "2026-10-24 00:14:05",
        "created_at": "2026-10-24 00:14:05",
        "manifest": {},
    }
    calls = {}

    monkeypatch.setattr(runs, "get_run", lambda _run_id: run)
    monkeypatch.setattr(
        runs.jobs_db,
        "pause_pending_for_pipeline",
        lambda run_id, since: calls.update(run_id=run_id, since=since) or 123,
    )
    monkeypatch.setattr(
        runs,
        "_finish_run",
        lambda run_id, status, message=None: calls.update(
            finished=(run_id, status, message)
        ),
    )

    outcome = runs._advance(42)  # noqa: SLF001

    assert outcome == {"outcome": "STOPPED"}
    assert calls["run_id"] == 42
    assert calls["since"] == "2026-10-24 00:14:05"
    assert calls["finished"][1] == "STOPPED"
    assert "123" in calls["finished"][2]

"""
Resumable pipeline supervisor (schema/031).

DB-free tests cover the pure helpers, the frozen-file filter and the API
routes (with the supervisor stubbed). The state-machine tests need PostgreSQL
and skip without INGEST_DB_*.
"""

from __future__ import annotations

import os
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.api import routes as api_routes
from app.api.main import app
from app.ingest import pipeline as ingest_pipeline
from app.runs import coordination
from app.supervisor import runs as pipeline_runs

client = TestClient(app, raise_server_exceptions=False)


def _db_available() -> bool:
    if not os.getenv("INGEST_DB_PASSWORD"):
        return False
    try:
        from app.ingest.database import get_connection

        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("select to_regclass('public.pipeline_runs')")
                return cur.fetchone()[0] is not None
    except Exception:
        return False


requires_db = pytest.mark.skipif(
    not _db_available(),
    reason="schema/031 (pipeline_runs) is not applied / no PostgreSQL",
)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_stage_order_is_fixed():
    assert pipeline_runs.STAGES == (
        "INGEST", "PREVIEW", "OCR", "DINO", "HYBRID", "ARBITRATION", "QWEN",
    )
    assert pipeline_runs._next_stage("INGEST") == "PREVIEW"
    assert pipeline_runs._next_stage("PREVIEW") == "OCR"
    assert pipeline_runs._next_stage("OCR") == "DINO"
    assert pipeline_runs._next_stage("DINO") == "HYBRID"
    assert pipeline_runs._next_stage("HYBRID") == "ARBITRATION"
    assert pipeline_runs._next_stage("ARBITRATION") == "QWEN"
    assert pipeline_runs._next_stage("QWEN") is None


def test_stage_orders_per_pipeline_mode():
    # A (legacy): DINO, затем OCR. B (number_first): OCR до DINO (STAGES).
    # C (dino_first_disputed): DINO, HYBRID, OCR спорных, арбитраж.
    order_a = pipeline_runs._stage_order("legacy")
    assert order_a == (
        "INGEST", "PREVIEW", "DINO", "OCR", "HYBRID", "ARBITRATION", "QWEN",
    )
    assert pipeline_runs._stage_order("number_first") == pipeline_runs.STAGES
    assert pipeline_runs._stage_order(None) == pipeline_runs.STAGES

    order_c = pipeline_runs._stage_order("dino_first_disputed")
    assert order_c == (
        "INGEST", "PREVIEW", "DINO", "HYBRID", "OCR", "ARBITRATION", "QWEN",
    )
    assert pipeline_runs._next_stage("HYBRID", order_c) == "OCR"
    assert pipeline_runs._next_stage("OCR", order_c) == "ARBITRATION"
    assert pipeline_runs._next_stage("DINO", order_a) == "OCR"


def test_cutoff_reads_manifest():
    assert pipeline_runs._cutoff({"manifest": {"photo_cutoff": "2026-10-16 10:00:00"}}) == (
        "2026-10-16 10:00:00"
    )
    assert pipeline_runs._cutoff({"manifest": {}}) is None


def test_stage_window_takes_only_new_photos():
    """Стадии прогона видят фото, зарегистрированные после прошлого прогона."""

    run = {
        "manifest": {
            "photo_since": "2026-11-14 13:13:52",
            "photo_cutoff": "2026-11-21 01:26:00",
        }
    }

    clause, params = pipeline_runs._cutoff_clause(run)

    assert clause == (
        " AND p.created_at > %s::timestamp"
        " AND p.created_at <= %s::timestamp"
    )
    assert params == ["2026-11-14 13:13:52", "2026-11-21 01:26:00"]

    # Первый прогон: прошлого нет — нижней границы нет, только cutoff.
    since, cutoff = pipeline_runs._window(
        {"manifest": {"photo_cutoff": "2026-11-21 01:26:00"}}
    )
    assert (since, cutoff) == (None, "2026-11-21 01:26:00")
    assert pipeline_runs._cutoff_clause({"manifest": {}}) == ("", [])


# ---------------------------------------------------------------------------
# Frozen file snapshot (INGEST filter)
# ---------------------------------------------------------------------------


def _make_jpeg(path):
    Image.new("RGB", (8, 8), (10, 20, 30)).save(path, format="JPEG")


def test_only_files_restricts_the_scan(tmp_path):
    _make_jpeg(tmp_path / "a.jpg")
    _make_jpeg(tmp_path / "b.jpg")

    full = ingest_pipeline.run(tmp_path, workers=1)
    assert full.discovered == 2

    scoped = ingest_pipeline.run(tmp_path, workers=1, only_files={"a.jpg"})
    assert scoped.discovered == 1
    assert {item.filename for item in scoped.results} == {"a.jpg"}


def test_only_files_with_no_match_processes_nothing(tmp_path):
    _make_jpeg(tmp_path / "a.jpg")

    result = ingest_pipeline.run(tmp_path, workers=1, only_files={"gone.jpg"})
    assert result.discovered == 0
    assert result.results == []


def test_run_reports_done_over_total_progress(tmp_path):
    _make_jpeg(tmp_path / "a.jpg")
    _make_jpeg(tmp_path / "b.jpg")

    seen = []
    ingest_pipeline.run(
        tmp_path, workers=1,
        progress=lambda done, total: seen.append((done, total)),
    )

    assert seen[0] == (1, 2)
    assert seen[-1] == (2, 2)
    assert all(total == 2 for _, total in seen)


# ---------------------------------------------------------------------------
# API routes (supervisor stubbed)
# ---------------------------------------------------------------------------


def _noop_launch_gate(monkeypatch):
    @contextmanager
    def guard():
        yield

    monkeypatch.setattr(coordination, "launch_guard", guard)
    monkeypatch.setattr(coordination, "active_operation", lambda: None)


def test_start_returns_409_when_busy(monkeypatch):
    def busy(**_kwargs):
        raise pipeline_runs.PipelineBusy("pipeline run already active")

    _noop_launch_gate(monkeypatch)
    monkeypatch.setattr(pipeline_runs, "create_run", busy)
    monkeypatch.setattr(api_routes.sources, "current_folder", lambda: "")

    response = client.post("/api/v1/pipeline/start", json={"folder": None})
    assert response.status_code == 409


def test_start_accepts_and_returns_run(monkeypatch):
    _noop_launch_gate(monkeypatch)
    monkeypatch.setattr(
        pipeline_runs, "create_run",
        lambda **_kwargs: {"run_id": 5, "status": "RUNNING", "stage": "INGEST", "stages": []},
    )
    monkeypatch.setattr(api_routes.sources, "current_folder", lambda: "")

    response = client.post("/api/v1/pipeline/start", json={})
    assert response.status_code == 202
    assert response.json()["run_id"] == 5


def test_current_returns_null_when_no_runs(monkeypatch):
    # Маршрут читает прогон без манифеста: `with_manifest=False`.
    monkeypatch.setattr(pipeline_runs, "active_run", lambda **_kwargs: None)
    monkeypatch.setattr(pipeline_runs, "latest_run", lambda **_kwargs: None)

    response = client.get("/api/v1/pipeline/current")
    assert response.status_code == 200
    assert response.json() == {"run": None}


def test_stop_unknown_run_is_409(monkeypatch):
    # Маршрут передаёт ещё и имя пользователя для журнала.
    monkeypatch.setattr(
        pipeline_runs, "request_stop", lambda _run_id, **_kwargs: False
    )
    response = client.post("/api/v1/pipeline/999999/stop")
    assert response.status_code == 409


def test_resume_busy_is_409(monkeypatch):
    def busy(_run_id):
        raise pipeline_runs.PipelineBusy("another pipeline run is active")

    monkeypatch.setattr(pipeline_runs, "resume_run", busy)
    response = client.post("/api/v1/pipeline/3/resume")
    assert response.status_code == 409


def test_pipeline_read_endpoints_require_read_scope(monkeypatch):
    monkeypatch.setenv("SCENE_API_TOKENS", "tok:jobs:write")
    response = client.get(
        "/api/v1/pipeline/current",
        headers={"Authorization": "Bearer tok"},
    )
    assert response.status_code == 403


def test_pipeline_start_requires_pipeline_write_scope(monkeypatch):
    monkeypatch.setenv("SCENE_API_TOKENS", "tok:read")
    response = client.post(
        "/api/v1/pipeline/start",
        json={},
        headers={"Authorization": "Bearer tok"},
    )
    assert response.status_code == 403


def test_pipeline_mutations_reject_manager_jobs_write_token(monkeypatch):
    """Разрыв прав закрыт: `jobs:write` Менеджера больше не пускает к прогону."""

    monkeypatch.setenv("SCENE_API_TOKENS", "manager:jobs:write")
    headers = {"Authorization": "Bearer manager"}

    for path in (
        "/api/v1/pipeline/start",
        "/api/v1/pipeline/1/stop",
        "/api/v1/pipeline/1/resume",
    ):
        response = client.post(path, json={}, headers=headers)
        assert response.status_code == 403


def test_pipeline_mutations_accept_pipeline_write_token(monkeypatch):
    """Админский scope проходит проверку доступа (дальше — 409 от заглушки)."""

    monkeypatch.setenv("SCENE_API_TOKENS", "admin:pipeline:write")

    def busy(**_kwargs):
        raise pipeline_runs.PipelineBusy("pipeline run already active")

    _noop_launch_gate(monkeypatch)
    monkeypatch.setattr(pipeline_runs, "create_run", busy)
    monkeypatch.setattr(api_routes.sources, "current_folder", lambda: "")

    response = client.post(
        "/api/v1/pipeline/start",
        json={},
        headers={"Authorization": "Bearer admin"},
    )
    assert response.status_code == 409


# ---------------------------------------------------------------------------
# State machine (PostgreSQL)
# ---------------------------------------------------------------------------


def _skip_if_pipeline_is_active():
    if pipeline_runs.active_run() is not None:
        pytest.skip("a real pipeline run is active; refusing to disturb it")


def _cleanup_pipeline_test_run(run_id: int) -> None:
    from app.ingest.database import get_connection

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.run_history')")
            if cur.fetchone()[0] is not None:
                cur.execute(
                    "DELETE FROM public.run_history "
                    "WHERE kind = 'pipeline' AND source_id = %s",
                    (str(run_id),),
                )
            cur.execute(
                "DELETE FROM public.pipeline_runs WHERE run_id = %s",
                (run_id,),
            )


@requires_db
def test_run_lifecycle_stop_and_resume(tmp_path):
    _skip_if_pipeline_is_active()

    run = pipeline_runs.create_run(mode="manual", folder=str(tmp_path))
    run_id = run["run_id"]

    try:
        assert run["stage"] == "INGEST"
        assert [s["stage"] for s in run["stages"]] == list(pipeline_runs.STAGES)

        # A second active run is refused.
        with pytest.raises(pipeline_runs.PipelineBusy):
            pipeline_runs.create_run(mode="manual", folder=str(tmp_path))

        # Stop before any work started flips it to STOPPED immediately, and the
        # log says who paused the run.
        assert pipeline_runs.request_stop(run_id, stopped_by="Тестер") is True
        stopped = pipeline_runs.get_run(run_id)
        assert stopped["status"] == "STOPPED"
        assert "Тестер" in (stopped["message"] or "")


        # Resume continues from the same stage and manifest.
        assert pipeline_runs.resume_run(run_id) is True
        assert pipeline_runs.get_run(run_id)["status"] == "RUNNING"
    finally:
        _cleanup_pipeline_test_run(run_id)


@requires_db
def test_tick_on_empty_folder_skips_ingest(tmp_path, monkeypatch):
    _skip_if_pipeline_is_active()

    # The tick must not enqueue real preview jobs while this test runs.
    monkeypatch.setattr(
        pipeline_runs, "enqueue_missing_previews", lambda **_kwargs: {"queued": 0}
    )

    run = pipeline_runs.create_run(mode="manual", folder=None)
    run_id = run["run_id"]

    try:
        # No folder -> INGEST is skipped and the run advances to the next stage.
        first = pipeline_runs.tick(run_id)
        assert first["outcome"] in {"ADVANCED", "DONE"}
    finally:
        _cleanup_pipeline_test_run(run_id)


# ---------------------------------------------------------------------------
# DINO stage: вход только у фото с превью, живые счётчики, сообщения
# ---------------------------------------------------------------------------


def test_dino_message_lists_files_and_skipped_photos():
    assert pipeline_runs._dino_message("нет фото без DINO", 0, 0) == (
        "нет фото без DINO"
    )
    assert pipeline_runs._dino_message(None, 0, 0) is None
    assert pipeline_runs._dino_message(None, 2, 1) == (
        "не удалось распознать файлов: 2; без превью (в DINO не ставим): 1"
    )


@requires_db
def test_dino_selector_needs_a_middle_preview(tmp_path):
    """Фото без превью в батч не попадает, но остаётся в счётчике пропуска."""

    import hashlib

    from PIL import Image as _Image

    from app.dino import database as dino_db
    from app.ingest import database as ingest_db
    from app.ingest.register import PhotoRecord

    ready_id = "PH_" + "1" * 24
    broken_id = "PH_" + "2" * 24
    ids = [ready_id, broken_id]

    records = []
    for photo_id in ids:
        image_path = tmp_path / f"{photo_id}.JPG"
        _Image.new("RGB", (16, 12), (5, 6, 7)).save(image_path, format="JPEG")
        records.append(
            PhotoRecord(
                photo_id=photo_id,
                source_path=str(image_path),
                filename=image_path.name,
                sha256=hashlib.sha256(image_path.read_bytes()).hexdigest(),
                container_format="JPEG",
                frame_count=1,
                width=16,
                height=12,
            )
        )

    try:
        for record in records:
            ingest_db.insert_photo(record)

        with ingest_db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.photo_previews (
                        photo_id, small_path, middle_path,
                        small_width, small_height, middle_width, middle_height
                    )
                    VALUES (%s, %s, %s, 32, 24, 128, 96)
                    """,
                    (ready_id, "/tmp/small.webp", "/tmp/middle.webp"),
                )

        selected = pipeline_runs._photos_without_dino({})

        assert ready_id in selected
        assert broken_id not in selected
        assert pipeline_runs._photos_without_preview({}) >= 1
    finally:
        with ingest_db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT batch_id FROM public.dino_runs "
                    "WHERE photo_id = ANY(%s)",
                    (ids,),
                )
                batch_ids = [row[0] for row in cur.fetchall()]
                cur.execute(
                    "DELETE FROM public.dino_runs WHERE photo_id = ANY(%s)", (ids,)
                )
                for batch_id in batch_ids:
                    cur.execute(
                        "DELETE FROM public.dino_batches WHERE batch_id = %s",
                        (batch_id,),
                    )
                cur.execute(
                    "DELETE FROM public.photo_previews WHERE photo_id = ANY(%s)",
                    (ids,),
                )
                cur.execute(
                    "DELETE FROM public.photos WHERE photo_id = ANY(%s)", (ids,)
                )

    # Батч из одного фото: счётчики читаются из dino_runs, а не из строки
    # батча, поэтому прогресс виден во время работы.
    batch = dino_db.create_batch("FORCE_RERUN", [ready_id])
    try:
        assert pipeline_runs._batch_run_counts(batch.batch_id) == {
            "done": 0,
            "failed": 0,
        }

        with ingest_db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.dino_runs SET status = 'DONE', "
                    "finished_at = CURRENT_TIMESTAMP WHERE batch_id = %s",
                    (batch.batch_id,),
                )

        assert pipeline_runs._batch_run_counts(batch.batch_id) == {
            "done": 1,
            "failed": 0,
        }
    finally:
        with ingest_db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.dino_runs WHERE batch_id = %s",
                    (batch.batch_id,),
                )
                cur.execute(
                    "DELETE FROM public.dino_batches WHERE batch_id = %s",
                    (batch.batch_id,),
                )


# ---------------------------------------------------------------------------
# Стадия OCR: номер таблички «Разр. № …» (опциональный этап Дино → OCR →
# HYBRID)
# ---------------------------------------------------------------------------


def test_ocr_stage_is_skipped_when_disabled(monkeypatch):
    from app.billboard import ocr_config as ocr_config_module

    defaults = {
        "enabled": ocr_config_module.DEFAULT_ENABLED,
        "mode": ocr_config_module.DEFAULT_MODE,
        "backend": ocr_config_module.DEFAULT_BACKEND,
        "variants": list(ocr_config_module.DEFAULT_VARIANTS),
        "workers": ocr_config_module.DEFAULT_WORKERS,
        "gpu": ocr_config_module.DEFAULT_GPU,
        "address_ids": list(ocr_config_module.DEFAULT_ADDRESS_IDS),
        "run_after_sort": ocr_config_module.DEFAULT_RUN_AFTER_SORT,
        "default_backend": ocr_config_module.DEFAULT_BACKEND,
        "default_variants": list(ocr_config_module.DEFAULT_VARIANTS),
        "modes": list(ocr_config_module.VALID_MODES),
        "backends": list(ocr_config_module.VALID_BACKENDS),
    }

    monkeypatch.setattr(
        ocr_config_module,
        "resolve_settings",
        lambda: {**defaults, "enabled": False},
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1}, {"status": "PENDING", "ref": {}, "total_count": 0}
    )

    assert result["outcome"] == "SKIPPED"
    assert result["total_count"] == 0


def test_ocr_stage_enqueues_photo_chunks_when_enabled(monkeypatch):
    from app.billboard import ocr as ocr_module
    from app.billboard import ocr_config as ocr_config_module

    defaults = {
        "enabled": ocr_config_module.DEFAULT_ENABLED,
        "mode": ocr_config_module.DEFAULT_MODE,
        "backend": ocr_config_module.DEFAULT_BACKEND,
        "variants": list(ocr_config_module.DEFAULT_VARIANTS),
        "workers": ocr_config_module.DEFAULT_WORKERS,
        "gpu": ocr_config_module.DEFAULT_GPU,
        "address_ids": list(ocr_config_module.DEFAULT_ADDRESS_IDS),
        "run_after_sort": ocr_config_module.DEFAULT_RUN_AFTER_SORT,
        "default_backend": ocr_config_module.DEFAULT_BACKEND,
        "default_variants": list(ocr_config_module.DEFAULT_VARIANTS),
        "modes": list(ocr_config_module.VALID_MODES),
        "backends": list(ocr_config_module.VALID_BACKENDS),
    }

    # Тест про нарезку на задания, а не про отбор «только новых»:
    # выключаем scan_only_new, иначе стадия полезет в БД за новыми фото.
    monkeypatch.setattr(
        ocr_config_module,
        "resolve_settings",
        lambda: {
            **defaults,
            "enabled": True,
            "mode": "all",
            "scan_only_new": False,
        },
    )
    monkeypatch.setattr(
        ocr_module,
        "select_photo_ids",
        lambda *, mode, run=None, address_ids=None: [
            f"PH_{index:024d}" for index in range(3)
        ],
    )
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *a, **k: None)
    enqueued = []

    def fake_enqueue(job_type, payload, **kwargs):
        enqueued.append((job_type, payload))
        return 77

    monkeypatch.setattr(pipeline_runs.jobs_db, "enqueue", fake_enqueue)

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1}, {"status": "PENDING", "ref": {}, "total_count": 0}
    )

    assert result["outcome"] == "WAIT"
    assert result["total_count"] == 3
    assert enqueued and enqueued[0][0] == "OCR_NUMBER"
    assert enqueued[0][1]["photo_ids"] == [
        f"PH_{index:024d}" for index in range(3)
    ]
    assert enqueued[0][1]["mode"] == "all"


def test_ocr_stage_wait_counts_running_chunk_progress(monkeypatch):
    """Счётчик стадии включает живой прогресс текущего чанка, не только DONE."""

    from app.billboard import ocr_config as ocr_config_module

    monkeypatch.setattr(ocr_config_module, "resolve_settings", lambda: {})

    jobs = {
        11: {
            "status": "DONE",
            "payload": {"photo_ids": ["PH_a"] * 100},
            "progress": {"done": 100},
        },
        12: {
            "status": "RUNNING",
            "payload": {"photo_ids": ["PH_b"] * 35},
            "progress": {"done": 20},
        },
    }
    monkeypatch.setattr(
        pipeline_runs.jobs_db, "get_job", lambda job_id: jobs[job_id]
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1, "manifest": {}},
        {"status": "RUNNING", "ref": {"job_ids": [11, 12]}, "total_count": 135},
    )

    assert result["outcome"] == "WAIT"
    assert result["done_count"] == 120
    assert result["total_count"] == 135


def _ocr_barrier_settings(monkeypatch):
    from app.billboard import ocr_config as ocr_config_module

    monkeypatch.setattr(
        ocr_config_module,
        "resolve_settings",
        lambda: {
            "enabled": True,
            "mode": "all",
            "backend": ocr_config_module.DEFAULT_BACKEND,
            "variants": list(ocr_config_module.DEFAULT_VARIANTS),
            "workers": ocr_config_module.DEFAULT_WORKERS,
            "gpu": ocr_config_module.DEFAULT_GPU,
            "address_ids": [],
            "run_after_sort": True,
            "numbering_only_enabled": False,
            "numbering_only_address_ids": [],
            "scan_only_new": False,
        },
    )
    monkeypatch.setattr(pipeline_runs, "_billboard_detect_enabled", lambda: True)
    monkeypatch.setattr(pipeline_runs, "_enqueue_missing_billboard_detects", lambda run: 2)


def test_ocr_stage_waits_for_detector_before_selecting(monkeypatch):
    # Последовательность «детектор → OCR»: пока очередь детекта не пуста,
    # отбор фото в OCR не делается вообще (иначе фото без ещё не созданного
    # региона молча выпадают из нумерации — прогон №50).
    from app.billboard import ocr as ocr_module

    _ocr_barrier_settings(monkeypatch)
    monkeypatch.setattr(pipeline_runs, "_active_billboard_detect_count", lambda run: 3)

    def fail_select(**kwargs):  # pragma: no cover - guard
        raise AssertionError("OCR selection ran before detector finished")

    monkeypatch.setattr(ocr_module, "select_photo_ids", fail_select)
    stages = []
    monkeypatch.setattr(
        pipeline_runs, "_set_stage",
        lambda run_id, stage, **kw: stages.append((stage, kw)),
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1}, {"status": "PENDING", "ref": {}, "total_count": 0}
    )

    assert result["outcome"] == "WAIT"
    assert result["total_count"] == 3
    assert stages and stages[0][1]["ref"]["phase"] == "detect"


def test_ocr_stage_proceeds_after_detector_drains(monkeypatch):
    from app.billboard import ocr as ocr_module

    _ocr_barrier_settings(monkeypatch)
    monkeypatch.setattr(pipeline_runs, "_active_billboard_detect_count", lambda run: 0)
    monkeypatch.setattr(
        ocr_module, "select_photo_ids",
        lambda *, mode, run=None, address_ids=None: ["PH_a", "PH_b"],
    )
    monkeypatch.setattr(
        ocr_module, "merge_numbering_pool",
        lambda ids, run=None, numbering_ids=None: ids,
    )
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *a, **k: None)
    enqueued = []
    monkeypatch.setattr(
        pipeline_runs.jobs_db, "enqueue",
        lambda job_type, payload, **kw: enqueued.append((job_type, payload)) or 55,
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1},
        {
            "status": "RUNNING",
            "ref": {"phase": "detect", "detect_total": 3, "detect_last_active": 3},
            "total_count": 3,
        },
    )

    assert result["outcome"] == "WAIT"
    assert result["total_count"] == 2
    assert enqueued and enqueued[0][0] == "OCR_NUMBER"


def test_ocr_stage_c_mode_forces_disputed_selection(monkeypatch):
    # Режим C: OCR идёт после HYBRID и читает только спорные вердикты,
    # даже при full_recheck и настройке этапа mode=all.
    from app.billboard import ocr as ocr_module
    from app.billboard import ocr_config as ocr_config_module

    defaults = {
        "enabled": True,
        "mode": "all",
        "backend": ocr_config_module.DEFAULT_BACKEND,
        "variants": list(ocr_config_module.DEFAULT_VARIANTS),
        "workers": ocr_config_module.DEFAULT_WORKERS,
        "gpu": ocr_config_module.DEFAULT_GPU,
        "address_ids": [],
        "run_after_sort": True,
        "numbering_only_enabled": False,
        "numbering_only_address_ids": [],
        "scan_only_new": False,
    }
    monkeypatch.setattr(ocr_config_module, "resolve_settings", lambda: defaults)
    seen = {}

    def fake_select(*, mode, run=None, address_ids=None):
        seen["mode"] = mode
        return ["PH_a", "PH_b"]

    monkeypatch.setattr(ocr_module, "select_photo_ids", fake_select)
    monkeypatch.setattr(
        ocr_module, "merge_numbering_pool", lambda ids, run=None, numbering_ids=None: ids
    )
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *a, **k: None)
    monkeypatch.setattr(pipeline_runs.jobs_db, "enqueue", lambda *a, **k: 88)

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1, "manifest": {"pipeline_mode": "dino_first_disputed", "full_recheck": True}},
        {"status": "PENDING", "ref": {}, "total_count": 0},
    )

    assert seen["mode"] == "disputed"
    assert result["outcome"] == "WAIT"
    assert result["total_count"] == 2


def test_ocr_stage_waits_for_running_jobs(monkeypatch):
    monkeypatch.setattr(
        pipeline_runs.jobs_db,
        "get_job",
        lambda job_id: {
            "status": "RUNNING",
            "payload": {"photo_ids": ["PH_a", "PH_b", "PH_c"]},
        }
        if job_id == 77
        else None,
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1},
        {"status": "RUNNING", "ref": {"job_ids": [77]}, "total_count": 3},
    )

    assert result["outcome"] == "WAIT"
    assert result["done_count"] == 0
    assert result["failed_count"] == 0


def test_ocr_stage_counts_done_photos_not_jobs(monkeypatch):
    # total_count — фото, done_count — тоже фото (не число job'ов): job77
    # обработал 100 фото, job78 ещё идёт.
    jobs = {
        77: {
            "status": "DONE",
            "payload": {"photo_ids": [f"PH_{i:024d}" for i in range(100)]},
        },
        78: {
            "status": "RUNNING",
            "payload": {"photo_ids": [f"PH_{i:024d}" for i in range(100, 200)]},
        },
    }
    monkeypatch.setattr(pipeline_runs.jobs_db, "get_job", jobs.get)

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1},
        {"status": "RUNNING", "ref": {"job_ids": [77, 78]}, "total_count": 200},
    )

    assert result["outcome"] == "WAIT"
    assert result["done_count"] == 100
    assert result["failed_count"] == 0


def test_ocr_stage_degrades_when_jobs_failed(monkeypatch):
    monkeypatch.setattr(
        pipeline_runs.jobs_db,
        "get_job",
        lambda job_id: {
            "status": "FAILED",
            "payload": {"photo_ids": ["PH_a", "PH_b", "PH_c"]},
        }
        if job_id == 77
        else None,
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1},
        {"status": "RUNNING", "ref": {"job_ids": [77]}, "total_count": 3},
    )

    assert result["outcome"] == "SKIPPED"
    assert result["failed_count"] == 3


def _hybrid_stage_row(hybrid_run_id):
    # Сырая строка pipeline_run_stages (_STAGE_COLUMNS): ref — индекс 7.
    return (
        1, "HYBRID", 4, "DONE", 2, 2, 0,
        {"hybrid_run_id": hybrid_run_id} if hybrid_run_id is not None else {},
        None, None, None,
    )


def test_arbitration_stage_is_skipped_when_no_hybrid_run(monkeypatch):
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *a, **k: None)
    monkeypatch.setattr(
        pipeline_runs, "_raw_stage", lambda run_id, stage: _hybrid_stage_row(None)
    )

    result = pipeline_runs._stage_arbitration(  # noqa: SLF001
        {"run_id": 1}, {"status": "PENDING", "ref": {}, "total_count": 0}
    )

    assert result["outcome"] == "SKIPPED"


def test_arbitration_stage_skips_when_disabled_in_manifest(monkeypatch):
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *a, **k: None)

    result = pipeline_runs._stage_arbitration(  # noqa: SLF001
        {"run_id": 1, "manifest": {"skip_arbitration": True}},
        {"status": "PENDING", "ref": {"hybrid_run_id": 5}, "total_count": 0},
    )

    assert result["outcome"] == "SKIPPED"


def test_arbitration_stage_applies_final_verdict(monkeypatch):
    monkeypatch.setattr(
        pipeline_runs, "_set_stage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        pipeline_runs, "_raw_stage", lambda run_id, stage: _hybrid_stage_row(5)
    )
    monkeypatch.setattr(
        "app.hybrid.arbitration.arbitrate_run",
        lambda hybrid_run_id, **_kwargs: {"decided": 2, "changed": 1, "sources": {"plate": 1}},
    )

    result = pipeline_runs._stage_arbitration(  # noqa: SLF001
        {"run_id": 1},
        {
            "status": "PENDING",
            "ref": {"hybrid_run_id": 5},
            "total_count": 0,
            "done_count": 0,
            "failed_count": 0,
        },
    )

    assert result["outcome"] == "DONE"
    assert result["total_count"] == 2
    assert result["done_count"] == 2
    assert result["failed_count"] == 0


def test_arbitration_stage_degrades_on_arbitration_error(monkeypatch):
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *a, **k: None)
    monkeypatch.setattr(
        pipeline_runs, "_raw_stage", lambda run_id, stage: _hybrid_stage_row(5)
    )
    monkeypatch.setattr(
        "app.hybrid.arbitration.arbitrate_run",
        lambda hybrid_run_id, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    result = pipeline_runs._stage_arbitration(  # noqa: SLF001
        {"run_id": 1},
        {"status": "PENDING", "ref": {"hybrid_run_id": 5}, "total_count": 0},
    )

    assert result["outcome"] == "FAILED"
    assert "Арбитраж" in str(result.get("message"))


# ---------------------------------------------------------------------------
# Стадия PREVIEW: очередь наполняется, пока превью не хватает
# ---------------------------------------------------------------------------


def _preview_env(monkeypatch, *, total, done, active, ref=None):
    queued = []

    monkeypatch.setattr(pipeline_runs, "_cutoff", lambda run: None)
    monkeypatch.setattr(pipeline_runs, "_photos_total", lambda cutoff: total)
    monkeypatch.setattr(
        pipeline_runs, "_preview_ready_count", lambda cutoff: done
    )
    monkeypatch.setattr(
        pipeline_runs, "_active_type_count", lambda job_type: active
    )
    monkeypatch.setattr(
        pipeline_runs,
        "_photos_without_preview_ids",
        lambda run, limit: [f"PH_{index:024d}" for index in range(min(limit, 3))],
    )
    monkeypatch.setattr(
        pipeline_runs,
        "enqueue_missing_previews",
        lambda **kwargs: queued.append(kwargs) or {"queued": 0},
    )
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *a, **k: None)

    return queued


def test_preview_stage_keeps_filling_the_queue(monkeypatch):
    """Одна страница превью не закрывает стадию, пока корпус не покрыт."""

    queued = _preview_env(monkeypatch, total=56_870, done=2_000, active=0)

    result = pipeline_runs._stage_preview(  # noqa: SLF001
        {"run_id": 1}, {"status": "RUNNING", "ref": {}}
    )

    assert result["outcome"] == "WAIT"
    assert queued and queued[0]["limit"] == pipeline_runs.PREVIEW_ENQUEUE_PAGE
    assert result["done_count"] == 2_000
    assert result["total_count"] == 56_870


def test_preview_stage_finishes_when_every_photo_has_a_preview(monkeypatch):
    queued = _preview_env(monkeypatch, total=100, done=100, active=0)

    result = pipeline_runs._stage_preview(  # noqa: SLF001
        {"run_id": 1}, {"status": "RUNNING", "ref": {}}
    )

    assert result["outcome"] == "DONE"
    assert queued == []


def test_preview_stage_gives_up_on_unreadable_files(monkeypatch):
    """Битые исходники превью не дадут: стадия завершается по сторожу."""

    _preview_env(monkeypatch, total=100, done=95, active=1)

    result = pipeline_runs._stage_preview(  # noqa: SLF001
        {"run_id": 1},
        {
            "status": "RUNNING",
            "ref": {"last_done": 95, "stall": pipeline_runs.PREVIEW_STALL_TICKS - 1},
        },
    )

    assert result["outcome"] == "DONE"
    assert result["failed_count"] == 5
    assert "нечитаемые" in result["message"]


def test_preview_refill_does_not_reset_the_stall_counter(monkeypatch):
    """Битые исходники: долив очереди не должен крутить стадию вечно."""

    queued = _preview_env(monkeypatch, total=56_870, done=56_868, active=0)

    result = pipeline_runs._stage_preview(  # noqa: SLF001
        {"run_id": 1},
        {
            "status": "RUNNING",
            "ref": {"last_done": 56_868, "stall": pipeline_runs.PREVIEW_STALL_TICKS - 1},
        },
    )

    assert queued, "очередь всё равно доливается"
    assert result["outcome"] == "DONE"
    assert result["failed_count"] == 2


def test_preview_stage_resets_the_stall_counter_on_progress(monkeypatch):
    _preview_env(monkeypatch, total=100, done=96, active=1)

    result = pipeline_runs._stage_preview(  # noqa: SLF001
        {"run_id": 1},
        {
            "status": "RUNNING",
            "ref": {"last_done": 95, "stall": pipeline_runs.PREVIEW_STALL_TICKS - 1},
        },
    )

    assert result["outcome"] == "WAIT"


def test_start_passes_the_scan_depth(monkeypatch):
    """
    Глубина сканирования новых фото: по умолчанию неделя (29.10.2026).

    Инспектор смотрит файлы, изменённые за период; «Все даты» — явный выбор
    (scan_days=None), он не должен превращаться в неделю.
    """

    seen: dict = {}

    def fake_create_run(**kwargs):
        seen.update(kwargs)
        return {"run_id": 42, "status": "RUNNING", "stage": "INGEST"}

    _noop_launch_gate(monkeypatch)
    monkeypatch.setattr(pipeline_runs, "create_run", fake_create_run)
    monkeypatch.setattr(api_routes.sources, "current_folder", lambda: "/tmp")

    client.post("/api/v1/pipeline/start", json={})
    assert seen["scan_days"] == 7

    client.post("/api/v1/pipeline/start", json={"scan_days": 30})
    assert seen["scan_days"] == 30

    client.post("/api/v1/pipeline/start", json={"scan_days": None})
    assert seen["scan_days"] is None


def test_the_snapshot_respects_the_scan_window(tmp_path, monkeypatch):
    """Окно считается по появлению файла на носителе (ctime), а не по mtime."""

    from datetime import date, timedelta

    from app.supervisor import runs as supervisor

    old = tmp_path / "old.jpg"
    fresh = tmp_path / "fresh.jpg"

    for path in (old, fresh):
        path.write_bytes(b"x")

    monkeypatch.setattr(
        "app.ingest.integrity.discover_files",
        lambda _folder, recursive=True: [str(old), str(fresh)],
    )
    monkeypatch.setattr(
        "app.ingest.video_integrity.discover_video_files",
        lambda _folder, recursive=True: [],
    )
    monkeypatch.setattr(
        "app.ingest.database.known_source_files", lambda _pairs: set()
    )

    # Копия старого снимка, положенная на носитель 30 дней назад, в недельное
    # окно не попадает; появившаяся сегодня — попадает.
    appeared = {
        old.name: date.today() - timedelta(days=30),
        fresh.name: date.today(),
    }
    monkeypatch.setattr(
        supervisor, "_appeared_on", lambda path: appeared[path.name]
    )

    week_ago = (date.today() - timedelta(days=7)).isoformat()

    assert supervisor._snapshot_files(str(tmp_path)) == ["fresh.jpg", "old.jpg"]
    assert supervisor._snapshot_files(str(tmp_path), week_ago) == ["fresh.jpg"]


def test_the_snapshot_takes_only_unregistered_files(tmp_path, monkeypatch):
    """«Обновление базы» затягивает только новые файлы: уже зарегистрированные
    (имя + размер) в снимок не попадают."""

    from app.supervisor import runs as supervisor

    new = tmp_path / "new.jpg"
    known = tmp_path / "known.jpg"

    for path in (new, known):
        path.write_bytes(b"x")

    monkeypatch.setattr(
        "app.ingest.integrity.discover_files",
        lambda _folder, recursive=True: [str(new), str(known)],
    )
    monkeypatch.setattr(
        "app.ingest.video_integrity.discover_video_files",
        lambda _folder, recursive=True: [],
    )
    monkeypatch.setattr(
        "app.ingest.database.known_source_files",
        lambda pairs: {(name, size) for name, size in pairs if name == "known.jpg"},
    )

    assert supervisor._snapshot_files(str(tmp_path)) == ["new.jpg"]


def test_ocr_stage_enqueues_deep_jobs_after_main_jobs(monkeypatch):
    from app.billboard import ocr as ocr_module
    from app.billboard import ocr_config as ocr_config_module

    monkeypatch.setattr(ocr_config_module, "resolve_settings", lambda: {})
    monkeypatch.setattr(ocr_config_module, "resolve_gpu_ratio", lambda value=None: 0.5)

    jobs = {
        11: {
            "status": "DONE",
            "payload": {"photo_ids": ["PH_a", "PH_b"], "device": "gpu", "mode": "all"},
            "progress": {"done": 2},
        },
        12: {
            "status": "DONE",
            "payload": {"photo_ids": ["PH_c"], "device": "gpu", "mode": "all"},
            "progress": {"done": 1},
        },
    }
    monkeypatch.setattr(pipeline_runs.jobs_db, "get_job", lambda job_id: jobs.get(job_id))
    monkeypatch.setattr(ocr_module, "filter_photos_without_number", lambda ids: ["PH_b"])
    monkeypatch.setattr(ocr_module, "select_photos_without_region", lambda run=None: [])
    monkeypatch.setattr(ocr_module, "chunk_device", lambda *a, **k: {"device": "gpu", "gpu": True})

    enqueued = []
    monkeypatch.setattr(
        pipeline_runs.jobs_db,
        "enqueue",
        lambda job_type, payload, **kw: enqueued.append((job_type, payload)) or 99,
    )
    stages = []
    monkeypatch.setattr(
        pipeline_runs, "_set_stage", lambda run_id, stage, **kw: stages.append(kw)
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1, "manifest": {}},
        {
            "status": "RUNNING",
            "ref": {"job_ids": [11, 12], "deep_scan": True, "mode": "all", "device": "gpu"},
            "total_count": 3,
        },
    )

    assert result["outcome"] == "WAIT"
    assert result["total_count"] == 4  # 3 main + 1 deep
    assert enqueued and enqueued[0][0] == "OCR_NUMBER"
    payload = enqueued[0][1]
    assert payload["photo_ids"] == ["PH_b"]
    assert payload["deep_scan"] is True
    assert payload["deep_only"] is True
    assert stages and stages[-1]["ref"]["deep_job_ids"] == [99]
    assert stages[-1]["ref"]["deep_total"] == 1


def test_ocr_stage_enqueues_deep_jobs_after_partial_main_failure(monkeypatch):
    from app.billboard import ocr as ocr_module
    from app.billboard import ocr_config as ocr_config_module

    monkeypatch.setattr(ocr_config_module, "resolve_settings", lambda: {})
    monkeypatch.setattr(ocr_config_module, "resolve_gpu_ratio", lambda value=None: 0.5)

    jobs = {
        11: {
            "status": "DONE",
            "payload": {"photo_ids": ["PH_a", "PH_b"], "device": "gpu", "mode": "all"},
            "progress": {"done": 2},
        },
        12: {
            "status": "FAILED",
            "payload": {"photo_ids": ["PH_c"], "device": "gpu", "mode": "all"},
            "progress": {"done": 0},
        },
    }
    monkeypatch.setattr(pipeline_runs.jobs_db, "get_job", lambda job_id: jobs.get(job_id))
    monkeypatch.setattr(ocr_module, "filter_photos_without_number", lambda ids: ["PH_b"])
    monkeypatch.setattr(ocr_module, "select_photos_without_region", lambda run=None: [])
    monkeypatch.setattr(ocr_module, "chunk_device", lambda *a, **k: {"device": "gpu", "gpu": True})

    enqueued = []
    monkeypatch.setattr(
        pipeline_runs.jobs_db,
        "enqueue",
        lambda job_type, payload, **kw: enqueued.append((job_type, payload)) or 99,
    )
    stages = []
    monkeypatch.setattr(
        pipeline_runs, "_set_stage", lambda run_id, stage, **kw: stages.append(kw)
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1, "manifest": {}},
        {
            "status": "RUNNING",
            "ref": {"job_ids": [11, 12], "deep_scan": True, "mode": "all", "device": "gpu"},
            "total_count": 3,
        },
    )

    assert result["outcome"] == "WAIT"
    assert enqueued and enqueued[0][1]["photo_ids"] == ["PH_b"]
    assert enqueued[0][1]["deep_only"] is True
    assert stages[-1]["ref"]["deep_job_ids"] == [99]


def test_ocr_stage_skips_deep_jobs_when_all_main_failed(monkeypatch):
    from app.billboard import ocr as ocr_module
    from app.billboard import ocr_config as ocr_config_module

    monkeypatch.setattr(ocr_config_module, "resolve_settings", lambda: {})

    jobs = {
        11: {
            "status": "FAILED",
            "payload": {"photo_ids": ["PH_a"], "device": "gpu", "mode": "all"},
            "progress": {"done": 0},
        },
    }
    monkeypatch.setattr(pipeline_runs.jobs_db, "get_job", lambda job_id: jobs.get(job_id))
    monkeypatch.setattr(
        ocr_module,
        "filter_photos_without_number",
        lambda ids: (_ for _ in ()).throw(AssertionError("must not be called")),
    )

    enqueued = []
    monkeypatch.setattr(
        pipeline_runs.jobs_db,
        "enqueue",
        lambda job_type, payload, **kw: enqueued.append((job_type, payload)) or 99,
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1, "manifest": {}},
        {
            "status": "RUNNING",
            "ref": {"job_ids": [11], "deep_scan": True, "mode": "all", "device": "gpu"},
            "total_count": 1,
        },
    )

    assert result["outcome"] == "SKIPPED"
    assert enqueued == []


def test_ocr_stage_deep_jobs_include_photos_without_region(monkeypatch):
    from app.billboard import ocr as ocr_module
    from app.billboard import ocr_config as ocr_config_module

    monkeypatch.setattr(ocr_config_module, "resolve_settings", lambda: {})
    monkeypatch.setattr(ocr_config_module, "resolve_gpu_ratio", lambda value=None: 0.5)

    jobs = {
        11: {
            "status": "DONE",
            "payload": {"photo_ids": ["PH_a"], "device": "gpu", "mode": "all"},
            "progress": {"done": 1},
        },
    }
    monkeypatch.setattr(pipeline_runs.jobs_db, "get_job", lambda job_id: jobs.get(job_id))
    monkeypatch.setattr(ocr_module, "filter_photos_without_number", lambda ids: [])
    monkeypatch.setattr(
        ocr_module,
        "select_photos_without_region",
        lambda run=None: ["PH_a", "PH_c"],
    )
    monkeypatch.setattr(ocr_module, "chunk_device", lambda *a, **k: {"device": "gpu", "gpu": True})

    enqueued = []
    monkeypatch.setattr(
        pipeline_runs.jobs_db,
        "enqueue",
        lambda job_type, payload, **kw: enqueued.append((job_type, payload)) or 99,
    )
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda run_id, stage, **kw: None)

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1, "manifest": {}},
        {
            "status": "RUNNING",
            "ref": {"job_ids": [11], "deep_scan": True, "mode": "all", "device": "gpu"},
            "total_count": 1,
        },
    )

    assert result["outcome"] == "WAIT"
    # PH_a уже в основном списке (дедуп), PH_c — фото без региона.
    assert enqueued and enqueued[0][1]["photo_ids"] == ["PH_c"]
    assert enqueued[0][1]["deep_only"] is True


def test_ocr_stage_deep_jobs_skip_no_region_outside_all_mode(monkeypatch):
    from app.billboard import ocr as ocr_module
    from app.billboard import ocr_config as ocr_config_module

    monkeypatch.setattr(ocr_config_module, "resolve_settings", lambda: {})

    jobs = {
        11: {
            "status": "DONE",
            "payload": {"photo_ids": ["PH_a"], "device": "gpu", "mode": "disputed"},
            "progress": {"done": 1},
        },
    }
    monkeypatch.setattr(pipeline_runs.jobs_db, "get_job", lambda job_id: jobs.get(job_id))
    monkeypatch.setattr(ocr_module, "filter_photos_without_number", lambda ids: [])
    monkeypatch.setattr(
        ocr_module,
        "select_photos_without_region",
        lambda run=None: (_ for _ in ()).throw(AssertionError("must not be called")),
    )

    enqueued = []
    monkeypatch.setattr(
        pipeline_runs.jobs_db,
        "enqueue",
        lambda job_type, payload, **kw: enqueued.append((job_type, payload)) or 99,
    )

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1, "manifest": {}},
        {
            "status": "RUNNING",
            "ref": {"job_ids": [11], "deep_scan": True, "mode": "disputed", "device": "gpu"},
            "total_count": 1,
        },
    )

    assert result["outcome"] == "DONE"
    assert enqueued == []


def test_ocr_stage_finishes_after_deep_jobs(monkeypatch):
    from app.billboard import ocr_config as ocr_config_module

    monkeypatch.setattr(ocr_config_module, "resolve_settings", lambda: {})

    jobs = {
        11: {"status": "DONE", "payload": {"photo_ids": ["PH_a", "PH_b"]}, "progress": {"done": 2}},
        99: {"status": "DONE", "payload": {"photo_ids": ["PH_b"]}, "progress": {"done": 1}},
    }
    monkeypatch.setattr(pipeline_runs.jobs_db, "get_job", lambda job_id: jobs.get(job_id))

    result = pipeline_runs._stage_ocr(  # noqa: SLF001
        {"run_id": 1, "manifest": {}},
        {
            "status": "RUNNING",
            "ref": {"job_ids": [11], "deep_job_ids": [99], "deep_scan": True},
            "total_count": 3,
        },
    )

    assert result["outcome"] == "DONE"
    assert result["done_count"] == 3
    assert result["failed_count"] == 0

from __future__ import annotations

from types import SimpleNamespace

from app.supervisor import runs as pipeline_runs


def test_full_recheck_window_includes_old_corpus_but_closes_at_cutoff():
    run = {
        "manifest": {
            "full_recheck": True,
            "photo_since": "2020-01-01 00:00:00",
            "photo_cutoff": "2026-12-10 18:00:00",
        }
    }

    assert pipeline_runs._window(run) == (None, "2026-12-10 18:00:00")
    clause, params = pipeline_runs._cutoff_clause(run)
    assert "p.created_at >" not in clause
    assert clause == " AND p.created_at <= %s::timestamp"
    assert params == ["2026-12-10 18:00:00"]


def test_full_recheck_dino_forces_rerun_for_every_prepared_photo(monkeypatch):
    created = {}

    monkeypatch.setattr(pipeline_runs, "_photos_all_with_preview", lambda _run: ["PH_1", "PH_2"])
    monkeypatch.setattr(pipeline_runs, "_photos_without_dino", lambda _run: [])
    monkeypatch.setattr(pipeline_runs, "_photos_without_preview", lambda _run: 0)
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *args, **kwargs: None)

    def create_batch(run_type, photo_ids):
        created["run_type"] = run_type
        created["photo_ids"] = photo_ids
        return SimpleNamespace(batch_id=99, total_count=len(photo_ids))

    monkeypatch.setattr(pipeline_runs.dino_db, "create_batch", create_batch)
    monkeypatch.setattr(pipeline_runs.jobs_db, "enqueue", lambda *_args, **_kwargs: 1)

    result = pipeline_runs._stage_dino(
        {"run_id": 1, "manifest": {"full_recheck": True}},
        {"status": "PENDING", "ref": {}},
    )

    assert result["outcome"] == "WAIT"
    assert created == {"run_type": "FORCE_RERUN", "photo_ids": ["PH_1", "PH_2"]}


def test_full_recheck_ocr_forces_all_and_preserves_numbering_settings(monkeypatch):
    from app.billboard import ocr as ocr_module
    from app.billboard import ocr_config as ocr_config_module

    settings = {
        "enabled": False,
        "run_after_sort": False,
        "mode": "off",
        "scan_only_new": True,
        "address_ids": [11],
        "numbering_only_enabled": True,
        "numbering_only_address_ids": [22, 33],
        "device": "cpu",
        "gpu_ratio": 0,
        "backend": "qwen",
        "variants": ["strip"],
        "workers": 1,
        "enhance": False,
    }
    original = dict(settings)
    calls = {}

    monkeypatch.setattr(ocr_config_module, "resolve_settings", lambda: settings)
    monkeypatch.setattr(ocr_config_module, "resolve_gpu_ratio", lambda value: 0)
    monkeypatch.setattr(ocr_config_module, "resolve_enhance", lambda value: bool(value))
    monkeypatch.setattr(ocr_config_module, "default_workers", lambda: 1)
    monkeypatch.setattr(ocr_module, "OCR_JOB_CHUNK", 100)

    def select_photo_ids(*, mode, run, address_ids):
        calls["mode"] = mode
        calls["address_ids"] = address_ids
        return ["PH_1"]

    def merge_numbering_pool(photo_ids, *, run, numbering_ids):
        calls["numbering_ids"] = numbering_ids
        return photo_ids

    def select_new_photos(_photo_ids):
        raise AssertionError("full recheck must not apply scan_only_new")

    monkeypatch.setattr(ocr_module, "select_photo_ids", select_photo_ids)
    monkeypatch.setattr(ocr_module, "merge_numbering_pool", merge_numbering_pool)
    monkeypatch.setattr(ocr_module, "select_new_photos", select_new_photos)
    monkeypatch.setattr(ocr_module, "chunk_device", lambda *args, **kwargs: {"device": "cpu", "gpu": False})
    monkeypatch.setattr(pipeline_runs.jobs_db, "enqueue", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *args, **kwargs: None)

    pipeline_runs._stage_ocr(
        {"run_id": 1, "manifest": {"full_recheck": True}},
        {"status": "PENDING", "ref": {}},
    )

    assert calls["mode"] == "all"
    assert calls["address_ids"] == [11]
    assert calls["numbering_ids"] == [22, 33]
    assert settings == original


def test_full_recheck_qwen_forces_all_and_does_not_require_global_toggle(monkeypatch):
    enqueued = []
    photo_ids = ["PH_1", "PH_2", "PH_3"]

    monkeypatch.setattr(pipeline_runs, "_photos_all", lambda _run: photo_ids)
    monkeypatch.setattr(pipeline_runs, "_photos_without_qwen", lambda _run: [])
    monkeypatch.setattr(pipeline_runs, "_photos_total", lambda _run: len(photo_ids))
    monkeypatch.setattr(pipeline_runs, "_qwen_count", lambda _run, _status: len(photo_ids))
    monkeypatch.setattr(pipeline_runs, "_active_type_count", lambda _type: 0)
    monkeypatch.setattr(pipeline_runs, "_qwen_in_pipeline", lambda: False)
    monkeypatch.setattr(pipeline_runs, "_refine_after_qwen", lambda _run, _stage: None)
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        pipeline_runs, "_finish_full_recheck_clip", lambda run, outcome=None: outcome or run
    )
    monkeypatch.setattr(pipeline_runs.jobs_db, "enqueue_qwen", lambda pid, **_kwargs: enqueued.append(pid))

    result = pipeline_runs._stage_qwen(
        {"run_id": 1, "manifest": {"full_recheck": True}},
        {"status": "PENDING", "ref": {}},
    )

    assert enqueued == photo_ids
    assert result["total_count"] == len(photo_ids)


def test_full_recheck_qwen_filters_manual_edit(monkeypatch):
    executed = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, params=None):
            executed.append(sql)

        def fetchall(self):
            return []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def cursor(self):
            return Cursor()

    monkeypatch.setattr(pipeline_runs, "get_connection", lambda: Connection())
    monkeypatch.setattr(pipeline_runs, "_cutoff_clause", lambda _run: ("", []))

    assert pipeline_runs._photos_all({"manifest": {"full_recheck": True}}) == []
    assert any("qwen_model = 'manual-edit'" in sql for sql in executed)


def test_full_recheck_ingest_clears_only_numbering_and_skips_early_qwen(monkeypatch, tmp_path):
    executed = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, params=None):
            executed.append((sql, params))

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def cursor(self):
            return Cursor()

    monkeypatch.setattr(pipeline_runs, "get_connection", lambda: Connection())
    monkeypatch.setattr(pipeline_runs, "_snapshot_files", lambda *_args: [])
    monkeypatch.setattr(pipeline_runs, "_set_stage", lambda *args, **kwargs: None)
    monkeypatch.setattr(pipeline_runs, "_update_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(pipeline_runs, "_find_active_job", lambda *_args: None)
    monkeypatch.setattr(pipeline_runs.jobs_db, "enqueue_ingest", lambda *args, **kwargs: 1)

    def early_qwen(*_args):
        raise AssertionError("early QWEN would read stale arbitration")

    monkeypatch.setattr(pipeline_runs, "_enqueue_early_qwen", early_qwen)

    import app.originals_sync as originals_sync

    monkeypatch.setattr(originals_sync, "resync_originals", lambda _folder: {"renamed": 0, "removed": 0})

    pipeline_runs._stage_ingest(
        {"run_id": 1, "folder": str(tmp_path), "manifest": {"full_recheck": True}},
        {"status": "PENDING", "ref": {}},
    )

    sql = "\n".join(statement for statement, _params in executed)
    assert "DELETE FROM public.photo_address_overrides" in sql
    assert "source = 'numbering'" in sql
    assert "source='numbering'" not in sql.replace("source = 'numbering'", "")
    assert "source = 'manual'" not in sql
    assert "source = 'legacy'" not in sql
    assert "legal_address" not in sql
    assert "simple_address" not in sql


def test_rebuild_clip_index_full_uses_gpu_and_full_rebuild(monkeypatch):
    called = {}

    def run(command, **kwargs):
        called["command"] = command
        called.update(kwargs)

    monkeypatch.setattr(pipeline_runs.subprocess, "run", run)

    pipeline_runs._rebuild_clip_index_full()

    command = called["command"]
    assert command[0] == pipeline_runs.sys.executable
    assert command[1].endswith("scripts/clip_rebuild.py")
    assert command[1].replace("\\", "/").endswith("/scripts/clip_rebuild.py")
    assert command[2] == "--full"
    # GPU разрешён: CUDA_VISIBLE_DEVICES не затирается в пустую строку.
    assert called["env"].get("CUDA_VISIBLE_DEVICES") != ""
    assert called["check"] is True

    from pathlib import Path

    assert Path(command[1]).is_file()


def test_recalc_full_api_is_thin_full_recheck_alias(monkeypatch):
    from app.api.routes import full_recalc
    from app.api.schemas import PipelineStartRequest

    # The route delegates all safety and pipeline invariants to start_pipeline_run.
    called = {}

    def start(request):
        called["request"] = request
        return {"run_id": 1}

    import app.api.routes as routes

    monkeypatch.setattr(routes, "start_pipeline_run", start)
    result = full_recalc(
        PipelineStartRequest(
            scan_days=1,
            skip_qwen=True,
            skip_refine=True,
            full_recheck=False,
            folder="/tmp",
        )
    )

    assert result == {"run_id": 1}
    request = called["request"]
    assert request.full_recheck is True
    assert request.scan_days is None
    assert request.skip_qwen is False
    assert request.skip_refine is False
    assert request.folder == "/tmp"


def test_full_recheck_root_unavailable_stops_before_clearing_or_recalc(monkeypatch, tmp_path):
    executed = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, params=None):
            executed.append(sql)

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def cursor(self):
            return Cursor()

    monkeypatch.setattr(pipeline_runs, "get_connection", lambda: Connection())
    monkeypatch.setattr(pipeline_runs, "_update_run", lambda *args, **kwargs: None)

    def early_or_ingest(*_args, **_kwargs):
        raise AssertionError("root unavailable must stop before further work")

    monkeypatch.setattr(pipeline_runs.jobs_db, "enqueue_ingest", early_or_ingest)
    monkeypatch.setattr(pipeline_runs, "_snapshot_files", early_or_ingest)

    import app.originals_sync as originals_sync

    monkeypatch.setattr(
        originals_sync,
        "resync_originals",
        lambda _folder: {"root_unavailable": str(tmp_path / "not-mounted"), "renamed": 0, "removed": 0},
    )

    result = pipeline_runs._stage_ingest(
        {"run_id": 1, "folder": str(tmp_path), "manifest": {"full_recheck": True}},
        {"status": "PENDING", "ref": {}},
    )

    assert result["outcome"] == "FAILED"
    assert "nothing was removed or recalculated" in result["message"]
    assert not any("photo_address_overrides" in sql for sql in executed)

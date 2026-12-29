"""Number-first wiring in the supervisor's DINO stage."""

from __future__ import annotations

from types import SimpleNamespace

from app.supervisor import runs as pipeline_runs


def _run(mode: str) -> dict:
    return {
        "run_id": 5,
        "manifest": {"full_recheck": True, "pipeline_mode": mode},
    }


def test_dino_stage_uses_number_first_plan(monkeypatch):
    monkeypatch.setattr(
        pipeline_runs, "_photos_all_with_preview", lambda run: ["PH_a", "PH_b"]
    )
    monkeypatch.setattr(pipeline_runs, "_photos_without_preview", lambda run: 0)
    monkeypatch.setattr(
        pipeline_runs,
        "_number_first_filter",
        lambda run, ids, full_recheck: (
            ["PH_b"],
            {"mode": "number_first", "candidates": 2, "dino": 1, "skip": 1},
        ),
    )

    created = {}

    def fake_create_batch(run_type, photo_ids):
        created["run_type"] = run_type
        created["photo_ids"] = list(photo_ids)
        return SimpleNamespace(batch_id=99, total_count=len(photo_ids))

    monkeypatch.setattr(pipeline_runs.dino_db, "create_batch", fake_create_batch)
    monkeypatch.setattr(pipeline_runs.jobs_db, "enqueue", lambda *a, **k: 1)

    stage_updates = {}
    monkeypatch.setattr(
        pipeline_runs,
        "_set_stage",
        lambda run_id, stage, **fields: stage_updates.update(fields),
    )

    result = pipeline_runs._stage_dino(
        _run("number_first"), {"status": "PENDING", "ref": {}}
    )

    assert result["outcome"] == "WAIT"
    assert created == {"run_type": "FORCE_RERUN", "photo_ids": ["PH_b"]}
    assert stage_updates["ref"]["number_first"]["skip"] == 1


def test_dino_stage_legacy_keeps_all_photos(monkeypatch):
    monkeypatch.setattr(
        pipeline_runs, "_photos_all_with_preview", lambda run: ["PH_a", "PH_b"]
    )
    monkeypatch.setattr(pipeline_runs, "_photos_without_preview", lambda run: 0)
    monkeypatch.setattr(
        pipeline_runs,
        "_number_first_filter",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")),
    )

    created = {}

    def fake_create_batch(run_type, photo_ids):
        created["photo_ids"] = list(photo_ids)
        return SimpleNamespace(batch_id=99, total_count=len(photo_ids))

    monkeypatch.setattr(pipeline_runs.dino_db, "create_batch", fake_create_batch)
    monkeypatch.setattr(pipeline_runs.jobs_db, "enqueue", lambda *a, **k: 1)
    monkeypatch.setattr(
        pipeline_runs, "_set_stage", lambda run_id, stage, **fields: None
    )

    pipeline_runs._stage_dino(
        _run("legacy"), {"status": "PENDING", "ref": {}}
    )

    assert created["photo_ids"] == ["PH_a", "PH_b"]


def test_hybrid_stage_skips_with_number_first_message(monkeypatch):
    monkeypatch.setattr(pipeline_runs, "_raw_stage", lambda run_id, stage: object())
    monkeypatch.setattr(
        pipeline_runs,
        "_stage_row",
        lambda row: {"ref": {"number_first": {"candidates": 3, "dino": 0, "skip": 3}}},
    )

    result = pipeline_runs._stage_hybrid(
        {"run_id": 5, "manifest": {}}, {"status": "PENDING", "ref": {}}
    )

    assert result["outcome"] == "SKIPPED"
    assert "все фото разрешены номером" in result["message"]


def test_hybrid_stage_without_batch_keeps_default_message(monkeypatch):
    monkeypatch.setattr(pipeline_runs, "_raw_stage", lambda run_id, stage: object())
    monkeypatch.setattr(pipeline_runs, "_stage_row", lambda row: {"ref": {}})

    result = pipeline_runs._stage_hybrid(
        {"run_id": 5, "manifest": {}}, {"status": "PENDING", "ref": {}}
    )

    assert result["outcome"] == "SKIPPED"
    assert result["message"] == "нет DINO batch"


def test_arbitration_skips_with_number_first_message(monkeypatch):
    monkeypatch.setattr(pipeline_runs, "_raw_stage", lambda run_id, stage: stage)
    monkeypatch.setattr(
        pipeline_runs,
        "_stage_row",
        lambda row: (
            {"ref": {}}
            if row == "HYBRID"
            else {"ref": {"number_first": {"candidates": 2, "dino": 0}}}
        ),
    )

    result = pipeline_runs._stage_arbitration(
        {"run_id": 5, "manifest": {}}, {"status": "PENDING", "ref": {}}
    )

    assert result["outcome"] == "SKIPPED"
    assert "все фото разрешены номером" in result["message"]


def test_number_first_filter_enables_series_for_normal_run(monkeypatch):
    from app.hybrid import number_first

    seen = {}
    plan = number_first.NumberFirstPlan(dino_ids=["PH_b"], modes={"skip": 1})

    def fake_build_plan(photo_ids, *, apply_series=True):
        seen["apply_series"] = apply_series
        return plan

    monkeypatch.setattr(number_first, "build_plan", fake_build_plan)
    monkeypatch.setattr(number_first, "apply_overrides", lambda plan: 1)

    dino_ids, summary = pipeline_runs._number_first_filter(
        {"run_id": 5, "manifest": {}},
        ["PH_a", "PH_b"],
        full_recheck=False,
    )

    assert seen["apply_series"] is True
    assert dino_ids == ["PH_b"]
    assert summary["overrides_written"] == 1


def test_number_first_filter_disables_series_for_pilot_sample(monkeypatch):
    from app.hybrid import number_first

    seen = {}
    plan = number_first.NumberFirstPlan(dino_ids=["PH_a"], modes={})

    def fake_build_plan(photo_ids, *, apply_series=True):
        seen["apply_series"] = apply_series
        return plan

    monkeypatch.setattr(number_first, "build_plan", fake_build_plan)
    monkeypatch.setattr(number_first, "apply_overrides", lambda plan: 0)

    pipeline_runs._number_first_filter(
        {"run_id": 5, "manifest": {"sample_photo_ids": ["PH_a", "PH_b"]}},
        ["PH_a", "PH_b"],
        full_recheck=True,
    )

    assert seen["apply_series"] is False

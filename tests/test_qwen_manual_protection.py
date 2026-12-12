from __future__ import annotations

from app.qwen import processor


def test_run_photo_skips_manual_edit_before_any_recognition_or_write(monkeypatch):
    monkeypatch.setattr(processor.db, "get_photo_source", lambda _pid: "/tmp/source.jpg")
    monkeypatch.setattr(processor.db, "get", lambda _pid: {"qwen_model": processor.db.MANUAL_MODEL})

    def forbidden(*_args, **_kwargs):
        raise AssertionError("manual-edit must not be read, archived or overwritten")

    monkeypatch.setattr(processor.db, "mark_running", forbidden)
    monkeypatch.setattr(processor.db, "save_success", forbidden)
    monkeypatch.setattr(processor.db, "save_failure", forbidden)
    monkeypatch.setattr(processor, "analyze_image", forbidden)
    monkeypatch.setattr(processor, "resolve_settings", forbidden)

    result = processor.run_photo("PH_" + "ab" * 12)

    assert result["skipped"] == "manual-edit"


def test_database_rechecks_manual_edit_on_conflict_and_refine():
    from app.qwen import database as qwen_db

    source = open(qwen_db.__file__, encoding="utf-8").read()
    assert source.count("photo_qwen.qwen_model IS DISTINCT FROM 'manual-edit'") >= 3
    assert "SELECT description, tags, status, qwen_model" in source
    assert "len(current) > 3 and current[3] == MANUAL_MODEL" in source

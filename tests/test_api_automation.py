"""
Tests for the automation scheduler (schema 012 + 042).

Scope checks run everywhere; settings/lifecycle need PostgreSQL. Ticks are
run with auto_qwen disabled so the tests never enqueue jobs.
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.ingest.database import get_connection

client = TestClient(app, raise_server_exceptions=False)


def _db_available() -> bool:
    if not os.getenv("INGEST_DB_PASSWORD"):
        return False
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("select to_regclass('public.automation_settings')")
                return cur.fetchone()[0] is not None
    except Exception:
        return False


requires_db = pytest.mark.skipif(
    not _db_available(),
    reason="automation_settings not available (INGEST_DB_* / schema 012)",
)


def _reset_settings():
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.automation_settings SET "
                "enabled = FALSE, auto_dino = FALSE, auto_qwen = FALSE, "
                "mode = 'interval', daily_time = NULL, "
                "interval_minutes = 60, last_tick = NULL WHERE id = 1"
            )
            cur.execute("DELETE FROM public.automation_timers")


@pytest.fixture
def restore_settings():
    _reset_settings()
    yield
    _reset_settings()


def test_update_requires_jobs_write_scope(monkeypatch):
    monkeypatch.setenv("SCENE_API_TOKENS", "tok:read")
    response = client.put(
        "/api/v1/automation",
        json={"enabled": True},
        headers={"Authorization": "Bearer tok"},
    )
    assert response.status_code == 403


def test_run_requires_jobs_write_scope(monkeypatch):
    monkeypatch.setenv("SCENE_API_TOKENS", "tok:read")
    response = client.post(
        "/api/v1/automation/run",
        headers={"Authorization": "Bearer tok"},
    )
    assert response.status_code == 403


@requires_db
def test_automation_lifecycle(restore_settings, monkeypatch):
    defaults = client.get("/api/v1/automation").json()
    assert set(defaults) == {
        "enabled",
        "interval_minutes",
        "mode",
        "daily_time",
        "auto_qwen",
        "last_tick",
        "updated_at",
        "last_run",
        "timers",
    }
    assert defaults["timers"] == []
    assert defaults["enabled"] is False
    assert defaults["auto_qwen"] is False

    updated = client.put(
        "/api/v1/automation",
        json={
            "enabled": True,
            "interval_minutes": 30,
            "mode": "daily",
            "daily_time": "09:30",
            "auto_qwen": False,
        },
    ).json()
    assert updated["enabled"] is True
    assert updated["interval_minutes"] == 30
    assert updated["mode"] == "daily"
    assert updated["daily_time"] == "09:30"
    assert updated["auto_qwen"] is False

    # Таймеры: добавить два, выключить один, удалить дубль-включение.
    created = client.post(
        "/api/v1/automation/timers", json={"time": "09:30"}
    ).json()
    assert created["timers"] == [
        {"timer_id": created["timers"][0]["timer_id"], "time": "09:30", "enabled": True}
    ]
    timer_id = created["timers"][0]["timer_id"]

    client.post("/api/v1/automation/timers", json={"time": "18:45"})
    toggled = client.put(
        f"/api/v1/automation/timers/{timer_id}", json={"enabled": False}
    ).json()
    assert [t["time"] for t in toggled["timers"]] == ["09:30", "18:45"]
    assert toggled["timers"][0]["enabled"] is False

    removed = client.delete(f"/api/v1/automation/timers/{timer_id}").json()
    assert [t["time"] for t in removed["timers"]] == ["18:45"]

    # Тик имитирует «Обновление базы»: один прогон пайплайна.
    monkeypatch.setattr(
        "app.jobs.automation._start_pipeline_run", lambda: 4242
    )
    result = client.post("/api/v1/automation/run?force=true").json()
    assert result.get("pipeline_run_id") == 4242
    assert result.get("qwen_jobs") == 0


@requires_db
def test_disabled_tick_is_skipped(restore_settings):
    client.put("/api/v1/automation", json={"enabled": False})
    result = client.post("/api/v1/automation/run").json()
    assert result == {"skipped": "disabled"}

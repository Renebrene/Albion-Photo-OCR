"""
Tests for the dry-run AI photo report (app.api.assistant).

The QWEN call is never made: the plan is tested with chat_text stubbed, and
run() is exercised with build_plan and repository.list_photos patched.
"""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.api import assistant
from app.api.main import app

client = TestClient(app, raise_server_exceptions=False)

TODAY = date(2026, 12, 20)


class _Item:
    def __init__(self, photo_id):
        self.photo_id = photo_id


def test_report_trigger_phrase():
    assert assistant.is_report_query(
        "Собери мне фотоотчет по яндекс лавке за декабрь"
    )
    assert assistant.is_report_query("собери фотоотчёт за декабрь")
    assert not assistant.is_report_query("найди яндекс лавку за декабрь")
    assert not assistant.is_report_query("собери все похожие фото")


def test_period_december_is_the_current_year():
    assert assistant._parse_period("за декабрь", TODAY) == (
        "2026-12-01",
        "2026-12-31",
    )


def test_period_january_is_the_past_january():
    # Январь ещё не наступил в декабре 2026: ближайший прошедший — 2026.
    assert assistant._parse_period("за январь", TODAY) == (
        "2026-01-01",
        "2026-01-31",
    )


def test_period_explicit_year_wins():
    assert assistant._parse_period("за декабрь 2025", TODAY) == (
        "2025-12-01",
        "2025-12-31",
    )


def test_period_without_month_is_empty():
    assert assistant._parse_period("яндекс лавка", TODAY) == (None, None)


def test_plan_falls_back_when_the_model_returns_garbage(monkeypatch):
    monkeypatch.setattr(assistant, "chat_text", lambda prompt: "не JSON")

    plan = assistant.build_plan(
        "Собери фотоотчет по яндекс лавке за декабрь", today=TODAY
    )

    assert plan["action"] == "photo_report"
    assert plan["date_from"] == "2026-12-01"
    assert plan["date_to"] == "2026-12-31"
    assert plan["client"] is None


def test_plan_keeps_model_filters_and_fills_missing_period(monkeypatch):
    monkeypatch.setattr(
        assistant,
        "chat_text",
        lambda prompt: '{"action": "photo_report", "client": "Яндекс Лавка", '
        '"date_from": null, "date_to": null}',
    )

    plan = assistant.build_plan(
        "Собери фотоотчет по яндекс лавке за декабрь", today=TODAY
    )

    assert plan["client"] == "Яндекс Лавка"
    assert plan["date_from"] == "2026-12-01"
    assert plan["date_to"] == "2026-12-31"


def test_plan_moves_a_future_month_to_the_past_year(monkeypatch):
    monkeypatch.setattr(
        assistant,
        "chat_text",
        lambda prompt: '{"action": "photo_report", "date_from": "2027-01-01", '
        '"date_to": "2027-01-31"}',
    )

    plan = assistant.build_plan("Собери фотоотчет за январь", today=TODAY)

    assert plan["date_from"] == "2026-01-01"
    assert plan["date_to"] == "2026-01-31"


def test_run_dry_run_searches_with_the_planned_period(monkeypatch):
    monkeypatch.setattr(
        assistant,
        "build_plan",
        lambda query: {
            "action": "photo_report",
            "q": None,
            "client": "Яндекс Лавка",
            "brand": None,
            "category": None,
            "address": None,
            "date_from": "2026-12-01",
            "date_to": "2026-12-31",
        },
    )

    calls = []

    def fake_list_photos(*, limit, cursor=None, query=None, date_from=None,
                         date_to=None, date_mode="upload", **kwargs):
        calls.append(
            {
                "query": query,
                "date_from": date_from,
                "date_to": date_to,
                "date_mode": date_mode,
            }
        )
        if cursor is None:
            return [_Item("PH_a"), _Item("PH_b")], "next"
        return [_Item("PH_b"), _Item("PH_c")], None

    from app.api import repository

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)

    result = assistant.run("Собери фотоотчет по яндекс лавке за декабрь")

    assert result["mode"] == "dry_run"
    assert result["photo_ids"] == ["PH_a", "PH_b", "PH_c"]
    assert result["count"] == 3
    assert result["truncated"] is False
    assert len(calls) == 2
    assert calls[0] == {
        "query": "Яндекс Лавка",
        "date_from": "2026-12-01",
        "date_to": "2026-12-31",
        "date_mode": "capture",
    }


def test_run_without_filters_searches_the_whole_period(monkeypatch):
    """«За декабрь» без клиента — все фото периода, а не поиск служебной фразы."""

    monkeypatch.setattr(
        assistant,
        "build_plan",
        lambda query: {
            "action": "photo_report",
            "q": None,
            "client": None,
            "brand": None,
            "category": None,
            "address": None,
            "date_from": "2026-12-01",
            "date_to": "2026-12-31",
        },
    )

    calls = []

    def fake_list_photos(*, limit, cursor=None, query=None, date_from=None,
                         date_to=None, date_mode="upload", **kwargs):
        calls.append(
            {
                "query": query,
                "date_from": date_from,
                "date_to": date_to,
            }
        )
        return [_Item("PH_dec_1"), _Item("PH_dec_2")], None

    from app.api import repository

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)

    result = assistant.run("Собери фотоотчет за декабрь")

    assert calls == [
        {
            "query": None,
            "date_from": "2026-12-01",
            "date_to": "2026-12-31",
        }
    ]
    assert result["photo_ids"] == ["PH_dec_1", "PH_dec_2"]
    assert result["count"] == 2


def _plan_without_filters():
    return {
        "action": "photo_report",
        "q": None,
        "client": None,
        "brand": None,
        "tag": None,
        "category": None,
        "address": None,
        "date_from": None,
        "date_to": None,
    }


def test_run_applies_the_dialog_clarification(monkeypatch):
    """Клиент/бренд/тег из окна отчёта перекрывают план модели."""

    monkeypatch.setattr(assistant, "build_plan", lambda query: _plan_without_filters())

    calls = []

    def fake_list_photos(*, limit, cursor=None, query=None, date_from=None,
                         date_to=None, date_mode="upload", **kwargs):
        calls.append({"query": query, "date_from": date_from, "date_to": date_to})
        return [_Item("PH_a")], None

    from app.api import repository

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)

    assistant.run(
        "Собери фотоотчет",
        client="Яндекс Лавка",
        tag="вывеска",
        date_from="2026-12-01",
        date_to="2026-12-31",
    )

    assert [call["query"] for call in calls] == ["Яндекс Лавка", "вывеска"]
    assert calls[0]["date_from"] == "2026-12-01"
    assert calls[0]["date_to"] == "2026-12-31"


def test_run_keeps_the_phrase_period_over_the_filter(monkeypatch):
    """Период, названный во фразе, важнее фильтра дат грида."""

    plan = _plan_without_filters()
    plan["date_from"] = "2026-10-01"
    plan["date_to"] = "2026-10-31"
    monkeypatch.setattr(assistant, "build_plan", lambda query: plan)

    calls = []

    def fake_list_photos(*, limit, cursor=None, query=None, date_from=None,
                         date_to=None, date_mode="upload", **kwargs):
        calls.append({"date_from": date_from, "date_to": date_to})
        return [], None

    from app.api import repository

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)

    assistant.run(
        "Собери фотоотчет за октябрь",
        date_from="2026-12-01",
        date_to="2026-12-31",
    )

    assert calls == [{"date_from": "2026-10-01", "date_to": "2026-10-31"}]


def test_run_resolves_a_typo_to_the_frequent_spelling(monkeypatch):
    """«вкусно и точно» → «Вкусно – и точка»: редкая опечатка не побеждает."""

    monkeypatch.setattr(
        assistant,
        "build_plan",
        lambda query: {**_plan_without_filters(), "client": "вкусно и точно"},
    )

    from app.api import repository

    monkeypatch.setattr(
        repository,
        "suggest_terms",
        lambda term, limit=10: [
            {"value": "Вкусно и Точно", "kind": "brand", "uses": 1},
            {"value": "Вкусно – и точка", "kind": "brand", "uses": 114},
        ],
    )

    calls = []

    def fake_list_photos(*, limit, cursor=None, query=None, **kwargs):
        calls.append(query)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)

    assistant.run("Собери фотоотчет по вкусно и точно")

    assert calls == ["Вкусно – и точка"]


def test_run_keeps_a_term_that_is_not_close_to_anything(monkeypatch):
    monkeypatch.setattr(
        assistant,
        "build_plan",
        lambda query: {**_plan_without_filters(), "client": "слоны"},
    )

    from app.api import repository

    monkeypatch.setattr(
        repository,
        "suggest_terms",
        lambda term, limit=10: [{"value": "Магнит", "kind": "brand", "uses": 500}],
    )

    calls = []

    def fake_list_photos(*, limit, cursor=None, query=None, **kwargs):
        calls.append(query)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)

    assistant.run("Собери фотоотчет по слоны")

    assert calls == ["слоны"]


def test_run_keeps_the_term_when_the_suggestion_lookup_fails(monkeypatch):
    monkeypatch.setattr(
        assistant,
        "build_plan",
        lambda query: {**_plan_without_filters(), "client": "яндекс лавка"},
    )

    from app.api import repository

    def broken(term, limit=10):
        raise RuntimeError("db is down")

    monkeypatch.setattr(repository, "suggest_terms", broken)

    calls = []

    def fake_list_photos(*, limit, cursor=None, query=None, **kwargs):
        calls.append(query)
        return [], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)

    assistant.run("Собери фотоотчет по яндекс лавке")

    assert calls == ["яндекс лавка"]


def test_run_rejects_the_zip_mode_for_now():
    with pytest.raises(ValueError):
        assistant.run("Собери фотоотчет за декабрь", dry_run=False)


def test_run_media_filters_similar_matches_by_the_filter_period(monkeypatch):
    """С приложенным файлом отчёт идёт по похожим фото, ограниченным датами."""

    from app.api import media_search, repository

    monkeypatch.setattr(
        media_search,
        "run",
        lambda path, progress=None: {
            "photo_ids": ["PH_a", "PH_b", "PH_c"],
            "qwen": {"description": "вывеска"},
            "truncated": False,
        },
    )

    calls = {}

    def fake_list_photos(*, limit, cursor=None, ids=None, date_from=None,
                         date_to=None, date_mode="upload", **kwargs):
        calls.update(
            {
                "ids": ids,
                "date_from": date_from,
                "date_to": date_to,
                "date_mode": date_mode,
            }
        )
        return [_Item("PH_a"), _Item("PH_c")], None

    monkeypatch.setattr(repository, "list_photos", fake_list_photos)

    result = assistant.run(
        None,
        media_path="/tmp/query.jpg",
        date_from="2026-12-01",
        date_to="2026-12-31",
    )

    assert result["plan"]["action"] == "similar_report"
    assert result["plan"]["date_from"] == "2026-12-01"
    assert result["photo_ids"] == ["PH_a", "PH_c"]
    assert result["count"] == 2
    assert calls == {
        "ids": ["PH_a", "PH_b", "PH_c"],
        "date_from": "2026-12-01",
        "date_to": "2026-12-31",
        "date_mode": "capture",
    }


def test_run_media_without_period_keeps_all_matches(monkeypatch):
    from app.api import media_search, repository

    monkeypatch.setattr(
        media_search,
        "run",
        lambda path, progress=None: {"photo_ids": ["PH_a", "PH_b"]},
    )
    monkeypatch.setattr(
        repository,
        "list_photos",
        lambda **kwargs: pytest.fail("без периода фильтр по датам не нужен"),
    )

    result = assistant.run(None, media_path="/tmp/query.jpg")

    assert result["photo_ids"] == ["PH_a", "PH_b"]


def test_media_enqueue_requires_searches_write_scope(monkeypatch):
    monkeypatch.setenv("SCENE_API_TOKENS", "tok:read")
    response = client.post(
        "/api/v1/jobs/assistant-report/media",
        files={"file": ("query.jpg", b"not an image", "image/jpeg")},
        headers={"Authorization": "Bearer tok"},
    )
    assert response.status_code == 403


def test_enqueue_requires_read_scope(monkeypatch):
    monkeypatch.setenv("SCENE_API_TOKENS", "tok:originals")
    response = client.post(
        "/api/v1/jobs/assistant-report",
        json={"query": "Собери фотоотчет за декабрь"},
        headers={"Authorization": "Bearer tok"},
    )
    assert response.status_code == 403

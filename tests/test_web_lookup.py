"""
Tests for the keyless web lookup (app/web_lookup.py).

No network is touched: _fetch_json is always stubbed and the options are
patched instead of reading the «Уточнение» rules.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import web_lookup
from app.api.main import app

client = TestClient(app)


def _options(monkeypatch, **overrides):
    values = {
        "enabled": True,
        "duckduckgo": True,
        "wikidata": True,
        "max_results": 5,
        **overrides,
    }
    monkeypatch.setattr(web_lookup, "_options", lambda: values)


def test_duckduckgo_topics_are_flattened_and_normalized(monkeypatch):
    _options(monkeypatch, wikidata=False)

    def fake_fetch(url, timeout):
        assert "api.duckduckgo.com" in url

        return {
            "Heading": "Вкусно и точка",
            "AbstractText": "Сеть ресторанов быстрого питания",
            "AbstractURL": "https://example.org/vkusno",
            "RelatedTopics": [
                {"Text": "Вкусно и точка - сеть", "FirstURL": "https://example.org/1"},
                {
                    "Name": "группа",
                    "Topics": [
                        {"Text": "Вкусно - ресторан", "FirstURL": "https://example.org/2"}
                    ],
                },
            ],
        }

    monkeypatch.setattr(web_lookup, "_fetch_json", fake_fetch)

    items = web_lookup.search("вкусно и точка")

    assert [item["source"] for item in items] == ["duckduckgo"] * 3
    assert items[0]["title"] == "Вкусно и точка"
    assert items[0]["description"] == "Сеть ресторанов быстрого питания"
    assert items[1]["url"] == "https://example.org/1"
    assert items[2]["title"] == "Вкусно"
    assert items[2]["description"] == "ресторан"


def test_wikidata_entities_are_normalized(monkeypatch):
    _options(monkeypatch, duckduckgo=False)

    def fake_fetch(url, timeout):
        assert "wikidata.org" in url
        assert "wbsearchentities" in url

        return {
            "search": [
                {
                    "id": "Q123",
                    "label": "Вкусно — и точка",
                    "description": "сеть ресторанов",
                    "concepturi": "https://www.wikidata.org/entity/Q123",
                }
            ]
        }

    monkeypatch.setattr(web_lookup, "_fetch_json", fake_fetch)

    items = web_lookup.search("вкусно и точка")

    assert items == [
        {
            "source": "wikidata",
            "title": "Вкусно — и точка",
            "description": "сеть ресторанов",
            "url": "https://www.wikidata.org/entity/Q123",
        }
    ]


def test_disabled_lookup_makes_no_request(monkeypatch):
    _options(monkeypatch, enabled=False)
    monkeypatch.setattr(
        web_lookup, "_fetch_json", lambda url, timeout: pytest.fail("нет сети")
    )

    assert web_lookup.search("вкусно и точка") == []


def test_a_failing_provider_does_not_hide_the_other(monkeypatch):
    _options(monkeypatch)

    def fake_fetch(url, timeout):
        if "duckduckgo" in url:
            raise OSError("no route to host")
        return {"search": [{"id": "Q1", "label": "Точка", "description": ""}]}

    monkeypatch.setattr(web_lookup, "_fetch_json", fake_fetch)

    items = web_lookup.search("точка")

    assert [item["source"] for item in items] == ["wikidata"]


def test_short_term_is_ignored(monkeypatch):
    _options(monkeypatch)
    monkeypatch.setattr(
        web_lookup, "_fetch_json", lambda url, timeout: pytest.fail("нет сети")
    )

    assert web_lookup.search("я") == []


def test_rules_carry_the_lookup_options_and_validate_values():
    from app.refine.rules import DEFAULT_RULES, validate_rules

    assert DEFAULT_RULES["web_lookup_enabled"] is True
    assert DEFAULT_RULES["web_lookup_duckduckgo"] is True
    assert DEFAULT_RULES["web_lookup_wikidata"] is True
    assert DEFAULT_RULES["web_lookup_max_results"] == 5

    with pytest.raises(ValueError):
        validate_rules({**DEFAULT_RULES, "web_lookup_max_results": 99})
    with pytest.raises(ValueError):
        validate_rules({**DEFAULT_RULES, "web_lookup_duckduckgo": "yes"})


def test_web_lookup_endpoint(monkeypatch):
    _options(monkeypatch)
    monkeypatch.setattr(
        web_lookup,
        "_fetch_json",
        lambda url, timeout: (
            {"search": [{"id": "Q1", "label": "Вкусно и точка", "description": ""}]}
            if "wikidata" in url
            else {}
        ),
    )

    response = client.get("/api/v1/web-lookup", params={"q": "вкусно"})

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["title"] for item in items] == ["Вкусно и точка"]

"""Подсказки поиска отдают каноническое имя из справочника алиасов."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.main import app

client = TestClient(app)


def test_suggestions_carry_the_canonical_name(monkeypatch):
    from app.api import repository

    monkeypatch.setattr(
        repository,
        "suggest_terms",
        lambda term, limit=8, group=None: [
            {"value": "СОЮЗ МАШИНОСТРОИТЕЛЕЙ РОССИИ", "kind": "brand", "uses": 3},
            {"value": "Магнит", "kind": "client", "uses": 500},
        ],
    )
    monkeypatch.setattr(
        repository,
        "client_alias_map",
        lambda: {"союз машиностроителей россии": "Союз машиностроителей России"},
    )

    response = client.get("/api/v1/search/suggestions", params={"q": "союз"})

    assert response.status_code == 200
    items = response.json()["items"]
    assert items[0]["canonical"] == "Союз машиностроителей России"
    assert "canonical" not in items[1]


def test_suggestions_survive_a_broken_alias_dictionary(monkeypatch):
    from app.api import repository

    monkeypatch.setattr(
        repository,
        "suggest_terms",
        lambda term, limit=8, group=None: [
            {"value": "Магнит", "kind": "client", "uses": 500},
        ],
    )

    def broken():
        raise RuntimeError("db is down")

    monkeypatch.setattr(repository, "client_alias_map", broken)

    response = client.get("/api/v1/search/suggestions", params={"q": "маг"})

    assert response.status_code == 200
    assert response.json()["items"][0]["value"] == "Магнит"

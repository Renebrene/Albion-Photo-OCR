"""
Tests for scripts/llm_alias_groups.py (LLM grouping of client/brand names).

The model is never called: clustering and alias writing are pure functions
with the repository patched.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "llm_alias_groups", REPO_ROOT / "scripts" / "llm_alias_groups.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


groups = _load_script()


def test_name_key_ignores_case_punctuation_and_conjunctions():
    assert groups.name_key("СОЮЗ МАШИНОСТРОИТЕЛЕЙ РОССИИ") == (
        "союз машиностроителей россии"
    )
    assert groups.name_key("Союз – и машиностроителей, России") == (
        "союз машиностроителей россии"
    )
    assert groups.name_key("Вкусно-и-Точка") == groups.name_key("Вкусно и точка")


def test_candidate_clusters_groups_variants_inside_a_block():
    entries = [
        {"name": "Союз машиностроителей России", "kind": "brand", "count": 467},
        {"name": "СОЮЗ МАШИНОСТРОИТЕЛЕЙ РОССИИ", "kind": "brand", "count": 3},
        {"name": "СОЮЗ МАШИНОСТРОЙТЕЛЕЙ РОССИИ", "kind": "brand", "count": 1},
        {"name": "Магнит", "kind": "client", "count": 500},
        {"name": "Пятёрочка", "kind": "client", "count": 300},
    ]

    clusters = groups.candidate_clusters(entries)

    assert len(clusters) == 1
    assert {item["name"] for item in clusters[0]} == {
        "Союз машиностроителей России",
        "СОЮЗ МАШИНОСТРОИТЕЛЕЙ РОССИИ",
        "СОЮЗ МАШИНОСТРОЙТЕЛЕЙ РОССИИ",
    }


def test_candidate_clusters_dedupes_exact_names_across_kinds():
    entries = [
        {"name": "Вкусно и точка", "kind": "brand", "count": 10},
        {"name": "Вкусно и точка", "kind": "client", "count": 2},
        {"name": "Вкусно-и-Точка", "kind": "brand", "count": 4},
    ]

    clusters = groups.candidate_clusters(entries)

    assert len(clusters) == 1
    merged = {item["name"]: item for item in clusters[0]}
    assert merged["Вкусно и точка"]["count"] == 12
    assert merged["Вкусно и точка"]["kinds"] == {"brand", "client"}


def test_parse_subgroups_splits_noise_and_keeps_real_variants():
    chunk = [
        [
            {"name": "Купер", "kinds": {"brand"}, "count": 1382},
            {"name": "КУПЕР", "kinds": {"brand"}, "count": 344},
            {"name": "Купед", "kinds": {"brand"}, "count": 4},
        ]
    ]
    data = {
        "groups": [
            {
                "id": 1,
                "subgroups": [
                    {"canonical": "Купер", "variants": ["Купер", "КУПЕР"]},
                    # Одна строка не считается подгруппой.
                    {"canonical": "Купед", "variants": ["Купед"]},
                ],
            }
        ]
    }

    result = groups.parse_subgroups(data, chunk)

    assert [
        ([item["name"] for item in items], canonical)
        for items, canonical in result
    ] == [(["Купер", "КУПЕР"], "Купер")]


def test_apply_decision_skips_existing_owner_aliases(monkeypatch):
    written = []
    monkeypatch.setattr(
        groups.repository,
        "upsert_client_alias",
        lambda alias, canonical, kind, actor: written.append(
            (kind, alias, canonical, actor)
        ),
    )

    cluster = [
        {"name": "СОЮЗ МАШИНОСТРОЙТЕЛЕЙ", "kinds": {"brand"}, "count": 1},
        {"name": "Союз машиностроителей", "kinds": {"brand"}, "count": 3},
        {"name": "Союз машиностроителей России", "kinds": {"brand"}, "count": 467},
    ]
    aliases = {"союз машиностроителей": "Другой владелец"}

    result = groups.apply_decision(
        cluster, "Союз машиностроителей России", aliases
    )

    # Владелец уже сопоставил это имя иначе — не перетираем.
    assert ("brand", "Союз машиностроителей") not in [
        (kind, alias) for kind, alias, _, _ in written
    ]
    assert ("brand", "СОЮЗ МАШИНОСТРОЙТЕЛЕЙ") in [
        (kind, alias) for kind, alias, _, _ in written
    ]
    assert all(actor == "llm" for *_, actor in written)
    assert result == [(kind, alias, canonical) for kind, alias, canonical, _ in written]


def test_apply_decision_force_overwrites(monkeypatch):
    written = []
    monkeypatch.setattr(
        groups.repository,
        "upsert_client_alias",
        lambda alias, canonical, kind, actor: written.append(
            (kind, alias, canonical)
        ),
    )

    groups.apply_decision(
        [{"name": "союз", "kinds": {"client"}, "count": 1}],
        "Союз Компания",
        {"союз": "Другой"},
        force=True,
    )

    assert written == [("client", "союз", "Союз Компания")]

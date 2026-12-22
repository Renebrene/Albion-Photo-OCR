"""Разрешение термина в отчёте: опечатки, дефисные буквы, цифры и шум."""

from __future__ import annotations

import pytest

from app.api import assistant


def _candidates(monkeypatch, values):
    from app.api import repository

    monkeypatch.setattr(
        repository,
        "suggest_terms",
        lambda term, limit=10: [
            {"value": value, "kind": "brand", "uses": uses}
            for value, uses in values
        ],
    )


def test_term_key_keeps_dash_letters_and_drops_lone_words():
    assert assistant._term_key("Мегафон-М") != assistant._term_key("Мегафон")
    assert assistant._term_key("Мегафон M") == assistant._term_key("Мегафон")
    assert assistant._term_key("Вкусно – и точка") == assistant._term_key(
        "Вкусно-и-Точка"
    )


def test_resolve_typo_prefers_the_frequent_brand(monkeypatch):
    _candidates(
        monkeypatch,
        [("Вкусно и Точно", 1), ("Вкусно – и точка", 114)],
    )

    assert (
        assistant._resolve_term("вкусно и точно") == "Вкусно – и точка"
    )


def test_resolve_spaced_word_ignores_far_candidate(monkeypatch):
    _candidates(monkeypatch, [("Билайн", 1), ("Биг Ланч", 5)])

    assert assistant._resolve_term("би лайн") == "Билайн"


def test_resolve_keeps_dash_model_separate(monkeypatch):
    _candidates(monkeypatch, [("МегаФон", 128), ("Мегафон", 53)])

    assert assistant._resolve_term("мегафон-м") == "мегафон-м"


def test_resolve_does_not_map_base_to_dash_model(monkeypatch):
    _candidates(monkeypatch, [("Мегафон-М", 50)])

    assert assistant._resolve_term("мегафон") == "мегафон"


def test_resolve_merges_space_letter_variant(monkeypatch):
    _candidates(monkeypatch, [("МегаФон", 128)])

    assert assistant._resolve_term("мегафон m") == "МегаФон"


def test_resolve_lone_letter_keeps_the_specific_bank(monkeypatch):
    _candidates(monkeypatch, [("Т БАНК", 12), ("банк", 73)])

    assert assistant._resolve_term("т банк") == "Т БАНК"


def test_resolve_never_changes_digits(monkeypatch):
    _candidates(monkeypatch, [("ТВ-канал", 5), ("ТВ-канал 3", 7)])

    assert assistant._resolve_term("тв канал 1") == "тв канал 1"


def test_resolve_does_not_choose_a_rare_typo(monkeypatch):
    _candidates(monkeypatch, [("тнинькофф", 1)])

    assert assistant._resolve_term("тинькофф") == "тинькофф"


def test_resolve_fixes_a_typo_to_a_frequent_name(monkeypatch):
    _candidates(monkeypatch, [("Пятёрочка", 500)])

    assert assistant._resolve_term("пятирочка") == "Пятёрочка"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("пятер очка", "Пятёрочка"),
        ("сбер банк", "Сбербанк"),
        ("союз машиностроителей", "Союз машиностроителей России"),
        ("союз машиностроения", "союз машиностроения"),
    ],
)
def test_resolve_live_style_examples(monkeypatch, query, expected):
    _candidates(
        monkeypatch,
        [
            ("Пятёрочка", 500),
            ("Сбербанк", 400),
            ("Союз машиностроителей России", 425),
            ("союз машиностроителей", 2),
            ("союз машиностроения", 3),
        ],
    )

    assert assistant._resolve_term(query) == expected

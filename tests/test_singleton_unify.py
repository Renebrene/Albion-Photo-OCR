"""Жадное объединение одиночных кадров: чистые решения без БД и CLIP."""

from __future__ import annotations

from app.refine.singleton_unify import (
    _merged_dominant,
    _merged_tags,
    evidence_score,
    greedy_assign,
    tag_weights,
    unify_decision,
)


def _row(description="", tags=None, client=None, brand=None):
    return {
        "description": description,
        "tags": tags or [],
        "client": client,
        "brand": brand,
        "qwen_model": "qwen",
    }


def test_evidence_uses_description_tags_or_name():
    left = _row(description="ООО Лента компания", tags=[" retail ", "food"])
    right = _row(description="лента компания", tags=["retail", "food"])

    score, description, tags = evidence_score(left, right)
    assert description >= 0.8
    assert tags == 1.0
    assert score >= 0.8


def test_unify_decision_fills_missing_name_and_chooses_longer_variant():
    seed = _row(description="Яндекс такси Москва", client="Ян", brand="Яндекс")
    candidate = _row(description="Яндекс такси", client="Яндекс", brand="Яндекс")

    decision = unify_decision("s", "c", seed, candidate, 0.93, None)
    assert decision is not None
    assert decision.changes["s"]["client"] == "Яндекс"
    assert ("Ян", "Яндекс", "client") in decision.aliases
    assert ("brand", "Яндекс") in decision.registry


def test_unify_decision_respects_registry_and_legal_forms():
    seed = _row(description="Сбербанк", client="ООО «Сбер»")
    candidate = _row(description="Сбербанк", client="Сбербанк")
    registry = {"client": {"сбер": "Сбербанк"}}

    decision = unify_decision("s", "c", seed, candidate, 0.95, registry)
    assert decision is not None
    assert decision.changes["s"]["client"] == "Сбербанк"
    assert ("Сбер", "Сбербанк", "client") in decision.aliases


def test_unify_decision_skips_low_clip_or_low_evidence():
    left = _row(description="совсем другой текст", client="A")
    right = _row(description="иное объявление", client="B")

    assert unify_decision("s", "c", left, right, 0.95, None) is None
    assert unify_decision("s", "c", left, right, 0.7, None) is None


def test_unify_decision_does_not_merge_conflicting_names():
    left = _row(description="одинаковый текст", tags=["x"], client="Лента")
    right = _row(description="одинаковый текст", tags=["x"], client="Магнит", brand="A")

    decision = unify_decision("s", "c", left, right, 0.9, None)
    assert decision is not None
    assert "client" not in decision.changes["s"]
    assert decision.changes["s"]["brand"] == "A"


def test_partial_billboard_tags_are_restored_from_similar_layout():
    partial = _row(
        description="Реклама кредитных карт",
        tags=["рекламный щит", "кредитные карты"],
    )
    full = _row(
        description="Реклама кредитных карт СБЕРбанка с акцией",
        tags=["рекламный щит", "кредитные карты", "СБЕРбанк", "акция"],
    )
    weights = tag_weights([partial, full, full, full, full])

    score, _description, tags = evidence_score(partial, full, weights)
    assert score >= 0.8  # подмножество уникальных тегов — доказательство
    assert tags >= 0.8

    decision = unify_decision("s", "c", partial, full, 0.94, None, weights=weights)
    assert decision is not None
    assert set(decision.changes["s"]["tags"]) == {
        "рекламный щит", "кредитные карты", "СБЕРбанк", "акция"
    }
    assert decision.changes["s"]["description"].startswith("Реклама кредитных карт СБЕРбанка")


def test_rare_tags_weigh_more_than_generic_ones():
    rows = [
        _row(tags=["рекламный щит", "уникальный бренд X"]),
        _row(tags=["рекламный щит"]),
        _row(tags=["рекламный щит"]),
    ]
    weights = tag_weights(rows)

    assert weights["уникальный бренд x"] > weights["рекламный щит"]


def test_merged_tags_and_description_ignore_unrelated_layouts():
    left = _row(description="щит", tags=["щит"])
    right = _row(description="совсем другой", tags=["другое"])

    assert _merged_tags(left["tags"], right["tags"], 0.8) is None
    assert _merged_dominant(left["description"], right["description"], 0.8) is None


def test_description_recovery_keeps_other_crop_segments():
    seed = _row(
        description="Реклама OMODA | второй щит", tags=["OMODA", "автомобиль"]
    )
    candidate = _row(
        description="Реклама электромобиля OMODA | третий щит",
        tags=["OMODA", "автомобиль", "электромобиль"],
    )

    decision = unify_decision("s", "c", seed, candidate, 0.94, None)
    assert decision is not None
    assert decision.changes["s"]["description"] == (
        "Реклама электромобиля OMODA | второй щит"
    )
    assert "c" not in decision.changes.get("description", {})


def test_greedy_assign_excludes_seed_and_candidates_from_later_pairs():
    rows = {
        "a": _row(description="одинаковое описание", client="a"),
        "b": _row(description="одинаковое описание", client="ab"),
        "c": _row(description="одинаковое описание", client="abc"),
    }
    neighbors = {"a": {"b": 0.95, "c": 0.92}, "b": {"c": 0.99}, "c": {"a": 0.91}}

    result = greedy_assign(["a", "b", "c"], neighbors, rows, None)

    assert result["processed"] == 3
    assert result["decisions"] == 1  # a-b дал канон; a-c уже совпадает; b-c исключён
    assert result["changes"]["a"]["client"] == "abc"
    assert result["changes"]["b"]["client"] == "abc"
    assert "c" not in result["changes"]

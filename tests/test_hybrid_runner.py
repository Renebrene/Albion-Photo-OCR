"""HYBRID verdict rules on fixed DINO candidates."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from app.hybrid.database import HybridWorkItem
from app.hybrid.runner import BEST_IMAGE_MARGIN, hybrid_one

# Явно ниже порога low-margin ветки: тесты не должны зависеть от его значения.
LOW_MARGIN = BEST_IMAGE_MARGIN / 2


def _candidate(fingerprint_id: str, score: float, best_image: float) -> dict:
    return {
        "id": fingerprint_id,
        "score": score,
        "best_image_score": best_image,
    }


def _item(
    *,
    best: str | None = "a",
    margin: float = LOW_MARGIN,
    candidates: list[dict] | None = None,
    photo_id: str = "PH_1",
    series_fp: str | None = None,
    plate: str | None = None,
    plate_addresses: tuple[int, ...] = (),
    plate_fingerprints: tuple[str, ...] = (),
) -> HybridWorkItem:
    return HybridWorkItem(
        photo_id=photo_id,
        dino_run_id=1,
        dino_best_id=best,
        dino_score=0.9 if best else None,
        dino_second_score=0.89 if best else None,
        dino_margin=margin if best else None,
        dino_confidence="AMBIGUOUS",
        dino_status="AMBIGUOUS",
        candidates=(
            [
                _candidate("a", 0.90, 0.80),
                _candidate("b", 0.89, 0.95),
            ]
            if candidates is None
            else candidates
        ),
        series_fp=series_fp,
        plate_number=plate,
        plate_address_ids=plate_addresses,
        plate_address_fingerprints=plate_fingerprints,
    )


def test_no_dino_best_falls_back_to_top_candidate():
    result = hybrid_one([_item(best=None)], 0)

    assert result["hybrid_final_id"] == "a"
    assert result["hybrid_changed"] is True


def test_no_dino_best_without_candidates_stays_unassigned():
    result = hybrid_one([_item(best=None, candidates=[])], 0)

    assert result["hybrid_final_id"] is None
    assert result["hybrid_changed"] is False
    assert result["hybrid_score"] == 0.0


def test_low_margin_prefers_two_neighbour_consensus():
    target = _item(
        candidates=[
            _candidate("a", 0.90, 0.99),
            _candidate("n", 0.80, 0.70),
        ],
        photo_id="PH_target",
    )
    left = _item(best="n", photo_id="PH_left")
    right = _item(best="n", photo_id="PH_right")

    result = hybrid_one([left, target, right], 1)

    assert result["hybrid_final_id"] == "n"
    assert result["hybrid_changed"] is True


def test_window_votes_switch_high_margin_candidate():
    """Окно ±10: два согласных соседа переключают кандидата с большим отрывом."""

    target = _item(margin=0.03)  # a: 0.90*10 = 9.0, b: 0.89*10 = 8.9
    left = _item(best="b", photo_id="PH_left")
    right = _item(best="b", photo_id="PH_right")

    result = hybrid_one([left, target, right], 1)

    # Голоса b: 8.9 + 2*1.0 = 10.9 против 9.0 → отрыв 1.9 > SWITCH_GAIN.
    assert result["hybrid_final_id"] == "b"
    assert result["hybrid_changed"] is True
    # hybrid_neighbors — JSON-строка для БД.
    neighbors = json.loads(result["hybrid_neighbors"])
    assert neighbors["votes"] == {"b": 2}


def test_single_neighbour_vote_does_not_switch():
    """Один голос (+1.0) не дотягивает до SWITCH_GAIN — переключения нет."""

    target = _item(margin=0.03)
    left = _item(best="a", photo_id="PH_left")
    right = _item(best="b", photo_id="PH_right")

    result = hybrid_one([left, target, right], 1)

    # Голоса: a +1.0 → 10.0, b +1.0 → 9.9; a остаётся лучшим.
    assert result["hybrid_final_id"] == "a"
    assert result["hybrid_changed"] is False


def test_low_margin_falls_back_to_best_image_without_consensus():
    target = _item(photo_id="PH_target")
    left = _item(best="l", photo_id="PH_left")
    right = _item(best="r", photo_id="PH_right")

    result = hybrid_one([left, target, right], 1)

    assert result["hybrid_final_id"] == "b"
    assert result["hybrid_changed"] is True


def test_high_margin_does_not_use_best_image():
    result = hybrid_one([_item(margin=0.03)], 0)

    assert result["hybrid_final_id"] == "a"
    assert result["hybrid_changed"] is False


def test_series_consensus_wins_over_neighbours_and_best_image():
    target = _item(
        candidates=[
            _candidate("a", 0.90, 0.99),
            _candidate("s", 0.80, 0.70),
            _candidate("b", 0.89, 0.95),
        ],
        photo_id="PH_target",
        series_fp="s",
    )
    left = _item(best="n", photo_id="PH_left")
    right = _item(best="n", photo_id="PH_right")

    result = hybrid_one([left, target, right], 1)

    assert result["hybrid_final_id"] == "s"
    assert result["hybrid_changed"] is True


def test_no_dino_best_prefers_series_over_top_candidate():
    target = _item(
        best=None,
        series_fp="s",
        candidates=[
            _candidate("a", 0.60, 0.90),
            _candidate("s", 0.50, 0.40),
        ],
        photo_id="PH_target",
    )

    result = hybrid_one([target], 0)

    assert result["hybrid_final_id"] == "s"
    assert result["hybrid_changed"] is True


def test_no_dino_best_prefers_two_neighbour_consensus():
    target = _item(
        best=None,
        candidates=[
            _candidate("a", 0.60, 0.90),
            _candidate("n", 0.50, 0.40),
        ],
        photo_id="PH_target",
    )
    left = _item(best="n", photo_id="PH_left")
    right = _item(best="n", photo_id="PH_right")

    result = hybrid_one([left, target, right], 1)

    assert result["hybrid_final_id"] == "n"
    assert result["hybrid_changed"] is True


def test_plate_series_corrects_confident_outlier():
    """Серия по табличке исправляет выброс даже при уверенном margin."""

    target = _item(
        best="a",
        margin=0.03,
        series_fp="s",
        plate="2683",
        candidates=[
            _candidate("a", 0.90, 0.99),
            _candidate("s", 0.80, 0.70),
        ],
    )

    result = hybrid_one([target], 0)

    assert result["hybrid_final_id"] == "s"
    assert result["hybrid_changed"] is True


def test_without_plate_confident_verdict_is_kept():
    target = _item(
        best="a",
        margin=0.03,
        series_fp="s",
        candidates=[
            _candidate("a", 0.90, 0.99),
            _candidate("s", 0.80, 0.70),
        ],
    )

    result = hybrid_one([target], 0)

    assert result["hybrid_final_id"] == "a"


def test_unique_plate_address_wins_over_confident_verdict():
    """Номер однозначен и адрес за ним закреплён: приоритет за номером."""

    target = _item(
        best="a",
        margin=0.03,
        plate="2683",
        plate_addresses=(201,),
        plate_fingerprints=("s",),
        candidates=[
            _candidate("a", 0.90, 0.99),
            _candidate("s", 0.80, 0.70),
        ],
    )

    result = hybrid_one([target], 0)

    assert result["hybrid_final_id"] == "s"
    assert result["hybrid_changed"] is True


def test_shared_plate_constrains_to_plate_owners():
    """Общий номер (две стороны) ограничивает выбор владельцами номера."""

    target = _item(
        best="a",
        margin=0.03,
        plate="8071",
        plate_addresses=(174, 175),
        plate_fingerprints=("s", "t"),
        candidates=[
            _candidate("a", 0.90, 0.99),
            _candidate("s", 0.80, 0.70),
        ],
    )

    result = hybrid_one([target], 0)

    assert result["hybrid_final_id"] == "s"
    assert result["hybrid_changed"] is True


def test_unique_plate_without_any_address_fingerprint_keeps_the_verdict():
    target = _item(
        best="a",
        margin=0.03,
        plate="2683",
        plate_addresses=(201,),
        plate_fingerprints=(),
    )

    result = hybrid_one([target], 0)

    assert result["hybrid_final_id"] == "a"


def test_unique_plate_address_wins_even_without_its_candidate():
    """Номер важнее сходства: адрес номера берётся, даже если DINO его не дал."""

    target = _item(
        best="a",
        margin=0.03,
        plate="6217",
        plate_addresses=(189,),
        plate_fingerprints=("17_v33",),
    )

    result = hybrid_one([target], 0)

    assert result["hybrid_final_id"] == "17_v33"
    assert result["hybrid_changed"] is True


# ---------------------------------------------------------------------------
# Правило почти-равного отрыва: no plate + tiny margin → check ±3 neighbours
# for candidate2.
# ---------------------------------------------------------------------------

def _filler(photo_id, best="x", offset=None):
    return _item(best=best, photo_id=photo_id)


def _cluster(candidate1_score=0.90, candidate2_score=0.895, margin=0.005, plate=None, left=None, right=None):
    target = _item(
        best="c1",
        photo_id="PH_target",
        candidates=[
            _candidate("c1", candidate1_score, 0.9),
            _candidate("c2", candidate2_score, 0.9),
        ],
        margin=margin,
        plate=plate,
    )
    k = 3
    left_items = left if left is not None else [_filler(f"PH_left_{i}") for i in range(k)]
    right_items = right if right is not None else [_filler(f"PH_right_{i}") for i in range(k)]
    return [*left_items, target, *right_items], len(left_items)


def test_small_margin_no_plate_checks_neighbors_for_candidate2_right():
    items, index = _cluster(right=[_item(best="c2", photo_id=f"PH_r{i}") for i in range(3)])
    result = hybrid_one(items, index)
    assert result["hybrid_final_id"] == "c2"
    assert "margin_small_candidate2" in (result.get("hybrid_neighbors") or "")


def test_small_margin_no_plate_checks_neighbors_for_candidate2_left():
    items, index = _cluster(left=[_item(best="c2", photo_id=f"PH_l{i}") for i in range(3)])
    result = hybrid_one(items, index)
    assert result["hybrid_final_id"] == "c2"
    assert "margin_small_candidate2" in (result.get("hybrid_neighbors") or "")


def test_small_margin_no_plate_neighbor_check_not_applied_without_candidate2_match():
    items, index = _cluster()
    result = hybrid_one(items, index)
    assert "margin_small_candidate2" not in (result.get("hybrid_neighbors") or "")


def test_small_margin_neighbor_with_plate_not_supporting_candidate2_is_skipped():
    """Сосед с №7925 (владельцы 08/23) не «голосует» за candidate2=35:
    его номер уже указывает на другой адрес — правило соседей не срабатывает."""

    items, index = _cluster(
        right=[
            _item(
                best="c2",
                photo_id=f"PH_r{i}",
                plate="7925",
                plate_addresses=(196, 197),
                plate_fingerprints=("08_v33", "23_v3"),
            )
            for i in range(3)
        ],
    )
    result = hybrid_one(items, index)
    assert "margin_small_candidate2" not in (result.get("hybrid_neighbors") or "")


def test_small_margin_neighbor_with_plate_owning_candidate2_supports():
    """Сосед с номером, владелец которого и есть candidate2, — поддержка."""

    items, index = _cluster(
        right=[
            _item(
                best="c2",
                photo_id=f"PH_r{i}",
                plate="7925",
                plate_addresses=(196, 197),
                plate_fingerprints=("c2",),
            )
            for i in range(3)
        ],
    )
    result = hybrid_one(items, index)
    assert result["hybrid_final_id"] == "c2"
    assert "margin_small_candidate2" in (result.get("hybrid_neighbors") or "")


def test_small_margin_no_plate_neighbor_check_not_applied_when_plate_number():
    items, index = _cluster(
        plate="6440",
        right=[_item(best="c2", photo_id=f"PH_r{i}") for i in range(3)],
    )
    result = hybrid_one(items, index)
    assert "margin_small_candidate2" not in (result.get("hybrid_neighbors") or "")


def test_small_margin_no_plate_neighbor_check_not_applied_when_margin_not_tiny():
    items, index = _cluster(
        margin=0.05,
        right=[_item(best="c2", photo_id=f"PH_r{i}") for i in range(3)],
    )
    result = hybrid_one(items, index)
    assert "margin_small_candidate2" not in (result.get("hybrid_neighbors") or "")


def test_small_margin_no_plate_checks_only_three_neighbors_per_side():
    # 4th matching neighbour on the right is outside k=3; but inside series
    # voting window ±10 it may still matter; assert our rule doesn't *require*
    # it, not that it can't fire. We only verify k boundary by removing series
    # confusion with all-other fillers. 
    items, index = _cluster(right=[_item(best="x", photo_id=f"PH_r{i}") for i in range(3)] + [_item(best="c2", photo_id="PH_r4")])
    result = hybrid_one(items, index)
    # series/consensus may still decide; just check rule's recorded side info
    # absent => our targeted rule didn't fire. 
    neighbors_dump = result.get("hybrid_neighbors") or ""
    assert "margin_small_candidate2" not in neighbors_dump

def test_very_small_margin_in_thousandths_with_plate_and_matching_candidate():
    """margin < 0.001: number + candidates verify; plate-owner wins."""
    target = _item(
        best="c1",
        photo_id="PH_target",
        candidates=[
            _candidate("c1", 0.9076, 0.9),
            _candidate("c2", 0.9072, 0.9),
            _candidate("c3", 0.9023, 0.9),
            _candidate("c4", 0.8995, 0.9),
            _candidate("c5", 0.8985, 0.9),
            _candidate("34_v33", 0.8983, 0.9),
        ],
        margin=0.0004,
        plate="6440",
        plate_addresses=(225,),
        plate_fingerprints=("34_v33",),
    )
    result = hybrid_one([target], 0)
    assert result["hybrid_final_id"] == "34_v33"


def test_very_small_margin_in_thousandths_no_plate_matching_candidate2():
    """margin < 0.001 + no number: check k=3 neighbours on both sides for candidate2."""
    items, index = _cluster(
        margin=0.0004,
        right=[_item(best="c2", photo_id=f"PH_r{i}") for i in range(3)],
    )
    result = hybrid_one(items, index)
    assert result["hybrid_final_id"] == "c2"
    assert "margin_small_candidate2" in (result.get("hybrid_neighbors") or "")


def _timed_item(
    *,
    photo_id: str,
    seconds: int,
    best: str | None,
    margin: float = LOW_MARGIN,
    candidates: list[dict] | None = None,
    folder: str = "/photos/17.12",
    plate: str | None = None,
):
    base = _item(
        best=best,
        margin=margin,
        candidates=candidates,
        photo_id=photo_id,
        plate=plate,
    )
    return HybridWorkItem(
        **{
            **base.__dict__,
            "taken_at": datetime(2026, 12, 16, 10, 42, 0) + timedelta(seconds=seconds),
            "source_dir": folder,
        }
    )


def test_burst_filter_ignores_neighbor_from_other_time_burst():
    """Сосед из другого burst-а (разрыв > 10 с) не голосует и не даёт left/right."""
    target = _timed_item(
        photo_id="PH_target",
        seconds=18,
        best="a",
        margin=LOW_MARGIN,
        candidates=[_candidate("a", 0.90, 0.99), _candidate("n", 0.80, 0.70)],
    )
    # Тот же момент съёмки, но это «другой» сосед только если в пределах burst;
    # здесь правый сосед далеко по времени (50 сек) — его игнорируем.
    far_right = _timed_item(photo_id="PH_far", seconds=68, best="n", margin=0.02)
    left = _timed_item(photo_id="PH_left", seconds=18, best="n", margin=0.02)

    result = hybrid_one([left, target, far_right], 1)

    neighbors = json.loads(result["hybrid_neighbors"])
    assert neighbors.get("right") is None
    assert neighbors.get("left") == "n"
    # Далёкий сосед не должен участвовать в выборе.
    assert result["hybrid_final_id"] == "n"


def test_burst_filter_ignores_neighbor_from_other_folder():
    target = _timed_item(
        photo_id="PH_target",
        seconds=0,
        best="a",
        margin=0.03,
        candidates=[_candidate("a", 0.90, 0.80), _candidate("b", 0.89, 0.95)],
        folder="/photos/28,12",
    )
    same_time_other_folder = _timed_item(
        photo_id="PH_other",
        seconds=0,
        best="b",
        margin=0.02,
        folder="/photos/17.12",
    )

    result = hybrid_one([same_time_other_folder, target], 1)

    neighbors = json.loads(result["hybrid_neighbors"])
    assert "left" not in neighbors
    assert neighbors.get("votes") is None
    assert result["hybrid_final_id"] == "a"


def test_single_agreed_burst_neighbor_beats_best_image_when_no_plate():
    """Кейс 9456: один сосед в том же burst-е согласен, номера нет — берём соседа."""
    target = _timed_item(
        photo_id="PH_9456",
        seconds=18,
        best="18_v33",
        margin=0.003,  # ниже BEST_IMAGE_MARGIN
        candidates=[
            _candidate("18_v33", 0.910, 0.80),
            _candidate("01_v33", 0.907, 0.99),
        ],
    )
    same_burst_neighbor = _timed_item(
        photo_id="PH_9455",
        seconds=18,
        best="18_v33",
        margin=0.006,
    )

    result = hybrid_one([same_burst_neighbor, target], 1)

    assert result["hybrid_final_id"] == "18_v33"
    assert result["hybrid_changed"] is False
    neighbors = json.loads(result["hybrid_neighbors"])
    assert neighbors["votes"] == {"18_v33": 1}


def test_without_plate_confident_verdict_survives_series_after_gap():
    """После разрыва серии (series_fp=None) уверенный вердикт не перетирается."""

    target = _item(
        best="31_v33",
        margin=0.03,
        series_fp=None,
        candidates=[
            _candidate("31_v33", 0.94, 0.99),
            _candidate("07_v34", 0.91, 0.70),
        ],
    )

    result = hybrid_one([target], 0)

    assert result["hybrid_final_id"] == "31_v33"
    assert result["hybrid_changed"] is False

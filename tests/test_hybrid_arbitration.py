"""Этап «Арбитраж»: финальный вердикт по номеру + Гибрид + серии."""

from __future__ import annotations

from app.hybrid.arbitration import arbitrate_final
from app.hybrid.database import HybridWorkItem


def _candidate(fingerprint_id: str, score: float) -> dict:
    return {"id": fingerprint_id, "score": score, "best_image_score": score}


def _item(
    *,
    best: str | None = "a",
    photo_id: str = "PH_1",
    series_fp: str | None = None,
    plate_number: str | None = None,
    plate_addresses: tuple[int, ...] = (),
    plate_fingerprints: tuple[str, ...] = (),
    candidates: list[dict] | None = None,
) -> HybridWorkItem:
    return HybridWorkItem(
        photo_id=photo_id,
        dino_run_id=1,
        dino_best_id=best,
        dino_score=0.9 if best else None,
        dino_second_score=0.89 if best else None,
        dino_margin=0.05 if best else None,
        dino_confidence="HIGH" if best else None,
        dino_status="DONE" if best else None,
        candidates=(
            [
                _candidate("a", 0.90),
                _candidate("b", 0.88),
                _candidate("c", 0.85),
            ]
            if candidates is None
            else candidates
        ),
        series_fp=series_fp,
        plate_number=plate_number,
        plate_address_ids=plate_addresses,
        plate_address_fingerprints=plate_fingerprints,
    )


def test_plate_confirmed_by_owner_keeps_hybrid_final():
    item = _item(best="a", plate_number="8310", plate_addresses=(144,), plate_fingerprints=("51_v35", "51_v33"))

    verdict = arbitrate_final(item, "51_v35")

    assert verdict["source"] == "plate"
    assert verdict["final_fingerprint_id"] == "51_v35"
    assert verdict["changed"] is False
    assert verdict["final_plate_number"] == "8310"


def test_plate_overrides_hybrid_final_when_owner_disagrees():
    # Номер закреплён за владельцами «f1/f2», а Гибрид выбрал чужой слепок.
    item = _item(
        best="neighbor",
        plate_number="8031",
        plate_addresses=(147,),
        plate_fingerprints=("8071",),
        candidates=[
            {"id": "neighbor", "score": 0.92, "best_image_score": 0.95},
            {"id": "8071", "score": 0.88, "best_image_score": 0.90},
        ],
    )

    verdict = arbitrate_final(item, "neighbor")

    assert verdict["source"] == "plate"
    assert verdict["final_fingerprint_id"] == "8071"
    assert verdict["changed"] is True
    assert verdict["final_plate_number"] == "8031"


def test_no_plate_falls_back_to_hybrid_verdict():
    item = _item(best="a")

    verdict = arbitrate_final(item, "a")

    assert verdict["source"] == "hybrid"
    assert verdict["final_fingerprint_id"] == "a"
    assert verdict["changed"] is False
    assert verdict["final_plate_number"] is None


def test_no_plate_without_series_keeps_hybrid_final():
    item = _item(best="a", series_fp=None)

    verdict = arbitrate_final(item, "a")

    assert verdict["source"] == "hybrid"
    assert verdict["final_fingerprint_id"] == "a"
    assert verdict["changed"] is False


def test_no_plate_confirmed_by_series_overrides_hybrid():
    item = _item(best="a", series_fp="series_fp_1")

    verdict = arbitrate_final(item, "a")

    assert verdict["source"] == "series"
    assert verdict["final_fingerprint_id"] == "series_fp_1"
    assert verdict["changed"] is True


def test_unknown_plate_owner_falls_back_to_hybrid():
    item = _item(best="a", plate_number="9999")

    verdict = arbitrate_final(item, "a")

    assert verdict["source"] == "hybrid"
    assert verdict["final_fingerprint_id"] == "a"
    assert verdict["changed"] is False


# ---------------------------------------------------------------------------
# Серийные проверки арбитража (номер + соседи; серия адресов Гибрида)
# ---------------------------------------------------------------------------

from datetime import datetime, timedelta  # noqa: E402

from dataclasses import replace  # noqa: E402

from app.hybrid.arbitration import series_diagnostic  # noqa: E402


def _series_item(
    photo_id: str,
    offset_seconds: int,
    *,
    plate_number: str | None = None,
    plate_addresses: tuple[int, ...] = (),
    source_dir: str = "/shots/series",
) -> HybridWorkItem:
    item = _item(
        photo_id=photo_id,
        plate_number=plate_number,
        plate_addresses=plate_addresses,
    )
    return replace(
        item,
        taken_at=datetime(2026, 12, 4, 14, 0, 0) + timedelta(seconds=offset_seconds),
        source_dir=source_dir,
        previous_final_id=None,
        series_fp=None,
        plate_address_fingerprints=(),
    )


def test_series_diagnostic_clean_series_and_plate_fit():
    items = [
        _series_item("PH_1", 0, plate_number="6440", plate_addresses=(225,)),
        _series_item("PH_2", 1, plate_number="6440", plate_addresses=(225,)),
        _series_item("PH_3", 2, plate_number="6440", plate_addresses=(225,)),
        _series_item("PH_4", 3, plate_number="6440", plate_addresses=(225,)),
    ]
    finals = {item.photo_id: "34_v33" for item in items}

    diagnostic = series_diagnostic(items, finals)

    for photo_id in finals:
        verdict = diagnostic[photo_id]
        assert verdict["series_fp"] == "34_v33"
        assert verdict["hybrid_series_match"] is True
        assert verdict["series_clean"] is True
        assert verdict["plate_series_fit"] is True
        assert verdict["plate_series_checked"] is True
        assert verdict["plate_series_conflict"] is False
        assert verdict["plate_series_number"] == "6440"


def test_series_diagnostic_detects_hybrid_outlier():
    items = [_series_item(f"PH_{n}", n) for n in range(4)]
    finals = {"PH_0": "34_v33", "PH_1": "34_v33", "PH_2": "34_v33", "PH_3": "95_v33"}

    diagnostic = series_diagnostic(items, finals)

    assert diagnostic["PH_3"]["hybrid_series_match"] is False
    assert diagnostic["PH_3"]["series_clean"] is False
    assert diagnostic["PH_3"]["series_fp"] == "34_v33"
    assert diagnostic["PH_0"]["hybrid_series_match"] is True
    assert diagnostic["PH_3"]["series_clean"] is False


def test_series_diagnostic_detects_plate_conflict_in_stable_series():
    items = [
        _series_item("PH_1", 0, plate_number="6440", plate_addresses=(225,)),
        _series_item("PH_2", 1, plate_number="6440", plate_addresses=(225,)),
        _series_item("PH_3", 2, plate_number="6440", plate_addresses=(225,)),
        _series_item("PH_4", 3, plate_number="9999", plate_addresses=(147,)),
    ]
    finals = {item.photo_id: "34_v33" for item in items}

    diagnostic = series_diagnostic(items, finals)

    assert diagnostic["PH_4"]["plate_series_fit"] is False
    assert diagnostic["PH_4"]["plate_series_conflict"] is True
    assert diagnostic["PH_1"]["plate_series_fit"] is True
    assert diagnostic["PH_1"]["plate_series_conflict"] is False

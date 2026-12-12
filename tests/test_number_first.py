"""Number-first planning: number-resolved photos skip DINO."""

from __future__ import annotations

from datetime import datetime

from app.hybrid import number_first


def _patch(
    monkeypatch,
    *,
    numbers,
    fingerprints,
    finals=None,
    overrides=(),
    screen_fps=(),
    screen_addresses=(),
    plate_number="8461",
):
    monkeypatch.setattr(
        number_first,
        "_address_maps",
        lambda: (numbers, fingerprints),
    )
    monkeypatch.setattr(
        number_first,
        "_photos",
        lambda ids: [
            {
                "photo_id": photo_id,
                "source_path": f"/photos/{photo_id}.jpg",
                "taken_at": datetime(2026, 12, 1, 12, 0, 0),
                "plate_number": plate_number,
            }
            for photo_id in ids
        ],
    )
    monkeypatch.setattr(
        number_first, "_latest_finals", lambda ids: dict(finals or {})
    )
    monkeypatch.setattr(
        number_first, "_screen_fingerprints", lambda: set(screen_fps)
    )
    monkeypatch.setattr(
        number_first, "_screen_address_ids", lambda: set(screen_addresses)
    )
    monkeypatch.setattr(
        number_first, "_existing_overrides", lambda ids: set(overrides)
    )
    # The series stage is exercised by its own tests; here the raw number is
    # what matters, so keep the correction map empty.
    monkeypatch.setattr(
        number_first, "plate_series_corrections", lambda items, known_plates=None: {}
    )


def test_single_owner_number_skips_dino(monkeypatch):
    _patch(
        monkeypatch,
        numbers={"8461": {176}},
        fingerprints={176: ["fp176"]},
        plate_number="8461",
    )

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["skip"] == 1
    assert plan.dino_ids == []
    assert plan.assignments == {"PH_1": 176}
    assert plan.numbers == {"PH_1": "8461"}


def test_shared_number_still_needs_dino(monkeypatch):
    _patch(monkeypatch, numbers={"1717": {179, 180}}, fingerprints={179: ["a"], 180: ["b"]}, plate_number="1717")

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["filtered_2"] == 1
    assert plan.dino_ids == ["PH_1"]
    assert plan.assignments == {}


def test_screen_final_blocks_non_screen_owner(monkeypatch):
    """A screen-final photo must not be pulled into a non-screen owner."""

    _patch(
        monkeypatch,
        numbers={"7655": {2179}},
        fingerprints={2179: ["fp"]},
        plate_number="7655",
        finals={"PH_1": "screen_fp"},
        screen_fps={"screen_fp"},
        screen_addresses={999},  # owner 2179 is NOT a screen
    )

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["skip"] == 1
    assert plan.dino_ids == ["PH_1"]
    assert plan.assignments == {}


def test_screen_final_allows_same_class_screen_owner(monkeypatch):
    """Screen photo + screen owner by number is safe to skip."""

    _patch(
        monkeypatch,
        numbers={"8461": {176}},
        fingerprints={176: ["fp176"]},
        plate_number="8461",
        finals={"PH_1": "screen_fp"},
        screen_fps={"screen_fp"},
        screen_addresses={176},
    )

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["skip"] == 1
    assert plan.dino_ids == []
    assert plan.assignments == {"PH_1": 176}


def test_existing_override_skips_dino_without_rewrite(monkeypatch):
    _patch(
        monkeypatch,
        numbers={"8461": {176}},
        fingerprints={176: ["fp176"]},
        overrides={"PH_1"},
    )

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["skip"] == 1
    assert plan.dino_ids == []
    assert plan.assignments == {}


def test_number_without_fingerprints_needs_dino(monkeypatch):
    # Новая логика: единственный владелец по номеру решает без слепка —
    # DINO не нужен (слепка, с чем сравнивать, нет).
    _patch(monkeypatch, numbers={"4138": {2127}}, fingerprints={}, plate_number="4138")

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["zero_fp"] == 1
    assert plan.dino_ids == []
    assert plan.assignments == {"PH_1": 2127}
    assert plan.numbers == {"PH_1": "4138"}


def test_number_without_fingerprints_screen_guard_still_blocks(monkeypatch):
    # Экранный финал + единственный владелец-не-экран без слепков: номер
    # не уводит экранное фото в не-экран — DINO всё равно нужен.
    _patch(
        monkeypatch,
        numbers={"5251": {2100}},
        fingerprints={},
        plate_number="5251",
        finals={"PH_1": "09_v33"},
        screen_fps={"09_v33"},
        screen_addresses={234},
    )

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["zero_fp"] == 1
    assert plan.dino_ids == ["PH_1"]
    assert plan.assignments == {}


def test_number_without_fingerprints_screen_owner_assigns(monkeypatch):
    # Малиновского 76 (экраны, слепков нет): единственный владелец-экран
    # по номеру 5251 получает фото без DINO, хотя финал — чужой экран.
    _patch(
        monkeypatch,
        numbers={"5251": {234}},
        fingerprints={},
        plate_number="5251",
        finals={"PH_1": "09_v33"},
        screen_fps={"09_v33"},
        screen_addresses={234},
    )

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["zero_fp"] == 1
    assert plan.dino_ids == []
    assert plan.assignments == {"PH_1": 234}

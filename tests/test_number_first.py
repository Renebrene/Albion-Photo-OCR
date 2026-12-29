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
    monkeypatch.setattr(number_first, "_neighbor_items", lambda photos: [])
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
        number_first, "_existing_overrides", lambda ids: dict(overrides or {})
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
        overrides={"PH_1": {"address_id": 999, "source": "manual"}},
    )

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["skip"] == 1
    assert plan.dino_ids == []
    # Ручную правку не перезаписываем.
    assert plan.assignments == {}


def test_stale_numbering_override_is_rebound_to_number_owner(monkeypatch):
    _patch(
        monkeypatch,
        numbers={"9001": {210}},
        fingerprints={210: ["fp210"]},
        overrides={"PH_1": {"address_id": 176, "source": "numbering"}},
        plate_number="9001",
    )

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["skip"] == 1
    assert plan.dino_ids == []
    assert plan.assignments == {"PH_1": 210}
    assert plan.numbers == {"PH_1": "9001"}


def test_consistent_numbering_override_skips_without_rewrite(monkeypatch):
    _patch(
        monkeypatch,
        numbers={"8461": {176}},
        fingerprints={176: ["fp176"]},
        overrides={"PH_1": {"address_id": 176, "source": "numbering"}},
    )

    plan = number_first.build_plan(["PH_1"])

    assert plan.modes["skip"] == 1
    assert plan.dino_ids == []
    assert plan.assignments == {}


def test_apply_overrides_rebinds_only_numbering_rows(monkeypatch):
    executed = []

    class _Cursor:
        rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            executed.append((" ".join(str(sql).split()), params))

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return _Cursor()

    monkeypatch.setattr(number_first, "get_connection", lambda: _Conn())

    plan = number_first.NumberFirstPlan(
        assignments={"PH_1": 210},
        numbers={"PH_1": "9001"},
    )

    assert number_first.apply_overrides(plan) == 1

    sql, params = executed[0]
    assert "ON CONFLICT (photo_id) DO UPDATE" in sql
    assert "WHERE o.source = 'numbering'" in sql
    assert "ON CONFLICT (photo_id) DO NOTHING" not in sql
    assert params == (["PH_1"], [210], ["9001"])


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


def test_length_no_plate_gets_number_from_database_neighbors(monkeypatch):
    """Кадр с потерянным номером получает номер серии из соседей в БД.

    В выборке прогона может быть только проблемный кадр: пронумерованные
    соседи уже пропущены number-first. ``_neighbor_items`` подтягивает их по
    папке/дате, ``plate_series_corrections`` переносит номер, а build_plan
    выбирает владельца номера.
    """

    monkeypatch.setattr(
        number_first,
        "_address_maps",
        lambda: ({"9601": {207}}, {207: ["19_v33"]}),
    )
    monkeypatch.setattr(
        number_first,
        "_photos",
        lambda ids: [
            {
                "photo_id": "PH_problem",
                "source_path": "/photos/selmash/img_2.jpg",
                "filename": "Сельмаш 20 (2).JPG",
                "taken_at": datetime(2026, 12, 24, 11, 50, 30),
                "plate_number": None,
            }
        ],
    )
    monkeypatch.setattr(
        number_first,
        "_neighbor_items",
        lambda photos: [
            {
                "photo_id": f"PH_n{i}",
                "source_path": f"/photos/selmash/img_{i}.jpg",
                "filename": f"Сельмаш 20 ({i}).JPG",
                "taken_at": datetime(2026, 12, 24, 11, 50, 0),
                "plate_number": "9601",
            }
            for i in range(1, 5)
        ],
    )
    monkeypatch.setattr(number_first, "_latest_finals", lambda ids: {})
    monkeypatch.setattr(number_first, "_screen_fingerprints", lambda: set())
    monkeypatch.setattr(number_first, "_screen_address_ids", lambda: set())
    monkeypatch.setattr(number_first, "_existing_overrides", lambda ids: {})

    plan = number_first.build_plan(["PH_problem"])

    assert plan.modes["skip"] == 1
    assert plan.numbers == {"PH_problem": "9601"}
    assert plan.assignments == {"PH_problem": 207}
    assert plan.dino_ids == []


def test_latest_finals_prefers_raw_hybrid_verdict(monkeypatch):
    """Ранние источники читают COALESCE(hybrid_verdict_id, hybrid_final_id)."""

    executed = []

    class _Cursor:
        def execute(self, sql, params=None):
            executed.append(" ".join(str(sql).split()))

        def fetchall(self):
            return [("PH_1", "03_v34")]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(number_first, "get_connection", lambda: _Conn())

    assert number_first._latest_finals(["PH_1"]) == {"PH_1": "03_v34"}
    assert "COALESCE(hybrid_verdict_id, hybrid_final_id)" in executed[0]

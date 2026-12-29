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


def test_arbitrate_final_prefers_series_over_unresolved_plate():
    item = _item(
        best="65_v33",
        plate_number="123456",
        plate_addresses=(),
        plate_fingerprints=(),
        series_fp="83_v33",
        candidates=[_candidate("83_v33", 0.90), _candidate("65_v33", 0.88)],
    )

    verdict = arbitrate_final(item, "65_v33")

    assert verdict["source"] == "series"
    assert verdict["final_fingerprint_id"] == "83_v33"
    assert verdict["changed"] is True


def test_force_plate_choice_picks_best_owner_for_disputed():
    # Режим C: спорный вердикт уточняется по номеру — лучший слепок ВЛАДЕЛЬЦЕВ
    # номера, даже если гибрид уже выбрал сторону внутри них.
    item = _item(
        best="a",
        plate_number="8310",
        plate_addresses=(144, 145),
        plate_fingerprints=("a", "b"),
        candidates=[_candidate("a", 0.80), _candidate("b", 0.95)],
    )

    verdict = arbitrate_final(item, "a", force_plate_choice=True)

    assert verdict["source"] == "plate"
    assert verdict["final_fingerprint_id"] == "b"
    assert verdict["changed"] is True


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


def test_series_diagnostic_plate_series_final_majority():
    """Мажоритарный финал кадров номера серии — fallback для кадров без номера."""

    items = [
        _series_item("PH_1", 0, plate_number="7925", plate_addresses=(196, 197)),
        _series_item("PH_2", 1, plate_number="7925", plate_addresses=(196, 197)),
        _series_item("PH_3", 2, plate_number="7925", plate_addresses=(196, 197)),
        _series_item("PH_4", 3, plate_number="7925", plate_addresses=(196, 197)),
    ]
    finals = {
        "PH_1": "23_v3",
        "PH_2": "23_v3",
        "PH_3": "23_v3",
        "PH_4": "08_v33",
    }

    diagnostic = series_diagnostic(items, finals)

    assert diagnostic["PH_1"]["plate_series_checked"] is True
    assert diagnostic["PH_1"]["plate_series_number"] == "7925"
    assert diagnostic["PH_1"]["plate_series_final"] == "23_v3"


def test_series_plate_decision_uses_series_final_without_owner_candidates():
    """DINO не показал слепков владельцев: решает финал серии кадров номера.

    Кадр 008 серии «нагибина_19_Б»: среди 15 кандидатов нет ни 08_v33, ни
    23_v3, но серия кадров №7925 дала финал 23_v3 → адрес серии.
    """

    from app.hybrid.arbitration import _series_plate_decision

    item = _item(
        plate_number=None,
        candidates=[_candidate("89_v33", 0.85), _candidate("35_v34", 0.89)],
    )
    verdict = {"source": "hybrid", "final_fingerprint_id": "35_v34"}
    diag = {
        "plate_series_checked": True,
        "plate_series_number": "7925",
        "plate_series_final": "23_v3",
    }
    owners = {"7925": ["08_v33", "23_v3"]}

    decision = _series_plate_decision(item, verdict, diag, owners)

    assert decision is not None
    assert decision["final_fingerprint_id"] == "23_v3"
    assert decision["source"] == "series_plate"
    assert decision["changed"] is True


def test_series_plate_decision_ignores_series_final_outside_owners():
    from app.hybrid.arbitration import _series_plate_decision

    item = _item(plate_number=None, candidates=[_candidate("89_v33", 0.85)])
    verdict = {"source": "hybrid", "final_fingerprint_id": "89_v33"}
    diag = {
        "plate_series_checked": True,
        "plate_series_number": "7925",
        "plate_series_final": "35_v34",  # не владелец номера — не берём
    }
    owners = {"7925": ["08_v33", "23_v3"]}

    assert _series_plate_decision(item, verdict, diag, owners) is None


def test_series_plate_decision_fixes_plate_frame_without_owner_scores():
    """Кадр с номером, финал которого DINO не оценил (кадр 004 серии
    «нагибина_19_Б»): общий номер两侧, среди кандидатов нет слепков
    владельцев — серия кадров номера решает за 23_v3 (Нагибина 19 Б)."""

    from app.hybrid.arbitration import _series_plate_decision

    item = _item(
        plate_number="7925",
        plate_addresses=(196, 197),
        plate_fingerprints=("08_v33", "23_v3"),
        candidates=[_candidate("35_v34", 0.90), _candidate("06_v34", 0.89)],
    )
    verdict = {
        "source": "plate",
        "final_fingerprint_id": "08_v33",  # не среди кандидатов DINO
    }
    diag = {
        "plate_series_checked": True,
        "plate_series_number": "7925",
        "plate_series_final": "23_v3",
    }
    owners = {"7925": ["08_v33", "23_v3"]}

    decision = _series_plate_decision(item, verdict, diag, owners)

    assert decision is not None
    assert decision["final_fingerprint_id"] == "23_v3"
    assert decision["source"] == "series_plate"
    assert decision["changed"] is True


def test_series_plate_decision_keeps_plate_frame_scored_by_dino():
    """Если DINO оценил слепок владельцев и выбрал его — серия не вмешивается."""

    from app.hybrid.arbitration import _series_plate_decision

    item = _item(
        plate_number="7925",
        plate_addresses=(196, 197),
        plate_fingerprints=("08_v33", "23_v3"),
        candidates=[
            _candidate("08_v33", 0.90),
            _candidate("23_v3", 0.80),
            _candidate("35_v34", 0.79),
        ],
    )
    verdict = {"source": "plate", "final_fingerprint_id": "08_v33"}
    diag = {
        "plate_series_checked": True,
        "plate_series_number": "7925",
        "plate_series_final": "23_v3",
    }
    owners = {"7925": ["08_v33", "23_v3"]}

    assert _series_plate_decision(item, verdict, diag, owners) is None


def test_run_arbitration_without_id_finds_latest_done_run(monkeypatch):
    """Кнопка с пустым `hybrid_run_id` не падает на запросе последнего run."""

    import app.api.routes as routes
    from app.api.schemas import ArbitrationRunRequest
    from app.hybrid import arbitration as arbitration_module
    from app.ingest import database as database_module

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, params=None):
            assert "hybrid_runs" in sql
            assert "status = 'DONE'" in sql

        def fetchone(self):
            return (41,)

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def cursor(self):
            return Cursor()

    called = {}

    def fake_arbitrate(run_id: int, **kwargs):
        called["run_id"] = run_id
        called["dry_run"] = kwargs.get("dry_run")
        return {"decided": 0, "changed": 0, "sources": {}}

    monkeypatch.setattr(database_module, "get_connection", lambda: Connection())
    monkeypatch.setattr(arbitration_module, "arbitrate_run", fake_arbitrate)

    result = routes.run_arbitration(ArbitrationRunRequest())

    assert called["run_id"] == 41
    assert result["hybrid_run_id"] == 41
    assert result["decided"] == 0


def test_shared_number_on_two_non_screen_sides_without_fingerprints_prefers_side_a():
    from app.hybrid.arbitration import _preferred_side_a_address_id

    class Cursor:
        def execute(self, sql, params=None):
            assert "panel_group" in sql
            assert "scope" in sql
            assert params == ([1, 2],)

        def fetchall(self):
            return [
                (1, "Конструкция, B*"),
                (2, "Конструкция, A"),
            ]

    assert _preferred_side_a_address_id(Cursor(), [1, 2]) == 2
    assert _preferred_side_a_address_id(Cursor(), [1]) is None


def test_arbitrate_run_shared_two_side_number_without_fingerprints_inserts_side_a(monkeypatch):
    from app.billboard import ocr_config
    from app.hybrid import arbitration as arbitration_module

    # Не зависим от живой настройки «Нумерации»: включаем её для всех адресов.
    monkeypatch.setattr(
        ocr_config,
        "resolve_settings",
        lambda: {"numbering_only_enabled": True, "numbering_only_address_ids": []},
    )

    class Cursor:
        def __init__(self):
            self.executed = []
            self.rowcount = 1
            self._fetch_mode = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, params=None):
            self.executed.append((sql, params))
            if "SELECT photo_id, hybrid_final_id" in sql:
                self._fetch_mode = "finals"
            self.rowcount = 1

        def fetchall(self):
            return [] if self._fetch_mode == "finals" else []

    class Connection:
        def __init__(self, cur):
            self.cur = cur

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def cursor(self):
            return self.cur

    cur = Cursor()
    item = _item(
        photo_id="PH_shared",
        plate_number="7391",
        plate_addresses=(10, 11),
        plate_fingerprints=(),
    )

    monkeypatch.setattr(arbitration_module, "get_run_items", lambda _run_id: [item])
    monkeypatch.setattr(arbitration_module, "get_connection", lambda: Connection(cur))
    monkeypatch.setattr(arbitration_module, "series_diagnostic", lambda _items, _finals: {})
    monkeypatch.setattr(
        arbitration_module,
        "arbitrate_final",
        lambda _item, _final, **_kwargs: {
            "photo_id": "PH_shared",
            "final_fingerprint_id": "a",
            "source": "hybrid",
            "changed": False,
        },
    )
    monkeypatch.setattr(arbitration_module, "_preferred_side_a_address_id", lambda _cur, _ids: 10)

    result = arbitration_module.arbitrate_run(77)

    inserts = [
        (sql, params)
        for sql, params in cur.executed
        if "INSERT INTO public.photo_address_overrides" in sql
    ]
    assert len(inserts) == 1
    sql, params = inserts[0]
    assert params == ("PH_shared", 10, "7391")
    assert "source='numbering'" in sql.replace("'numbering'", "'numbering'") or "'numbering'" in sql
    assert "VALUES (%s, %s, 'numbering', %s)" in sql
    assert "ON CONFLICT (photo_id) DO UPDATE" in sql
    assert "source = 'numbering'" in sql
    assert result["side_a_fallbacks"] == 1


def test_non_video_screen_number_overrides_disagreeing_fingerprints(monkeypatch):
    from app.billboard import ocr_config
    from app.hybrid import arbitration as arbitration_module

    # Не зависим от живой настройки «Нумерации»: включаем её для всех адресов.
    monkeypatch.setattr(
        ocr_config,
        "resolve_settings",
        lambda: {"numbering_only_enabled": True, "numbering_only_address_ids": []},
    )

    class Cursor:
        def __init__(self):
            self.executed = []
            self.rowcount = 1
            self.fetch_mode = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, params=None):
            self.executed.append((sql, params))
            self.rowcount = 1
            if "SELECT photo_id, hybrid_final_id" in sql:
                self.fetch_mode = "finals"
            elif "FROM public.address_directory" in sql and "format" in sql:
                self.fetch_mode = "non_video_screen"
            else:
                self.fetch_mode = ""

        def fetchall(self):
            if self.fetch_mode == "finals":
                return [("PH_numbered", "86_v33")]
            if self.fetch_mode == "non_video_screen":
                return [(2127,)]
            return []

    class Connection:
        def __init__(self, cur):
            self.cur = cur

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def cursor(self):
            return self.cur

    cur = Cursor()
    item = _item(
        photo_id="PH_numbered",
        best="86_v33",
        plate_number="4138",
        plate_addresses=(2127,),
        plate_fingerprints=("86_v33",),
        series_fp="86_v33",
    )

    monkeypatch.setattr(arbitration_module, "get_run_items", lambda _run_id: [item])
    monkeypatch.setattr(arbitration_module, "get_connection", lambda: Connection(cur))
    monkeypatch.setattr(arbitration_module, "series_diagnostic", lambda _items, _finals: {})

    result = arbitration_module.arbitrate_run(28)

    inserts = [
        (sql, params)
        for sql, params in cur.executed
        if "INSERT INTO public.photo_address_overrides" in sql
    ]
    assert len(inserts) == 1
    sql, params = inserts[0]
    assert params == ("PH_numbered", 2127, "4138")
    assert "VALUES (%s, %s, 'numbering', %s)" in sql
    assert "ON CONFLICT (photo_id) DO UPDATE" in sql
    assert "source = 'numbering'" in sql
    assert result["side_a_fallbacks"] == 1


def test_screen_owner_without_fingerprints_assigned_by_number(monkeypatch):
    # Малиновского 76: владелец-экраны без слепков, номер однозначен —
    # слепок не нужен, фото получает адрес по номеру (numbering override).
    from app.billboard import ocr_config
    from app.hybrid import arbitration as arbitration_module

    monkeypatch.setattr(
        ocr_config,
        "resolve_settings",
        lambda: {"numbering_only_enabled": True, "numbering_only_address_ids": [234]},
    )

    class Cursor:
        def __init__(self):
            self.executed = []
            self.rowcount = 1
            self.fetch_mode = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, params=None):
            self.executed.append((sql, params))
            self.rowcount = 1
            if "SELECT photo_id, hybrid_final_id" in sql:
                self.fetch_mode = "finals"
            elif "FROM public.address_directory" in sql and "format" in sql:
                self.fetch_mode = "non_video_screen"
            else:
                self.fetch_mode = ""

        def fetchall(self):
            if self.fetch_mode == "finals":
                return [("PH_m76", "09_v33")]
            if self.fetch_mode == "non_video_screen":
                return []  # 234 — экраны, не не-видео
            return []

    class Connection:
        def __init__(self, cur):
            self.cur = cur

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def cursor(self):
            return self.cur

    cur = Cursor()
    item = _item(
        photo_id="PH_m76",
        best="09_v33",
        plate_number="5251",
        plate_addresses=(234,),
        plate_fingerprints=(),
        series_fp="09_v33",
    )

    monkeypatch.setattr(arbitration_module, "get_run_items", lambda _run_id: [item])
    monkeypatch.setattr(arbitration_module, "get_connection", lambda: Connection(cur))
    monkeypatch.setattr(arbitration_module, "series_diagnostic", lambda _items, _finals: {})

    result = arbitration_module.arbitrate_run(28)

    inserts = [
        (sql, params)
        for sql, params in cur.executed
        if "INSERT INTO public.photo_address_overrides" in sql
    ]
    assert len(inserts) == 1
    assert inserts[0][1] == ("PH_m76", 234, "5251")
    assert result["side_a_fallbacks"] == 1


def test_number_only_address_id_chooses_single_owner_or_side_a_and_refuses_guessing(monkeypatch):
    from app.hybrid.arbitration import _number_only_address_id

    class SingleCursor:
        def execute(self, sql, params=None):
            raise AssertionError("single owner needs no extra query")

    assert _number_only_address_id(SingleCursor(), [2127]) == 2127

    # 3+ owners: same construction (same base) -> deterministic A1(1).
    class SameBaseCursor:
        def execute(self, sql, params=None):
            self.rows = [
                (1225, '40 Лет Победы пр-кт 154 (в город), A1(3)'),
                (1223, '40 Лет Победы пр-кт 154 (в город), A1(1)'),
                (1224, '40 Лет Победы пр-кт 154 (в город), A1(2)'),
            ]

        def fetchall(self):
            return self.rows

    assert _number_only_address_id(SameBaseCursor(), [1223, 1224, 1225]) == 1223

    # 3+ owners: different constructions/positions -> no guess.
    class DifferentBaseCursor:
        def execute(self, sql, params=None):
            self.rows = [
                (2422, 'Стачки пр-кт 178 - Тружеников пл. (позиция 2 левый), A'),
                (2423, 'Стачки пр-кт 178 - Тружеников пл. (позиция 2 левый), B*'),
                (214, 'Стачки пр-кт 178 - Тружеников пл. (позиция 1 правый), B'),
            ]

        def fetchall(self):
            return self.rows

    assert _number_only_address_id(DifferentBaseCursor(), [214, 2422, 2423]) is None


def test_series_plate_decision_picks_best_owner_candidate():
    """Нет своей таблички: номер серии соседей (8071) решает спор кандидатов."""
    from app.hybrid.arbitration import _series_plate_decision

    item = _item(
        plate_number=None,
        candidates=[
            _candidate("89_v33", 0.852),
            _candidate("30_v33", 0.862),
            _candidate("23_v3", 0.855),
        ],
    )
    verdict = {"source": "hybrid", "final_fingerprint_id": "89_v33"}
    diag = {"plate_series_checked": True, "plate_series_number": "8071"}
    owners = {"8071": ["04_v33", "30_v33"]}

    decision = _series_plate_decision(item, verdict, diag, owners)

    assert decision is not None
    assert decision["final_fingerprint_id"] == "30_v33"
    assert decision["source"] == "series_plate"
    assert decision["changed"] is True


def test_series_plate_decision_skips_own_plate():
    from app.hybrid.arbitration import _series_plate_decision

    item = _item(plate_number="8071", candidates=[_candidate("30_v33", 0.86)])
    verdict = {"source": "plate", "final_fingerprint_id": "30_v33"}
    diag = {"plate_series_checked": True, "plate_series_number": "8071"}

    assert _series_plate_decision(item, verdict, diag, {"8071": ["30_v33"]}) is None


def test_series_plate_decision_skips_unchecked_series():
    from app.hybrid.arbitration import _series_plate_decision

    item = _item(plate_number=None, candidates=[_candidate("30_v33", 0.86)])
    verdict = {"source": "hybrid", "final_fingerprint_id": "89_v33"}
    diag = {"plate_series_checked": False, "plate_series_number": "8071"}

    assert _series_plate_decision(item, verdict, diag, {"8071": ["30_v33"]}) is None


def test_series_plate_decision_skips_when_no_owner_candidate():
    from app.hybrid.arbitration import _series_plate_decision

    item = _item(plate_number=None, candidates=[_candidate("89_v33", 0.85)])
    verdict = {"source": "hybrid", "final_fingerprint_id": "89_v33"}
    diag = {"plate_series_checked": True, "plate_series_number": "8071"}

    assert _series_plate_decision(item, verdict, diag, {"8071": ["30_v33"]}) is None


def test_series_diagnostic_reports_dino_series_majority():
    items = [
        _series_item("PH_1", 0),
        _series_item("PH_2", 1),
        _series_item("PH_3", 2),
    ]
    # give DINO verdicts
    items = [
        replace(items[0], dino_best_id="83_v33"),
        replace(items[1], dino_best_id="83_v33"),
        replace(items[2], dino_best_id="65_v33"),
    ]
    finals = {"PH_1": "83_v33", "PH_2": "83_v33", "PH_3": "65_v33"}

    diagnostic = series_diagnostic(items, finals)

    assert diagnostic["PH_3"]["dino_series_fp"] == "83_v33"
    assert diagnostic["PH_3"]["dino_series_checked"] is True
    assert diagnostic["PH_3"]["dino_series_match"] is False
    assert diagnostic["PH_1"]["dino_series_match"] is True


def test_series_dino_decision_overrides_hybrid_outlier_without_plate():
    from app.hybrid.arbitration import _series_dino_decision

    item = _item(
        best="65_v33",
        plate_number=None,
        candidates=[_candidate("83_v33", 0.90), _candidate("65_v33", 0.88)],
    )
    verdict = {"source": "hybrid", "final_fingerprint_id": "65_v33"}
    diag = {"dino_series_fp": "83_v33", "dino_series_checked": True}

    decision = _series_dino_decision(item, verdict, diag)

    assert decision is not None
    assert decision["final_fingerprint_id"] == "83_v33"
    assert decision["source"] == "series"
    assert decision["changed"] is True


def test_series_dino_decision_overrides_noisy_unresolved_plate():
    from app.hybrid.arbitration import _series_dino_decision

    item = _item(
        best="65_v33",
        plate_number="123456",
        plate_addresses=(),
        plate_fingerprints=(),
        candidates=[_candidate("83_v33", 0.90), _candidate("65_v33", 0.88)],
    )
    verdict = {"source": "hybrid", "final_fingerprint_id": "65_v33"}
    diag = {"dino_series_fp": "83_v33", "dino_series_checked": True}

    decision = _series_dino_decision(item, verdict, diag)

    assert decision is not None
    assert decision["final_fingerprint_id"] == "83_v33"
    assert decision["source"] == "series"
    assert decision["changed"] is True


def test_series_dino_decision_does_not_override_when_plate_exists():
    from app.hybrid.arbitration import _series_dino_decision

    item = _item(
        best="65_v33",
        plate_number="4154",
        plate_addresses=(199,),
        plate_fingerprints=("83_v33",),
        candidates=[_candidate("83_v33", 0.90), _candidate("65_v33", 0.88)],
    )
    verdict = {"source": "plate", "final_fingerprint_id": "83_v33"}
    diag = {"dino_series_fp": "83_v33", "dino_series_checked": True}

    assert _series_dino_decision(item, verdict, diag) is None


def test_series_dino_decision_skips_when_winner_not_in_candidates():
    from app.hybrid.arbitration import _series_dino_decision

    item = _item(
        best="65_v33",
        plate_number=None,
        candidates=[_candidate("65_v33", 0.90), _candidate("01_v33", 0.88)],
    )
    verdict = {"source": "hybrid", "final_fingerprint_id": "65_v33"}
    diag = {"dino_series_fp": "83_v33", "dino_series_checked": True}

    assert _series_dino_decision(item, verdict, diag) is None

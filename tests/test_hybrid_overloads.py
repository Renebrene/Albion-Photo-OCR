"""
Overload-правила арбитража («дабл» Малиновского 25).

Чистые тесты решений: контекст собирается руками, БД и файлы не нужны.
"""

from __future__ import annotations

from app.hybrid.overloads import (
    ArbitrationContext,
    DoublePlateOverload,
    PlateRegionInfo,
    SeriesColorStats,
    classify_color,
    color_stats_for_vectors,
    decide_with_overloads,
)


def _ctx(regions, item=None, screen_fp_by_address=None, **kwargs):
    return ArbitrationContext(
        photo_id="PH_x",
        item=item,
        hybrid_final_id=None,
        plate_regions=tuple(regions),
        screen_fp_by_address=screen_fp_by_address
        or {192: "fp_stachki", 193: "fp_dovatora"},
        **kwargs,
    )


def _region(number, center):
    return PlateRegionInfo(
        region_id=1, plate_number=number, center_x_rel=center
    )


def test_two_plates_rightmost_3623_is_dovatora_screen():
    ctx = _ctx([_region("3659", 0.2), _region("3623", 0.8)])

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 193
    assert decision.final_fingerprint_id == "fp_dovatora"


def test_two_plates_rightmost_3659_is_stachki_screen():
    ctx = _ctx([_region("3623", 0.2), _region("3659", 0.8)])

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 192
    assert decision.final_fingerprint_id == "fp_stachki"


def test_two_plates_same_number_abstains():
    ctx = _ctx([_region("3623", 0.2), _region("3623", 0.8)])

    assert DoublePlateOverload().decide(ctx) is None


def test_single_plate_series_anchor_screen():
    ctx = _ctx(
        [_region("3623", 0.5)], series_screen_number="3623"
    )

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 193
    assert decision.final_fingerprint_id == "fp_dovatora"


def test_single_plate_series_anchor_static_other_number():
    # Якорь серии — экран 3623 (Доватора); одинокий 3659 в той же серии —
    # щит той же стороны, без слепка.
    ctx = _ctx(
        [_region("3659", 0.5)], series_screen_number="3623"
    )

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 2097
    assert decision.final_fingerprint_id is None


def test_single_plate_color_screen():
    stats = SeriesColorStats("3659", crops=10, clusters=6, mean_pairwise=0.6)
    ctx = _ctx([_region("3659", 0.5)], series_color={"3659": stats})

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 192
    assert decision.final_fingerprint_id == "fp_stachki"


def test_single_plate_color_static():
    stats = SeriesColorStats(
        "3623", crops=10, clusters=1, mean_pairwise=0.05, span_seconds=30
    )
    ctx = _ctx([_region("3623", 0.5)], series_color={"3623": stats})

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 2094
    assert decision.final_fingerprint_id is None


def test_single_plate_color_ambiguous_abstains():
    stats = SeriesColorStats("3623", crops=9, clusters=3, mean_pairwise=0.5)
    ctx = _ctx([_region("3623", 0.5)], series_color={"3623": stats})

    assert DoublePlateOverload().decide(ctx) is None


def test_single_plate_without_stats_abstains():
    ctx = _ctx([_region("3623", 0.5)])

    assert decide_with_overloads(ctx) is None


def test_single_plate_color_ambiguous_falls_back_to_dino_margin():
    # Цвет молчит (3 кластера): решает отрыв кандидатов экранов.
    # Одиночная 3659 с уверенным кандидатом 193 — экран Доватора,
    # а не экран Стачки по номеру.
    stats = SeriesColorStats("3659", crops=9, clusters=3, mean_pairwise=0.5)
    ctx = _ctx(
        [_region("3659", 0.5)],
        series_color={"3659": stats},
        dino_suspected=True,
        scope_candidate_scores={"fp_dovatora": 0.9, "fp_stachki": 0.7},
    )

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 193
    assert decision.final_fingerprint_id == "fp_dovatora"


def test_classify_color_boundaries():
    assert classify_color(None) is None
    assert classify_color(SeriesColorStats("3623", 3, 9, 0.9)) is None
    assert (
        classify_color(SeriesColorStats("3623", 8, 4, 0.3)) == "screen"
    )
    assert (
        classify_color(
            SeriesColorStats("3623", 8, 2, 0.2, span_seconds=25)
        )
        == "static"
    )
    # Ролик экрана — 5–10 с: серия короче двух роликов статикой не бывает,
    # даже если кропов много (серийная съёмка одного ролика).
    assert (
        classify_color(
            SeriesColorStats("3623", 10, 1, 0.1, span_seconds=3)
        )
        is None
    )
    # Два кластера далеко друг от друга — призматрон в ротации или экран
    # с двумя роликами: честно не решаем.
    assert classify_color(SeriesColorStats("3623", 8, 2, 0.6)) is None
    assert classify_color(SeriesColorStats("3623", 8, 3, 0.1)) is None
    # Короткая серия статично выглядящего экрана — главный источник
    # противоречий на корпусе: статикой считаем только длинные серии.
    assert classify_color(SeriesColorStats("3623", 5, 1, 0.1)) is None
    assert classify_color(SeriesColorStats("3623", 5, 6, 0.5)) is None


def _one_hot(axis):
    vector = [0.0] * 64
    vector[axis] = 1.0
    return tuple(vector)


def test_color_stats_identical_vectors_one_cluster():
    stats = color_stats_for_vectors("3623", [_one_hot(0)] * 5)

    assert stats.crops == 5
    assert stats.clusters == 1
    assert stats.mean_pairwise == 0.0


def test_color_stats_far_vectors_separate_clusters():
    vectors = [_one_hot(0)] * 3 + [_one_hot(20)] * 3 + [_one_hot(40)] * 3
    stats = color_stats_for_vectors("3623", vectors)

    assert stats.crops == 9
    assert stats.clusters == 3
    assert stats.mean_pairwise > 0.5


def test_color_stats_span_from_times():
    vectors = [_one_hot(0)] * 3
    stats = color_stats_for_vectors(
        "3623", vectors, times=[100.0, 115.0, 131.0]
    )

    assert stats.span_seconds == 31.0


def test_dino_suspicion_applies_and_decides_by_margin():
    ctx = _ctx(
        [],
        dino_suspected=True,
        scope_candidate_scores={"fp_dovatora": 0.9, "fp_stachki": 0.7},
    )

    assert DoublePlateOverload().applies(ctx)

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 193
    assert decision.final_fingerprint_id == "fp_dovatora"


def test_dino_close_scores_abstain():
    ctx = _ctx(
        [],
        dino_suspected=True,
        scope_candidate_scores={"fp_dovatora": 0.82, "fp_stachki": 0.80},
    )

    assert DoublePlateOverload().decide(ctx) is None


def test_dino_suspicion_with_series_anchor():
    ctx = _ctx(
        [],
        dino_suspected=True,
        scope_candidate_scores={"fp_dovatora": 0.55, "fp_stachki": 0.60},
        series_screen_number="3659",
    )

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 192
    assert decision.final_fingerprint_id == "fp_stachki"


def test_dino_single_candidate_best_decides():
    from types import SimpleNamespace

    ctx = _ctx(
        [],
        item=SimpleNamespace(dino_best_id="fp_dovatora"),
        dino_suspected=True,
        scope_candidate_scores={"fp_dovatora": 0.9},
    )

    decision = DoublePlateOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 193


def test_no_plate_no_suspicion_does_not_apply():
    ctx = _ctx([])

    assert not DoublePlateOverload().applies(ctx)
    assert decide_with_overloads(ctx) is None


def test_basket_pairs_expand():
    from app.api.repository import _expand_basket_pairs

    assert _expand_basket_pairs([193]) == [193, 2097]
    assert _expand_basket_pairs([2097]) == [193, 2097]
    assert _expand_basket_pairs([192]) == [192, 2094, 2095, 2096]
    assert _expand_basket_pairs([2095]) == [192, 2095]
    assert _expand_basket_pairs([999]) == [999]


def test_dachnaya_plate_decides_target_screen():
    from app.hybrid.overloads import DachnayaOverload

    ctx = _ctx(
        [_region("8310", 0.8)],
        screen_fp_by_address={144: "51_v33"},
        address_fps={144: ("51_v33", "51_v35")},
        scope_candidate_scores={"51_v33": 0.8, "51_v35": 0.9},
        dino_suspected=True,
    )

    decision = DachnayaOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 144
    assert decision.final_fingerprint_id == "51_v35"
    assert decision.source == "overload_dachnaya"


def test_dachnaya_series_anchor_without_plate():
    from app.hybrid.overloads import DachnayaOverload

    ctx = _ctx(
        [],
        screen_fp_by_address={144: "51_v33"},
        series_plate_numbers=("8310",),
        dino_suspected=True,
    )

    decision = DachnayaOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 144
    assert decision.final_fingerprint_id == "51_v33"


def test_dachnaya_candidate_only_abstains():
    # Подозрение по кандидату без таблички и якоря — не решение:
    # точность такого триггера на корпусе 4% (`experiment_dachnaya_variants`).
    from app.hybrid.overloads import DachnayaOverload

    ctx = _ctx(
        [_region("13861", 0.5)],
        screen_fp_by_address={144: "51_v33"},
        scope_candidate_scores={"51_v33": 0.9},
        dino_suspected=True,
    )

    assert not DachnayaOverload().applies(ctx)
    assert DachnayaOverload().decide(ctx) is None


def test_decide_with_overloads_respects_enabled_filter():
    from app.hybrid.overloads import decide_with_overloads

    ctx = _ctx([_region("3659", 0.2), _region("3623", 0.8)])

    assert decide_with_overloads(ctx, enabled=set()) is None
    assert decide_with_overloads(ctx, enabled={"dachnaya_vavilova"}) is None

    decision = decide_with_overloads(ctx, enabled={"double_plate"})
    assert decision is not None
    assert decision.address_id == 193


def test_overload_enabled_defaults_and_explicit(monkeypatch):
    from app import settings_store
    from app.hybrid import overloads as ov

    monkeypatch.setattr(settings_store, "get", lambda key: None)
    assert ov.enabled_overload_names() == {
        "double_plate",
        "dachnaya_vavilova",
        "shared_number_pair",
        "cluster_anchor",
    }

    monkeypatch.setattr(
        settings_store,
        "get",
        lambda key: False if key == "overload_double_enabled" else None,
    )
    assert ov.enabled_overload_names() == {
        "dachnaya_vavilova",
        "shared_number_pair",
        "cluster_anchor",
    }
    assert ov.public_overload_settings() == {
        "double_plate": False,
        "dachnaya_vavilova": True,
        "shared_number_pair": True,
        "cluster_anchor": True,
    }


def test_shared_pair_series_anchor_wins():
    from app.hybrid.overloads import SharedNumberPairOverload

    ctx = _ctx(
        [_region("8071", 0.5)],
        screen_fp_by_address={174: "04_v33", 175: "30_v33"},
        address_fps={174: ("04_v33",), 175: ("30_v33", "03_v35")},
        scope_candidate_scores={"04_v33": 0.9, "30_v33": 0.7},
        series_majority_address_id=175,
    )

    decision = SharedNumberPairOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 175
    assert decision.final_fingerprint_id == "30_v33"
    assert decision.source == "overload_pair"


def test_shared_pair_dino_margin_decides():
    from app.hybrid.overloads import SharedNumberPairOverload

    ctx = _ctx(
        [_region("1717", 0.5)],
        screen_fp_by_address={179: "11_ts_v33", 180: "12_v33"},
        address_fps={179: ("11_ts_v33",), 180: ("12_v33",)},
        scope_candidate_scores={"11_ts_v33": 0.7, "12_v33": 0.92},
    )

    decision = SharedNumberPairOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 180


def test_shared_pair_close_scores_abstain():
    from app.hybrid.overloads import SharedNumberPairOverload

    ctx = _ctx(
        [_region("1717", 0.5)],
        screen_fp_by_address={179: "11_ts_v33", 180: "12_v33"},
        address_fps={179: ("11_ts_v33",), 180: ("12_v33",)},
        scope_candidate_scores={"11_ts_v33": 0.71, "12_v33": 0.72},
    )

    assert SharedNumberPairOverload().decide(ctx) is None


def test_cluster_anchor_decides():
    from app.hybrid.overloads import ClusterAnchorOverload

    ctx = _ctx(
        [],
        screen_fp_by_address={217: "93_v33"},
        address_fps={217: ("93_v33",), 211: ("92_v33",)},
        scope_candidate_scores={"93_v33": 0.5, "92_v33": 0.55},
        series_majority_address_id=217,
    )

    decision = ClusterAnchorOverload().decide(ctx)

    assert decision is not None
    assert decision.address_id == 217
    assert decision.source == "overload_cluster"


def test_cluster_anchor_abstains_without_fingerprint():
    from app.hybrid.overloads import ClusterAnchorOverload

    # Якорь 157 (Зорге 21) без слепков: штамповать нечего — отказ,
    # иначе фото потеряет адрес.
    ctx = _ctx(
        [],
        screen_fp_by_address={217: "93_v33"},
        address_fps={217: ("93_v33",)},
        series_majority_address_id=217,
    )
    # 157 в кластеры не входит — для проверки гарда подменяем большинство
    # адресом кластера без слепков через прямую проверку decide:
    ctx2 = _ctx(
        [],
        screen_fp_by_address={},
        address_fps={},
        series_majority_address_id=217,
    )

    assert ClusterAnchorOverload().decide(ctx) is not None
    assert ClusterAnchorOverload().decide(ctx2) is None


def test_cluster_anchor_abstains_when_unique_plate_owner_candidate_confirms_other():
    from app.hybrid.overloads import ClusterAnchorOverload

    class _Item:
        plate_address_ids = (208,)
        plate_address_fingerprints = ("02_v33",)
        candidates = [{"id": "02_v33", "score": 0.93}, {"id": "92_v36", "score": 0.92}]

    ctx = _ctx(
        [],
        item=_Item(),
        screen_fp_by_address={211: "92_v36"},
        address_fps={211: ("92_v36",), 208: ("02_v33",)},
        scope_candidate_scores={"92_v36": 0.92, "02_v33": 0.93},
        series_majority_address_id=211,
    )

    assert ClusterAnchorOverload().decide(ctx) is None


def test_cluster_anchor_decides_when_plate_owner_has_no_candidate():
    from app.hybrid.overloads import ClusterAnchorOverload

    class _Item:
        plate_address_ids = (208,)
        plate_address_fingerprints = ("02_v33",)
        candidates = [{"id": "92_v36", "score": 0.92}]

    ctx = _ctx(
        [],
        item=_Item(),
        screen_fp_by_address={211: "92_v36"},
        address_fps={211: ("92_v36",), 208: ("02_v33",)},
        scope_candidate_scores={"92_v36": 0.92},
        series_majority_address_id=211,
    )

    decision = ClusterAnchorOverload().decide(ctx)
    assert decision is not None
    assert decision.address_id == 211

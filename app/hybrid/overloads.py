"""
Overload-правила арбитража: особые правила для отдельных адресов.

Обычный арбитраж (`arbitrate_final`) не различает ситуацию «дабл»: один
номер таблички принадлежит двум конструкциям на разных сторонах
разделительной полосы, а направление по одному номеру не определить.
Здесь такие адреса описываются явным правилом с геометрией табличек
и цветовой динамикой серии; правило получает контекст фото и возвращает
финальное решение раньше общего приоритета «номер > серия > гибрид».

Разбор постановки и альтернатив — `docs/double_plates.md`.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# «Дабл» Малиновского 25: номер 3623 — экран в сторону Доватора (193) и
# призматрон в сторону Стачки (2094–2096, поверхности B(1)..B(3)); номер
# 3659 — экран в сторону Стачки (192) и щит в сторону Доватора (2097).
DOUBLE_SCOPE: dict[str, dict[str, int]] = {
    "3623": {"screen": 193, "static": 2094},
    "3659": {"screen": 192, "static": 2097},
}

# Корзины одной стороны: фото стороны видно в корзине каждого формата
# стороны (в кадре обе конструкции). Расширение множества id в чтении
# (`app/api/repository.py::_expand_basket_pairs`).
DOUBLE_BASKET_PAIRS: dict[int, set[int]] = {
    192: {2094, 2095, 2096},
    193: {2097},
    2094: {192},
    2095: {192},
    2096: {192},
    2097: {193},
    # Стачки/Вагулевского: экран+сосед одной стороны в одном кадре.
    209: {2406},
    210: {2407, 2408, 2409},
    2406: {209},
    2407: {210},
    2408: {210},
    2409: {210},
}

FINAL_SOURCE_OVERLOAD = "overload_double"
FINAL_SOURCE_DACHNAYA = "overload_dachnaya"

# «Дачная/Вавилова»: нужен только правый экран (8310, адрес 144). Соседний
# экран слева — с синей табличкой белыми буквами: её номер OCR почти не
# читает (32 из 34 соседних кропов — пустой номер при DONE-статусе).
DACHNAYA_PLATE = "8310"
DACHNAYA_ADDRESS_ID = 144

SCOPE_PLATES = set(DOUBLE_SCOPE) | {DACHNAYA_PLATE}


@dataclass(frozen=True)
class PlateRegionInfo:
    """Один кроп щита на фото (с номером таблички или без)."""

    region_id: int
    # Прочитанный номер; пустая строка — регион без номера (DINO-подозрение).
    plate_number: str
    # Центр кропа относительно ширины фото, 0..1 (позиция слева направо).
    center_x_rel: float
    # Кроп самого щита (для цвета серии); может отсутствовать.
    crop_path: str | None = None
    # Слот слева направо среди кропов щитов фото (для цвета серии без номера).
    slot: int = 0
    # Статус чтения таблички этого региона (для серийных якорей).
    plate_status: str = "DONE"


@dataclass(frozen=True)
class SeriesColorStats:
    """Цветовая динамика одного номера в серии кадров."""

    plate_number: str
    crops: int
    clusters: int
    mean_pairwise: float
    # Длительность серии в секундах (первый–последний кроп). Ролик экрана
    # длится 5–10 с: статику можно констатировать, только посмотрев
    # заметно дольше одного ролика.
    span_seconds: float = 0.0


@dataclass(frozen=True)
class OverloadDecision:
    """Решение overload-правила по одному фото."""

    # Финальный слепок; None — у целевого адреса слепков нет (не-экран),
    # адрес получает только override.
    final_fingerprint_id: str | None
    # Явный адрес для override: номер неоднозначен, слепок выбрать не из чего.
    address_id: int | None
    source: str
    reason: str


@dataclass
class ArbitrationContext:
    """Контекст фото для overload-правил арбитража."""

    photo_id: str
    item: Any
    hybrid_final_id: str | None
    plate_regions: tuple[PlateRegionInfo, ...] = ()
    # Цвет серии по номеру таблички (только номера из области правила).
    series_color: dict[str, SeriesColorStats] = field(default_factory=dict)
    # Цвет серии по слоту кропа (для DINO-подозрений без номера).
    series_color_slot: dict[int, SeriesColorStats] = field(default_factory=dict)
    # Номер экрана в серии: якорь из кадров с двумя табличками той же серии.
    series_screen_number: str | None = None
    # Активные слепки экранов области правила: address_id → fingerprint_id.
    screen_fp_by_address: dict[int, str] = field(default_factory=dict)
    # Все активные слепки адресов области: address_id → fingerprint_id….
    address_fps: dict[int, tuple[str, ...]] = field(default_factory=dict)
    # DINO-подозрение: слепок одного из экранов области есть в кандидатах,
    # лучшем DINO или финале гибрида — правило запускается и без таблички.
    dino_suspected: bool = False
    # Оценки кандидатов экранов области: fingerprint_id → score.
    scope_candidate_scores: dict[str, float] = field(default_factory=dict)
    # Номера табличек с устойчивой серией в группе фото (якоря серий).
    series_plate_numbers: tuple[str, ...] = ()
    # Адрес большинства финалов соседей по серии (якорь кластера).
    series_majority_address_id: int | None = None


def classify_color(stats: SeriesColorStats | None) -> str | None:
    """
    Классификация динамики: ``"screen"`` / ``"static"`` / None (не решаем).

    Экран в серии меняет картинку много раз — кластеров гистограмм ≥4
    (ролик длится 5–10 с, за проезд их проходит несколько).
    Статика (щит, одна грань призматрона за проезд) — ≤2 кластеров и малые
    попарные расстояния, но только на серии от 8 кропов длительностью
    ≥20 с: за два ролика экран обязан сменить картинку, а короткая серия
    экрана с одним роликом неотличима от щита (проверено на корпусе
    кадров с двумя табличками). Всё между — честный отказ: призматрон
    с 3 гранями и экран с 2–3 роликами в короткой серии по одному цвету
    не отличить.
    """

    if stats is None or stats.crops < 4:
        return None
    if stats.clusters >= 4 and stats.crops >= 6:
        return "screen"
    if (
        stats.clusters <= 2
        and stats.mean_pairwise <= 0.20
        and stats.crops >= 8
        and stats.span_seconds >= 20
    ):
        return "static"
    return None


class DoublePlateOverload:
    """
    Правило «дабл»: направление по порядку табличек и цвету серии.

    Два кропа табличек в кадре: правый — всегда экран (эмпирика адреса),
    левый — соседний формат. Направление — по номеру правого кропа:
    3623 справа → сторона Доватора (экран 193), 3659 справа → сторона
    Стачки (экран 192).

    Один кроп: сначала якорь серии (кадр с двумя табличками в той же
    серии задаёт экранный номер всей серии), иначе цветовая динамика
    кропов этого номера в серии.
    """

    name = "double_plate"

    def applies(self, ctx: ArbitrationContext) -> bool:
        # Любое подозрение на Малиновского 25: табличка области в кадре
        # или слепок экрана области в DINO-кандидатах/лучшем/финале.
        return ctx.dino_suspected or any(
            region.plate_number in DOUBLE_SCOPE for region in ctx.plate_regions
        )

    def decide(self, ctx: ArbitrationContext) -> OverloadDecision | None:
        regions = sorted(
            (r for r in ctx.plate_regions if r.plate_number in DOUBLE_SCOPE),
            key=lambda r: r.center_x_rel,
        )

        if len(regions) >= 2:
            return self._decide_two(ctx, regions)

        if len(regions) == 1:
            return self._decide_one(ctx, regions[0])

        return self._decide_dino(ctx)

    def _decide_dino(self, ctx: ArbitrationContext) -> OverloadDecision | None:
        """
        Табличек области нет: работают якорь серии и DINO-оценки экранов.

        Якорь (соседние кадры серии с двумя табличками) сильнее: серия —
        один проезд одной стороны. Без якоря решает только уверенный
        отрыв одного экранного слепка от другого; близкие оценки — отказ.
        """

        if ctx.series_screen_number:
            return self._screen_decision(
                ctx,
                ctx.series_screen_number,
                "дабл: DINO-подозрение + якорь серии без своей таблички",
            )

        # Только свои слепки: чужие экраны других overload-правил
        # в общий зачёт не идут.
        own_fps = set(ctx.screen_fp_by_address.values())
        scores = {
            fp: score
            for fp, score in ctx.scope_candidate_scores.items()
            if fp in own_fps
        }
        if len(scores) >= 2:
            ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            (best_fp, best_score), (_, second_score) = ranked[0], ranked[1]
            if best_score - second_score < 0.05:
                return None
            address_id = self._address_of_fp(ctx, best_fp)
            if address_id is None:
                return None
            return OverloadDecision(
                final_fingerprint_id=best_fp,
                address_id=address_id,
                source=FINAL_SOURCE_OVERLOAD,
                reason="дабл: DINO-подозрение, уверенный экранный кандидат",
            )

        if len(scores) == 1:
            fingerprint_id = next(iter(scores))
            if getattr(ctx.item, "dino_best_id", None) == fingerprint_id:
                address_id = self._address_of_fp(ctx, fingerprint_id)
                if address_id is None:
                    return None
                return OverloadDecision(
                    final_fingerprint_id=fingerprint_id,
                    address_id=address_id,
                    source=FINAL_SOURCE_OVERLOAD,
                    reason="дабл: DINO-подозрение, единственный экран — лучший",
                )

        return None

    @staticmethod
    def _address_of_fp(ctx: ArbitrationContext, fingerprint_id: str) -> int | None:
        for address_id, fp in ctx.screen_fp_by_address.items():
            if fp == fingerprint_id:
                return address_id
        return None

    def _screen_decision(
        self, ctx: ArbitrationContext, plate_number: str, reason: str
    ) -> OverloadDecision:
        address_id = DOUBLE_SCOPE[plate_number]["screen"]
        return OverloadDecision(
            final_fingerprint_id=ctx.screen_fp_by_address.get(address_id),
            address_id=address_id,
            source=FINAL_SOURCE_OVERLOAD,
            reason=reason,
        )

    def _static_decision(
        self, ctx: ArbitrationContext, plate_number: str, reason: str
    ) -> OverloadDecision:
        return OverloadDecision(
            final_fingerprint_id=None,
            address_id=DOUBLE_SCOPE[plate_number]["static"],
            source=FINAL_SOURCE_OVERLOAD,
            reason=reason,
        )

    def _decide_two(
        self, ctx: ArbitrationContext, regions: list[PlateRegionInfo]
    ) -> OverloadDecision | None:
        rightmost = regions[-1]
        leftmost = regions[0]

        if rightmost.plate_number == leftmost.plate_number:
            # Один номер двумя кропами — направление не опровергнуто и не
            # подтверждено: обычная логика разберётся лучше.
            return None

        return self._screen_decision(
            ctx,
            rightmost.plate_number,
            f"дабл: правый кроп {rightmost.plate_number} — экран",
        )

    def _decide_one(
        self, ctx: ArbitrationContext, region: PlateRegionInfo
    ) -> OverloadDecision | None:
        number = region.plate_number

        # Якорь серии: соседи по проезду уже определили сторону.
        if ctx.series_screen_number:
            if number == ctx.series_screen_number:
                return self._screen_decision(
                    ctx, number, f"дабл: экран серии по якорю ({number})"
                )
            return self._static_decision(
                ctx,
                number,
                f"дабл: не-экран якорной серии ({number})",
            )

        kind = classify_color(ctx.series_color.get(number))

        if kind == "screen":
            return self._screen_decision(
                ctx, number, f"дабл: цвет серии — экран ({number})"
            )
        if kind == "static":
            return self._static_decision(
                ctx, number, f"дабл: цвет серии — статика ({number})"
            )

        # Цвет молчит — решает DINO: табличка указывает только номер,
        # сторону уточняют слепки. Эксперимент на корпусе с именами
        # файлов: одиночная 3659 чаще щит стороны Доватора, и отрыв
        # кандидатов экранов различает стороны точнее общего приоритета
        # номера (single_3659: 98% по отрыву против 67% текущего пути).
        return self._decide_dino(ctx)


class DachnayaOverload:
    """
    Правило «Дачная/Вавилова»: нужен только правый экран (8310).

    В кадре два экрана рядом; левый нежеланный — с синей табличкой белыми
    буквами, её номер почти не читается (пустой номер при DONE-статусе),
    поэтому отсутствие номера у левого кропа — ожидаемая подпись, а не
    помеха. Решения только по доказанно точным признакам (эксперимент
    `scripts/experiment_dachnaya_variants.py`, разметка по именам файлов):
    прочитанная табличка 8310 (precision 100%) и якорь серии 8310
    (precision 100% добавок). Подозрение по кандидатам вообще
    (precision 4%) и DINO-best (73%) решением НЕ являются — воздержание.
    Табличка 8310 в кадре всегда на правом кропе (0 нарушений в корпусе).
    """

    name = "dachnaya_vavilova"

    def applies(self, ctx: ArbitrationContext) -> bool:
        return any(
            region.plate_number == DACHNAYA_PLATE
            and region.plate_status == "DONE"
            for region in ctx.plate_regions
        ) or DACHNAYA_PLATE in ctx.series_plate_numbers

    def decide(self, ctx: ArbitrationContext) -> OverloadDecision | None:
        if not self.applies(ctx):
            return None

        target_fps = set(ctx.address_fps.get(DACHNAYA_ADDRESS_ID, ()))
        if not target_fps and DACHNAYA_ADDRESS_ID in ctx.screen_fp_by_address:
            target_fps = {ctx.screen_fp_by_address[DACHNAYA_ADDRESS_ID]}
        scored = [
            (fp, score)
            for fp, score in ctx.scope_candidate_scores.items()
            if fp in target_fps
        ]
        if scored:
            fingerprint_id = max(scored, key=lambda kv: kv[1])[0]
        elif ctx.hybrid_final_id in target_fps:
            fingerprint_id = ctx.hybrid_final_id
        else:
            fingerprint_id = ctx.screen_fp_by_address.get(DACHNAYA_ADDRESS_ID)

        has_plate = any(
            region.plate_number == DACHNAYA_PLATE
            and region.plate_status == "DONE"
            for region in ctx.plate_regions
        )
        return OverloadDecision(
            final_fingerprint_id=fingerprint_id,
            address_id=DACHNAYA_ADDRESS_ID,
            source=FINAL_SOURCE_DACHNAYA,
            reason=(
                "дачная: табличка 8310 — правый экран"
                if has_plate
                else "дачная: якорь серии 8310"
            ),
        )


@dataclass(frozen=True)
class SharedNumberPair:
    """Пара экранов с общей табличкой: номер сторону не указывает."""

    plate: str
    addresses: tuple[int, int]


# Пары экранов с общим номером (аудит корзин 15.12.2026): сторону
# уточняют серия и отрыв DINO между двумя слепками пары.
SHARED_NUMBER_PAIRS: tuple[SharedNumberPair, ...] = (
    SharedNumberPair("8071", (174, 175)),  # Космонавтов 14-16 А/Б
    SharedNumberPair("1717", (179, 180)),  # Космонавтов 42 Б/А
)

FINAL_SOURCE_PAIR = "overload_pair"
FINAL_SOURCE_CLUSTER = "overload_cluster"


def _best_fp_for_address(
    ctx: ArbitrationContext, address_id: int
) -> str | None:
    """Лучший по оценке слепок адреса; иначе первый слепок адреса."""

    fps = set(ctx.address_fps.get(address_id, ()))
    if address_id in ctx.screen_fp_by_address:
        fps.add(ctx.screen_fp_by_address[address_id])
    scored = [
        (fp, score)
        for fp, score in ctx.scope_candidate_scores.items()
        if fp in fps
    ]
    if scored:
        return max(scored, key=lambda kv: kv[1])[0]
    if ctx.hybrid_final_id in fps:
        return ctx.hybrid_final_id
    return ctx.screen_fp_by_address.get(address_id)


def _pair_side_scores(ctx: ArbitrationContext, pair: SharedNumberPair):
    scores: dict[int, float] = {}
    for address_id in pair.addresses:
        fps = set(ctx.address_fps.get(address_id, ()))
        if address_id in ctx.screen_fp_by_address:
            fps.add(ctx.screen_fp_by_address[address_id])
        present = [
            score
            for fp, score in ctx.scope_candidate_scores.items()
            if fp in fps
        ]
        if present:
            scores[address_id] = max(present)
    return scores


class SharedNumberPairOverload:
    """
    Пара экранов с общей табличкой (Космонавтов 14-16, Космонавтов 42).

    Эксперимент по именам файлов: табличка сторону не различает;
    серия (96% на Космонавтов 42) и отрыв DINO между слепками пары
    различают надёжно. Порядок: якорь серии → уверенный отрыв →
    единственный слепок пары, он же лучший DINO кадра.
    """

    name = "shared_number_pair"

    def applies(self, ctx: ArbitrationContext) -> bool:
        for pair in SHARED_NUMBER_PAIRS:
            if pair.plate in ctx.series_plate_numbers:
                return True
            if any(
                region.plate_number == pair.plate
                and region.plate_status == "DONE"
                for region in ctx.plate_regions
            ):
                return True
            pair_fps = {
                fp
                for address_id in pair.addresses
                for fp in (
                    *ctx.address_fps.get(address_id, ()),
                    ctx.screen_fp_by_address.get(address_id, ""),
                )
                if fp
            }
            if pair_fps & set(ctx.scope_candidate_scores) or (
                ctx.hybrid_final_id in pair_fps
            ):
                return True
        return False

    def decide(self, ctx: ArbitrationContext) -> OverloadDecision | None:
        for pair in SHARED_NUMBER_PAIRS:
            decision = self._decide_pair(ctx, pair)
            if decision is not None:
                return decision
        return None

    def _decide_pair(
        self, ctx: ArbitrationContext, pair: SharedNumberPair
    ) -> OverloadDecision | None:
        triggered = (
            pair.plate in ctx.series_plate_numbers
            or any(
                region.plate_number == pair.plate
                and region.plate_status == "DONE"
                for region in ctx.plate_regions
            )
        )
        scores = _pair_side_scores(ctx, pair)
        triggered = triggered or bool(scores) or (
            ctx.hybrid_final_id is not None
            and ctx.hybrid_final_id
            in {
                fp
                for address_id in pair.addresses
                for fp in ctx.address_fps.get(address_id, ())
            }
        )
        if not triggered:
            return None

        anchor = ctx.series_majority_address_id
        if anchor in pair.addresses:
            return OverloadDecision(
                final_fingerprint_id=_best_fp_for_address(ctx, anchor),
                address_id=anchor,
                source=FINAL_SOURCE_PAIR,
                reason=f"пара {pair.plate}: якорь серии",
            )

        if len(scores) >= 2:
            ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            if ranked[0][1] - ranked[1][1] >= 0.05:
                winner = ranked[0][0]
                return OverloadDecision(
                    final_fingerprint_id=_best_fp_for_address(ctx, winner),
                    address_id=winner,
                    source=FINAL_SOURCE_PAIR,
                    reason=f"пара {pair.plate}: отрыв DINO",
                )
            return None

        if len(scores) == 1:
            winner = next(iter(scores))
            if getattr(ctx.item, "dino_best_id", None) in {
                *ctx.address_fps.get(winner, ()),
                ctx.screen_fp_by_address.get(winner, ""),
            }:
                return OverloadDecision(
                    final_fingerprint_id=_best_fp_for_address(ctx, winner),
                    address_id=winner,
                    source=FINAL_SOURCE_PAIR,
                    reason=f"пара {pair.plate}: единственный слепок — лучший DINO",
                )

        return None


# Географические кластеры экранов: DINO путает соседей по проспекту,
# серия (большинство финалов соседей) устойчивее одиночного вердикта.
CLUSTERS: tuple[tuple[int, ...], ...] = (
    (173, 174, 175),
    (179, 180),
    (211, 212, 213, 217, 220),
    # Часто путаемые пары по аудиту 15.12.2026 (серия — лучший сигнал):
    (192, 193, 211),
    (180, 193),
    (172, 178),
    (161, 162),
    (168, 170, 171),
    (187, 189),
)

SCOPE_PLATES.update(pair.plate for pair in SHARED_NUMBER_PAIRS)
CLUSTER_ADDRESSES = sorted({a for cluster in CLUSTERS for a in cluster})


def _plate_owner_confirms_other(ctx: ArbitrationContext, anchor: int) -> bool:
    """
    Подтверждённый номером единственный владелец вне якоря кластера.

    Номер таблички — 100% обоснование адреса; если у фото есть уникальный
    владелец таблички и его активный слепок присутствует среди кандидатов
    DINO, серия соседей (якорь кластера) не должна уводить кадр в другой
    адрес.
    """

    item = getattr(ctx, "item", None)
    if item is None:
        return False

    owner_ids = tuple(getattr(item, "plate_address_ids", ()) or ())
    if len(owner_ids) != 1 or owner_ids[0] == anchor:
        return False

    owner_fps = set(getattr(item, "plate_address_fingerprints", ()) or ())
    if not owner_fps:
        return False

    candidate_ids = {
        str(candidate.get("id"))
        for candidate in (getattr(item, "candidates", None) or [])
        if candidate.get("id") is not None
    }
    return bool(owner_fps & candidate_ids)


class ClusterAnchorOverload:
    """
    Якорь кластера по серии: большинство финалов соседей выигрывает
    у одиночного спорного вердикта внутри географического кластера.

    Только когда специфичные правила выше воздержались и у серии есть
    устойчивое большинство (≥2 голосов, доля ≥75%). Эксперимент:
    Стачки-кластер — 99% на покрытых серией, Космонавтов 42 — 96%.
    """

    name = "cluster_anchor"

    def applies(self, ctx: ArbitrationContext) -> bool:
        anchor = ctx.series_majority_address_id
        return anchor is not None and any(
            anchor in cluster for cluster in CLUSTERS
        )

    def decide(self, ctx: ArbitrationContext) -> OverloadDecision | None:
        anchor = ctx.series_majority_address_id
        if anchor is None or not self.applies(ctx):
            return None
        # Подтверждённый владелец таблички вне якоря важнее серии соседей:
        # иначе ошибочный финал серии закрепляется кластером как override.
        if _plate_owner_confirms_other(ctx, anchor):
            return None
        # У адреса без слепков финал нечего штамповать: решение только
        # по большинству превратилось бы в потерю адреса (override без
        # таблички не встанет). Такие адреса — не сюда, а в слепки.
        fingerprint_id = _best_fp_for_address(ctx, anchor)
        if fingerprint_id is None:
            return None
        return OverloadDecision(
            final_fingerprint_id=fingerprint_id,
            address_id=anchor,
            source=FINAL_SOURCE_CLUSTER,
            reason="кластер: большинство финалов серии",
        )


# Реестр overload-правил в порядке приоритета: первое решение выигрывает.
OVERLOADS: tuple = (
    DoublePlateOverload(),
    DachnayaOverload(),
    SharedNumberPairOverload(),
    ClusterAnchorOverload(),
)


def decide_with_overloads(
    ctx: ArbitrationContext, enabled: set[str] | None = None
) -> OverloadDecision | None:
    """
    Первое применившееся правило решает; иначе обычная логика арбитража.

    ``enabled`` — имена включённых правил (переключатели вкладки
    «Арбитраж»); None — все включённые по реестру.
    """

    for overload in OVERLOADS:
        if enabled is not None and overload.name not in enabled:
            continue
        if not overload.applies(ctx):
            continue
        decision = overload.decide(ctx)
        if decision is not None:
            return decision

    return None


# --- Переключатели правил (вкладка «Арбитраж») ------------------------------

OVERLOAD_SETTING_KEYS: dict[str, str] = {
    "double_plate": "overload_double_enabled",
    "dachnaya_vavilova": "overload_dachnaya_enabled",
    "shared_number_pair": "overload_shared_pair_enabled",
    "cluster_anchor": "overload_cluster_enabled",
}


def overload_enabled(name: str) -> bool:
    """Правило включено, если настройка явно не выключена (дефолт — включено)."""

    key = OVERLOAD_SETTING_KEYS[name]
    try:
        from app import settings_store

        value = settings_store.get(key)
    except Exception:  # noqa: BLE001 - без настроек правила работают как раньше
        return True

    if value is None:
        return True
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"0", "false", "no", "off"}


def enabled_overload_names() -> set[str]:
    return {
        name for name in OVERLOAD_SETTING_KEYS if overload_enabled(name)
    }


def public_overload_settings() -> dict[str, bool]:
    return {
        name: overload_enabled(name) for name in OVERLOAD_SETTING_KEYS
    }


def set_overload_settings(**values: bool | None) -> dict[str, bool]:
    """Сохранить переключатели (None — не менять) и вернуть текущие."""

    from app import settings_store

    for name, value in values.items():
        if value is None or name not in OVERLOAD_SETTING_KEYS:
            continue
        settings_store.set_value(OVERLOAD_SETTING_KEYS[name], bool(value))

    return public_overload_settings()


# --- Цвет серии ------------------------------------------------------------

_HIST_BINS = 4
_CLUSTER_EPS = 0.30
_MAX_VECTORS = 48


def _crop_histogram(path: str) -> tuple[float, ...] | None:
    """Нормированная RGB-гистограмма кропа (4×4×4); None — файла нет."""

    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - без PIL правило молча воздерживается
        return None

    try:
        with Image.open(path) as image:
            small = image.convert("RGB").resize((24, 24))
            pixels = list(small.getdata())
    except Exception:  # noqa: BLE001 - битый/отсутствующий кроп пропускаем
        return None

    bins = [0.0] * (_HIST_BINS**3)
    for red, green, blue in pixels:
        bins[
            (red * _HIST_BINS // 256) * 16
            + (green * _HIST_BINS // 256) * 4
            + (blue * _HIST_BINS // 256)
        ] += 1.0

    total = float(len(pixels)) or 1.0
    return tuple(value / total for value in bins)


def _l1_half(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    return 0.5 * sum(abs(x - y) for x, y in zip(a, b))


def color_stats_for_vectors(
    plate_number: str,
    vectors: list[tuple[float, ...]],
    times: list[float | None] | None = None,
) -> SeriesColorStats:
    """Кластеры и среднее попарное расстояние гистограмм серии."""

    vectors = list(vectors[:_MAX_VECTORS])
    span_seconds = 0.0
    if times:
        known = [t for t in times[:_MAX_VECTORS] if t is not None]
        if len(known) >= 2:
            span_seconds = max(known) - min(known)

    if not vectors:
        return SeriesColorStats(plate_number, 0, 0, 0.0)

    centroids: list[list[float]] = []
    counts: list[int] = []

    for vector in vectors:
        placed = False
        for index, centroid in enumerate(centroids):
            if _l1_half(vector, tuple(centroid)) <= _CLUSTER_EPS:
                counts[index] += 1
                weight = counts[index]
                for axis, value in enumerate(vector):
                    centroid[axis] += (value - centroid[axis]) / weight
                placed = True
                break
        if not placed:
            centroids.append(list(vector))
            counts.append(1)

    if len(vectors) < 2:
        mean_pairwise = 0.0
    else:
        total = 0.0
        pairs = 0
        for left in range(len(vectors)):
            for right in range(left + 1, len(vectors)):
                total += _l1_half(vectors[left], vectors[right])
                pairs += 1
        mean_pairwise = total / pairs if pairs else 0.0

    return SeriesColorStats(
        plate_number=plate_number,
        crops=len(vectors),
        clusters=len(centroids),
        mean_pairwise=mean_pairwise,
        span_seconds=span_seconds,
    )


# --- Обогащение контекстов в arbitrate_run ---------------------------------


def build_overload_contexts(
    cur, items: list, finals: dict[str, str | None]
) -> dict[str, ArbitrationContext]:
    """
    Контексты overload-правил по фото прогона.

    Триггер контекста — любое подозрение на адреса области: табличка
    области в кадре или слепок экрана области в DINO-кандидатах, лучшем
    DINO, финале гибрида или предыдущем финале. Для DINO-подозрений
    подтягиваются все кропы щитов (цвет серии по слотам), для табличечных
    — геометрия прочитанных номеров области. Вызывающий код обязан
    оборачивать в try/except: отказ обогащения = правила молчат.
    """

    from app.hybrid import series as series_mod

    photo_ids = [str(item.photo_id) for item in items]

    screen_addresses = sorted(
        {v["screen"] for v in DOUBLE_SCOPE.values()}
        | {DACHNAYA_ADDRESS_ID}
        | set(CLUSTER_ADDRESSES)
    )
    screen_fp_by_address: dict[int, str] = {}
    cur.execute(
        """
        SELECT af.address_id, af.fingerprint_id
        FROM public.address_fingerprints AS af
        JOIN public.fingerprints AS reg
          ON reg.fingerprint_id = af.fingerprint_id AND reg.active
        WHERE af.active AND af.address_id = ANY(%s)
        ORDER BY af.address_id, af.fingerprint_id
        """,
        (screen_addresses,),
    )
    address_fps_all: dict[int, list[str]] = {}
    for address_id, fingerprint_id in cur.fetchall():
        screen_fp_by_address.setdefault(int(address_id), str(fingerprint_id))
        address_fps_all.setdefault(int(address_id), []).append(
            str(fingerprint_id)
        )
    address_fps = {
        address_id: tuple(fps) for address_id, fps in address_fps_all.items()
    }

    scope_fps = set(screen_fp_by_address.values())

    def _candidate_scores(item) -> dict[str, float]:
        scores: dict[str, float] = {}
        for candidate in getattr(item, "candidates", None) or []:
            candidate_id = candidate.get("id")
            if candidate_id is not None and str(candidate_id) in scope_fps:
                scores[str(candidate_id)] = float(candidate.get("score") or 0.0)
        return scores

    suspected_ids: list[str] = []
    for item in items:
        photo_id = str(item.photo_id)
        probes = {
            str(getattr(item, "dino_best_id", "") or ""),
            str(finals.get(photo_id) or ""),
            str(getattr(item, "previous_final_id", "") or ""),
        }
        if probes & scope_fps or _candidate_scores(item):
            suspected_ids.append(photo_id)

    regions_by_photo: dict[str, list[PlateRegionInfo]] = {}

    if photo_ids:
        cur.execute(
            """
            SELECT pr.photo_id, pr.region_id, pr.plate_number, pr.plate_status,
                   pr.bbox_x, pr.bbox_w, pr.crop_path, p.width
            FROM public.photo_regions AS pr
            JOIN public.photos AS p ON p.photo_id = pr.photo_id
            WHERE pr.photo_id = ANY(%s)
              AND pr.kind = 'billboard'
              AND (
                    (pr.plate_status = 'DONE'
                     AND pr.plate_number = ANY(%s))
                    OR pr.photo_id = ANY(%s)
                  )
            """,
            (photo_ids, sorted(SCOPE_PLATES), suspected_ids),
        )
        for (
            photo_id,
            region_id,
            number,
            plate_status,
            bbox_x,
            bbox_w,
            crop_path,
            width,
        ) in cur.fetchall():
            center = float(bbox_x or 0) + 0.5 * float(bbox_w or 0)
            center_rel = center / float(width) if width else center
            regions_by_photo.setdefault(str(photo_id), []).append(
                PlateRegionInfo(
                    region_id=int(region_id),
                    plate_number=str(number or ""),
                    center_x_rel=center_rel,
                    crop_path=str(crop_path) if crop_path else None,
                    plate_status=str(plate_status or ""),
                )
            )

        # Слоты слева направо по геометрии кадра.
        for regions in regions_by_photo.values():
            regions.sort(key=lambda r: r.center_x_rel)
            for slot, region in enumerate(regions):
                object.__setattr__(region, "slot", slot)

    suspected_set = set(suspected_ids)
    contexts: dict[str, ArbitrationContext] = {}
    for item in items:
        photo_id = str(item.photo_id)
        regions = regions_by_photo.get(photo_id) or []
        if not regions and photo_id not in suspected_set:
            continue
        contexts[photo_id] = ArbitrationContext(
            photo_id=photo_id,
            item=item,
            hybrid_final_id=finals.get(photo_id),
            plate_regions=tuple(regions),
            screen_fp_by_address=dict(screen_fp_by_address),
            address_fps=dict(address_fps),
            dino_suspected=photo_id in suspected_set,
            scope_candidate_scores=_candidate_scores(item),
        )

    # Серии: цвет по номеру и якорь экрана из кадров с двумя табличками.
    usable = [
        item
        for item in items
        if series_mod._as_datetime(getattr(item, "taken_at", None))
        and getattr(item, "source_dir", None)
    ]

    if usable and contexts:
        histogram_cache: dict[str, tuple[float, ...] | None] = {}

        def histogram(path: str | None):
            if not path:
                return None
            if path not in histogram_cache:
                histogram_cache[path] = _crop_histogram(path)
            return histogram_cache[path]

        groups = series_mod._group(
            usable,
            series_mod._folder_key,
            gap_seconds=series_mod.DEFAULT_GAP_SECONDS,
        )
        for group in groups:
            group_contexts = [
                contexts[str(item.photo_id)]
                for item in group
                if str(item.photo_id) in contexts
            ]
            if not group_contexts:
                continue

            anchors = Counter()
            for ctx in group_contexts:
                scoped = sorted(
                    (
                        r
                        for r in ctx.plate_regions
                        if r.plate_number in DOUBLE_SCOPE
                    ),
                    key=lambda r: r.center_x_rel,
                )
                if len(scoped) >= 2 and (
                    len({r.plate_number for r in scoped}) >= 2
                ):
                    anchors[scoped[-1].plate_number] += 1

            screen_number = (
                anchors.most_common(1)[0][0] if anchors else None
            )

            vectors_by_number: dict[
                str, list[tuple[tuple[float, ...], float | None]]
            ] = {}
            vectors_by_slot: dict[
                int, list[tuple[tuple[float, ...], float | None]]
            ] = {}
            for ctx in group_contexts:
                taken = getattr(ctx.item, "taken_at", None)
                taken_ts = taken.timestamp() if taken is not None else None
                for region in ctx.plate_regions:
                    vector = histogram(region.crop_path)
                    if vector is None:
                        continue
                    if region.plate_number in DOUBLE_SCOPE:
                        vectors_by_number.setdefault(
                            region.plate_number, []
                        ).append((vector, taken_ts))
                    if ctx.dino_suspected:
                        vectors_by_slot.setdefault(region.slot, []).append(
                            (vector, taken_ts)
                        )

            def _stats(key, pairs):
                return color_stats_for_vectors(
                    key,
                    [vector for vector, _ in pairs],
                    times=[taken_ts for _, taken_ts in pairs],
                )

            stats_by_number = {
                number: _stats(number, pairs)
                for number, pairs in vectors_by_number.items()
            }
            stats_by_slot = {
                slot: _stats(f"slot{slot}", pairs)
                for slot, pairs in vectors_by_slot.items()
            }

            # Устойчивые номера серии (якоря для правил без своей таблички).
            numbered = [
                region.plate_number
                for ctx in group_contexts
                for region in ctx.plate_regions
                if region.plate_number and region.plate_status == "DONE"
            ]
            checked_numbers: tuple[str, ...] = ()
            if numbered:
                checked_numbers = tuple(
                    sorted(
                        number
                        for number, votes in Counter(numbered).items()
                        if votes >= 3 and votes / len(numbered) >= 0.75
                    )
                )

            # Большинство финалов соседей по серии (якорь кластеров).
            # Голоса считаем по прошлому вердикту Hybrid, а не по текущему
            # финалу: иначе ошибочный финал от прошлого арбитража (например
            # 92_v36/33_v33 по серии без видимой таблички) сам себя
            # подтверждает через «финалы» и закрепляет кластер навсегда.
            fp_to_address = {
                fp.lower(): address_id
                for address_id, fps in address_fps.items()
                for fp in fps
            }
            majority_votes: Counter = Counter()
            for mate in group:
                mate_fp = getattr(mate, "previous_final_id", None)
                if not mate_fp:
                    continue
                mate_address = fp_to_address.get(str(mate_fp).lower())
                if mate_address is not None:
                    majority_votes[mate_address] += 1
            majority_address_id = None
            total_votes = sum(majority_votes.values())
            if total_votes >= 2 and majority_votes:
                top_address, top_votes = majority_votes.most_common(1)[0]
                if top_votes / total_votes >= 0.75:
                    majority_address_id = top_address

            for ctx in group_contexts:
                if screen_number:
                    ctx.series_screen_number = screen_number
                ctx.series_plate_numbers = checked_numbers
                ctx.series_majority_address_id = majority_address_id
                for number, stats in stats_by_number.items():
                    if any(
                        r.plate_number == number for r in ctx.plate_regions
                    ):
                        ctx.series_color[number] = stats
                if ctx.dino_suspected:
                    for region in ctx.plate_regions:
                        slot_stats = stats_by_slot.get(region.slot)
                        if slot_stats is not None:
                            ctx.series_color_slot[region.slot] = slot_stats

    return contexts
